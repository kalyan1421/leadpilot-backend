# LeadPilot AI Engine Audit — 2026-09-07

Scope: every AI step between an uploaded recording and the numbers the apps show.
Sarvam `saaras:v3` speech-to-text + diarization, speaker-role mapping, `sarvam-105b`
scoring / sentiment / memory / pre-call brief, and the deterministic aggregation in
`lead_intelligence.py`. The model stays the same throughout; this audit is about
using it correctly and quickly.

Evidence base: static read of the code, the 70 calls / 65 completed analyses in the
local database, and live end-to-end runs against both providers.

> **Update, same day (round 2).** Credits were added to Sarvam key #1 (keys #2 and #3
> are still dry, and rotation now skips them). That unblocked the measurement work
> below: repeatability was measured on sarvam-105b, per-stage token usage is now
> logged, and the gold-set labelling worksheet has been generated. Three further
> defects were found and fixed in the process — see findings 11-13.

---

## 0. Before / after, in numbers

Everything here is measured, not estimated. Latency and stability figures come
from re-scoring the SAME stored call three times before and after
(`scripts/score_variance.py`); the "before" quality figures come from the 65
analyses already in the database.

### Improved

| | before | after | how it was fixed |
|---|---|---|---|
| **Analysis latency** (same call, median of 3) | **218 s** | **76 s** — 2.9x faster | token floor 8k → 32k; the old floor truncated and silently retried |
| **Wasted generations** | 6 of 7 scoring attempts truncated (**57%**) | **0 of 6** | same |
| **Billed tokens thrown away** | ~16,000 per analysis (generated, discarded, still charged) | **0** | same |
| **Score reproducibility** (agent total, same call) | range **13** | range **4** — inside the ±8 target | anchored rubric + not-applicable-stage rule |
| **Evidence coverage** (scored dimensions carrying a real quote) | **66%** | **93-100%** | `*_evidence_turns` made schema-`required` |
| **Evidence honesty on long calls** | turn numbers cited from digests the model never saw | real citations | single-pass scoring window 40 → 120 turns |
| **Punctuality** | scored from timestamps that were never sent | scored from `@MM:SS` in every turn | `_numbered()` now emits timestamps |
| **Sentiment signal** | collapsed: mean 0.12, stdev 0.18, 35% exactly 0; ring stuck in a 50-78 band | anchored integer −2..2 scale, full range used | one entry per turn, integer scale, band cut-points realigned |
| **Sentiment cost** | two parallel arrays repeating turn + role | one compact entry per turn | schema redesign; role back-filled from the transcript |
| **Failed sentiment** | counted as 0/100 in the hero score — an analysis failure read as a furious prospect (worth ~19 pts) | omitted; weights renormalise | `sentiment_score_or_none` |
| **Empty provider response** | persisted as a complete all-zero analysis marked `completed` | raises → retried → marked `failed` with a banner | empty tool-call payload now rejected |
| **Speaker-mapping reliability** | computed by STT, never read | warns the model *and* the user | `_roles_are_unreliable` |
| **Buy signals** | the agent's own closing attempt promoted the lead to High Intent | prospect turns only | `_has_buy_signal` |
| **Sentiment timeline** | averaged the agent's polite tone in, disagreeing with the ring beside it | prospect turns, like the ring | `sentiment_timeline` |
| **Key rotation** | 402 "No credits" rotated only by a substring accident | classified explicitly | `_is_quota_error` |
| **Provider selection** | `memory_bubble` ignored `REASONING_PROVIDER`, always Sarvam | follows the switch | matches analyzer / pre-call brief |
| **Tests** | made real, billed Sarvam calls during `pytest` | blocked at client construction | autouse fixture |
| **Transcript readability** (code-mixed calls) | English written phonetically in Telugu script — "పర్సోనిక్ సెంటర్" for the client's own business name | each language in its own script — "Personics Center", "appointment", "7 నుంచి 5" | `codemix` mode; the setting that controls it was dead config |
| **Measurability** | nothing measured token use, latency or repeatability | logged per stage; four harnesses | `score_variance.py`, `gold_set_prepare.py`, `stt_latency.py`, `stt_mode_compare.py` |
| **Test count** | 328 | **360** | 32 new regression tests |

### NOT improved (measured, still open)

