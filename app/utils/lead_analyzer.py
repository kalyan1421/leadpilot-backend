"""
Lead Analyzer — full post-call AI analysis, 2026-standard.

Design (why it's built this way):
  - STRUCTURED OUTPUT via forced tool-calling (app.utils.sarvam.sarvam_extract) — the
    model's output is constrained to a JSON schema, so we never "parse-and-pray". This
    removes the unparseable-JSON failure class entirely.
  - DECOMPOSITION — holistic scoring and per-turn sentiment are SEPARATE focused calls.
    Smaller, single-purpose outputs are far more reliable than one mega-prompt.
  - MAP-REDUCE for long calls — transcripts beyond one window are chunked (with overlap),
    each chunk digested (map), then scored from the digests (reduce). Sentiment is mapped
    per chunk and concatenated. Short calls collapse to the single-window fast path.
  - DETERMINISTIC AGGREGATION stays downstream (lead_intelligence): the LLM emits signals,
    code computes BANT totals / agent total / rings. Provider = Sarvam only (key rotation
    handled in app.utils.sarvam).

Output contract is unchanged — every field the DB / /score endpoint / memory read is produced:
  sentiment_arc, intent_tags, entities, bant_score, bant_breakdown, lead_verdict,
  call_summary, key_points, next_steps(+action_label), next_action, agent_debrief(+*_note).
"""

import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from app.config import settings
from app.utils.gemini import GeminiTruncatedError
from app.utils.lead_intelligence import sentiment_label
from app.utils.sarvam import SarvamTruncatedError, sarvam_extract

_MAP_WORKERS = 4  # bounded concurrency for per-chunk map calls on long transcripts

logger = logging.getLogger(__name__)

# Retry each structured call a couple times — Sarvam can transiently 5xx / return junk args.
_MAX_RETRIES = 2

# sarvam-105b is a REASONING model: hidden reasoning tokens come out of the SAME
# max_tokens budget as the answer, and it spends them freely. Measured against a
# real recording from this app: a THREE-turn, 21-word transcript truncated at
# max_tokens=4000 (finish_reason=length, completion_tokens=4000) before emitting
# a single byte of tool call — so the old flat 4000 default failed analysis on
# even the shortest calls, not just long ones. Start high and escalate on
# truncation (see _call); unused budget is free, only generated tokens are
# billed. Same root cause and same remedy as utils/precall_brief.py.
#
# 2026-09-07, now MEASURED rather than guessed (see sarvam._log_usage). Observed
# truncation rate across 22 real generations on 3 calls:
#     budget  8000 -> 8/14 truncated (57%)
#     budget 16000 -> 2/8  truncated (25%)
# Successful generations landed anywhere in 4,686..13,964 completion tokens for
# the same tasks, and BOTH stages were seen to blow past 16,000 occasionally.
#
# The economics are strongly asymmetric, which is what sets this number:
#   - Unused budget is FREE. Generation stops when the model is done; max_tokens
#     is a ceiling, not a target (measured: given 16000 it used 9494).
#   - A truncation costs an ENTIRE wasted generation — tens of seconds of
#     latency, plus every discarded token, which IS billed because it was
#     generated — and only then retries at the next rung.
# So over-provisioning costs nothing and under-provisioning is expensive: put the
# floor above the observed tail rather than near the median.
_BASE_MAX_TOKENS = 32000
_TOKEN_ESCALATION = 2
# Hard ceiling for the escalation ladder. sarvam-105b's context is 128K TOTAL
# (prompt + hidden reasoning + answer), so an unbounded doubling from a 32000
# floor would reach 128000 on the third attempt and ask for the entire window —
# an API error rather than the clean truncation the retry logic expects.
_MAX_TOKEN_CEILING = 64000
_RETRY_BASE = 2.0

# Scoring window: a call up to this many turns is scored in ONE pass over the full
# numbered transcript, so every *_evidence_turns citation points at text the model
# actually read. Was 40 turns (~2-3 minutes of Telugu), which pushed ordinary
# 5-minute calls (median real call here is short, but 47-99-turn calls exist in
# the stored data) through map-reduce: two SEQUENTIAL LLM rounds instead of one,
# and — worse — evidence turn numbers "cited" from segment digests the model had
# no transcript for, i.e. fabricated quotes. 120 turns of code-mixed Telugu is
# well under 10k tokens; sarvam-105b's window is far larger than that.
_SCORE_WINDOW_TURNS = 120
# Sentiment/intent is per-turn output, so it stays chunked (smaller responses,
# parallel workers). No overlap needed: each turn is judged independently.
_CHUNK_TURNS = 40
# Digest overlap for calls beyond the scoring window (map-reduce path only).
_CHUNK_OVERLAP = 4

_VERDICTS = ["Hot", "Warm", "Cold", "Junk"]
_TONES = ["positive", "neutral", "negative", "mixed"]
_ACTION_TYPES = ["send_whatsapp", "send_sms", "send_email", "schedule_callback", "schedule_visit", "note"]


def _valid_or_log(value: Any, allowed: List[str], field: str, default: str) -> str:
    """Same silent-downgrade guard as `lead_verdict` above, for any other
    enum-constrained field: a value outside `allowed` means the provider
    broke the forced-tool-call schema, not that the model "chose" `default`.
    """
    if value is not None and value not in allowed:
        logger.warning(f"Lead analysis: unexpected {field} {value!r} — defaulting to {default!r}")
    return value if value in allowed else default

_ACTION_LABELS = {
    "send_whatsapp": "Send now", "send_sms": "Send now", "send_email": "Send now",
    "schedule_callback": "Schedule", "schedule_visit": "Schedule", "note": "Note",
}

# ---------------------------------------------------------------------------
# Tool schemas (forced — output is constrained to these)
# ---------------------------------------------------------------------------

