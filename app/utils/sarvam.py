"""
Sarvam AI transport — the provider for:
  - Speech-to-Text + speaker DIARIZATION (batch job, saaras:v3)  → transcription.py
  - Translation (Mayura)                                         → translation.py
  - Structured LLM extraction (sarvam-105b) when REASONING_PROVIDER=sarvam,
    reached through app.ai.gateway (never call sarvam_extract directly for
    analysis — the gateway owns retries, the truncation ladder, concurrency,
    the circuit breaker and the llm_generations ledger).

THREE-KEY ROTATION: keys come from SARVAM_API_KEYS (comma-separated in .env). When a
key hits insufficient-credits (402/403) or rate-limit (429), we advance to the next key
and retry the SAME call. When all keys are exhausted we raise — caller decides what to do.

This is the one place provider auth/rotation lives, so swapping or adding keys is config-only.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.ai.errors import SttTimeoutError, TruncatedError
from app.ai.gateway import EXTRACT_TEMPERATURE, ExtractResult
from app.config import settings

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_key_idx = 0  # which key we're currently using (module-global, rotates forward)


class SarvamTruncatedError(TruncatedError, ValueError):
    """Legacy name for `app.ai.errors.TruncatedError` raised by this transport.

    The generation hit max_tokens before the model finished its tool call —
    not a transient failure: retrying at the identical budget can only
    truncate again, so the gateway escalates the budget instead. ValueError
    stays in the MRO for callers that still catch that.
    """


# Ceiling on how long transcribe_file waits for a Sarvam batch STT job. The
# SDK's own default is 600s; a stuck job used to hold a pipeline thread for
# that long with an opaque TimeoutError. Read via os.environ because
# app/config.py is outside this phase's file ownership.
STT_WAIT_TIMEOUT_SECONDS = int(os.environ.get("AI_STT_WAIT_TIMEOUT_SECONDS", "900"))

# Brief pause before rotating on a 429 specifically — without it, a burst of rate-limit
# errors across all keys burns through the whole rotation in milliseconds with zero
# cooldown. Not applied to 403 (insufficient credits) — no amount of waiting fixes an
# exhausted quota, so that case should still rotate immediately.
_RATE_LIMIT_BACKOFF_SECONDS = 0.75
ROLE_MAPPING_VERSION = "semantic_v1"

# Budget for the speaker-role classification below. Measured 2026-08-31 on a real
# 30-turn call: at the shipped max_tokens=500 sarvam-105b truncated 5 times out of
# 5, and it still truncated at 2000, 4000 and 8000 — it reasons unboundedly on
# this particular task, non-deterministically (the same request at 4000 succeeded
# on one run and failed on another). Raising the ceiling alone therefore does not
# fix it, and cannot: this call sits inside the per-call STT path, so a ladder of
# 60-90s attempts would add minutes to every upload. Hence Gemini first — see
# _identify_roles.
_ROLE_CLASSIFY_SARVAM_TOKENS = 4000
_ROLE_CLASSIFY_GEMINI_TOKENS = 2000
_ROLE_CLASSIFY_ESCALATION = 2


def _keys() -> List[str]:
    return [k.strip() for k in (settings.sarvam_api_keys or "").split(",") if k.strip()]


def _log_usage(tool_name: str, resp: Any, max_tokens: Optional[int]) -> None:
    """Record what a generation actually cost, per stage.

    Every token budget in this codebase (_BASE_MAX_TOKENS=8000 and its
    doubling ladder) was set from one-off manual measurements written into
    code comments, because nothing ever logged real usage. A truncation costs
    a full 60-90s retry, so the budget matters — but so does knowing the p95
    rather than guessing. One INFO line per call is enough to size these from
    production traffic instead of anecdote.
    """
    u = getattr(resp, "usage", None)
    if u is None:
        return
    completion = getattr(u, "completion_tokens", None)
    prompt = getattr(u, "prompt_tokens", None)
    logger.info(
        f"sarvam usage tool={tool_name} prompt_tokens={prompt} "
        f"completion_tokens={completion} max_tokens={max_tokens}"
    )


def _client_for(key: str):
    from sarvamai import SarvamAI
    # Explicit timeout: the SDK's default read timeout is shorter than a long
    # reasoning generation (a full pre-call brief runs ~60-90s), which surfaced as
    # an opaque ReadTimeout mid-generation. See settings.sarvam_http_timeout.
    return SarvamAI(api_subscription_key=key, timeout=settings.sarvam_http_timeout)


def _is_quota_error(e: Exception) -> bool:
    """
    Only a 403 (insufficient credits) or 429 (rate limit) should rotate keys.
    Classify by status_code + the structured body message — NOT the raw repr, whose
    header dump contains noise like 'payment=()' that caused false rotations.
    """
    # 401 = invalid key (config error) — let it propagate, don't burn through all keys.
    # 402 = "No credits available" (insufficient_quota_error) — observed live on
    # 2026-09-07; previously only matched via the body-message fallback below.
    if getattr(e, "status_code", None) in (402, 403, 429):
        return True
    body = getattr(e, "body", None)
    msg = ""
    if isinstance(body, dict):
        err = body.get("error")
        msg = str(err.get("message", "") if isinstance(err, dict) else err).lower()
    return any(x in msg for x in (
        "insufficient", "quota", "credit", "exhaust", "rate limit", "too many requests",
    ))


def _is_rate_limit_error(e: Exception) -> bool:
    """429 specifically, as distinct from 403 (insufficient credits) — used to decide
    whether a brief backoff is worth it before rotating (see _RATE_LIMIT_BACKOFF_SECONDS)."""
    if getattr(e, "status_code", None) == 429:
        return True
    body = getattr(e, "body", None)
    msg = ""
    if isinstance(body, dict):
        err = body.get("error")
        msg = str(err.get("message", "") if isinstance(err, dict) else err).lower()
    return any(x in msg for x in ("rate limit", "too many requests"))


def _is_invalid_key_error(e: Exception) -> bool:
    """401 — this specific key is bad (revoked/typo'd), not a quota/rate issue.
    With a single configured key this is a config error worth failing loudly for,
    but with several keys rotating in `_run_with_rotation`, one bad key must not
    take down every request that happens to land on it — skip it and try the rest."""
    return getattr(e, "status_code", None) == 401


def _run_with_rotation(call: Callable[[Any], Any]) -> Any:
    """Run `call(client)`, rotating through all keys on quota/rate errors."""
    global _key_idx
    keys = _keys()
    if not keys:
        raise RuntimeError("No SARVAM_API_KEYS configured in .env")
    last_err: Optional[Exception] = None
    for _ in range(len(keys)):
        with _lock:
            idx = _key_idx % len(keys)
            key = keys[idx]
        try:
            return call(_client_for(key))
        except Exception as e:  # noqa: BLE001 — we classify below
            last_err = e
            if _is_quota_error(e):
                logger.warning(f"Sarvam key #{idx + 1}/{len(keys)} exhausted/limited "
                               f"({str(e)[:100]}); rotating to next key")
                if _is_rate_limit_error(e):
                    time.sleep(_RATE_LIMIT_BACKOFF_SECONDS)
                with _lock:
                    if _key_idx % len(keys) == idx:  # only advance once per exhaustion
                        _key_idx = (idx + 1) % len(keys)
                continue
            if _is_invalid_key_error(e) and len(keys) > 1:
                logger.error(f"Sarvam key #{idx + 1}/{len(keys)} rejected as invalid "
                             f"({str(e)[:100]}); skipping to next key — this key needs "
                             f"to be fixed or removed from SARVAM_API_KEYS")
                with _lock:
                    if _key_idx % len(keys) == idx:
                        _key_idx = (idx + 1) % len(keys)
                continue
            raise
    if last_err is not None and _is_invalid_key_error(last_err):
        raise RuntimeError(f"All {len(keys)} Sarvam keys are invalid. Last error: {last_err}")
    raise RuntimeError(f"All {len(keys)} Sarvam keys exhausted/limited. Last error: {last_err}")


# ---------------------------------------------------------------------------
# LLM chat (analysis, memory synthesis, translation)
# ---------------------------------------------------------------------------

def sarvam_chat(messages: List[Dict[str, str]], *, model: Optional[str] = None,
                temperature: Optional[float] = 0.2, max_tokens: Optional[int] = 4000,
                reasoning_effort: Optional[str] = "low") -> str:
    """
    One chat completion → the assistant text. Rotates keys on exhaustion.

    NOTE: sarvam-30b/105b are REASONING models — with the default effort they spend the
    whole token budget on hidden reasoning and return EMPTY content. We force
    reasoning_effort='low' so the budget goes to the actual answer (right for our
    structured-JSON extraction). Verified live: 'low' returns content, default returns None.
    """
    mdl = model or settings.sarvam_chat_model

    def call(client):
        kw: Dict[str, Any] = {"messages": messages, "model": mdl}
        if temperature is not None:
            kw["temperature"] = temperature
        if max_tokens is not None:
            kw["max_tokens"] = max_tokens
        if reasoning_effort is not None:
            kw["reasoning_effort"] = reasoning_effort
        resp = client.chat.completions(**kw)
        _log_usage("chat", resp, max_tokens)
        return resp.choices[0].message.content or ""

    return _run_with_rotation(call)


# Sampling temperature for every structured (tool-call) extraction. This path
# used to send NOTHING, so scoring ran at the provider's default. Measured on
# the stored analyses (2026-09-07): the SAME 30-turn transcript scored 16 times
# came back BANT 52-90 and agent total 22-74 — far beyond what wording
# differences explain. The value is now the gateway-wide constant so both
# providers sample identically.
_EXTRACT_TEMPERATURE = EXTRACT_TEMPERATURE


def _usage_counts(resp: Any) -> Tuple[int, int]:
    u = getattr(resp, "usage", None)
    return (int(getattr(u, "prompt_tokens", 0) or 0), int(getattr(u, "completion_tokens", 0) or 0))


def sarvam_extract(messages: List[Dict[str, str]], *, schema: Dict[str, Any],
                   tool_name: str = "extract", model: Optional[str] = None,
                   max_tokens: Optional[int] = 4000,
                   reasoning_effort: Optional[str] = "low",
                   temperature: Optional[float] = None) -> ExtractResult:
    """
    Schema-constrained structured output via FORCED tool-calling — the 2026 way to
    guarantee valid JSON (no 'return only JSON' prompt-and-pray, no unparseable output).

    The model's tool arguments are constrained to `schema`; we parse + return them as
    an `ExtractResult` (a dict carrying token usage + the raw payload for the ledger).
    Going straight to the tool call also stops the reasoning model from burning the
    whole token budget on hidden thinking. Rotates keys on exhaustion.
    """
    mdl = model or settings.sarvam_chat_model
    temp = _EXTRACT_TEMPERATURE if temperature is None else temperature
    tools = [{"type": "function", "function": {
        "name": tool_name,
        "description": "Return the structured analysis result. Fill every field.",
        "parameters": schema,
    }}]
    tool_choice = {"type": "function", "function": {"name": tool_name}}

    def call(client):
        kw: Dict[str, Any] = {"messages": messages, "model": mdl,
                              "tools": tools, "tool_choice": tool_choice, "temperature": temp}
        if max_tokens is not None:
            kw["max_tokens"] = max_tokens
        if reasoning_effort is not None:
            kw["reasoning_effort"] = reasoning_effort
        resp = client.chat.completions(**kw)
        parsed, raw = _tool_payload(resp, tool_name=tool_name, max_tokens=max_tokens)
        prompt_tokens, completion_tokens = _usage_counts(resp)
        return ExtractResult(parsed, raw=raw, model=mdl, prompt_tokens=prompt_tokens,
                             completion_tokens=completion_tokens, finish_reason="stop")

    return _run_with_rotation(call)


def _tool_payload(resp: Any, *, tool_name: str, max_tokens: Optional[int]) -> Tuple[Dict[str, Any], str]:
    """(parsed tool arguments, raw text) from one chat completion, or raise:
    `SarvamTruncatedError` when the budget ran out, `ValueError` /
    `JSONDecodeError` on a genuine contract break."""
    choice = resp.choices[0]
    msg = choice.message
    tcs = getattr(msg, "tool_calls", None) or []
    finish = getattr(choice, "finish_reason", None)
    if tcs:
        args = tcs[0].function.arguments
        if isinstance(args, str):
            args = args.strip()
            if not args:
                # An EMPTY tool-call payload is a provider contract violation,
                # not an empty answer — and returning {} for it was silent data
                # corruption. Observed live 2026-09-07: sarvam-105b emitted a
                # tool call with no arguments; `{}` flowed into
                # lead_analyzer._assemble, every clamp() fell back to its floor,
                # the absent lead_verdict defaulted to "Cold", and the pipeline
                # persisted a fully-shaped all-zero analysis with status
                # "completed" — indistinguishable, to every screen and every
                # aggregate, from a real call that genuinely scored 0.
                # Raise so the gateway's retry loop re-issues (this is transient:
                # the same call succeeded on the surrounding attempts) and, if it
                # persists, the call is marked FAILED with a retry banner instead
                # of silently wrong.
                raise ValueError(
                    f"Sarvam returned a '{tool_name}' tool call with EMPTY arguments "
                    f"(finish_reason={finish}) — no analysis was produced"
                )
            try:
                return json.loads(args), args
            except json.JSONDecodeError as e:
                # Half-written arguments (`{"steps": [{"title": "Greet` …) are the
                # OTHER face of hitting max_tokens: the model got far enough to
                # start the tool call, so `tool_calls` is present, but the JSON was
                # cut mid-string. Classify it by finish_reason so the gateway
                # escalates the budget instead of re-issuing the same doomed
                # request. A malformed payload that did NOT run out of room is a
                # genuine contract break and still raises JSONDecodeError.
                if finish == "length":
                    _, used = _usage_counts(resp)
                    raise SarvamTruncatedError(
                        f"Sarvam '{tool_name}' tool arguments truncated at "
                        f"max_tokens={max_tokens} (finish_reason=length, "
                        f"completion_tokens={used}) — raise max_tokens for this call",
                        max_tokens=max_tokens, completion_tokens=used,
                    ) from e
                raise
        parsed = args or {}
        return parsed, json.dumps(parsed, ensure_ascii=False)
    # Fallback: model answered in content instead of a tool call.
    content = (getattr(msg, "content", None) or "").strip()
    if content:
        start, end = content.find("{"), content.rfind("}") + 1
        if start != -1 and end > start:
            try:
                parsed = json.loads(content[start:end])
            except json.JSONDecodeError:
                # The FIRST '{' to LAST '}' span isn't guaranteed to be
                # valid JSON on its own — prose that mentions more than
                # one JSON-looking snippet (two separate examples, or a
                # brace pair quoted from the transcript being discussed)
                # produces a span that's neither one. This used to raise
                # a raw, uncaught JSONDecodeError here instead of falling
                # through to the same clear "no tool_call and no
                # parseable content" error truly empty content gets.
                parsed = None
            # A dict is the only shape a real analysis answer can take;
            # a span bounded by '{' and '}' can only parse to an object
            # if it parses at all, so this is defensive rather than a
            # case that's actually been observed.
            if isinstance(parsed, dict):
                return parsed, content
    # No tool call AND no content almost always means the generation was cut off
    # at max_tokens before the model finished emitting tool arguments — the
    # reasoning tokens are spent first, so a budget that is merely "generous for
    # the answer" still yields a completely empty message. Say so explicitly:
    # "no tool_call and no parseable content" on its own sent debugging down a
    # provider/schema rabbit hole. A truncation is NOT transient — retrying the
    # same request with the same budget can only fail again.
    if finish == "length":
        _, used = _usage_counts(resp)
        raise SarvamTruncatedError(
            f"Sarvam response truncated at max_tokens={max_tokens} "
            f"(finish_reason=length, completion_tokens={used}) before it emitted the "
            f"'{tool_name}' tool call — raise max_tokens for this call",
            max_tokens=max_tokens, completion_tokens=used,
        )
    raise ValueError(
        f"Sarvam returned no tool_call and no parseable content (finish_reason={finish})"
    )


def sarvam_translate_text(
    text: str,
    *,
    source_language_code: str,
    target_language_code: str = "en-IN",
    mode: str = "modern-colloquial",
) -> str:
    """Translate with Sarvam's dedicated Indic translation API.

    Translation used to go through the general-purpose chat model. That model
    is useful for reasoning, but it paraphrased and occasionally invented
    details in short Telugu call turns. Mayura/Sarvam-Translate is the provider
    API designed for faithful Indic translation and preserves conversational
    meaning substantially better.
    """
    if not text.strip():
        return text

    def call(client):
        model = settings.sarvam_translate_model
        response = client.text.translate(
            input=text,
            source_language_code=source_language_code,
            target_language_code=target_language_code,
            # Sarvam-Translate supports formal mode only; Mayura supports the
            # conversational mode that is a better fit for call transcripts.
            mode="formal" if model == "sarvam-translate:v1" else mode,
            model=model,
        )
        return (response.translated_text or "").strip()

    return _run_with_rotation(call)


# ---------------------------------------------------------------------------
# Speech-to-Text + diarization (batch job)
# ---------------------------------------------------------------------------

def _seconds_to_mmss(sec: Any) -> str:
    try:
        s = max(0, int(float(sec)))
    except (TypeError, ValueError):
        return "00:00"
    return f"{s // 60:02d}:{s % 60:02d}"


def _identify_roles(messages: List[Dict[str, str]], schema: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Run the AGENT/LEAD classification, preferring whichever provider can
    actually answer it.

    Gemini first when configured: measured, it returns in ~6s where sarvam-105b
    burned its entire budget on reasoning and emitted nothing at 500, 2000, 4000
    AND 8000 tokens. That is not a budget that needs raising — it is the wrong
    model for a one-token classification that blocks the STT pipeline. This is
    deliberately NOT governed by settings.reasoning_provider: that switch chooses
    the brain for post-call ANALYSIS, whereas this is a latency-critical support
    step inside transcription — so each provider is named explicitly.

    Falls back to Sarvam (with one escalated retry, no transient retries — each
    attempt costs 40-90s inside the STT path) whenever Gemini is absent or
    errors, so a deployment with no GEMINI_API_KEYS still works — just less
    reliably. Returns None if nothing answered; the caller then keeps the
    transcript and marks the mapping unverified rather than failing the call.
    """
    from app.ai.gateway import get_provider, load_prompt

    prompt = load_prompt("role_classify")
    input_text = messages[-1].get("content", "") if messages else ""
    common = dict(prompt=prompt, schema=schema, messages=messages, input_text=input_text,
                  stage="role_classify", max_retries=0)
    if settings.gemini_api_keys:
        try:
            return get_provider("gemini").generate_structured(
                max_output_tokens=_ROLE_CLASSIFY_GEMINI_TOKENS,
                ceiling=_ROLE_CLASSIFY_GEMINI_TOKENS * _ROLE_CLASSIFY_ESCALATION, **common,
            ).parsed
        except Exception as e:  # noqa: BLE001 — any Gemini failure just falls through
            logger.warning(f"Gemini role classification failed ({str(e)[:100]}); trying Sarvam")
    try:
        return get_provider("sarvam").generate_structured(
            max_output_tokens=_ROLE_CLASSIFY_SARVAM_TOKENS,
            ceiling=_ROLE_CLASSIFY_SARVAM_TOKENS * _ROLE_CLASSIFY_ESCALATION, **common,
        ).parsed
    except Exception as e:  # noqa: BLE001 — fail soft; STT must stay usable
        logger.warning(f"role classification failed: {str(e)[:100]}")
        return None


def _infer_agent_speaker(
    entries: List[Dict[str, Any]], speaker_ids: List[Any]
) -> "tuple[Any, Optional[str]]":
    """Identify the telecaller by conversational role, never turn order.

    Call recordings can begin after the lead has already said hello, so "first
    speaker = agent" swaps the full conversation surprisingly often. The STT
    provider supplies speaker separation but not business roles; this small
    constrained classification step maps those stable speaker IDs to the person
    representing the company.

    Returns (agent_speaker_id, confidence). confidence is the classifier's own
    "high"/"medium"/"low" self-rating (schema-required, but previously read
    and then discarded — a "low" answer was persisted identically to a "high"
    one, with nothing distinguishing a shaky guess from a confident one). None
    for confidence means either there was only one speaker to begin with, or
    classification didn't run/answer at all (caller falls back to turn order).
    """
    if len(speaker_ids) <= 1:
        return (speaker_ids[0] if speaker_ids else None, None)

    labels = {sid: f"SPEAKER_{i + 1}" for i, sid in enumerate(speaker_ids)}
    label_to_id = {label: sid for sid, label in labels.items()}
    lines = []
    used_chars = 0
    for entry in entries:
        text = (entry.get("transcript") or "").strip()
        sid = entry.get("speaker_id")
        if not text or sid not in labels:
            continue
        line = f"{labels[sid]}: {text}"
        # Role cues are concentrated in introductions, qualification questions,
        # and product explanations. Keep enough conversation for those cues
        # without sending an unbounded transcript to the classifier.
        if used_chars + len(line) > 8000:
            break
        lines.append(line)
        used_chars += len(line)

    schema = {
        "type": "object",
        "properties": {
            "agent_speaker": {
                "type": "string",
                "enum": list(label_to_id),
            },
            "confidence": {
                "type": "string",
                "enum": ["high", "medium", "low"],
            },
        },
        "required": ["agent_speaker", "confidence"],
    }
    from app.ai.prompts import load_prompt

    try:
        result = _identify_roles(
            [
                {"role": "system", "content": load_prompt("role_classify").text},
                {"role": "user", "content": "\n".join(lines)},
            ],
            schema,
        )
        if result:
            inferred = label_to_id.get(result.get("agent_speaker"))
            if inferred is not None:
                return (inferred, result.get("confidence"))
    except Exception as exc:  # fail soft; STT must still be usable
        logger.warning("Speaker-role classification failed; using fallback: %s", exc)

    return (None, None)


def reclassify_transcript_roles(turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Repair AGENT/USER labels while preserving turn order and text.

    Used for older stored transcripts created before semantic speaker-role
    mapping was added. Requires the stable ``speaker_id`` emitted by Sarvam's
    diarizer; if it is unavailable, the original labels are preserved.
    """
    speaker_ids: List[Any] = []
    entries: List[Dict[str, Any]] = []
    for turn in turns:
        text = (turn.get("content") or "").strip()
        sid = turn.get("speaker_id")
        if not text or sid is None:
            continue
        if sid not in speaker_ids:
            speaker_ids.append(sid)
        entries.append({"speaker_id": sid, "transcript": text})

    if len(speaker_ids) < 2:
        return [dict(turn) for turn in turns]

    agent_speaker, _confidence = _infer_agent_speaker(entries, speaker_ids)
    if agent_speaker is None:
        raise RuntimeError("Speaker-role classifier returned no agent")
    repaired = []
    for turn in turns:
        updated = dict(turn)
        sid = turn.get("speaker_id")
        if sid is not None:
            updated["role"] = "AGENT" if sid == agent_speaker else "USER"
        repaired.append(updated)
    return repaired


def _parse_diarized(output_dir: str) -> Dict[str, Any]:
    """
    Turn Sarvam's diarized JSON into our turn contract:
      {"turns": [{"role":"AGENT|USER","content","timestamp","speaker_id"}], "full_text", "language"}

    Speaker→role mapping is inferred from what each participant says. Sarvam
    diarization separates voices but does not identify which voice belongs to
    the telecaller, and the lead may be the first audible speaker.
    """
    files = sorted(glob.glob(os.path.join(output_dir, "*.json")))
    if not files:
        return {"turns": [], "full_text": "", "language": "unknown", "quality": "failed", "error": "no Sarvam output json"}

    try:
        with open(files[0], "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        return {"turns": [], "full_text": "", "language": "unknown", "quality": "failed",
                "error": f"corrupt Sarvam output json: {e}"}

    lang = (data.get("language_code") or "unknown").split("-")[0] or "unknown"

    # Contract check: the job succeeded (we already returned above if there was no
    # output file at all), so the output JSON must contain at least one of the two
    # keys we know how to read — `diarized_transcript` (2-speaker case) or the
    # top-level `transcript` fallback (single-speaker/non-diarized case). If neither
    # is present, Sarvam has changed the response shape under us; that must raise
    # loudly instead of silently degrading to an empty result indistinguishable from
    # a genuinely silent recording.
    has_diarized_key = "diarized_transcript" in data
    has_transcript_key = "transcript" in data
    if not has_diarized_key and not has_transcript_key:
        raise RuntimeError(
            "Sarvam STT response shape not recognized: expected top-level key "
            "'diarized_transcript' (with nested 'entries') or 'transcript', found "
            f"neither. Got top-level keys: {sorted(data.keys())}"
        )

    diarized = data.get("diarized_transcript")
    if has_diarized_key and not (isinstance(diarized, dict) and "entries" in diarized):
        # The key exists but has been restructured (e.g. renamed to something other
        # than "entries") — also an unrecognized shape, not a legitimately-empty one.
        raise RuntimeError(
            "Sarvam STT response shape not recognized: 'diarized_transcript' is "
            f"present but has no 'entries' key. Got: {diarized!r}"
        )

    # A present `diarized_transcript` with an empty (or absent) `entries` list is the
    # legitimate "diarization ran, nothing was said" case — not a schema break.
    entries = (diarized.get("entries") or []) if has_diarized_key else []
    turns: List[Dict[str, Any]] = []
    role_mapping = ROLE_MAPPING_VERSION

    if entries:
        # Ignore empty segments when establishing the real speaker set.
        order: List[Any] = []
        for e in entries:
            if not (e.get("transcript") or "").strip():
                continue
            sid = e.get("speaker_id")
            if sid not in order:
                order.append(sid)
        agent_speaker, confidence = _infer_agent_speaker(entries, order)
        if agent_speaker is None:
            # Keep transcription available during a temporary classifier/API
            # outage, but do not mark this mapping as semantically verified.
            agent_speaker = order[0] if order else None
            role_mapping = "first_speaker_fallback_v1"
        elif confidence == "low":
            # The classifier answered but flagged its own guess as shaky —
            # still very likely better than turn order, but shipping this
            # identically to a confident mapping is exactly how a swapped
            # AGENT/USER label goes unnoticed (it silently inverts scoring
            # downstream). Distinguish it so callers can treat it with the
            # same caution as the fallback case.
            role_mapping = "semantic_v1_low_confidence"
        role_map = {sid: ("AGENT" if sid == agent_speaker else "USER") for sid in order}
        for e in entries:
            text = (e.get("transcript") or "").strip()
            if not text:
                continue
            turns.append({
                "role": role_map.get(e.get("speaker_id"), "USER"),
                "content": text,
                "timestamp": _seconds_to_mmss(e.get("start_time_seconds")),
                "speaker_id": e.get("speaker_id"),
            })
    else:
        text = (data.get("transcript") or "").strip()
        if text:
            turns = [{"role": "AGENT", "content": text, "timestamp": "00:00"}]

    words = sum(len((t.get("content") or "").split()) for t in turns)
    # Heuristic quality flag (no per-word confidence on the batch API): failed / low / ok.
    quality = "failed" if not turns else ("low" if (len(turns) < 2 or words < 20) else "ok")
    return {
        "turns": turns,
        "full_text": " ".join(t["content"] for t in turns),
        "language": lang,
        "quality": quality,
        "role_mapping": role_mapping,
    }


def transcribe_file(audio_path: str, *, mode: Optional[str] = None,
                    with_diarization: bool = True, num_speakers: int = 2,
                    language_code: str = "unknown") -> Dict[str, Any]:
    """
    Batch STT with speaker diarization. Returns our turn contract. Rotates keys.
    `mode`: 'transcribe' (original language) or 'translate' (→ English). Default from config.
    """
    if not os.path.exists(audio_path):
        return {"turns": [], "full_text": "", "language": "unknown", "quality": "failed", "error": "file not found"}

    stt_mode = mode or settings.sarvam_stt_mode

    def call(client):
        job = client.speech_to_text_job.create_job(
            model=settings.sarvam_stt_model,
            mode=stt_mode,
            with_diarization=with_diarization,
            with_timestamps=True,
            language_code=language_code,
            num_speakers=num_speakers,
        )
        job.upload_files(file_paths=[audio_path], timeout=600)
        job.start()
        # Diarization is BATCH-only on Sarvam (sync STT can't do it), so this job is the
        # only path to a 2-speaker transcript. Its latency is Sarvam's queue/processing
        # (~30s for a 2-min call), not our code — poll tighter (2s vs default 5s) to shave
        # the detection slack. This runs in the background ProcessingJob queue, so it never
        # blocks the user (upload → 202 + call_id → poll status). The wait is
        # bounded (STT_WAIT_TIMEOUT_SECONDS): a job Sarvam never finishes must
        # not hold a worker thread forever.
        try:
            job.wait_until_complete(poll_interval=2, timeout=STT_WAIT_TIMEOUT_SECONDS)
        except TimeoutError as e:
            raise SttTimeoutError(
                f"Sarvam STT job {job.job_id} did not complete within "
                f"{STT_WAIT_TIMEOUT_SECONDS}s (AI_STT_WAIT_TIMEOUT_SECONDS); giving up so the "
                f"pipeline thread is released"
            ) from e
        if job.is_failed():
            raise RuntimeError(f"Sarvam STT job {job.job_id} failed")
        out_dir = tempfile.mkdtemp(prefix="sarvam_stt_")
        job.download_outputs(output_dir=out_dir)
        return _parse_diarized(out_dir)

    return _run_with_rotation(call)