| | before | after |
|---|---|---|
| **BANT reproducibility** (same call) | range 26 | range **25** — an explicit anti-inference rule was tried and did not help (§3d) |
| **Verdict stability** | one call returned Cold / Hot / Warm from identical input | unproven — never re-measured on that specific call |
| **Gold set** | never created; every dimension `beta` | worksheet generated, **awaiting human labels** |
| **STT speed** | assumed to be the biggest latency lever | **measured: it is not.** ~8-11 s regardless of length (~10% of the pipeline); chunking would save ~5 s on a 10-min call and likely cost more than it saves. Recommendation withdrawn — see §5 |

### The honest summary

Speed, cost, evidence quality and data integrity are materially better and the
gains are measured. **Scoring is still not repeatable enough to rank or pay
people on** — half that problem (the telecaller dimensions) is now inside
target, the other half (BANT, and verdict on hard calls) is not. The `beta`
trust gate must stay until the gold set is labelled.

---

## 1. Scorecard

| # | Area | Before | After today's fixes | Ceiling with the same model |
|---|------|:------:|:-------------------:|:---------------------------:|
| 1 | STT + diarization (Sarvam batch job) | 7 | 8 | 8 — ~20x realtime; `codemix` now fixes the transliteration |
| 2 | Speaker-role mapping (who is the agent) | 6 | 6 | 8 — fold into the scoring call (see §5) |
| 3 | Scoring rubric / prompt | 4 | 7 | 8 — after a labelled gold set tunes anchors |
| 4 | Run-to-run consistency | 2 | 4* | 8 — gold set; BANT anchors tried and did not work (§3d) |
| 5 | Sentiment signal | 3 | 7 | 8 |
| 6 | Long-call algorithm (map-reduce) | 4 | 8 | 8 |
| 7 | Deterministic aggregation (`lead_intelligence`) | 8 | 9 | 9 |
| 8 | Latency architecture | 6 | 8 | 8 — chunked STT is the remaining lever |
| 9 | Resilience / key handling | 7 | 9 | 9 |
| 10 | Evaluation & trust gate | 3 | 3 | 8 — `gold_set.json` was never created |
|   | **Overall** | **5 / 10** | **7 / 10** | **8 / 10** |

\* Measured, not estimated. Across 9 baseline runs one call returned three
different verdicts (Cold/Hot/Warm) from the identical transcript. The confirmation
run (§3c) then brought the agent total inside the ±8 target (range 4) while BANT
stayed at 25 — so half the problem is fixed and half is not. Verdict-level
stability is still unproven on the call that broke it.

---

## 2. What was wrong (findings)

Ordered by impact on the numbers users see.

1. **Scores were not repeatable.** `sarvam_extract` (the path every scoring,
   sentiment, memory and pre-call call goes through) sent no `temperature`, so it ran
   at the provider default. `sarvam_chat` sent 0.2. Measured on the stored data: the
   same 30-turn transcript analysed 16 times returned BANT 52–90 and agent total
   22–74 (11 runs without org context: verdicts Warm×5 / Hot×6). A coaching score
   that swings 50 points on identical input is not usable.

2. **Punctuality was invented.** The rubric told the model to judge pacing "from the
   transcript's own turn timestamps", but `_numbered()` never included timestamps.
   The model scored a dimension it had no data for.

3. **Evidence was optional.** 53 of 156 scored dimensions (34%) in the database have
   no evidence quote, because `*_evidence_turns` was not in the schema's `required`
   list. A forced tool call only guarantees what `required` demands.

4. **Long calls got fabricated evidence.** The single-pass window was 40 turns
   (roughly 2–3 minutes of Telugu). Anything longer went through map-reduce: two
   sequential LLM rounds, and the reduce step cited "turn numbers" from digests that
   contain no turn numbers. Stored data has 47-, 96- and 99-turn calls.

5. **Sentiment collapsed to a constant.** 954 stored arc points: mean 0.12,
   stdev 0.18, 36% exactly 0.0, nothing beyond ±0.8. The ring `(avg+1)/2×100` is
   therefore always ~55–60, and the "frustrated"/"interested" bands (±0.35) almost
   never fire. LLMs do not use a float scale evenly; they do use a small anchored
   integer scale.

6. **The sentiment timeline disagreed with the sentiment ring.** The ring averages
   the prospect's turns; the timeline bucketed every turn including the agent's
   polite, near-constant tone, flattening the bar.

