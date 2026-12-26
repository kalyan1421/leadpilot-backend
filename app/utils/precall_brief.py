"""
Pre-Call Brief generator.

Produces the AI content the Pre-Call screen needs to actually be useful:
opening line, key talking points, a step-by-step call script, likely
objections + suggested responses, and a prep checklist — all grounded in the
Organisation Knowledge Base (industry/services/pricing/USPs/brand voice) and,
when they exist, this specific contact's memory bubble (facts, BANT,
open objections, pending commitments, running verdict) and any note left on
their pending follow-up.

Same design as LeadAnalyzer / MemoryBubbleBuilder: one structured call through
app.ai.gateway so output is schema-valid JSON, never parse-and-pray. Provider
follows settings.reasoning_provider, same switch the analyzer uses.

Without a memory bubble (brand-new lead, zero calls yet) this still produces
a sensible cold-open brief from the org KB alone — a lead's very first call
is exactly when a script matters most.
"""

import logging
from typing import Any, Dict, List, Optional

from app.ai import gateway
from app.ai.prompts import load_prompt, render_org_context
from app.config import settings

logger = logging.getLogger(__name__)

_MAX_RETRIES = gateway.MAX_RETRIES

# sarvam-105b is a REASONING model: hidden reasoning tokens come out of the SAME
# max_tokens budget as the answer. This brief's schema is the largest one in the
# codebase (opening line + key points + 4-6 script steps + objections + checklist),
# and a real prompt (org KB + contact memory + follow-up note) measures ~4.8k
# completion tokens. The old 1500 budget was consumed entirely by reasoning, so
# every generation came back with finish_reason=length, no tool call and no
# content — surfacing as "Sarvam returned no tool_call and no parseable content"
# on all three attempts.
#
# How long the model reasons is not stable run-to-run: the same prompt measured
# 4.8k tokens once and blew straight past 8k the next time. So the budget is a
# STARTING point that a truncation escalates (8k -> 16k -> 32k) rather than a
# ceiling to guess right — see _call. Unused budget costs nothing; only tokens
# actually generated are billed.
_MAX_TOKENS = 8000
_TOKEN_ESCALATION = gateway.TOKEN_ESCALATION

_BRIEF_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "opening_line": {"type": "string"},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "subtitle": {"type": "string"},
                },
                "required": ["title", "subtitle"],
            },
        },
        "objections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "response": {"type": "string"},
                },
                "required": ["question", "response"],
            },
        },
        "checklist": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["opening_line", "key_points", "steps", "checklist"],
}

_BRIEF_PROMPT = load_prompt("brief")
_BRIEF_SYS = _BRIEF_PROMPT.text

# What the brief says when there is no org KB at all (the analyzer's block
# is simply absent in that case — its prompt defaults is_relevant=true).
_NO_ORG_CONTEXT = "\n\nORGANISATION CONTEXT: none configured — write a generic but professional brief."