_SCORING_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        # reasoning-bearing verdict first so the model commits after weighing the call
        "lead_verdict": {"type": "string", "enum": _VERDICTS},
        "lead_verdict_reason": {"type": "string"},
        # BANT — each dimension 0-25 + a short reason
        "budget_score": {"type": "integer"}, "budget_reason": {"type": "string"},
        "authority_score": {"type": "integer"}, "authority_reason": {"type": "string"},
        "need_score": {"type": "integer"}, "need_reason": {"type": "string"},
        "timeline_score": {"type": "integer"}, "timeline_reason": {"type": "string"},
        # Telecaller execution — each dimension 0-20 + a one-line note (renders under the bar)
        "opening_score": {"type": "integer"}, "opening_note": {"type": "string"},
        "discovery_score": {"type": "integer"}, "discovery_note": {"type": "string"},
        "pitch_score": {"type": "integer"}, "pitch_note": {"type": "string"},
        "objection_handling_score": {"type": "integer"}, "objection_handling_note": {"type": "string"},
        "closing_score": {"type": "integer"}, "closing_note": {"type": "string"},
        # Punctuality (0-10) — judged from the transcript's OWN turn timestamps
        # (pacing: no rambling/dead air, timely progression), not any external
        # scheduling data (the system has no reliable call-was-scheduled-for-X
        # signal to compare against). Additive to the 5 dimensions above, not a
        # replacement — those keep their existing 0-20 scale unchanged.
        "punctuality_score": {"type": "integer"}, "punctuality_note": {"type": "string"},
        "punctuality_evidence_turns": {"type": "array", "items": {"type": "integer"}},
        # Evidence: the transcript Turn numbers that justify each dimension's score.
        # Resolved to exact quote+timestamp+speaker downstream (auditable, not paraphrased).
        "opening_evidence_turns": {"type": "array", "items": {"type": "integer"}},
        "discovery_evidence_turns": {"type": "array", "items": {"type": "integer"}},
        "pitch_evidence_turns": {"type": "array", "items": {"type": "integer"}},
        "objection_handling_evidence_turns": {"type": "array", "items": {"type": "integer"}},
        "closing_evidence_turns": {"type": "array", "items": {"type": "integer"}},
        # Script compliance checklist — order/timing judgment for the SAME 5
        # dimensions above, reused as "steps" rather than a separate per-org
        # custom script definition (none exists in this system).
        "script_compliance": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "step": {"type": "string", "enum": [
                    "opening", "discovery", "pitch", "objection_handling", "closing",
                ]},
                "status": {"type": "string", "enum": ["followed", "too_early", "too_late", "skipped"]},
                "note": {"type": "string"},
            },
            "required": ["step", "status"],
        }},
        "strengths": {"type": "array", "items": {"type": "string"}},
        "improvements": {"type": "array", "items": {"type": "string"}},
        # Summary + actions
        "headline": {"type": "string"},
        "key_moments": {"type": "array", "items": {"type": "string"}},
        "objections_raised": {"type": "array", "items": {"type": "string"}},
        "commitments_made": {"type": "array", "items": {"type": "string"}},
        "overall_tone": {"type": "string", "enum": _TONES},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "next_steps": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "step": {"type": "integer"},
                "text": {"type": "string"},
                "action_type": {"type": "string", "enum": _ACTION_TYPES},
            },
            "required": ["text", "action_type"],
        }},
        "recommended_action": {"type": "string"},
        "channel": {"type": "string"},
        "urgency": {"type": "string"},
        # Entities (optional — left null when not stated, to avoid hallucination)
        "entity_budget": {"type": "string"}, "entity_authority": {"type": "string"},
        "entity_need": {"type": "string"}, "entity_timeline": {"type": "string"},
        "entity_location": {"type": "string"}, "entity_product_interest": {"type": "string"},
        "objections": {"type": "array", "items": {"type": "string"}},
        # Relevance filter — only meaningful when ORGANISATION CONTEXT was supplied.
        # Lets a call about a wrong number / unrelated topic be flagged instead of
        # scored as if it were a normal (bad) sales conversation.
        "is_relevant": {"type": "boolean"},
        "relevance_reason": {"type": "string"},
    },
    "required": [
        "lead_verdict", "lead_verdict_reason",
        "budget_score", "authority_score", "need_score", "timeline_score",
        "opening_score", "discovery_score", "pitch_score", "objection_handling_score",
        "closing_score", "punctuality_score", "script_compliance",
        # Evidence was optional in the schema even though the prompt calls it
        # CRITICAL — measured on the stored analyses, 53 of 156 scored dimensions
        # (34%) shipped with no quote at all. A forced tool call only guarantees
        # what `required` demands.
        "opening_evidence_turns", "discovery_evidence_turns", "pitch_evidence_turns",
        "objection_handling_evidence_turns", "closing_evidence_turns",
        "key_points", "next_steps", "overall_tone", "is_relevant",
    ],
}

_SENTIMENT_LABELS = ["frustrated", "cautious", "neutral", "interested"]
_INTENT_TAGS = [
    "introduction", "discovery", "pitch", "objection", "buy_signal",
    "defer", "close", "small_talk", "neutral",
]

# One entry per turn carrying sentiment AND intent. Previously two parallel
# arrays (arc + intent), each repeating turn number and role: ~2x the output
# objects for the same information, on the slowest part of every analysis
# (per-turn output scales with call length). `role` is no longer requested at
# all — it is known from the transcript and back-filled in _sentiment.
# `score` is an INTEGER -2..2, not a float: measured on 954 stored arc points the
# float scale collapsed to a mean of 0.12 / stdev 0.18 with 36% exactly 0.0 —
# the "Sentiment" ring was effectively a constant ~55. Small integer scales with
# named anchors (see _SENTIMENT_SYS) are what LLMs apply consistently; it is
# mapped back to the stored -1..1 contract in _sentiment.
_SENTIMENT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "turns": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "turn": {"type": "integer"},
                "score": {"type": "integer"},
                "label": {"type": "string", "enum": _SENTIMENT_LABELS},
                "intent": {"type": "string", "enum": _INTENT_TAGS},
            },
            "required": ["turn", "score", "label", "intent"],
        }},
    },
    "required": ["turns"],
}

_DIGEST_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        # Real turn numbers of this segment's decisive moments, so the reduce
        # step has genuine turns to cite as evidence instead of guessing.
        "key_turns": {"type": "array", "items": {"type": "integer"}},
        "signals": {"type": "array", "items": {"type": "string"}},
        "objections": {"type": "array", "items": {"type": "string"}},
        "commitments": {"type": "array", "items": {"type": "string"}},
        "budget": {"type": "string"}, "authority": {"type": "string"},
        "need": {"type": "string"}, "timeline": {"type": "string"},
        "location": {"type": "string"}, "product_interest": {"type": "string"},
    },
    "required": ["summary"],
}