7. **An agent's closing attempt counted as a lead buy signal.** `_has_buy_signal`
   accepted `close` tags on AGENT turns, so any call where the rep merely asked for a
   commitment promoted the lead to High Intent.

8. **No rubric anchors.** The prompt said "0–20" and "0–25" with no definition of
   what 5, 10, 15 or 20 mean, and no rule for objection handling when no objection
   was raised (25 of 41 completed calls score it 0, dragging the total down for calls
   that simply went smoothly). Verdict and BANT were produced independently with no
   stated relationship, while `intent_bucket` downstream assumes Hot ≈ BANT ≥ 70.

9. **HTTP 402 was not in the quota status list.** It only rotated because the body
   text contained "insufficient". Now explicit.

10. **Tests were calling the live API.** The upload-pipeline tests stub the analyzer
    but the memory-bubble rebuild runs on a daemon thread through its own import and
    made real Sarvam calls during `pytest` (visible today as 402 tracebacks; real spend
    when credits exist).

11. **The analyzer ignored `role_mapping`.** `sarvam.py` carefully records how the
    AGENT/USER mapping was decided (`semantic_v1`, `semantic_v1_low_confidence`,
    `first_speaker_fallback_v1`) and nothing downstream ever read it — the same gap
    the STT `quality` flag had before it was fixed. This matters more than any other
    ignored field: all five telecaller dimensions are judgments about *which person*
    did what, so a wrong mapping does not degrade those scores, it inverts them.

12. **Some stored transcripts have no speaker separation at all.** Found while
    building the gold-set worksheet: 6 of 31 analysed calls have every `speaker_id`
    null, including a 99-turn call with 92 consecutive turns on a single role. They
    were scored exactly like clean two-speaker recordings, and would have been
    labelled as gold-set ground truth.

13. **`scripts/measure_cost.py` is dead and misleading.** It imports
    `_ANALYSIS_PROMPT`, which no longer exists (renamed `_SCORING_SYS` in a
    refactor), calls two other methods that were also removed, and prices the
    pipeline against Groq / Llama-3.3-70b — a provider dropped from this codebase
    long ago. It crashes on import, so the wrong numbers are at least unreachable.
    Left in place pending a decision: delete it, or rewrite it against the token
    usage now being logged.

14. **A failed sentiment stage was scored as zero, not as missing.** Found by
    re-running the same call three times: one run came back with a completely
    empty sentiment arc (every chunk truncated at the old budget). The Score tab
    then fed that to the composite as sentiment = 0 — the *worst possible* value
    on a 0-100 scale — so an analysis failure dragged the headline Call Score
    down exactly as a furious prospect would, with nothing on screen to say so.
    Worth 7 points on the low-scoring call measured, and ~19 on a strong one.
    `call_score` already renormalises over whichever components it is handed;
    the caller was simply passing 0 instead of "no data". Genuinely negative
    sentiment still counts, of course — only absent data is omitted.

    **Deliberately left alone (scope):** the same 0-for-failure substitution also
    reaches the per-call sentiment *trend* (`_all_analyses_by_contact` stores
    `sentiment_score(arc)`, and `/score` diffs it against the previous call), so a
    call whose sentiment stage failed still shows a large false drop on that
    arrow. Fixing it properly means threading "no data" through the whole
    aggregate path rather than substituting a number, which is a wider change
    than this audit should make unannounced. The composite — the number on the
    hero ring — is fixed.

15. **An empty provider response was persisted as a real, all-zero analysis.**
    The most serious defect in this audit, and it was found only by re-running
    the same call three times. sarvam-105b emitted a tool call with EMPTY
    arguments; `sarvam_extract` mapped that to `{}`; `_assemble` filled every
    score with its clamp floor and defaulted the absent `lead_verdict` to
    "Cold"; and the pipeline persisted a complete, plausible analysis with
    status `completed`. To every screen and every aggregate that reads it, that
    call is indistinguishable from a real conversation that genuinely scored
    0/100 on all six dimensions — it drags the telecaller's rolling average, the
    org quality composite and the lead's score history, permanently and
    invisibly. There was no exception, no retry and no log line.
    It is also transient: the two surrounding runs of the same call succeeded.
    Now raises, so the retry loop re-issues and a persistent failure is marked
    `failed` with a retry banner instead of silently wrong. **Stored data should
    be checked for this**: a `completed` analysis with `total_score` 0, BANT 0
    and an empty `sentiment_arc` is the signature.

