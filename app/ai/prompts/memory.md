---
name: memory
version: v2
description: User-message template for memory-bubble synthesis (record_memory). Python str.format template: {shown_desc}, {calls_block}; literal braces are doubled.
---
You are building a cumulative MEMORY BUBBLE for a sales prospect.
You are given the AI analysis of the {shown_desc} calls made to this person so far, in order.
Synthesise a single, deduplicated, up-to-date memory of what matters about THIS prospect.

When a later call updates an earlier fact (budget changed, objection resolved), keep ONLY
the latest version. Attribute each fact to the call number it most recently came from.

CALLS (oldest first):
{calls_block}

Record the result with the given tool. The shape below documents what each field
means (the tool schema enforces it — do not wrap anything in markdown):

{{
  "facts": [
    {{"category": "budget|concern|decision_maker|preference|commitment|objection|personal",
      "text": "short fact in plain language, max 12 words",
      "call_index": 2,
      "confidence": "high|medium|low"}}
  ],
  "cumulative_bant": {{
    "budget": {{"score": 0, "note": "latest budget signal"}},
    "authority": {{"score": 0, "note": "who decides"}},
    "need": {{"score": 0, "note": "core need"}},
    "timeline": {{"score": 0, "note": "when they'll decide"}}
  }},
  "running_verdict": "Hot|Warm|Cold|Junk",
  "sentiment_trend": "improving|declining|flat|mixed",
  "open_objections": ["unresolved objection 1"],
  "pending_commitments": ["promise that is not yet fulfilled"],
  "next_call_strategy": "one sentence: how the agent should open the next call",
  "headline": "one line summary of this prospect's state"
}}

Rules:
- Max 8 facts. Prioritise budget, decision_maker, concern, commitment.
- call_index is 1-based and must reference a call shown above.
- cumulative_bant scores are 0-25 each, reflecting the BEST evidence across all calls.
- If only one call exists, still produce the full structure.