class PreCallBriefGenerator:
    def __init__(self):
        self.provider = (settings.reasoning_provider or "sarvam").lower()
        self.model = gateway.get_provider(self.provider).default_model()

    def generate(
        self,
        *,
        lead_name: str,
        intent_bucket: Optional[str] = None,
        org_context: Optional[Dict[str, Any]] = None,
        memory: Optional[Dict[str, Any]] = None,
        follow_up_note: Optional[str] = None,
        recent_activity: Optional[str] = None,
        org_id: Optional[str] = None,
        call_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            messages = self._messages(lead_name, intent_bucket, org_context, memory, follow_up_note, recent_activity)
            with gateway.generation_context(call_id=call_id, org_id=org_id):
                data = self._call(messages)
            if not data:
                return None
            return self._sanitise(data)
        except Exception as e:
            logger.error(f"Pre-call brief generation failed for {lead_name!r}: {e}", exc_info=True)
            return None

    # -- LLM call ------------------------------------------------------------

    def _call(self, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        """One structured call through the gateway: transient retries with
        backoff, and a x2 truncation ladder (8k -> 16k -> 32k) that now works
        on BOTH providers — the old Gemini transport floored every request at
        32,768 tokens, so its ladder was three identical attempts, and this
        module only caught Sarvam's truncation error in the first place."""
        return gateway.get_provider(self.provider).generate_structured(
            prompt=_BRIEF_PROMPT, schema=_BRIEF_SCHEMA, messages=messages,
            input_text=messages[-1].get("content", "") if messages else "",
            stage="brief", max_output_tokens=_MAX_TOKENS, model=self.model,
        ).parsed

    # -- prompt building ------------------------------------------------

    @staticmethod
    def _org_block(org_context: Optional[Dict[str, Any]]) -> str:
        # The same block the analyzer renders — one template, one renderer.
        return render_org_context(org_context, empty=_NO_ORG_CONTEXT)

    @staticmethod
    def _memory_block(memory: Optional[Dict[str, Any]]) -> str:
        if not memory or not memory.get("total_calls"):
            return "\n\nCONTACT HISTORY: none yet — this will be the first call to this contact."
        facts = memory.get("facts") or []
        facts_txt = "; ".join(f.get("text", "") for f in facts if f.get("text")) or "none recorded"
        open_obj = memory.get("open_objections") or []
        commitments = memory.get("pending_commitments") or []
        return (
            "\n\nCONTACT HISTORY (from prior calls with this same person):\n"
            f"Calls so far: {memory.get('total_calls')}\n"
            f"Running verdict: {memory.get('running_verdict') or 'unknown'}\n"
            f"Headline: {memory.get('headline') or 'none'}\n"
            f"Known facts: {facts_txt}\n"
            f"Open objections: {'; '.join(open_obj) or 'none'}\n"
            f"Pending commitments (promises made to this contact, not yet fulfilled): "
            f"{'; '.join(commitments) or 'none'}\n"
            f"Suggested strategy from memory: {memory.get('next_call_strategy') or 'none'}\n"
        )

    def _messages(
        self,
        lead_name: str,
        intent_bucket: Optional[str],
        org_context: Optional[Dict[str, Any]],
        memory: Optional[Dict[str, Any]],
        follow_up_note: Optional[str],
        recent_activity: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        follow_up_line = (
            f"\n\nPENDING FOLLOW-UP the telecaller scheduled with themself for this call: {follow_up_note}"
            if follow_up_note else ""
        )
        if recent_activity:
            follow_up_line += f"\n\nACTIVITY BETWEEN CALLS (newest first): {recent_activity}"
        user = (
            f"Contact: {lead_name or 'this lead'}"
            + (f" (intent: {intent_bucket})" if intent_bucket else "")
            + self._org_block(org_context)
            + self._memory_block(memory)
            + follow_up_line
        )
        return [{"role": "system", "content": _BRIEF_SYS}, {"role": "user", "content": user}]

    # -- sanitisation ------------------------------------------------------

    @staticmethod
    def _sanitise(data: Dict[str, Any]) -> Dict[str, Any]:
        steps = []
        for s in (data.get("steps") or [])[:6]:
            if isinstance(s, dict) and s.get("title"):
                steps.append({"title": str(s["title"]).strip(), "subtitle": str(s.get("subtitle") or "").strip()})
        objections = []
        for o in (data.get("objections") or [])[:4]:
            if isinstance(o, dict) and o.get("question"):
                objections.append({
                    "question": str(o["question"]).strip(),
                    "response": str(o.get("response") or "").strip(),
                })
        return {
            "opening_line": str(data.get("opening_line") or "").strip(),
            "key_points": [str(p).strip() for p in (data.get("key_points") or [])[:5] if str(p).strip()],
            "steps": steps,
            "objections": objections,
            "checklist": [str(c).strip() for c in (data.get("checklist") or [])[:6] if str(c).strip()],
        }


_generator: Optional[PreCallBriefGenerator] = None


def get_generator() -> PreCallBriefGenerator:
    global _generator
    if _generator is None:
        _generator = PreCallBriefGenerator()
    return _generator


def generate_precall_brief(
    *,
    lead_name: str,
    intent_bucket: Optional[str] = None,
    org_context: Optional[Dict[str, Any]] = None,
    memory: Optional[Dict[str, Any]] = None,
    follow_up_note: Optional[str] = None,
    recent_activity: Optional[str] = None,
    org_id: Optional[str] = None,
    call_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    return get_generator().generate(
        lead_name=lead_name, intent_bucket=intent_bucket, org_context=org_context,
        memory=memory, follow_up_note=follow_up_note, recent_activity=recent_activity, org_id=org_id, call_id=call_id,
    )