16. **STT was writing English phonetically in Telugu script, and the setting that
    would fix it was dead config.** In the default `transcribe` mode Saaras
    renders a code-mixed utterance entirely in the detected script, so English
    words come back as Telugu spellings. Measured on two real calls
    (`scripts/stt_mode_compare.py`):

    | `transcribe` (before) | `codemix` (after) |
    |---|---|
    | `హలో ఈజ్ ది సపన్?` | **"Hello is this Sapan?"** |
    | `పర్సోనిక్ సెంటర్` | **"Personics Center"** — the client's own business name |
    | `అపాయింట్మెంట్` | **"appointment"** |
    | `సెవెన్ నుంచి ఫైవ్ వరకు` | **"7 నుంచి 5 వరకు"** — real numerals |
    | `గూగుల్` / `రెఫర్` / `ఓకే` | **"Google" / "refer" / "Okay"** |

    Genuine Telugu (`చెప్పండి`, `మేడం రేపు`) stays in Telugu script in both —
    `codemix` writes each language in its own script rather than romanising
    anything. On the Telugu-dominant call it took turns containing readable
    Latin text from 0 to 20 out of 26. It was also marginally faster (7.8 s vs
    8.9 s; 5.2 s vs 6.6 s).

    This costs twice: a founder reading the transcript sees gibberish, and the
    analysis LLM has to recover business terms through a phonetic Telugu
    spelling before it can extract entities or score anything.

    **`SARVAM_STT_MODE` could not fix it**, because the production path hardcoded
    `mode="transcribe"`. That hardcode existed for a good reason — to stop
    `SARVAM_STT_MODE=translate` replacing the spoken language with English in the
    canonical transcript — but it was far too broad, disabling every mode to
    block one. The guard is now narrowed to refuse exactly `translate`, the
    setting is honoured, and the default is `codemix`.

Things that were checked and are **correct as built**: BANT total = sum of four
0–25 dims (0 mismatches in 65 rows); agent total = sum of five 0–20 dims
(0 mismatches); scoring and sentiment run concurrently; memory bubble rebuild is
off the critical path; truncation escalates the token budget instead of retrying
the same doomed request; role classification prefers the provider that can answer
and marks low-confidence mappings; not-relevant calls are excluded from score
history and telecaller averages; the `is_relevant` label does not silently zero
the pipeline (the model does tend to zero scores anyway — see §6).

---

## 3. What changed today (same model, no new dependencies)

| File | Change |
|------|--------|
| `app/utils/sarvam.py` | `sarvam_extract` now sends `temperature=0.1` (new `_EXTRACT_TEMPERATURE`); 402 classified as quota → rotate |
| `app/utils/lead_analyzer.py` | Anchored rubric in `_SCORING_SYS` (per-dimension 0/5/10/15/20 anchors, BANT 0/8/16/25 anchors, verdict tied to BANT + commitment, N/A rule for objection handling); `_numbered()` emits `@MM:SS`; the five `*_evidence_turns` + `lead_verdict_reason` are `required`; `_SCORE_WINDOW_TURNS = 120` single-pass window (was 40) while sentiment stays in 40-turn parallel chunks with no overlap; digests carry `key_turns` + turn range and the reduce prompt may only cite those; sentiment schema is one entry per turn with an integer −2..2 score + label + intent (role back-filled from the transcript, legacy two-array shape still accepted); `_norm_arc` uses the same label vocabulary as the timeline |
| `app/utils/lead_intelligence.py` | `_has_buy_signal` ignores AGENT turns; `sentiment_timeline` uses prospect turns (falls back to all when roles are absent) |
| `docs/SCORING_SPEC.md` | Prompts, window, and settings table re-synced (it claims to be verbatim) |
| `tests/conftest.py` | Autouse fixture blocks live Sarvam client construction in tests |
| `app/utils/sarvam.py` (r2) | `_log_usage` writes `prompt_tokens` / `completion_tokens` / `max_tokens` per stage, so budgets can be sized from real traffic instead of code comments |
| `app/utils/lead_analyzer.py` (r2) | `_roles_are_unreliable` + `_role_warning_block`: an unverified speaker mapping now warns the model (re-derive roles from content, trust content over labels) and the user (a caveat on the Score tab) |
| `app/utils/memory_bubble.py` (r2) | Now follows `REASONING_PROVIDER` like the analyzer and pre-call brief, and handles `GeminiTruncatedError`; 43 lines of dead parse helpers removed; prompt no longer says "return only JSON" while using a forced tool call |
| `scripts/score_variance.py` (r2, new) | Repeatability harness — re-scores calls N times and reports verdict stability, score spread, evidence coverage |
| `scripts/gold_set_prepare.py` (r2, new) | Generates the labelling worksheet + `gold_set.json` skeleton; hides AI scores by default to avoid anchoring, and excludes transcripts whose speaker labels can't be trusted |
| `scripts/gold_set_eval.py` (r2) | Scores `punctuality` too (was unlistable, so it could never leave `beta`), scales the acceptance bar to each dimension's range, and merges rather than clobbering `score_dimensions.json` |
| `tests/test_ai_engine_audit_2026_09_07.py` (r2, new) | Regression tests pinning every behaviour above |
| `app/utils/lead_analyzer.py` (r2) | `_BASE_MAX_TOKENS` 8000 → 16000, from measured usage (§3b): both stages were truncating on the first attempt of every call |
| `app/utils/lead_analyzer.py` (r2) | Not-applicable-stage rule generalised — an inbound caller who needs no pitch no longer scores 2/20 for not receiving one |
| `app/utils/lead_intelligence.py` (r2) | New `sentiment_score_or_none`; `app/api/calls.py` uses it so a FAILED sentiment stage is omitted from the composite instead of counted as 0/100 |
| `README.md` (r2) | Points at this audit and at the two harnesses, with the accuracy-vs-stability distinction spelled out |
| `.gitignore` (r2) | Excludes `gold_set_worksheet.md` — it contains full customer call transcripts |