_SCORING_SYS = (
    "You are an expert sales-call analyst for an Indian telecalling team (Telugu/Hindi/English, "
    "often code-mixed). Analyse the call and record the structured result. Each transcript line "
    "is 'Turn N [ROLE] @MM:SS: text' where AGENT is the telecaller and USER is the prospect. "
    "Judge ONLY from what was actually said — never invent facts, names, prices or intentions.\n\n"
    "TELECALLER DIMENSIONS (each 0-20). Anchors: 0 = did not happen; 5 = attempted but weak or "
    "incomplete; 10 = adequate/basic; 15 = good, clear and customer-focused; 20 = excellent, "
    "textbook. Score in steps of 1, not only multiples of 5.\n"
    "- opening: greets, names self and company, states the purpose, checks the prospect can talk.\n"
    "- discovery: asks about the prospect's need, situation, budget, timeline and who decides; "
    "listens and acknowledges answers instead of talking over them.\n"
    "- pitch: explains the offering in terms of the prospect's STATED need with specifics (price, "
    "location, benefit, next step) rather than generic claims.\n"
    "- objection_handling: acknowledges a concern, answers it with facts, and checks it is resolved. "
    "If the prospect raised NO objection or hesitation, score how well the agent pre-empted doubts "
    "and kept the call smooth (typically 10-14) — 0 is reserved for objections that were raised "
    "and ignored.\n"
    "- closing: asks for a concrete commitment (visit, appointment, callback, payment), confirms "
    "date/time/details, and ends with a clear next step. Merely saying goodbye scores at most 5.\n"
    "Each *_note is ONE sentence (max 14 words) naming the specific behaviour behind the score.\n"
    "NOT-APPLICABLE STAGES: score 0 only when a stage was genuinely NEEDED and the agent skipped "
    "it. When the call itself made a stage unnecessary — an INBOUND caller who already knows what "
    "they want needs no pitch; a caller who states their need immediately needs little discovery; "
    "a caller who raises no doubts needs no objection handling — do not punish the agent for its "
    "absence. Score how well they handled it not being needed (typically 10-14) and say so in the "
    "note. A short, efficient call that achieved its purpose is a GOOD call, not a low-scoring "
    "one.\n\n"
    "BANT (each 0-25 — lead quality for THIS business). Anchors: 0 = not discussed or clearly "
    "absent; 8 = vague or indirect hint; 16 = stated but not confirmed; 25 = explicitly confirmed "
    "by the prospect. budget = money available or the quoted price accepted; authority = this "
    "person decides (buying for themselves counts); need = a real, stated need the offering "
    "serves; timeline = when they will act (a booked appointment or visit = 25; 'someday' = 8). "
    "Each *_reason is one short sentence citing what was said.\n"
    "SCORE EACH BANT DIMENSION ONLY FROM WHAT WAS SAID ABOUT THAT DIMENSION. If a dimension "
    "never came up, score it 0 and write 'not discussed' — do NOT infer it from the prospect's "
    "enthusiasm, politeness, or willingness to meet. A caller who books an appointment without "
    "any mention of money scores budget 0, not a high budget because they sounded committed. "
    "Enthusiasm is already captured by need, timeline and the verdict; counting it again under "
    "budget or authority double-counts the same signal.\n\n"
    "VERDICT must agree with BANT and behaviour: Hot = clear buy intent AND a concrete "
    "commitment (booked, will visit, will pay, 'send details and I will confirm'), BANT total "
    "usually >= 70. Warm = genuine interest but no commitment yet (typically 40-69). Cold = "
    "little interest, deferred or declined (typically below 40). Junk = wrong number, spam, no "
    "real conversation, or entirely unrelated. lead_verdict_reason: one sentence naming the "
    "deciding moment.\n\n"
    "EVIDENCE (CRITICAL): for each of the 5 telecaller dimensions return *_evidence_turns = the "
    "1-2 Turn NUMBERS where that behaviour actually happens (or where it should have happened). "
    "Use DISTINCT, specific turns per dimension — do NOT cite Turn 1 for everything — and only "
    "cite turn numbers that exist in the transcript.\n\n"
    "PUNCTUALITY (0-10): pacing judged from the @MM:SS timestamps only — 10 = brisk, no dead air, "
    "moves through the stages promptly; 5 = some drift or repetition; 0 = long gaps or the call "
    "dragged with no progress. This is NOT about whether the call happened at an externally "
    "scheduled time (you cannot see that).\n\n"
    "SCRIPT COMPLIANCE: one entry per step (opening, discovery, pitch, objection_handling, "
    "closing): 'followed' (done at the right point), 'too_early' (e.g. pricing before "
    "discovery), 'too_late' (done but delayed), or 'skipped' (never done).\n\n"
    "ENTITIES: fill only with values that were actually stated; leave blank otherwise. "
    "next_steps: 1-4 concrete actions for the telecaller, each with a valid action_type. "
    "key_points: 3-5 short bullets a manager can skim.\n\n"
    "RELEVANCE FILTER: if an ORGANISATION CONTEXT block is present, first judge whether this call "
    "is actually about that business's stated services. If it clearly is not (wrong number, "
    "unrelated topic, spam), set is_relevant=false and explain why in relevance_reason — this is "
    "a LABEL only. Still score EVERY dimension honestly from what actually happened (telecaller "
    "performance, BANT, punctuality, every script_compliance entry) exactly as for a relevant "
    "call; do NOT blank scores to 0 or force the verdict to Junk just because the call is "
    "off-topic — a genuine wrong number will naturally score low on lead quality. If it IS "
    "relevant, set is_relevant=true and let the organisation's services, pricing, audience and "
    "brand voice sharpen your judgement of fit and next steps. If no ORGANISATION CONTEXT is "
    "present, always set is_relevant=true and score normally."
)
_SENTIMENT_SYS = (
    "You are a sentiment analyst for sales calls (Telugu/Hindi/English, often code-mixed). For EACH "
    "transcript turn output exactly ONE entry with the same turn number. "
    "score is an INTEGER from -2 to 2: -2 = hostile, angry, or trying to end the call; -1 = doubtful, "
    "annoyed, or pushing back; 0 = neutral, factual, plain greeting or answer; +1 = engaged, curious, "
    "agreeable; +2 = enthusiastic or committed (asks to book, confirms, thanks warmly). Use the whole "
    "range — do not mark nearly everything 0 or +1. "
    "label must match the score: frustrated (-2), cautious (-1), neutral (0), interested (+1 or +2). "
    "On USER turns score the PROSPECT's emotion; on AGENT turns score the agent's tone. "
    "intent is EXACTLY ONE of: introduction (greeting/identifying), discovery (asking or answering "
    "about needs, budget, timing, decision-maker), pitch (describing the offering), objection "
    "(pushback on price, trust, need or timing), buy_signal (prospect shows willingness to buy, "
    "visit, book or pay), defer (asks to call later / will think about it), close (asking for or "
    "agreeing to a concrete next step), small_talk, or neutral."
)
_DIGEST_SYS = (
    "You are summarising ONE part of a longer sales call. Capture what happened, buying signals, "
    "objections, commitments, and any budget/authority/need/timeline/location/product details stated. "
    "key_turns: the Turn NUMBERS (from the lines shown) of this segment's most decisive moments."
)

