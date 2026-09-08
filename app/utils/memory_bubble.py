"""
Memory Bubble engine — the LeadPilot moat.

A memory bubble is a per-contact (phone number) cumulative store of everything
the AI has learned across ALL calls with that person. It powers:
  - The Lead Detail "Memory Bubble" card (facts with Call #N attribution)
  - AI script generation before the next call
  - Cumulative BANT / verdict evolution

Design:
  - Keyed by `contact_key` (phone number in production; a name-slug today since
    the current dataset has no phone field — backend swaps this for `lead.phone`).
  - Rebuilt incrementally: each new call's lead_analysis is MERGED into the bubble.
    We re-synthesise with the LLM so duplicate / superseded facts collapse
    (e.g. "budget 50L" in call 1 -> "budget confirmed 80L-1Cr" in call 2).
  - Every fact carries: category, the call_index it came from, and confidence.

The LLM call is small (summaries only, never raw transcripts), so it stays fast
and cheap even with many calls.
"""

import logging
import re
from typing import Dict, Any, List, Optional

from app.ai import gateway
from app.ai.prompts import load_prompt
from app.config import settings

logger = logging.getLogger(__name__)

# Retries are gateway policy (transient failures back off; truncations
# escalate). Without retries a single transient error permanently regressed
# a contact's real, multi-call memory bubble back to "no history yet" (see
# build()'s failure path below), since this rebuild runs after every call.
_MAX_RETRIES = gateway.MAX_RETRIES

# sarvam-105b is a REASONING model: hidden reasoning tokens come out of the SAME
# max_tokens budget as the answer. Measured 2026-08-31 against six real analysed
# calls for one contact, the old flat 2000 truncated on ALL THREE attempts
# (finish_reason=length, completion_tokens=2000) — so build() returned None and,
# because every caller guards on `if not bubble`, the contact's memory silently
# never updated. Start high and escalate on truncation (see _call); unused budget
# is free, only generated tokens are billed. Same fix as lead_analyzer.py and
# precall_brief.py.
_BASE_MAX_TOKENS = 8000
_TOKEN_ESCALATION = gateway.TOKEN_ESCALATION

# Bounds the memory-bubble prompt to the most recent N calls regardless of how many
# total calls a contact has had. Without this, a high-touch lead's every new call
# re-sent the full history to the LLM, so both latency and cost grew unbounded with
# call count. Older facts aren't lost — they were already folded into the fact list
# by earlier builds; this just stops re-deriving them from raw history every time.
_MAX_MEMORY_CALLS = 15

# Categories shown in the Figma memory bubble (colored dots map to these)
FACT_CATEGORIES = [
    "budget",          # green   — "Confirmed budget ₹80L–₹1Cr"
    "concern",         # orange  — "Worried about project completion timeline"
    "decision_maker",  # purple  — "Wife's opinion needed before decision"
    "preference",      # purple  — "Prefers Phase 2 over Phase 3 location"
    "commitment",      # blue    — "Agreed to site visit this weekend"
    "objection",       # red     — "Thinks price is higher than Sobha"
    "personal",        # gray    — "Works in IT, has a 4-year-old"
]

# Versioned in app/ai/prompts/memory.md — a str.format template taking
# {shown_desc} and {calls_block}. The one-line system message stays here: it
# carries no instructions, the template is the prompt.
_MEMORY_PROMPT_FILE = load_prompt("memory")
_MEMORY_PROMPT = _MEMORY_PROMPT_FILE.text
_MEMORY_SYSTEM = "You synthesise cumulative sales memory for a prospect."

# Schema for FORCED tool-calling (guaranteed-valid JSON — plain-prompt JSON is unreliable
# on Sarvam's reasoning models, same reason the analyzer uses tool-calling).
_MEMORY_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {"type": "array", "items": {"type": "object", "properties": {
            "category": {"type": "string", "enum": FACT_CATEGORIES},
            "text": {"type": "string"},
            "call_index": {"type": "integer"},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        }, "required": ["category", "text"]}},
        "cumulative_bant": {"type": "object", "properties": {
            d: {"type": "object", "properties": {
                "score": {"type": "integer", "minimum": 0, "maximum": 25},
                "note": {"type": "string"},
            }} for d in ("budget", "authority", "need", "timeline")
        }},
        "running_verdict": {"type": "string", "enum": ["Hot", "Warm", "Cold", "Junk"]},
        "sentiment_trend": {"type": "string", "enum": ["improving", "declining", "flat", "mixed"]},
        "open_objections": {"type": "array", "items": {"type": "string"}},
        "pending_commitments": {"type": "array", "items": {"type": "string"}},
        "next_call_strategy": {"type": "string"},
        "headline": {"type": "string"},
    },
    "required": ["facts", "running_verdict", "headline"],
}