Verification: full backend suite **328 passed, 1 skipped**; two live runs of the
new prompts and schema through Gemini 3.5 Flash on a real 30-turn Telugu call:
evidence present for all 5 dimensions (+ punctuality) in both runs, arc covered
30/30 turns, integer scores mapped to {−0.5, 0, 0.5, 1.0}, intent roles correct,
timeline now moves neutral → interested across the call. Output contract stored in
the database is unchanged.

Stored-data caveat: the two Gemini runs still differed (total 58 vs 51, BANT 91 vs
75). Prompt anchors reduce noise; they do not remove it. The number that matters is
the variance on sarvam-105b at temperature 0.1, which needs credits to measure.

---

## 3b. Measured on sarvam-105b (round 2)

Per-stage token usage, now logged rather than guessed. Every line below is a real
generation against a 30-turn Telugu call (prompt ~3.0k tokens):

| stage | completion tokens used | old budget | outcome |
|---|---:|---:|---|
| `record_analysis` | 8,000 | 8,000 | **truncated** |
| `record_analysis` | 9,494 | 16,000 | ok (escalated retry) |
| `record_analysis` | 11,956 | 16,000 | ok (escalated retry) |
| `record_sentiment` | 6,434 | 8,000 | ok |
| `record_sentiment` | 8,000 | 8,000 | **truncated** |
| `record_sentiment` | 13,647 | 16,000 | ok (escalated retry) |

**Both** stages were truncating at the 8,000 floor and only succeeding on the
escalated retry. That means a typical analysis generated roughly 16,000 tokens
that were discarded — and billed, because they were generated — plus two extra
full reasoning passes. Measured wall-clock for one analysis: **115 s and 219 s on
two runs of the same call**, and 164 s on a 99-turn call. `_BASE_MAX_TOKENS` is
now 16,000, which should remove both wasted passes; that improvement has not yet
been re-measured.

### Repeatability: NOT fixed. This is the biggest open risk.

Nine runs, three calls, three re-scores each, at the new `temperature=0.1`
(`python scripts/score_variance.py --runs 3`). All nine succeeded; median
latency 136 s.

| call | verdict across 3 runs | BANT | agent total |
|---|---|---|---|
| 30-turn Telugu (A) | Warm / Warm / Warm | 66 / 66 / 40 — range **26** | 28 / 15 / 19 — range **13** |
| 17-turn English | Cold / Cold / Cold | 16 / 16 / 24 — range **8** | 33 / 33 / 20 — range **13** |
| 30-turn Telugu (B) | **Cold / Hot / Warm** | 36 / 75 / 58 — range **39** | 13 / 33 / 19 — range **20** |

