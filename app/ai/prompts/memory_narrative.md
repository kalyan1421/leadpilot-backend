---
name: memory_narrative
version: v1
description: User-message template for the ledger-backed memory bubble (stage memory_narrative). The facts are given, with provenance; the model writes only the narrative — headline, next_call_strategy, open objections, pending commitments. Python str.format template: {facts_block}, {calls_block}, {shown_desc}.
---
You are writing the NARRATIVE layer of a sales prospect's memory. The facts below are the record — they were extracted from the calls with the turn they came from, and you must not add, change or drop any. Your job is to say what they add up to.

ACTIVE FACTS (the record):
{facts_block}

RECENT CALLS ({shown_desc}, oldest first — for tone and sequence only):
{calls_block}

Record the result with the given tool:
- headline: one line on where this prospect stands right now.
- next_call_strategy: one sentence on how the agent should open the next call, grounded in the facts.
- open_objections: the objections in the record that no later fact shows as resolved, each in a few words. Empty if none.
- pending_commitments: promises in the record (by either side) that are not yet fulfilled, each in a few words. Empty if none.
Do not restate every fact; do not invent anything that is not in the record.
