<div align="center">

# 💰 LeadPilot — AI Cost Analysis
### Every number below is **measured**, not estimated · rewritten **8 Sep 2026** · ₹95/US$

</div>

> **Live source (Phase 6, 2026-09-09):** the numbers on this page are a snapshot. The
> same figures from real traffic — per day, per stage, per telecaller, with p95 latency
> and a 30-day projection that includes STT — are served by `GET /api/admin/ai/cost`,
> `/projection` and `/calls/{call_id}/generations` (founder/admin), read from the
> `llm_generations` ledger. See `docs/AI_OPERATIONS.md` §3. Re-check this page against
> `/projection` before quoting it.

> **This document was rewritten from scratch on 2026-09-08.** The previous version
> (24 Aug 2026) put the all-in cost at **₹5,600/telecaller/month**. That was wrong by
> about 2.5x, for two compounding reasons — see [§6](#6-why-the-previous-version-was-wrong).
> Token counts here come from real API responses logged by `sarvam._log_usage` and
> `gemini._log_usage`; quality and latency come from `scripts/score_variance.py`.

---

## 1) The workload being priced

```
   5 hrs of calls/day  ·  24 working days  =  120 hrs/month
   ~2 min average call  =>  ~150 calls/day  =>  ~3,600 calls/month   (per telecaller)
```

Unchanged from the previous version, so the totals are directly comparable.

---

## 2) The bill, per telecaller per month

**Current configuration** (`REASONING_PROVIDER=gemini`, `GEMINI_MODEL=gemini-3.5-flash-lite`):

| stage | ₹/call | ₹/day | ₹/month |
|---|---:|---:|---:|
| scoring + sentiment | 0.48 | 72 | **1,727** |
| memory bubble + pre-call brief | — | 37 | **892** |
| speech-to-text (Saaras, ₹45/hr) | — | 225 | **5,400** |
| **TOTAL** | | **₹334** | **₹8,019** |

**Previous configuration** (`sarvam-105b`) for comparison: **₹651/day, ₹15,618/month.**

Switching the reasoning brain saves **₹7,599/telecaller/month — 49% of the bill.**
At 10 telecallers that is **₹76,000/month**.

> Speech-to-text is now **67% of the remaining bill** and is the same ₹45/hr on
> every option. It is not a lever (see [§5](#5-speech-to-text-is-not-a-lever)).

---

## 3) Why: it is token *volume*, not token *price*

Measured on the same stored call, 3 re-scores each:

| model | ₹/1M in | ₹/1M out | out tokens/call | **₹/call** |
|---|---:|---:|---:|---:|
| sarvam-105b | 29.28 | 73.20 | **23,830** | 1.87 |
| gemini-3.5-flash | 142.50 | 855.00 | 2,257 | 2.39 |
| **gemini-3.5-flash-lite** | 28.50 | 237.50 | **1,665** | **0.48** |

sarvam-105b has the **cheapest per-token price of the three** and is still ~4x more
expensive per call, because it is a reasoning model that bills its hidden thinking
as output and emits **14x more of it** to produce the same ~1.5k of JSON.

Full `gemini-3.5-flash` is the worst value of the three: 28% more than Sarvam for
quality `flash-lite` already matches.

> Flash-Lite's published price is quoted as either $0.15/$1.25 or $0.30/$2.50 per
> 1M tokens depending on source. **The table uses the more expensive quote**, so the
> real saving may be larger.

---

## 4) The switch is not a cost/quality trade-off

Flash-Lite is cheaper **and** measurably better. Same 3 calls, 3 re-scores each
(9 runs), `scripts/score_variance.py`:

| | sarvam-105b | **gemini-3.5-flash-lite** |
|---|---|---|
| verdict stable across re-runs | 2 of 3 calls | **3 of 3** |
| BANT spread (same transcript) | median 26, max 39 | **0** |
| agent-total spread | median 13, max 20 | **7** |
| evidence coverage | 89% | **95%** |
| latency per analysis | 136 s median | **4 s** |

One call scored **Cold, Hot and Warm** from the identical transcript on sarvam-105b.
On Flash-Lite that same call returns Hot / Hot / Hot with BANT 75 every time.

**What this does NOT establish.** Repeatability is proven; **accuracy is not.**
Flash-Lite scores higher in absolute terms (totals 52–59 vs 38–42; BANT 75 vs 41–66).
Which is closer to a human rater is exactly what `scripts/gold_set_prepare.py` →
`scripts/gold_set_eval.py` exists to decide, and it has not been run.

### Two non-cost trade-offs to weigh

| | Sarvam | Gemini |
|---|---|---|
| **Currency** | ₹ native — immune to the dollar | USD-pegged; ₹8,019 moves with the rate |
| **Data residency** | India-hosted | Google-hosted — a DPDP question for `GOVERNANCE.md` |

The previous version of this document weighted both heavily. They have not gone
away; they are now the *only* arguments for staying on Sarvam, and they are
business decisions rather than technical ones.

---

## 5) Speech-to-text is not a lever

Measured with `scripts/stt_latency.py`:

| audio | total | vs realtime |
|---:|---:|---:|
| 50 s | 8.7 s | 5.8x |
| 136 s | 7.6 s | 18.1x |
| 217 s | 10.6 s | 20.4x |

**total ≈ 8 s fixed + 0.01 s per second of audio** — near-constant regardless of
call length. Chunked/parallel STT was previously ranked the biggest latency lever;
it is not, and the recommendation is withdrawn (see the audit doc §5).

`codemix` mode costs **nothing extra**: Saaras is ₹45/hour whatever the mode, and it
measured marginally *faster* than `transcribe`. It is a pure accuracy win — see the
audit doc, finding 16.

---

## 6) Why the previous version was wrong

It claimed **₹5,600/month** all-in, with reasoning at "≈₹2/hr". Two compounding errors:

1. **Sarvam raised prices on 5 August 2026.** Output went ₹16 → ₹73.20 per 1M tokens,
   a **4.6x** increase. The doc was compiled 24 August but priced against the old rate.
2. **It assumed a non-reasoning token profile.** ₹2/hr implies ~₹240/month of
   reasoning. Measured, sarvam-105b cost **₹8,531/month** — about **35x** more —
   because hidden reasoning tokens are billed as output and dominate the response.

The error also inverted the document's central claim. It said STT dominates the bill
and the reasoning brain is the only lever. On the old configuration the **LLM was
two-thirds of the bill**. Only after moving to Flash-Lite does STT dominate — and
then it genuinely is not a lever.

> **Lesson worth keeping:** both errors came from estimating tokens instead of
> measuring them. Per-stage usage is now logged in both providers, so
> `scripts/score_variance.py --usage` re-derives every number in this document.

---

## 7) Already banked

Before the 2026-09-07 token-floor fix, every call generated ~9,200 output tokens that
were truncated, discarded, and **still billed** (a truncated generation is charged in
full). That was **₹0.67/call = ₹2,424/telecaller/month** spent on output nobody ever saw.

---

## 8) What to re-check, and when

| trigger | command |
|---|---|
| any prompt or schema change | `python scripts/score_variance.py --runs 3 --usage` |
| considering a model change | run the above under both, compare ₹/call **and** spread |
| Sarvam or Google change prices | update §3; token counts stay valid |
| before trusting any score | `scripts/gold_set_prepare.py` → label → `gold_set_eval.py` |

Sources: [Sarvam pricing](https://docs.sarvam.ai/api/getting-started/pricing) ·
[Gemini pricing](https://benchlm.ai/google/api-pricing) ·
[Gemini 3.5 Flash on OpenRouter](https://openrouter.ai/google/gemini-3.5-flash)