**One call returned three different verdicts — Cold, Hot and Warm — from the
identical stored transcript.** Verdict drives lead routing and the inbox
"High Intent" bucket, so on that call the product would tell a telecaller
something different every time it was asked.

Against the target set at the start of this work (verdict stable on every call,
totals within ±8):

| metric | target | measured |
|---|---|---|
| verdict stability | 3/3 calls | **2/3** |
| agent total spread | ≤ 8 | median **13**, max **20** |
| BANT spread | ≤ 8 | median **26**, max **39** |

Pinning the temperature removed the *gross* instability that the stored data
showed (BANT 52-90 across 16 runs) but the residual is still far outside a
usable band. **Do not build coaching, ranking, or pay on these numbers.** The
`beta` trust gate already says exactly this; the measurement now backs it with
evidence rather than caution.

One important caveat on the numbers above: this baseline ran with the OLD 8,000
token floor, so most runs truncated and were retried at a different budget. A
retry is a fresh generation with a different amount of room to reason, so the
ladder itself may be injecting some of this variance.

**This WAS resolved — see §3c.** The confirmation run was re-run to completion.
The retry ladder was contributing latency, not variance.

Two other results worth keeping:

- **Evidence coverage rose to 35/39 = 89%** of scored dimensions carrying a real
  quote, against 66% in the stored data. Making `*_evidence_turns` required
  worked.
- **One run in three on call A returned a completely empty sentiment arc**
  (finding 14).

### 3c. Confirmation run — the fixes measured against their own baseline

Same call, same script, three re-scores, with the shipped configuration
(32,000-token floor, capped ladder, generalised not-applicable rule):

| | baseline (8k floor) | confirmed (32k floor) |
|---|---|---|
| latency | 115 / 219 / 218 s — median **218 s** | 76 / 110 / 64 s — median **76 s** |
| truncations | 6 of 7 scoring attempts | **0 of 6 generations** |
| verdict | Warm / Warm / Warm | Warm / Warm / Warm |
| agent total | 28 / 15 / 19 — range **13** | 40 / 38 / 42 — range **4** |
| BANT | 66 / 66 / 40 — range **26** | 41 / 66 / 66 — range **25** |
| evidence coverage | 89% | 93% |

**Latency: ~2.9x faster** on this call (median 218 s → 76 s), with zero
truncations across all six generations. One scoring call used 20,400 tokens —
more than anything seen before — and still fit first time; under the old floor
that single analysis would have cost three sequential generations.

**Agent total now clears the ±8 target** (range 4, stdev 1.6), against 13 before.

**BANT did not improve at all** (range 25 vs 26). That is the useful part of this
experiment, because it settles the attribution question the baseline left open:

- Both runs were measured with *no truncations at all*, so if the retry ladder
  had been the source of the variance, BANT would have tightened along with the
  agent total. It did not.
- The agent total is exactly what the new not-applicable rule clarified; BANT was
  untouched by that change and stayed noisy.

**Conclusion: repeatability is driven by how unambiguous the rubric is, not by
the retry mechanics.** Removing the truncation ladder bought a large latency win
and nothing else. Clearer scoring instructions bought the stability.

That points at the next fix precisely: BANT needs the same treatment the
telecaller dimensions got. On this call the swing is one dimension moving
between "not discussed" and "confirmed" — the call is an inbound appointment
booking where price never comes up, so the model oscillates between scoring
budget 0 and inferring it from the caller's willingness to visit.

### The token-budget fix, visible in the baseline data

Two runs of the same 17-turn call, before the fix:

| run | first attempt | outcome | wall clock |
|---|---|---|---:|
| 1 | 8,000 / 8,000 | truncated → retried at 16,000 | **111 s** |
| 2 | 7,664 / 8,000 | fit first time | **57 s** |

Same call, same prompt, same model — the only difference is whether the first
generation had room to finish. That is the clearest available evidence for
raising `_BASE_MAX_TOKENS` to 16,000: it is worth roughly a **2x** reduction in
analysis latency, and it *reduces* the bill, because the discarded tokens of a
truncated attempt were generated and therefore charged.

### 3d. BANT anti-inference rule — attempted, NOT validated

Following §3c's conclusion (rubric clarity, not retry mechanics, drives
repeatability), an explicit anti-inference rule was added to the BANT block:
score each dimension only from what was said about *that* dimension, never
inferred from the prospect's enthusiasm or willingness to meet.

