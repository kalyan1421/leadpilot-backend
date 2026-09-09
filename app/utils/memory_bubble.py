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

Phase 5: when the lead has rows in the fact ledger (`lead_facts`, written by
app.ai.facts_ledger after every Stage A extraction) the bubble is built FROM
THE LEDGER — facts come straight from the rows with their call/turn
provenance, cumulative BANT and the sentiment trend are computed, and the
model writes only the narrative (headline, next-call strategy, open
objections, pending commitments) over the ledger + the last 5 analyses. The
re-synthesis path above is the fallback for leads with no ledger rows yet.
"""

import logging
import re
from typing import Dict, Any, List, Optional

from app.ai import facts_ledger, gateway, rubric
from app.ai.prompts import load_prompt
from app.config import settings
from app.utils.lead_intelligence import _avg_sentiment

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

# Ledger-backed path: the model only writes prose; everything numeric comes
# from the ledger and the stored analyses (see _build_from_ledger).
_NARRATIVE_PROMPT_FILE = load_prompt("memory_narrative")
_NARRATIVE_PROMPT = _NARRATIVE_PROMPT_FILE.text
_NARRATIVE_STAGE = "memory_narrative"
_NARRATIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "next_call_strategy": {"type": "string"},
        "open_objections": {"type": "array", "items": {"type": "string"}},
        "pending_commitments": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["headline", "next_call_strategy", "open_objections", "pending_commitments"],
}
# How many of the newest analyses the narrative call sees for tone/sequence.
_NARRATIVE_RECENT_CALLS = 5
# The Figma card lists facts; the ledger is the full record. Newest N shown.
_MAX_BUBBLE_FACTS = 12
# Ledger categories -> the card's colour vocabulary (FACT_CATEGORIES above).
_LEDGER_TO_CARD_CATEGORY = {
    "budget": "budget", "authority": "decision_maker", "need": "preference", "timeline": "commitment",
    "objection": "objection", "commitment": "commitment", "preference": "preference", "other": "personal",
}
# Sentiment trend: mean prospect sentiment of the last call vs the calls
# before it, on the stored -1..1 scale.
_TREND_DELTA = 0.15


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
              org_id: Optional[str] = None, call_id: Optional[str] = None,
              db: Any = None, lead_id: Optional[str] = None,
              facts: Optional[List[Any]] = None) -> Optional[Dict[str, Any]]:
        """
        calls: list (oldest first) of dicts:
          {"call_id", "timestamp", "analysis": <lead_analysis dict>}
        Returns the memory bubble dict, or None if it couldn't be built.
        `org_id` / `call_id` label the ledger row (call_id defaults to the
        newest call's id).

        Ledger lookup: `facts` (LeadFact rows) wins when given; otherwise the
        lead's active facts are read through `db` (or a short-lived session
        when none is passed), resolving `lead_id` from the newest call's
        AudioCall.lead_id when it is not supplied. No rows -> the legacy
        re-synthesis path below.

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

        rows = facts if facts is not None else self._ledger_rows(calls, db=db, lead_id=lead_id)
        if rows:
            return self._build_from_ledger(contact_key, calls, rows, org_id=org_id,
                                           call_id=call_id or calls[-1].get("call_id"))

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
            with gateway.generation_context(call_id=call_id or calls[-1].get("call_id"), org_id=org_id):
                data = self._call(calls_block, shown_desc)
            if not data:
                return None

            data["contact_key"] = contact_key
            data["total_calls"] = total_calls
            data["last_call_id"] = calls[-1].get("call_id")
            data["last_call_at"] = calls[-1].get("timestamp")
            data["facts"] = self._sanitise_facts(data.get("facts", []), total_calls)
            data["memory_source"] = "analyses"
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

    # -- ledger-backed path ------------------------------------------------

    @staticmethod
    def _ledger_rows(calls: List[Dict[str, Any]], *, db: Any = None,
                     lead_id: Optional[str] = None) -> List[Any]:
        """Active LeadFact rows for the lead behind these calls, or []. Opens
        its own short session when the caller has none (the calls.py sites
        run the build on a worker thread without a session in hand)."""
        # Resolved at call time: the test suite swaps app.database.SessionLocal
        # for an in-memory engine per test.
        import app.database as app_database
        from app.models import AudioCall

        own = db is None
        session = app_database.SessionLocal() if own else db
        try:
            lead = lead_id
            if not lead:
                newest = calls[-1].get("call_id")
                call = session.query(AudioCall).filter(AudioCall.call_id == newest).first() if newest else None
                lead = call.lead_id if call else None
            if not lead:
                return []
            rows = facts_ledger.active_facts(session, lead)
            # Read every column now: a detached row must not lazy-load later.
            for r in rows:
                _ = (r.id, r.call_id, r.category, r.text, r.turn, r.confidence, r.created_at)
            return rows
        except Exception as e:  # noqa: BLE001 — a ledger read failure degrades to the legacy path
            logger.warning(f"memory bubble: ledger read failed, using analyses: {str(e)[:120]}")
            return []
        finally:
            if own:
                session.close()

    def _build_from_ledger(self, contact_key: str, calls: List[Dict[str, Any]], rows: List[Any], *,
                           org_id: Optional[str], call_id: Optional[str]) -> Optional[Dict[str, Any]]:
        total_calls = len(calls)
        index_by_id = {c.get("call_id"): i + 1 for i, c in enumerate(calls)}
        recent = calls[-_NARRATIVE_RECENT_CALLS:]
        start_index = total_calls - len(recent) + 1
        shown_desc = f"most recent {len(recent)}" if total_calls > len(recent) else "every"
        facts_block = facts_ledger.facts_block(rows, call_index_by_id=index_by_id)
        calls_block = self._format_calls(recent, start_index=start_index)
        user = _NARRATIVE_PROMPT.format(facts_block=facts_block, calls_block=calls_block, shown_desc=shown_desc)
        messages = [{"role": "system", "content": _MEMORY_SYSTEM}, {"role": "user", "content": user}]
        logger.info(f"Building memory bubble for {contact_key} from {len(rows)} ledger fact(s), "
                    f"{len(recent)}/{total_calls} call(s)")
        try:
            with gateway.generation_context(call_id=call_id, org_id=org_id):
                narrative = gateway.get_provider(self.provider).generate_structured(
                    prompt=_NARRATIVE_PROMPT_FILE, schema=_NARRATIVE_SCHEMA, messages=messages,
                    input_text=user, stage=_NARRATIVE_STAGE, max_output_tokens=_BASE_MAX_TOKENS,
                    model=self.model,
                ).parsed
        except Exception as e:  # noqa: BLE001 — gateway already retried; leave the stored bubble alone
            logger.error(f"memory narrative failed after retries for {contact_key}: {e}")
            return None
        if not narrative:
            return None

        analyses = [c.get("analysis") or {} for c in calls]
        bant = self._cumulative_bant(analyses, rows)
        pending = [str(x) for x in (narrative.get("pending_commitments") or []) if str(x).strip()]
        latest_verdict = (analyses[-1].get("lead_verdict") or "") if analyses else ""
        running_verdict = latest_verdict if latest_verdict in ("Hot", "Warm", "Cold", "Junk") else \
            rubric.derive_verdict(sum(d["score"] for d in bant.values()),
                                  prospect_commitment=bool(pending), buy_signal=False)
        return {
            "contact_key": contact_key,
            "total_calls": total_calls,
            "last_call_id": calls[-1].get("call_id"),
            "last_call_at": calls[-1].get("timestamp"),
            "facts": self._facts_from_rows(rows, index_by_id, total_calls),
            "cumulative_bant": bant,
            "running_verdict": running_verdict,
            "sentiment_trend": self._sentiment_trend(analyses),
            "open_objections": [str(x) for x in (narrative.get("open_objections") or []) if str(x).strip()],
            "pending_commitments": pending,
            "next_call_strategy": str(narrative.get("next_call_strategy") or "").strip(),
            "headline": str(narrative.get("headline") or "").strip(),
            "memory_source": "ledger",
        }

    @staticmethod
    def _facts_from_rows(rows: List[Any], index_by_id: Dict[Any, int], total_calls: int) -> List[Dict[str, Any]]:
        def level(conf: Any) -> str:
            c = float(conf or 0)
            return "high" if c >= 0.8 else "medium" if c >= 0.5 else "low"
        out = [{
            "category": _LEDGER_TO_CARD_CATEGORY.get(r.category, "personal"),
            "text": r.text,
            "call_index": index_by_id.get(r.call_id, total_calls),
            "confidence": level(r.confidence),
            "turn": r.turn,
            "fact_id": r.id,
        } for r in rows]
        return out[-_MAX_BUBBLE_FACTS:]

    @staticmethod
    def _cumulative_bant(analyses: List[Dict[str, Any]], rows: List[Any]) -> Dict[str, Dict[str, Any]]:
        """Best evidence across calls: the max per-axis score any analysis gave,
        annotated with the axis's active ledger fact when there is one."""
        out: Dict[str, Dict[str, Any]] = {}
        for axis in ("budget", "authority", "need", "timeline"):
            best_score, best_note = 0, ""
            for a in analyses:
                d = (a.get("bant_breakdown") or {}).get(axis) or {}
                score = d.get("score")
                if isinstance(score, (int, float)) and score >= best_score:
                    best_score, best_note = int(score), str(d.get("reason") or "")
            fact = next((r for r in reversed(rows) if r.category == axis), None)
            out[axis] = {"score": best_score, "note": fact.text if fact else best_note}
        return out

    @staticmethod
    def _sentiment_trend(analyses: List[Dict[str, Any]]) -> str:
        means = [m for m in (_avg_sentiment(a.get("sentiment_arc")) for a in analyses) if m is not None]
        if len(means) < 2:
            return "flat"
        earlier = sum(means[:-1]) / len(means[:-1])
        delta = means[-1] - earlier
        if delta >= _TREND_DELTA:
            return "improving"
        if delta <= -_TREND_DELTA:
            return "declining"
        spread = max(means) - min(means)
        return "mixed" if spread >= 2 * _TREND_DELTA else "flat"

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
                        org_id: Optional[str] = None, call_id: Optional[str] = None,
                        db: Any = None, lead_id: Optional[str] = None,
                        facts: Optional[List[Any]] = None) -> Optional[Dict[str, Any]]:
    return get_builder().build(contact_key, calls, org_id=org_id, call_id=call_id, db=db,
                               lead_id=lead_id, facts=facts)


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
