# AI operations — closing the measurement loop

*Phase 6 of the architecture plan (`LeadPilot_Architecture_Audit_and_Target_2026-09-08.md`, §5.5 and §6).*

The audit's verdict on the AI engine was that nothing closed the loop: every
number was measured once by hand and never re-checked. This page is the
runbook for the four loops that now exist, who runs each, and what to do
when one of them speaks.

| Loop | Question it answers | Where | Cadence |
|---|---|---|---|
| Accuracy | Are the scores *right*? (vs human labels) | `scripts/gold_set_eval.py`, `scripts/eval_smoke.py`, nightly `eval-smoke` job | nightly + on every prompt change |
| Precision | Are the scores *stable*? (same call, re-scored) | `scripts/score_variance.py`, nightly `score-variance` job (manual) | on prompt change |
| Cost and latency | What is the AI costing, per stage, per telecaller, right now? | `GET /api/admin/ai/cost`, `/projection`, `/calls/{id}/generations` | live |
| Drift | Did this week's scoring change shape? | `leadpilot.weekly_drift_report`, `GET /api/admin/ai/drift`, `scripts/drift_report.py` | weekly (Mon 03:00 IST) |

---

## 1. Labelling the gold set (the only step no code can do)

Every score dimension the app shows is `beta` in `config/score_dimensions.json`
until it clears the accuracy bar against **human** labels. As of 2026-09-08
the gold set has 25 calls, 150 label slots and **0 labels**. Nothing below
moves until this is done.

**Who:** two raters who know the domain (founder + senior telecaller is the
right pair). Independently — the second rater must not see the first's
numbers.

**Steps**

1. Someone with database access builds the worksheet once:
   ```
   python scripts/gold_set_prepare.py --limit 30
   ```
   This writes `gold_set.json` (call ids + empty label slots — **committed**)
   and `gold_set_worksheet.md` (the full transcripts — **never committed**,
   it is customer conversation text; hand it to raters out of band).
   It refuses to overwrite an existing `gold_set.json`, so labels are never lost.
2. Each rater reads every transcript in the worksheet and writes one number
   per dimension into their own copy of `gold_set.json`:
   `opening`, `discovery`, `pitch`, `objection_handling`, `closing` on 0–20;
   `punctuality` on 0–10. Score what the **telecaller** did, not how good the
   lead was. The anchors are at the top of the worksheet
   (`0 = didn't happen · 5 = weak · 10 = adequate · 15 = good · 20 = excellent`).
   Leave a call `null` if its speaker labels look swapped — a guessed label
   is worse than none.
3. Merge: average the two raters per slot (round to the nearest integer) into
   the one committed `gold_set.json`. Because the file is tracked, each rater
   can commit theirs on a branch and the merge is a normal review. Where the
   two disagree by more than 5 points, talk before averaging — that gap is
   usually a rubric ambiguity worth writing down in `docs/SCORING_SPEC.md`.
4. Commit `gold_set.json`. The nightly `eval-smoke` job reports coverage
   (`n/150 slots`) the next morning.

Do **not** run `gold_set_prepare.py --show-ai` before labelling: it prints the
model's own scores and anchors the rater, which flatters the MAE.

## 2. Running the accuracy eval

Two scripts, one bar (`MAE ≤ 3.0` on the 0–20 scale, `≤ 1.5` for punctuality,
with `n ≥ 8` labelled calls to promote):

* **`python scripts/eval_smoke.py`** — free, no provider call. Reports label
  coverage; when labels exist, compares them with the **stored** analysis
  rows for those calls. Exit 0 with a summary when there is nothing to check;
  exit 1 when a labelled dimension is over its bar. This is what
  `.github/workflows/nightly.yml` runs at 02:00 UTC.
  `--min-n 8` makes it fail only at the promotion bar; `--json` for machines.
  It needs `DATABASE_URL` to point at a database that *holds the analyses* —
  the nightly job's fresh Postgres does not, so until the job is pointed at
  the eval database (`EVAL_DATABASE_URL`, currently only wired into the
  `score-variance` job) its MAE half reports "no stored analysis" and its
  coverage half is the useful signal.
* **`python scripts/gold_set_eval.py`** — the full report with correlation;
  `--write` promotes passing dimensions to `validated` in
  `config/score_dimensions.json`, which is what `/score` gates the trust
  badge on. Run this by hand after a green smoke, and commit the config
  change with the prompt change that earned it. Note it falls back to a
  live model call for a labelled call with no stored analysis.