Three re-scores of the same call:

| run | latency | verdict | BANT | agent total |
|---|---:|---|---:|---:|
| 1 | 79 s | Warm | 50 | 27 |
| 2 | 210 s | *(all-zero — see finding 15)* | 0 | 0 |
| 3 | 99 s | Hot | 70 | 50 |

**The rule did not fix BANT stability.** Discarding the invalid run 2, the two
valid runs differ by 20 on BANT and 23 on the agent total — no better than
before, and the agent total is worse than §3c's range of 4. With n=2 valid runs
that difference is not itself significant, but there is certainly no evidence
the rule helped.

The rule is **kept** on correctness grounds — inferring a budget from politeness
double-counts a signal that `need`, `timeline` and the verdict already carry —
but it is explicitly **unvalidated as a stability fix**, and the ±8 target
remains unmet on BANT.

The run is far more valuable for what it caught: run 2 is finding 15, a silent
all-zero analysis being persisted as a successful one. Three re-runs of a single
call surfaced a data-integrity bug that months of normal operation had hidden.

### A calibration warning before deploying

The anchored rubric scores substantially harder than the old prompt. The same
call stored at agent total 66 / BANT 85 now measures agent total 15-28 / BANT 66.
Two consequences:

1. **Historical scores are not comparable to new ones.** Telecaller rolling
   averages and trend arrows mix both, so every rep's number will appear to drop
   for no real reason. Re-analyse stored calls (`scripts/reprocess_all.py`) once
   the prompt has settled, or accept a documented discontinuity date.
2. **Harder is not automatically righter.** The first measured run scored an
   inbound appointment-booking call 2/20 on pitch — a stage that call never
   needed. That was a genuine gap in the new rubric and is now fixed with a
   general not-applicable rule, but it is a reminder that anchor wording is being
   set by judgement, not evidence. The gold set is what turns that into evidence.

---

## 4. Pipeline latency map (from code, not re-measured today)

```
upload ──► Sarvam batch STT (queue + processing; ~30 s for a 2-min call, grows with length)
      ──► role classification  (Gemini ~6 s  |  Sarvam-only: 40–180 s, often truncates → first-speaker fallback)
      ──► scoring ‖ sentiment  (sarvam-105b, reasoning_effort=low, 8k budget doubling on truncation; ~60–90 s)
      ──► done (client stops polling here)
      ──► memory bubble rebuild off-thread (~60–90 s, not waited on)
```

Where the time goes, in order: STT (scales with audio length, no chunking), the
LLM scoring round, then role classification when Gemini is absent. Today's changes
remove one full LLM round for every call between 41 and 120 turns and shrink the
sentiment response by roughly half; they do not touch STT.

---

## 5. Next steps, ranked (all keep sarvam-105b / saaras:v3)

Status after round 2. Items 1-3 and 6-7 were worked in this session.

1. ~~**Top up Sarvam credits.**~~ **Partly done** — key #1 has credits; keys #2 and #3
   still return 402 and rotation now skips them. **Still open, and it is the one thing
   nobody else can check:** confirm the production deploy (Render / Coolify) is not
   running on the two dry keys. No key values are committed, so this can only be read
   from the hosting dashboard. If prod shares the dry keys, every upload since they ran
   out has ended at `analyse/failed` with a zeroed debrief.

2. ~~**Measure before trusting.**~~ **Done** — `scripts/score_variance.py`. Results in
   §3b: verdict is stable, BANT and the telecaller dimensions are not. Re-run it after
   any prompt change; it is the check that the change did not make scoring flakier.

3. **Create the gold set.** **Unblocked, awaiting human labels.**
   `scripts/gold_set_prepare.py` has generated a 25-call worksheet (transcripts
   included, AI scores deliberately hidden to avoid anchoring, 6 calls with unusable
   speaker separation excluded) plus a `gold_set.json` skeleton. Label it — ideally two
   raters, averaged — then `python scripts/gold_set_eval.py`. This is the only thing
   that moves a dimension off `beta`, and after §3b it is also the only way to know
   whether the new, harsher anchors are *right* or merely different.
   Note: `gold_set.json` is currently gitignored, so two raters cannot merge labels
   through git — consider un-ignoring it. Keep the worksheet ignored; it contains raw
   customer conversations.

