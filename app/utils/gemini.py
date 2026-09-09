"""
Gemini transport adapter — request shape, key rotation, response parsing.

WHY THIS EXISTS
  Sarvam is Indic-SOTA for STT / diarization, but a *weak general reasoner*.
  Gemini is the frontier reasoner that does post-call analysis (scoring,
  sentiment, digests, memory, briefs) when REASONING_PROVIDER=gemini. STT +
  diarization always stay on Sarvam.

WHAT LIVES HERE (and what does not)
  This module is a TRANSPORT: it turns our [{role, content}] messages into a
  generateContent request with a responseSchema, rotates GEMINI_API_KEYS on
  429/503, and parses the answer into an `ExtractResult`. Retries, the
  truncation escalation ladder, concurrency caps, the circuit breaker, cost,
  the `llm_generations` ledger and logging all live in `app.ai.gateway` —
  call `get_provider("gemini")` rather than this module directly.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.ai.errors import TruncatedError
from app.ai.gateway import EXTRACT_TEMPERATURE, ExtractResult
from app.config import settings

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_key_idx = 0  # rotates forward across GEMINI_API_KEYS on quota/rate errors
_TIMEOUT = httpx.Timeout(120.0, connect=10.0)

# Finish reasons that mean "ran out of budget," not "the model chose to stop."
_TRUNCATION_FINISH_REASONS = {"MAX_TOKENS"}

# Smallest output budget worth sending. Thinking tokens share the output
# budget on Gemini 3, so anything below this truncates before the JSON starts.
# This is a FLOOR for tiny requests only — the caller's budget is otherwise
# honoured as-is. The previous transport floored EVERY request at 32,768,
# which turned the memory and brief escalation ladders into three identical
# doomed attempts (audit finding A4).
MIN_OUTPUT_TOKENS = 4096

# Keys of the OpenAPI subset Gemini's `Schema` accepts in responseSchema.
# `minimum`/`maximum` are in the documented subset, so score bounds travel to
# the model; anything outside this list (e.g. `$schema`, `additionalProperties`)
# would 400 the request and is stripped.
_GEMINI_SCHEMA_KEYS = {
    "type", "format", "title", "description", "nullable", "enum", "maxItems", "minItems",
    "properties", "required", "minProperties", "maxProperties", "minLength", "maxLength",
    "pattern", "example", "anyOf", "propertyOrdering", "default", "items", "minimum", "maximum",
}


class GeminiTruncatedError(TruncatedError, ValueError):
    """Legacy name for `app.ai.errors.TruncatedError` raised by this transport.
    ValueError is kept in the MRO for callers that still catch that."""

    def __init__(self, message: str, *, max_tokens: Optional[int] = None,
                 completion_tokens: Optional[int] = None):
        super().__init__(message, max_tokens=max_tokens,
                         completion_tokens=completion_tokens if completion_tokens is not None else max_tokens)


def _keys() -> List[str]:
    return [k.strip() for k in (settings.gemini_api_keys or "").split(",") if k.strip()]


def _to_gemini(messages: List[Dict[str, str]]):
    """Convert our [{role, content}] messages → Gemini (systemInstruction, contents)."""
    sys_parts: List[str] = []
    contents: List[Dict[str, Any]] = []
    for m in messages:
        role = (m.get("role") or "user").lower()
        text = m.get("content") or ""
        if role == "system":
            sys_parts.append(text)
        else:
            contents.append({"role": "model" if role == "assistant" else "user",
                             "parts": [{"text": text}]})
    system_instruction = {"parts": [{"text": "\n\n".join(sys_parts)}]} if sys_parts else None
    return system_instruction, contents


def sanitize_response_schema(schema: Any) -> Any:
    """Recursively drop JSON-schema keywords Gemini's Schema type does not
    accept. `properties` maps field NAMES to sub-schemas, so its keys are kept
    verbatim and only its values are sanitised."""
    if not isinstance(schema, dict):
        return schema
    out: Dict[str, Any] = {}
    for key, value in schema.items():
        if key not in _GEMINI_SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: sanitize_response_schema(sub) for name, sub in value.items()}
        elif key == "items":
            out[key] = sanitize_response_schema(value)
        elif key == "anyOf" and isinstance(value, list):
            out[key] = [sanitize_response_schema(v) for v in value]
        else:
            out[key] = value
    return out


def _candidate_text(data: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """(answer text without thought parts, finishReason). Raises ValueError on
    a blocked prompt — that is not something a bigger budget fixes."""
    cands = data.get("candidates") or []
    if not cands:
        pf = (data.get("promptFeedback") or {}).get("blockReason")
        raise ValueError(f"Gemini returned no candidates (blockReason={pf})")
    cand = cands[0]
    parts = ((cand.get("content") or {}).get("parts")) or []
    text = "".join(p.get("text", "") for p in parts
                   if isinstance(p, dict) and not p.get("thought")).strip()
    return text, cand.get("finishReason")


def _parse(data: Dict[str, Any], *, effective_max_tokens: Optional[int] = None) -> Dict[str, Any]:
    """Pull the JSON answer out of a generateContent response (ignores thought parts).

    Raises `GeminiTruncatedError` (a `TruncatedError`) whenever the finish
    reason shows the token budget ran out before a usable answer came back —
    no text at all, or text cut off mid-JSON — so the gateway escalates the
    budget instead of re-issuing the identical request. A plain `ValueError`
    means something a bigger budget would not fix (blocked prompt, genuinely
    malformed output).
    """
    text, finish = _candidate_text(data)
    truncated = finish in _TRUNCATION_FINISH_REASONS
    if not text:
        if truncated:
            raise GeminiTruncatedError(
                f"Gemini truncated before emitting any content (finishReason={finish})",
                max_tokens=effective_max_tokens,
            )
        raise ValueError(f"Gemini returned empty content (finishReason={finish})")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        s, e = text.find("{"), text.rfind("}") + 1
        try:
            if s != -1 and e > s:
                return json.loads(text[s:e])
        except json.JSONDecodeError:
            pass
        if truncated:
            raise GeminiTruncatedError(
                f"Gemini truncated mid-output (finishReason={finish})",
                max_tokens=effective_max_tokens,
            )
        raise ValueError(f"Gemini output was not valid JSON: {text[:200]}")


def _usage(data: Dict[str, Any]) -> Dict[str, int]:
    u = data.get("usageMetadata") or {}
    return {
        "prompt_tokens": int(u.get("promptTokenCount") or 0),
        "completion_tokens": int(u.get("candidatesTokenCount") or 0),
        "thinking_tokens": int(u.get("thoughtsTokenCount") or 0),
    }


def gemini_extract(messages: List[Dict[str, str]], *, schema: Dict[str, Any],
                   tool_name: str = "extract", model: Optional[str] = None,
                   max_tokens: Optional[int] = 4000,
                   thinking_level: Optional[str] = None,
                   temperature: Optional[float] = None) -> ExtractResult:
    """
    Schema-constrained structured output from Gemini (responseMimeType=application/json
    + responseSchema — the Gemini-equivalent of forced tool-calling). `tool_name` is
    accepted for signature parity with sarvam_extract. Rotates GEMINI_API_KEYS on
    429/503; every other failure raises to the gateway, which owns retries.
    """
    keys = _keys()
    if not keys:
        raise RuntimeError("No GEMINI_API_KEYS configured in .env")
    mdl = model or settings.gemini_model
    level = thinking_level or settings.gemini_thinking_level
    system_instruction, contents = _to_gemini(messages)
    effective_max_tokens = max(int(max_tokens or MIN_OUTPUT_TOKENS), MIN_OUTPUT_TOKENS)

    gen_cfg: Dict[str, Any] = {
        "responseMimeType": "application/json",
        "responseSchema": sanitize_response_schema(schema),
        "temperature": EXTRACT_TEMPERATURE if temperature is None else temperature,
        "maxOutputTokens": effective_max_tokens,
    }
    if level:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": level}

    body: Dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
    if system_instruction:
        body["systemInstruction"] = system_instruction

    global _key_idx
    last_err: Optional[Exception] = None
    for _ in range(len(keys)):
        with _lock:
            idx = _key_idx % len(keys)
            key = keys[idx]
        # Key goes in a header, not the URL: httpx.HTTPStatusError.__str__ embeds
        # the full request URL, and callers log that exception message verbatim —
        # a `?key=...` query param would leak the key into application logs.
        url = f"{settings.gemini_base_url}/models/{mdl}:generateContent"
        r = httpx.post(url, json=body, timeout=_TIMEOUT, headers={"x-goog-api-key": key})
        if r.status_code in (429, 503):  # quota / rate limit / overloaded → rotate
            last_err = RuntimeError(f"Gemini {r.status_code}: {r.text[:160]}")
            logger.warning(f"Gemini key #{idx + 1}/{len(keys)} {r.status_code}; rotating")
            with _lock:
                if _key_idx % len(keys) == idx:
                    _key_idx = (idx + 1) % len(keys)
            continue
        r.raise_for_status()  # 4xx (bad request / auth) — surface it, never rotate
        payload = r.json()
        parsed = _parse(payload, effective_max_tokens=effective_max_tokens)
        text, _finish = _candidate_text(payload)
        return ExtractResult(parsed, raw=text, model=mdl, finish_reason="stop", **_usage(payload))
    raise RuntimeError(f"Gemini extract failed after {len(keys)} key(s): {last_err}")