**After any prompt, rubric, model or temperature change:** run
`eval_smoke.py` (accuracy) and `score_variance.py --runs 3` (precision)
before merging. Both are one command; neither needs a device.

## 3. Reading the cost page

All three endpoints are founder/admin only and scoped to the caller's org.
They read the `llm_generations` ledger (one row per model attempt, written by
`app/ai/ledger.py`), so the numbers are real traffic, not a snapshot.

* `GET /api/admin/ai/cost?days=30` — per day, per stage:
  `calls`, `cost_inr`, `tokens`, `avg_latency_ms`, `p95_latency_ms`,
  `truncation_rate` (`finish_reason='length'` / calls), `error_rate`.
  `totals.by_stage` is the month at a glance.
  What to look at: **p95 latency** on `score` (the user-visible wait),
  **truncation_rate** above ~2% (a prompt outgrew its token ladder — see
  audit finding 4), and **error_rate** (provider health).
* `GET /api/admin/ai/calls/{call_id}/generations` — every attempt behind
  one call with its cost. This is where a "why did this call cost ₹9?"
  question is answered: retries and truncation escalations show up as
  extra rows.
* `GET /api/admin/ai/projection` — last 7 days × 30/7, per telecaller.
  LLM spend is attributed through `audio_calls.telecaller_id`; STT is added
  at ₹45/hour from transcript length (STT does not go through the gateway,
  so it has no ledger row). Generations with no call (pre-call briefs) land
  in the `unattributed` bucket. Compare `totals.projected_30d_inr` with
  `docs/COST_ANALYSIS.md` §2; a gap of more than ~20% means the model mix or
  call volume assumption in that document is stale.

Stages in the ledger: `score`, `sentiment`, `digest`, `memory`, `brief`,
`role_classify`.

## 4. The drift alert

Every Monday at 03:00 IST (`app/workers/beat.py`, task
`leadpilot.weekly_drift_report` on the `default` queue) the job compares,
per org, the **last 7 days** of completed analyses with the **8 weeks before
them**:

* the share of each verdict (Hot / Warm / Cold / Junk), and
* the mean BANT score.

It writes an `ai_drift` notification (severity `warning`) for the org's
founders when any verdict share moves by **more than 15 percentage points**
or mean BANT by **more than 10 points**. An org with no analyses in either
window is reported as "insufficient data", never as drift.

**What it means.** Drift is a symptom with two very different causes:

1. *The model or prompt changed.* Check `GET /api/admin/ai/cost` for a new
   `model` or a jump in tokens/truncation the same week, and the git log for
   `app/ai/prompts/`. If so, the scores changed, not the leads — re-run the
   accuracy and precision evals before trusting the week's numbers, and do
   not use them for coaching or ranking.
2. *The leads changed.* A new campaign, a new source, a new telecaller.
   Then the alert is information, not a bug; the drift job will settle once
   the new mix is in the baseline (eight weeks).

Same numbers on demand: `GET /api/admin/ai/drift` (one org, the caller's) or
```
python scripts/drift_report.py --org <org_id>
python scripts/drift_report.py --all            # every org, what the job sees
python scripts/drift_report.py --all --notify   # also write the notifications
```

**Running beat and the worker.** `celery_app.conf.imports` lists only the
pipeline tasks, so the scheduled task is registered by importing
`app.workers.beat`. Point both processes at it:
```
celery -A app.workers.beat beat -l info
celery -A app.workers.beat worker -Q default,stt,llm,translate,memory -l info
```
(Or add `"app.workers.tasks_ops"` to `imports` in `app/workers/celery_app.py`
and keep `-A app.workers.celery_app` for workers.) Without Redis the app runs
Celery eagerly and beat does nothing; run `scripts/drift_report.py --all
--notify` from cron instead.

## 5. Nightly workflow

`.github/workflows/nightly.yml`, 02:00 UTC and on manual dispatch:

| Job | Runs | Needs | Fails when |
|---|---|---|---|
| `eval-smoke` | always | nothing (placeholder keys, service Postgres) | a labelled dimension is over its MAE bar |
| `score-variance` | manual dispatch only | `GEMINI_API_KEYS`, `SARVAM_API_KEYS`, `EVAL_DATABASE_URL` secrets; optional `EVAL_REASONING_PROVIDER` variable | the script errors (it prints spread; the ±8 target is read by a human from the uploaded `score_variance.json` artifact) |

`score-variance` spends real credits (one full analysis per run, 9 runs), which
is why it never runs on the schedule.