class MemoryBubbleBuilder:
    def __init__(self):
        # Follows REASONING_PROVIDER, the same switch LeadAnalyzer and
        # PreCallBriefGenerator use. This module used to hardcode Sarvam, so
        # setting REASONING_PROVIDER=gemini moved scoring and pre-call briefs
        # to Gemini but silently left memory synthesis on Sarvam — a split
        # brain across the three features that read the same contact history,
        # and an outage on the unselected provider that nothing explained.
        self.provider = (settings.reasoning_provider or "sarvam").lower()
        self.model = gateway.get_provider(self.provider).default_model()

    def build(self, contact_key: str, calls: List[Dict[str, Any]], *,
              org_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        calls: list (oldest first) of dicts:
          {"call_id", "timestamp", "analysis": <lead_analysis dict>}
        Returns the memory bubble dict, or None if it couldn't be built.
        `org_id` only labels the ledger row; the newest call's id is the
        call_id the generation is attributed to.

        Deliberately returns None (not a minimal/empty bubble) on failure —
        this runs after EVERY call analysed for a contact, and every caller
        (see _build_and_store_memory / _rebuild_memory_for_call in
        app/api/calls.py) already skips the DB write on a falsy result. An
        empty-but-truthy bubble used to sail past that guard and overwrite a
        real, multi-call memory with "no history yet" on a single transient
        provider error — silent data loss on the product's own stated moat.
        """
        if not calls:
            return None

        total_calls = len(calls)
        recent_calls = calls[-_MAX_MEMORY_CALLS:]
        # Absolute call number of recent_calls[0], so "CALL N" labels (and the
        # call_index the LLM attributes facts to) stay correct against the full
        # history even though only the tail of it is shown in the prompt.
        start_index = total_calls - len(recent_calls) + 1
        shown_desc = "most recent 15" if total_calls > len(recent_calls) else "every"
        calls_block = self._format_calls(recent_calls, start_index=start_index)

        try:
            logger.info(
                f"Building memory bubble for {contact_key} from {len(recent_calls)}/{total_calls} call(s)"
            )
            with gateway.generation_context(call_id=calls[-1].get("call_id"), org_id=org_id):
                data = self._call(calls_block, shown_desc)
            if not data:
                return None

            data["contact_key"] = contact_key
            data["total_calls"] = total_calls
            data["last_call_id"] = calls[-1].get("call_id")
            data["last_call_at"] = calls[-1].get("timestamp")
            data["facts"] = self._sanitise_facts(data.get("facts", []), total_calls)
            return data
        except Exception as e:
            logger.error(f"Memory bubble build failed for {contact_key}: {e}", exc_info=True)
            return None

    def _call(self, calls_block: str, shown_desc: str) -> Optional[Dict[str, Any]]:
        """One structured call through the gateway (retries, x2 truncation
        ladder 8k -> 16k -> 32k, breaker, ledger). Returns None after the
        gateway gives up — build() then leaves the stored bubble untouched."""
        user = _MEMORY_PROMPT.format(calls_block=calls_block, shown_desc=shown_desc)
        messages = [{"role": "system", "content": _MEMORY_SYSTEM}, {"role": "user", "content": user}]
        try:
            return gateway.get_provider(self.provider).generate_structured(
                prompt=_MEMORY_PROMPT_FILE, schema=_MEMORY_SCHEMA, messages=messages, input_text=user,
                stage="memory", max_output_tokens=_BASE_MAX_TOKENS, model=self.model,
            ).parsed
        except Exception as e:  # noqa: BLE001 — gateway already retried; report and degrade
            logger.error(f"memory_bubble failed after retries: {e}")
            return None

    # ------------------------------------------------------------------

    @staticmethod
    def _format_calls(calls: List[Dict[str, Any]], start_index: int = 1) -> str:
        """Compact each call's analysis into a short block (never raw transcript)."""
        blocks = []
        for offset, c in enumerate(calls):
            i = start_index + offset
            a = c.get("analysis") or {}
            summary = a.get("call_summary") or {}
            ents = a.get("entities") or {}
            bant = a.get("bant_breakdown") or {}
            parts = [
                f"--- CALL {i} (id={c.get('call_id')}, at={c.get('timestamp')}) ---",
                f"verdict: {a.get('lead_verdict')} (bant {a.get('bant_score')})",
                f"headline: {summary.get('headline')}",
            ]
            if ents:
                parts.append(
                    "entities: "
                    + ", ".join(
                        f"{k}={ents.get(k)}"
                        for k in ("budget", "authority", "need", "timeline", "location", "product_interest")
                        if ents.get(k)
                    )
                )
            if ents.get("objections"):
                parts.append("objections: " + "; ".join(ents["objections"]))
            if summary.get("commitments_made"):
                parts.append("commitments: " + "; ".join(summary["commitments_made"]))
            if bant:
                parts.append(
                    "bant_notes: "
                    + ", ".join(f"{d}={bant.get(d, {}).get('reason')}" for d in ("budget", "authority", "need", "timeline"))
                )
            # Drop only fields that rendered as a bare null (": None"), not legit
            # content that happens to end in the word "None".
            blocks.append("\n".join(p for p in parts if p and not str(p).rstrip().endswith(": None")))
        return "\n\n".join(blocks)

    @staticmethod
    def _sanitise_facts(facts: List[Dict[str, Any]], n_calls: int) -> List[Dict[str, Any]]:
        clean = []
        for f in facts[:8]:
            cat = f.get("category", "personal")
            if cat not in FACT_CATEGORIES:
                cat = "personal"
            ci = f.get("call_index", n_calls)
            try:
                ci = max(1, min(int(ci), n_calls))
            except (ValueError, TypeError):
                ci = n_calls
            text = str(f.get("text", "")).strip()
            if text:
                clean.append({"category": cat, "text": text, "call_index": ci,
                              "confidence": f.get("confidence", "medium")})
        return clean


_builder: Optional[MemoryBubbleBuilder] = None


def get_builder() -> MemoryBubbleBuilder:
    global _builder
    if _builder is None:
        _builder = MemoryBubbleBuilder()
    return _builder


def build_memory_bubble(contact_key: str, calls: List[Dict[str, Any]], *,
                        org_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    return get_builder().build(contact_key, calls, org_id=org_id)


def contact_key_from_call_id(call_id: str) -> str:
    """
    TEMPORARY: derive a stable contact key from call_id so multiple calls to the
    same person group together in today's phone-less dataset.

    call_abdul_latif_02ce678a   -> abdul_latif
    call_nitish_1.2_0ec60fcd    -> nitish      (version marker dropped so repeat
    call_nitish_b1043aec        -> nitish       calls to one person group together)

    BACKEND: replace every call to this with the real `lead.phone`.
    """
    s = re.sub(r"^call_", "", call_id)
    s = re.sub(r"_[0-9a-f]{6,}$", "", s)   # strip trailing uuid fragment
    s = re.sub(r"_\d+\.\d+$", "", s)       # strip version marker like _1.2
    return s or call_id


def normalize_phone(phone: Optional[str]) -> str:
    """Normalise a phone number into a stable contact_key.

    Keeps only digits, drops a leading Indian country code (91) when the result
    is a 12-digit 91XXXXXXXXXX, so the same person dialled as +91 98765 43210,
    098765 43210, or 9876543210 all collapse to one key. Returns "" for empty /
    junk input so callers can fall back to a name slug via `or`.

    This is the canonical contact key going forward — phone is a far more stable
    identity than the name-slug that contact_key_from_call_id derives, which
    collides on same-name contacts and breaks history on a name edit.
    """
    if not phone:
        return ""
    digits = re.sub(r"\D+", "", phone)
    # Iteratively peel IDD ("00"), country-code ("91"), and trunk ("0")
    # prefixes so +91 98765 43210, 0091 98765 43210 (full IDD dial-out),
    # 098765 43210, and a stray leftover "0" after stripping "91" (e.g. a
    # contact re-exported as 91 0 98765 43210) all collapse to the same
    # 10-digit key. A single-pass check here previously missed any
    # combination beyond a bare 12-digit "91…" or 11-digit "0…", so the same
    # real number could produce two different contact_keys and split a
    # contact's calls/leads across two rows.
    while len(digits) > 10:
        if digits.startswith("0091"):
            digits = digits[4:]
        elif digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        else:
            break
    return digits if len(digits) >= 7 else ""


def slugify_contact(name: str) -> str:
    """
    Stable contact_key from a lead's name — matches the slug embedded in call_ids
    so a Lead row and its uploaded calls group together.

    "Rakesh Sharma" -> "rakesh_sharma"   (same as contact_key_from_call_id of an
    uploaded recording named "Rakesh Sharma").

    BACKEND: key by normalised phone instead.
    """
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_") or "lead"