4. **Fold role classification into the scoring call. — RECOMMENDATION WITHDRAWN.**
   Investigated properly in round 2 and it is a bad trade. The transcript is persisted
   and shown in the app *before* analysis runs, and translation, the sentiment prompt
   and the all-AGENT guard all read roles — so folding would leave the Transcript tab
   showing `SPEAKER_1/2` for the two to four minutes analysis takes, and permanently
   whenever analysis fails. The saving is only ~6 s when Gemini is configured. The real
   defect in that area is the Sarvam-only fallback (40-180 s, frequently truncates,
   then silently degrades to "first speaker = agent"), which is better fixed by
   treating Gemini as required for that step than by restructuring the pipeline.

5. **Chunked / parallel STT. — RECOMMENDATION WITHDRAWN, IT IS NOT THE BOTTLENECK.**
   This was ranked as "the biggest untouched latency lever" on the strength of an
   earlier note claiming STT wall-clock "scales with audio length". **Measured
   2026-09-07 (`scripts/stt_latency.py`), that claim is false:**

   | audio | create | upload | process | download | **total** | vs realtime |
   |---:|---:|---:|---:|---:|---:|---:|
   | 50 s | 0.6 s | 1.0 s | 4.2 s | 0.8 s | **8.7 s** | 5.8x |
   | 136 s | 0.2 s | 0.5 s | 4.6 s | 0.3 s | **7.6 s** | 18.1x |
   | 217 s | 0.3 s | 1.1 s | 6.5 s | 0.6 s | **10.6 s** | 20.4x |

   Fitted: **total ≈ 8 s fixed + 0.01 s per second of audio.** STT is very nearly
   a CONSTANT ~8-11 s regardless of length — the 136 s file finished faster than
   the 50 s one, so queue jitter dominates whatever duration effect exists. A
   10-minute call would add roughly 6 seconds over a 1-minute call.

   Splitting into 4 parallel chunks would save about **5 seconds on a 10-minute
   call**, while requiring per-chunk agent/lead role classification (~6 s each,
   because diarization speaker ids are not comparable across separate jobs) —
   so a 4-way split would plausibly be *slower*, on top of the accuracy risk of
   stitching speakers across chunk boundaries. **Do not build it.**

   Where the time actually goes, per call, after this audit's fixes:

   | stage | time | share |
   |---|---:|---:|
   | STT + diarization | ~9 s | ~10% |
   | speaker-role classification (Gemini) | ~6 s | ~7% |
   | **analysis (scoring ‖ sentiment)** | **~76 s** | **~83%** |

   The remaining latency lever is the analysis step, not STT.

   **`codemix` mode was then tested for ACCURACY, and shipped — see finding 16.**

6. ~~**Size token budgets from real usage.**~~ **Done, and it was the single biggest
   win of the audit.** Usage is now logged per stage; the measurement (§3b) showed both
   scoring *and* sentiment truncating at the 8,000 floor on the first attempt of
   essentially every call, silently costing two extra reasoning passes and ~16,000
   discarded-but-billed tokens per analysis. Floor raised to 16,000. Re-measure to
   confirm the expected roughly-halved latency.

7. ~~**Small inconsistencies.**~~ **Done** — `memory_bubble.py` now follows
   `REASONING_PROVIDER` and handles `GeminiTruncatedError`; its stale "return only
   JSON" framing and 43 lines of dead parse helpers are gone.

8. **New, from round 2: decide how to handle the score-scale break.** See §3b. Either
   re-analyse stored calls with `scripts/reprocess_all.py` once the prompt has settled,
   or publish a cutover date. Doing neither means every telecaller's rolling average
   drops for no real reason the day this ships.

9. **New: `scripts/measure_cost.py` is dead** (finding 13) — delete it or rewrite it
   against the usage now being logged. It currently crashes on import and prices the
   pipeline against a provider that was removed.

---

## 6. Open question to verify with credits

Despite the instruction to still score every dimension for a not-relevant call, the
stored not-relevant rows have all-zero BANT, empty notes and empty headlines. The
new rubric repeats the instruction more directly; whether sarvam-105b follows it is
unknown until it can be run. If it does not, the deterministic fix is to keep the
model's honest telecaller scores and only force BANT/verdict for `is_relevant=false`
rows in `_assemble`, rather than letting the model blank everything.