class LeadAnalyzer:
    def __init__(self):
        # Reasoning provider is config-selected. STT/diarization stay on Sarvam regardless;
        # this only decides which LLM does the structured analysis/scoring/sentiment.
        self.provider = (settings.reasoning_provider or "sarvam").lower()
        self.model = settings.gemini_model if self.provider == "gemini" else settings.sarvam_chat_model

    # -- public ------------------------------------------------------------

    def analyze(self, transcript: Dict[str, Any], org_context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        turns = self._turns(transcript)
        if not turns:
            return self._empty_result()
        if not any(t.get("role") == "USER" for t in turns):
            # An all-AGENT transcript (voicemail/no-answer, or a diarization/
            # role-classification failure that mapped every turn to AGENT —
            # see sarvam.py's single-speaker and first-speaker-fallback paths)
            # has no lead speech to ground BANT/need/budget judgments in.
            # Running the full scoring schema against it doesn't fail loudly;
            # it produces plausible-looking numbers the model has to invent
            # from nothing. A distinct, honest result beats a fabricated one.
            return self._empty_result("The lead never spoke on this call — nothing to score.")
        quality = transcript.get("quality")
        roles_unreliable = self._roles_are_unreliable(transcript.get("role_mapping"), turns)
        if roles_unreliable:
            logger.warning(
                "Lead analysis: speaker roles unverified "
                f"(role_mapping={transcript.get('role_mapping')!r}) — telecaller scores "
                "for this call are attribution-dependent and flagged to the user"
            )
        try:
            # Two different windows on purpose: scoring reads the whole call in one
            # pass whenever it fits (real evidence, one LLM round); sentiment is
            # per-turn output and stays in small parallel chunks.
            chunks = _chunk(turns, _SCORE_WINDOW_TURNS, _CHUNK_OVERLAP)
            sentiment_chunks = _chunk(turns, _CHUNK_TURNS, 0)

            def _score() -> Dict[str, Any]:
                if len(chunks) == 1:
                    return self._call(
                        self._score_messages(self._numbered(turns), org_context, quality,
                                             roles_unreliable),
                        _SCORING_SCHEMA, "record_analysis")
                logger.info(f"Lead analysis: long call → map-reduce over {len(chunks)} chunks")
                def _digest(c):
                    rng = [c["start"], c["start"] + len(c["turns"]) - 1]
                    try:
                        out = self._call(self._digest_messages(self._numbered(c["turns"], c["start"])),
                                         _DIGEST_SCHEMA, "record_digest")
                        # Stay falsy when the model returned nothing usable: the
                        # aggregate "N/M segment digests failed" warning below
                        # counts falsy entries, and unconditionally attaching the
                        # turn range would make an empty digest look successful.
                        return {**out, "_turn_range": rng} if out else {}
                    except Exception as e:  # one bad chunk shouldn't kill the whole call
                        logger.warning(f"digest chunk @ {c['start']} failed: {str(e)[:80]}")
                        return {}
                with ThreadPoolExecutor(max_workers=_MAP_WORKERS) as ex:
                    digests = list(ex.map(_digest, chunks))
                failed_count = sum(1 for d in digests if not d)
                if failed_count:
                    # Each failure is already logged individually above; this
                    # is the aggregate signal — "3 of 5 segments failed" is
                    # what actually tells you the reduce step is scoring off
                    # a badly-degraded picture of the call, which a single
                    # buried warning line per chunk doesn't communicate.
                    logger.warning(
                        f"Lead analysis: {failed_count}/{len(digests)} segment digests "
                        "failed — reduce step will score from a partial picture of the call"
                    )
                # Scale with digest count like _sentiment already scales with
                # turn count (line ~368) — the reduce prompt concatenates one
                # block per digest, so a call with many segments starts with
                # a larger prompt than _BASE_MAX_TOKENS was sized for, making
                # it more likely to truncate on the very first attempt purely
                # from segment count rather than genuine reasoning length.
                reduce_budget = max(_BASE_MAX_TOKENS, len(digests) * 500)
                return self._call(self._reduce_messages(digests, org_context, quality,
                                                        roles_unreliable),
                                  _SCORING_SCHEMA, "record_analysis", max_tokens=reduce_budget)

            # Sentiment is computed straight from `chunks` — it doesn't depend on
            # scoring/digests at all, so run it concurrently with _score() instead
            # of after it. Was previously sequential (scoring fully done, *then*
            # sentiment started), wasting the entire sentiment phase's wall-clock
            # time on every call.
            with ThreadPoolExecutor(max_workers=2) as top_ex:
                score_future = top_ex.submit(_score)
                sentiment_future = top_ex.submit(self._sentiment, sentiment_chunks)
                scoring = score_future.result()
                arc, intent = sentiment_future.result()

            result = self._assemble(scoring, arc, intent, turns)
            # Both caveats below piggyback on relevance_reason, the one field
            # that already renders on the mobile Score tab ("Relevance note:
            # ..."), rather than adding a new field that would need a mobile
            # change to ever be seen. Neither overrides a real answer from
            # the model — they only fill a gap the model had no way to fill.
            caveats = []
            if not org_context:
                # _SCORING_SYS explicitly tells the model to always set
                # is_relevant=true with no org context — it has no basis to
                # judge otherwise. That's the right default (guessing without
                # grounding risks false-negative-ing a real lead), but it was
                # previously silent: a genuine wrong-number/spam call got
                # scored and marked "completed" exactly like a real lead, with
                # nothing distinguishing "the AI checked and it's relevant"
                # from "relevance was never checked at all".
                caveats.append(
                    "No organisation knowledge base configured — every call "
                    "is scored without a relevance check."
                )
            if quality == "low":
                caveats.append(
                    "This transcript was flagged low-confidence by speech-to-text "
                    "(very short/sparse) — scores may be less reliable than usual."
                )
            if roles_unreliable:
                caveats.append(
                    "Speaker separation on this recording was weak, so which lines belong "
                    "to the telecaller is unverified — treat the telecaller scores as "
                    "indicative only."
                )
            if caveats and not result.get("relevance_reason"):
                result["relevance_reason"] = " ".join(caveats)
            logger.info(f"Lead analysis ok: verdict={result['lead_verdict']} bant={result['bant_score']} "
                        f"agent={result['agent_debrief']['total_score']} arc={len(arc)}")
            return result
        except Exception as e:
            logger.error(f"Lead analysis failed: {e}", exc_info=True)
            return None

    # -- LLM calls (with light retry) --------------------------------------

    def _call(self, messages: List[Dict[str, str]], schema: Dict[str, Any], tool: str,
              max_tokens: int = _BASE_MAX_TOKENS) -> Dict[str, Any]:
        last = None
        budget = max_tokens
        for attempt in range(_MAX_RETRIES + 1):
            try:
                if self.provider == "gemini":
                    from app.utils.gemini import gemini_extract
                    return gemini_extract(messages, schema=schema, tool_name=tool,
                                          model=self.model, max_tokens=budget)
                return sarvam_extract(messages, schema=schema, tool_name=tool,
                                      model=self.model, max_tokens=budget)
            except (SarvamTruncatedError, GeminiTruncatedError) as e:
                # The model spent the entire budget on hidden reasoning and never
                # reached the tool call. Not transient: re-issuing the identical
                # request can only truncate identically, which is what used to
                # happen — three attempts, three truncations, analysis returns
                # None and the call is marked failed. Escalate and retry at once;
                # nothing upstream needs time to recover. Applies equally to
                # Gemini — it used to fall into the generic branch below and get
                # 3 identical-budget retries guaranteed to fail identically.
                last = e
                if budget >= _MAX_TOKEN_CEILING:
                    # Already at the ceiling — another identical request would
                    # truncate identically, so stop rather than burn a third
                    # multi-minute generation for the same result. Break to the
                    # shared give-up path below so the failure still surfaces as
                    # the RuntimeError every caller of _call already expects.
                    logger.error(f"{tool} truncated at the {_MAX_TOKEN_CEILING}-token "
                                 f"ceiling; giving up rather than retrying identically")
                    break
                budget = min(budget * _TOKEN_ESCALATION, _MAX_TOKEN_CEILING)
                logger.warning(f"{tool} attempt {attempt + 1} truncated at "
                               f"{e.max_tokens} tokens; retrying with {budget}")
            except Exception as e:
                last = e
                logger.warning(f"{tool} attempt {attempt + 1} failed: {str(e)[:120]}")
                time.sleep(_RETRY_BASE * (attempt + 1))
        raise RuntimeError(f"{tool} failed after retries: {last}")

    def _sentiment(self, chunks: List[Dict[str, Any]]):
        """Per-turn sentiment + intent, mapped per chunk (in parallel) and concatenated.

        Output contract is unchanged (arc: [{turn, role, score(-1..1), label}],
        intent: [{turn, role, intent}]); only the model-facing shape changed —
        see _SENTIMENT_SCHEMA. Accepts the legacy two-array shape too, so a
        provider/test returning the old format still works.
        """
        role_by_turn: Dict[int, str] = {}
        for c in chunks:
            for i, t in enumerate(c["turns"]):
                role_by_turn[c["start"] + i] = (t.get("role") or "USER").upper()

        def one(c):
            msgs = [{"role": "system", "content": _SENTIMENT_SYS},
                    {"role": "user", "content": "TRANSCRIPT:\n" + self._numbered(c["turns"], c["start"])}]
            # One compact entry per turn now (~25 output tokens each), but the
            # budget still scales with chunk size so a long chunk can't get
            # truncated mid-JSON; unused budget is free.
            budget = max(_BASE_MAX_TOKENS, len(c["turns"]) * 120)
            try:
                return self._call(msgs, _SENTIMENT_SCHEMA, "record_sentiment", max_tokens=budget)
            except Exception as e:
                logger.warning(f"sentiment chunk @ {c['start']} failed: {str(e)[:80]}")
                return None

        with ThreadPoolExecutor(max_workers=_MAP_WORKERS) as ex:
            outs = list(ex.map(one, chunks))

        arc: List[Dict[str, Any]] = []
        intent: List[Dict[str, Any]] = []
        seen_arc = set()
        seen_intent = set()
        missing_turns: List[int] = []
        for chunk, out in zip(chunks, outs):
            if not out:
                # This chunk's turn range has NO sentiment/intent coverage at
                # all — previously silent (just `continue`), indistinguishable
                # from those turns genuinely having nothing notable to report.
                missing_turns.extend(
                    range(chunk["start"], chunk["start"] + len(chunk["turns"]))
                )
                continue
            for item in _sentiment_items(out):
                t = item["turn"]
                role = role_by_turn.get(t) or (item.get("role") or "USER").upper()
                if t not in seen_arc:  # overlap dedup
                    seen_arc.add(t)
                    arc.append({"turn": t, "role": role, "score": item["score"],
                                "label": item.get("label") or sentiment_label(item["score"])})
                if item.get("intent") and (t, role) not in seen_intent:
                    seen_intent.add((t, role))
                    intent.append({"turn": t, "role": role, "intent": item["intent"]})
        if missing_turns:
            logger.warning(
                f"Sentiment analysis incomplete: no coverage for {len(missing_turns)} "
                f"turn(s) (chunk(s) failed after retries) — turns {missing_turns}"
            )
        arc.sort(key=lambda x: x.get("turn", 0))
        intent.sort(key=lambda x: x.get("turn", 0))
        return arc, intent

    # -- message builders --------------------------------------------------

    @staticmethod
    def _org_context_block(org_context: Optional[Dict[str, Any]]) -> str:
        """Renders the Organisation Knowledge Base as prompt context so scoring,
        relevance-filtering, and next-action suggestions are grounded in what this
        specific business actually sells — not generic sales-call heuristics."""
        if not org_context:
            return ""
        services = ", ".join(org_context.get("services") or []) or "not specified"
        usps = ", ".join(org_context.get("usps") or []) or "not specified"
        competitors = ", ".join(org_context.get("competitors") or []) or "not specified"
        languages = ", ".join(org_context.get("languages") or []) or "not specified"
        pricing_min, pricing_max = org_context.get("pricing_min"), org_context.get("pricing_max")
        if pricing_min is not None or pricing_max is not None:
            pricing = f"{pricing_min or '?'} - {pricing_max or '?'}"
        else:
            pricing = "not specified"
        return (
            "\n\nORGANISATION CONTEXT:\n"
            f"Business: {org_context.get('name') or 'unknown'} ({org_context.get('industry') or 'unspecified industry'})\n"
            f"Website: {org_context.get('website_url') or 'not specified'}\n"
            f"Services offered: {services}\n"
            f"Pricing range: {pricing}\n"
            f"Target audience: {org_context.get('target_audience') or 'not specified'}\n"
            f"Brand voice: {org_context.get('brand_voice') or 'not specified'}\n"
            f"Competitors: {competitors}\n"
            f"Languages spoken: {languages}\n"
            f"USPs: {usps}\n"
        )

    @staticmethod
    def _quality_block(quality: Optional[str]) -> str:
        """Sarvam's own heuristic STT confidence flag (sarvam.py's
        quality = "failed"/"low"/"ok", set from turn count + word count) was
        computed and stored but never read again — a transcript already
        flagged low-confidence at the STT stage was scored with exactly the
        same trust as a clean one. This tells the model to factor that in
        directly (favour "not stated" over a confident-sounding guess) rather
        than silently produce a normal-looking score from shaky input."""
        if quality != "low":
            return ""
        return (
            "\n\nTRANSCRIPT QUALITY WARNING: this transcript was flagged low-confidence "
            "by speech-to-text (very short and/or sparse). Entities/scores you can't "
            "clearly support from the actual text should lean toward 'not stated' or a "
            "lower score rather than a confident guess."
        )

    @staticmethod
    def _roles_are_unreliable(role_mapping: Optional[str], turns: List[Dict[str, Any]]) -> bool:
        """True when this transcript's AGENT/USER labels can't be trusted.

        sarvam.py already records HOW the mapping was decided (`semantic_v1`,
        `semantic_v1_low_confidence`, `first_speaker_fallback_v1`) — and nothing
        downstream ever read it, exactly like the STT `quality` flag before it.
        That matters more here than for any other field: all five telecaller
        dimensions are judgments about WHICH PERSON did what, so a swapped
        mapping doesn't degrade those scores, it inverts them.

        Also catches transcripts where diarization never ran at all (no distinct
        speaker ids) or produced an implausible split. Seen in stored data:
        a 99-turn call with 92 consecutive turns on one role and every
        speaker_id null — scored, at the time, exactly like a clean recording.
        """
        if role_mapping in ("first_speaker_fallback_v1", "semantic_v1_low_confidence"):
            return True
        if len(turns) < 8:
            return False  # too short for the structural checks below to mean anything
        speaker_ids = {t.get("speaker_id") for t in turns}
        if len(speaker_ids) <= 1:  # includes {None}: diarization produced no separation
            return True
        roles = [(t.get("role") or "").upper() for t in turns]
        top = max(roles.count("AGENT"), roles.count("USER"))
        return len(turns) >= 10 and top / len(turns) >= 0.9

    @staticmethod
    def _role_warning_block(unreliable: bool) -> str:
        if not unreliable:
            return ""
        return (
            "\n\nSPEAKER ATTRIBUTION WARNING: the [AGENT]/[USER] labels on this transcript are "
            "UNVERIFIED and may be wrong or swapped (speaker separation was weak or the role "
            "classifier could not decide). Work out from the CONTENT who is selling and who is "
            "buying — the person introducing a company, pitching, and asking qualification "
            "questions is the agent — and if the labels contradict the content, trust the content. "
            "If you genuinely cannot tell the two apart, score the telecaller dimensions "
            "conservatively and say so in the notes rather than guessing."
        )

    def _score_messages(
        self, text: str, org_context: Optional[Dict[str, Any]] = None,
        quality: Optional[str] = None, roles_unreliable: bool = False,
    ) -> List[Dict[str, str]]:
        return [{"role": "system", "content": _SCORING_SYS + self._org_context_block(org_context)
                  + self._quality_block(quality) + self._role_warning_block(roles_unreliable)},
                {"role": "user", "content": f"TRANSCRIPT:\n{text}"}]

    def _digest_messages(self, text: str) -> List[Dict[str, str]]:
        return [{"role": "system", "content": _DIGEST_SYS},
                {"role": "user", "content": f"CALL SEGMENT:\n{text}"}]

    def _reduce_messages(
        self, digests: List[Dict[str, Any]], org_context: Optional[Dict[str, Any]] = None,
        quality: Optional[str] = None, roles_unreliable: bool = False,
    ) -> List[Dict[str, str]]:
        digests = [d if isinstance(d, dict) else {} for d in digests]  # tolerate bad map output
        # `d.get(field)` alone rendered a missing field as the literal string
        # "None" in the prompt (e.g. "budget=None") — text the reduce-step
        # model could read as an actually-stated value ("the customer's
        # budget is None") rather than "this wasn't captured for this
        # segment". "not stated" matches the wording _SCORING_SYS already
        # uses elsewhere for a genuinely unknown entity.
        def _f(v):
            return v if v not in (None, "") else "not stated"
        def _rng(d):
            r = d.get("_turn_range")
            return f" (Turns {r[0]}-{r[1]})" if isinstance(r, list) and len(r) == 2 else ""
        block = "\n\n".join(
            f"--- SEGMENT {i + 1}{_rng(d)} ---\nsummary: {_f(d.get('summary'))}\n"
            f"key turns: {', '.join(str(k) for k in (d.get('key_turns') or []) if type(k) is int) or 'not stated'}\n"
            f"signals: {', '.join(d.get('signals') or [])}\n"
            f"objections: {', '.join(d.get('objections') or [])}\n"
            f"commitments: {', '.join(d.get('commitments') or [])}\n"
            f"budget={_f(d.get('budget'))} authority={_f(d.get('authority'))} need={_f(d.get('need'))} "
            f"timeline={_f(d.get('timeline'))} location={_f(d.get('location'))} product={_f(d.get('product_interest'))}"
            for i, d in enumerate(digests)
        )
        return [{"role": "system", "content": _SCORING_SYS + self._org_context_block(org_context)
                  + self._quality_block(quality) + self._role_warning_block(roles_unreliable)},
                {"role": "user", "content": "The call was long; here are ordered segment digests. "
                                            "Score the WHOLE call from them. For *_evidence_turns cite "
                                            "only turn numbers listed under a segment's 'key turns' or "
                                            f"inside its turn range:\n\n{block}"}]

    # -- assembly into the output contract ---------------------------------

    def _assemble(self, s: Dict[str, Any], arc: List[Dict[str, Any]], intent: List[Dict[str, Any]],
                  turns: List[Dict[str, Any]]) -> Dict[str, Any]:
        def clamp(v, lo, hi):
            try:
                f = float(v)
            except (TypeError, ValueError):
                return lo
            if not math.isfinite(f):   # guard inf/-inf/nan (OverflowError on int(round(inf)))
                return lo
            return max(lo, min(hi, int(round(f))))

        bant = {
            "budget": {"score": clamp(s.get("budget_score"), 0, 25), "reason": s.get("budget_reason") or ""},
            "authority": {"score": clamp(s.get("authority_score"), 0, 25), "reason": s.get("authority_reason") or ""},
            "need": {"score": clamp(s.get("need_score"), 0, 25), "reason": s.get("need_reason") or ""},
            "timeline": {"score": clamp(s.get("timeline_score"), 0, 25), "reason": s.get("timeline_reason") or ""},
        }
        bant_score = sum(d["score"] for d in bant.values())  # SUM (0-100), not average

        debrief = {
            "strengths": s.get("strengths") or [],
            "improvements": s.get("improvements") or [],
            "opening_score": clamp(s.get("opening_score"), 0, 20), "opening_note": s.get("opening_note") or "",
            "opening_evidence": self._evidence(s.get("opening_evidence_turns"), turns),
            "discovery_score": clamp(s.get("discovery_score"), 0, 20), "discovery_note": s.get("discovery_note") or "",
            "discovery_evidence": self._evidence(s.get("discovery_evidence_turns"), turns),
            "pitch_score": clamp(s.get("pitch_score"), 0, 20), "pitch_note": s.get("pitch_note") or "",
            "pitch_evidence": self._evidence(s.get("pitch_evidence_turns"), turns),
            "objection_handling_score": clamp(s.get("objection_handling_score"), 0, 20),
            "objection_handling_note": s.get("objection_handling_note") or "",
            "objection_handling_evidence": self._evidence(s.get("objection_handling_evidence_turns"), turns),
            "closing_score": clamp(s.get("closing_score"), 0, 20), "closing_note": s.get("closing_note") or "",
            "closing_evidence": self._evidence(s.get("closing_evidence_turns"), turns),
            "punctuality_score": clamp(s.get("punctuality_score"), 0, 10),
            "punctuality_note": s.get("punctuality_note") or "",
            "punctuality_evidence": self._evidence(s.get("punctuality_evidence_turns"), turns),
            "script_compliance": self._script_compliance(s.get("script_compliance")),
        }
        # total_score is unchanged (still the original 5 dims, /100) — punctuality is
        # additive and surfaced separately (get_call_score's breakdown, dashboard.py's
        # quality aggregate) rather than folded into what "Overall"/total_score already
        # means everywhere it's displayed today.
        debrief["total_score"] = (debrief["opening_score"] + debrief["discovery_score"] + debrief["pitch_score"]
                                  + debrief["objection_handling_score"] + debrief["closing_score"])

        next_steps = []
        for i, ns in enumerate(s.get("next_steps") or [], 1):
            if not isinstance(ns, dict) or not ns.get("text"):
                logger.warning(f"Lead analysis: dropping malformed next_steps entry {ns!r}")
                continue
            at = _valid_or_log(ns.get("action_type"), _ACTION_TYPES, "next_steps.action_type", "note")
            next_steps.append({"step": len(next_steps) + 1, "text": ns["text"],
                               "action_type": at, "action_label": _ACTION_LABELS.get(at, "Note")})

        raw_verdict = s.get("lead_verdict")
        if raw_verdict is None:
            # `lead_verdict` is schema-`required`, so its absence means the payload
            # is not a real analysis. Silently defaulting to "Cold" below is how an
            # empty provider response used to reach the database looking like a
            # confidently-scored bad call (see sarvam.sarvam_extract's empty
            # tool-arguments guard). Defaulting is still the safe behaviour here —
            # this runs after the retries — but it must never be silent.
            logger.error(
                "Lead analysis: scoring payload has NO lead_verdict — the provider "
                "returned an incomplete result; scores in this debrief are unreliable"
            )
        if raw_verdict is not None and raw_verdict not in _VERDICTS:
            # The schema constrains this to an enum via forced tool-calling —
            # a value outside it means the provider broke that contract, not
            # that the model "chose" Cold. Silently downgrading with no trace
            # made a real contract violation indistinguishable from an
            # honestly-scored Cold lead.
            logger.warning(f"Lead analysis: unexpected lead_verdict {raw_verdict!r} — defaulting to Cold")
        verdict = raw_verdict if raw_verdict in _VERDICTS else "Cold"

        return {
            "sentiment_arc": [self._norm_arc(a) for a in arc],
            "intent_tags": intent,
            "entities": {
                "budget": s.get("entity_budget") or None, "authority": s.get("entity_authority") or None,
                "need": s.get("entity_need") or None, "timeline": s.get("entity_timeline") or None,
                "location": s.get("entity_location") or None, "product_interest": s.get("entity_product_interest") or None,
                "objections": s.get("objections") or [],
            },
            "bant_breakdown": bant,
            "bant_score": bant_score,
            "lead_verdict": verdict,
            "lead_verdict_reason": s.get("lead_verdict_reason") or "",
            "call_summary": {
                "headline": s.get("headline") or "", "key_moments": s.get("key_moments") or [],
                "objections_raised": s.get("objections_raised") or [],
                "commitments_made": s.get("commitments_made") or [],
                "overall_tone": _valid_or_log(s.get("overall_tone"), _TONES, "overall_tone", "neutral"),
            },
            "key_points": s.get("key_points") or [],
            "next_steps": next_steps,
            "next_action": {
                "recommended_action": s.get("recommended_action") or ("call_back" if verdict in ("Hot", "Warm") else "nurture"),
                "follow_up_script": "",
                "channel": s.get("channel") or "whatsapp",
                "urgency": s.get("urgency") or ("immediate" if verdict == "Hot" else "within_week"),
            },
            "agent_debrief": debrief,
            "is_relevant": bool(s.get("is_relevant", True)),
            "relevance_reason": s.get("relevance_reason") or "",
        }

    @staticmethod
    def _norm_arc(a: Dict[str, Any]) -> Dict[str, Any]:
        try:
            score = max(-1.0, min(1.0, float(a.get("score", 0))))
        except (TypeError, ValueError):
            score = 0.0
        return {"turn": a.get("turn"), "role": (a.get("role") or "").upper() or "USER",
                "score": score, "label": a.get("label") or sentiment_label(score)}

    @staticmethod
    def _evidence(turn_nums: Any, turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Resolve cited Turn numbers → exact {turn, t, speaker, text} from the transcript (auditable quote)."""
        out: List[Dict[str, Any]] = []
        seen = set()
        for n in (turn_nums or []):
            if type(n) is int and 1 <= n <= len(turns) and n not in seen:  # exclude bool, dedup
                seen.add(n)
                t = turns[n - 1]
                text = (t.get("content") or "").strip()
                if text:
                    out.append({"turn": n, "t": t.get("timestamp") or "0:00",
                                "speaker": (t.get("role") or "").upper() or "USER", "text": text})
                if len(out) >= 3:
                    break
        return out

    _SCRIPT_STEPS = ("opening", "discovery", "pitch", "objection_handling", "closing")
    _SCRIPT_STATUSES = ("followed", "too_early", "too_late", "skipped")

    @classmethod
    def _script_compliance(cls, raw: Any) -> List[Dict[str, str]]:
        """Validates/dedupes the model's script_compliance array — one entry per
        known step, unknown steps/statuses dropped rather than trusted verbatim."""
        by_step: Dict[str, Dict[str, str]] = {}
        for entry in (raw or []):
            if not isinstance(entry, dict):
                continue
            step = entry.get("step")
            status = entry.get("status")
            if step not in cls._SCRIPT_STEPS or status not in cls._SCRIPT_STATUSES:
                # Distinct from a step the model simply never mentioned (which
                # legitimately defaults to "skipped" below) — this is an
                # enum-constrained field the provider returned a value
                # outside of, and the dropped entry then reads identically to
                # a real "skipped", with nothing to tell the two apart later.
                logger.warning(f"Lead analysis: dropping invalid script_compliance entry {entry!r}")
                continue
            by_step[step] = {"step": step, "status": status, "note": entry.get("note") or ""}
        # Any step the model didn't return an entry for defaults to "skipped" —
        # better than silently omitting it from the checklist.
        return [by_step.get(step, {"step": step, "status": "skipped", "note": ""})
                for step in cls._SCRIPT_STEPS]

    # -- transcript helpers ------------------------------------------------

    @staticmethod
    def _turns(transcript: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not isinstance(transcript, dict):
            return []
        turns = transcript.get("turns") or []
        return [t for t in turns if isinstance(t, dict) and (t.get("content") or "").strip()]

    @staticmethod
    def _numbered(turns: List[Dict[str, Any]], start: int = 1) -> str:
        """'Turn N [ROLE] @MM:SS: text'. The timestamp was previously NOT sent, even
        though _SCORING_SYS asked the model to judge PUNCTUALITY "from the
        transcript's own turn timestamps" — that score was being invented from
        nothing. Costs ~3 tokens per turn."""
        lines = []
        for i, t in enumerate(turns):
            ts = str(t.get("timestamp") or "").strip()
            stamp = f" @{ts}" if ts else ""
            lines.append(
                f"Turn {start + i} [{(t.get('role') or 'UNKNOWN').upper()}]{stamp}: "
                f"{(t.get('content') or '').strip()}"
            )
        return "\n".join(lines)

    @classmethod
    def _empty_debrief(cls, reason: str = "") -> Dict[str, Any]:
        """A fully-shaped debrief with every field the success path emits, all
        zeroed. Used for the no-transcript path AND the analysis-failure path
        (see empty_analysis) so the Score tab always has all 6 dimensions +
        script_compliance to render — greyed at 0 — instead of a blank tab or
        missing keys."""
        debrief: Dict[str, Any] = {"strengths": [], "improvements": []}
        for dim in ("opening", "discovery", "pitch", "objection_handling", "closing"):
            debrief[f"{dim}_score"] = 0
            debrief[f"{dim}_note"] = reason
            debrief[f"{dim}_evidence"] = []
        debrief["punctuality_score"] = 0
        debrief["punctuality_note"] = reason
        debrief["punctuality_evidence"] = []
        debrief["script_compliance"] = [
            {"step": step, "status": "skipped", "note": ""} for step in cls._SCRIPT_STEPS
        ]
        debrief["total_score"] = 0
        return debrief

    @classmethod
    def _empty_result(cls, reason: str = "No transcript available") -> Dict[str, Any]:
        return {
            "sentiment_arc": [], "intent_tags": [],
            "entities": {"budget": None, "authority": None, "need": None, "timeline": None,
                         "location": None, "product_interest": None, "objections": []},
            "bant_breakdown": {k: {"score": 0, "reason": "no transcript"} for k in ("budget", "authority", "need", "timeline")},
            "bant_score": 0, "lead_verdict": "Junk", "lead_verdict_reason": reason,
            "call_summary": {"headline": "No transcript", "key_moments": [], "objections_raised": [],
                             "commitments_made": [], "overall_tone": "neutral"},
            "key_points": [], "next_steps": [],
            "next_action": {"recommended_action": "disqualify", "follow_up_script": "", "channel": "none", "urgency": "low_priority"},
            "agent_debrief": cls._empty_debrief(reason),
            "is_relevant": True, "relevance_reason": "",
        }


def _clamp_score(v: Any, lo: float, hi: float) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return max(lo, min(hi, f))


def _sentiment_items(out: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Normalise a sentiment tool result to [{turn, score(-1..1), label?, intent?, role?}].

    New shape: {"turns": [{turn, score(int -2..2), label, intent}]}.
    Legacy shape: {"arc": [{turn, role, score(float), label}], "intent": [{turn, role, intent}]}.
    Non-integer / bool turn numbers are dropped in both.
    """
    items: List[Dict[str, Any]] = []
    if isinstance(out.get("turns"), list):
        for it in out["turns"]:
            if not isinstance(it, dict) or type(it.get("turn")) is not int:
                continue
            raw = _clamp_score(it.get("score"), -2, 2)
            if raw is None:
                continue
            score = round(raw / 2.0, 2)
            label = it.get("label") if it.get("label") in _SENTIMENT_LABELS else None
            intent = it.get("intent") if it.get("intent") in _INTENT_TAGS else None
            items.append({"turn": it["turn"], "score": score, "label": label, "intent": intent,
                          "role": it.get("role")})
        return items
    by_turn: Dict[int, Dict[str, Any]] = {}
    for it in (out.get("arc") or []):
        if not isinstance(it, dict) or type(it.get("turn")) is not int:
            continue
        score = _clamp_score(it.get("score", 0), -1, 1)
        by_turn[it["turn"]] = {"turn": it["turn"], "score": 0.0 if score is None else score,
                               "label": it.get("label") or None, "intent": None, "role": it.get("role")}
    for it in (out.get("intent") or []):
        if not isinstance(it, dict) or type(it.get("turn")) is not int:
            continue
        entry = by_turn.setdefault(it["turn"], {"turn": it["turn"], "score": None, "label": None,
                                                 "intent": None, "role": it.get("role")})
        entry["intent"] = it.get("intent") if it.get("intent") in _INTENT_TAGS else None
    for entry in by_turn.values():
        if entry["score"] is None:
            # intent-only turn in the legacy shape: no sentiment signal -> neutral
            entry["score"] = 0.0
        items.append(entry)
    return items


_MAX_CHUNKS = 30  # see the widen-instead-of-drop comment below


def _chunk(turns: List[Dict[str, Any]], size: int, overlap: int) -> List[Dict[str, Any]]:
    """Split turns into overlapping windows. Returns [{start: 1-based global index, turns: [...]}]."""
    if len(turns) <= size:
        return [{"start": 1, "turns": turns}]
    step = max(1, size - overlap)
    n_chunks = math.ceil(max(0, len(turns) - overlap) / step)
    if n_chunks > _MAX_CHUNKS:
        # An extremely long call (thousands of turns) would otherwise explode
        # into hundreds of chunks — each its own digest + sentiment LLM call,
        # unbounded latency/cost for a single analysis. Widen the window
        # instead of capping chunk count outright and dropping trailing
        # turns: every turn still gets covered, just in fewer, larger
        # segments (each digest naturally summarizes more, same as it
        # already does for any long chunk).
        step = max(1, math.ceil(max(0, len(turns) - overlap) / _MAX_CHUNKS))
        size = step + overlap
    out, i = [], 0
    while i < len(turns):
        out.append({"start": i + 1, "turns": turns[i:i + size]})
        i += step
    return out


_analyzer: Optional[LeadAnalyzer] = None


def get_analyzer() -> LeadAnalyzer:
    global _analyzer
    if _analyzer is None:
        _analyzer = LeadAnalyzer()
    return _analyzer


def analyze_call(transcript: Dict[str, Any], org_context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    return get_analyzer().analyze(transcript, org_context=org_context)


def empty_analysis(reason: str = "Analysis unavailable") -> Dict[str, Any]:
    """Fully-shaped, all-zero analysis result. The upload pipeline persists this
    (with LeadAnalysis.status='failed') when the analyzer can't produce a real
    result, so the Score tab still renders all 6 dimensions greyed at 0 with an
    error banner instead of 404-ing or showing a blank screen."""
    return LeadAnalyzer._empty_result(reason)
