# LeadPilot — P2 Deferred Register (Entry Conditions, Not Commitments)

**Status:** Register — deliberately not specified to acceptance-criteria depth
**Owner:** AK
**Date:** 2026-09-23
**Phase:** P2 of the Feature Gap Roadmap (12 Sep 2026)
**Reads with:** `PRD_P0_PARITY.md`, `PRD_P1_DIFFERENTIATORS.md`

> **Why this document is shaped differently.** P0 and P1 are specified to acceptance criteria
> because they are buildable today. Most of P2 is gated on a decision that has not been forced
> yet — a BSP contract, a telephony provider, a signed client with a particular need. Writing
> detailed criteria against undecided dependencies produces fake precision: numbers that look
> estimated but are guessed, and criteria that will be rewritten the moment the dependency
> resolves. So each item here records **what must be true before work starts**, what it is
> worth, and what it costs — and stops there.

---

## 0. Locked decisions

| # | Decision | Chosen | Consequence |
|---|---|---|---|
| D9 | Consent / DND (R24) | **Minimum pulled forward into P0 and P1; full module stays P2** | R24 is no longer purely a P2 item. A consent-and-provenance record at capture and a DND check before outbound calling ship with the features that create the obligation. See §2 — this amends both earlier PRDs. |
| D10 | AI voice agent (R20) | **Kept, gated behind two explicit entry conditions** | Cannot be scheduled, demoed or promised until the telephony layer is live **and** scoring is repeatable. The gate is the decision — it exists to stop this being pulled into a demo. |
| D11 | iOS telecaller app (R25) | **Not building it. Android-only, stated in sales.** | Removes R25 from the roadmap rather than deferring it. Also settles P1's open question 1: caller ID is permanently Android-only. |
| D12 | CRM sync (R23) | **Outbound webhooks + scheduled Google Sheets export. No two-way sync.** | Covers "we keep our old CRM" without taking on per-vendor field mapping, conflict resolution and maintenance forever. |

## 1. Corrections to the roadmap's P2 framing

Verified against the repos on 2026-09-23.

| Roadmap claim | Verified reality |
|---|---|
| R21 "can reuse the Ad Manager AI Analyst Chat" | **No such feature exists.** `ad_manager` is only a *role* (`app/schemas_auth.py:17`) with read-only permissions (`app/api/auth.py:103`), and `app/api/admin_ai.py` is the AI cost/latency/drift ops page, not a chat. R21 is a from-scratch build with nothing to reuse. |
| R24 "Needed before selling to larger or regulated buyers" | Frames compliance as a *sales unlock*. It is an *operating obligation* that begins the day P0 R1 captures its first lead automatically and P1 R17 uploads hashed contact data. There is currently **zero** consent/DND/DPDP code anywhere in the backend. Hence D9. |
| R22 "Cheap to build" | Correct, and cheaper than implied — the Performance Matrix and Comparison pages already compute every figure a leaderboard needs. This is presentation over existing aggregates. |

## 2. Amendment to P0 and P1 (D9)

The minimum that ships with the feature creating the obligation, not later:

**Into P0** (alongside R1, applied to `PRD_P0_PARITY.md` as **R24a**):
- Every captured lead records **how** it was obtained — source, timestamp, and the raw payload
  (`lead_enquiries.payload` already carries this) — so lawful basis is evidenced rather than assumed.
- `leads.dnd` flag plus an org-level DND list, checked before a lead enters the R6 calling
  queue. A DND lead is visible but not callable, and says why.

**Into P1** (applied to `PRD_P1_DIFFERENTIATORS.md` as an R17 criterion):
- A conversion upload is skipped for any lead flagged DND or lacking a recorded capture basis.

Full DPDP tooling — consent versioning, withdrawal, audit export, erasure-on-request,
retention windows — remains in this register as **R24b**.

---

## 3. The register

### R19 — WhatsApp drip for cold and zombie leads
**Entry condition:** a BSP contract exists (reverses D4).
**Already built:** the cohorts. The Zombie and Wastage pages compute exactly these leads today.
**Remaining:** sequencing, quiet hours, stop-on-reply, and per-template opt-out.
**Worth:** this is the strongest *commercial* argument for buying a BSP — the targeting is done, only the pipe is missing. Estimate it together with the BSP decision, not separately.
**Blocked by:** D4 · **Related:** R24b (drips are exactly where consent gets tested)

### R20 — AI first-call voice agent for after-hours leads
**Entry conditions — both, not either:**
1. The telephony layer is live (reverses D3). There is no call leg to attach an agent to.
2. Scoring is repeatable. The 2026-09-07 audit found identical input scoring Cold/Hot/Warm.
**Also needed:** streaming STT, TTS, turn-taking and barge-in. Sarvam is the natural provider — already the reasoning provider and India-hosted, which matters under DPDP. **Bolna was removed from the codebase** and re-adding it is a fresh evaluation, not a restoration.
**The real risk is not technical.** An agent that speaks to real prospects, built on an engine that contradicts itself, damages the client's brand rather than ours. The gate is the point.
**Cheaper substitute, available today:** an after-hours auto-reply plus a first-thing-morning callback task at the top of the R11 plan. Most of the value, a fraction of the build. Ship this and measure whether anyone still wants the agent.

### R21 — "Ask LeadPilot" chat
**Entry condition: ALREADY MET — corrected 2026-09-23.** The typed analysis columns have landed: migration `hh7a8b9c0d1e_add_lead_analysis_typed_columns.py` is the current Alembic head, and `lead_analysis` carries typed `verdict`, the four BANT axes and the six agent dimensions (`app/models.py:262+`). This register originally listed the gate as outstanding; it is not.
**Why the gate existed:** natural-language querying over `agent_debrief` JSON blobs is slow, fragile and expensive; over typed columns it is ordinary. That work is done, so R21 is now buildable whenever it is prioritised.
**Premise correction:** nothing exists to reuse (§1).
**Scope note when it starts:** read-only, org-scoped, and it must refuse rather than guess. A chat that fabricates a number a founder then repeats to their team is worse than no chat.

### R22 — Leaderboard, targets and streaks
**Entry condition:** none. Buildable today.
**Effort:** days. The aggregates exist in the Performance Matrix and Comparison pages.
**Honest assessment:** the roadmap is right that nobody buys for this. It is a retention and morale feature for telecallers who already use the product. Ship it in a gap between larger items, not as a milestone.
**One caution:** a leaderboard ranking on AI quality scores inherits the determinism problem and will be the first place a telecaller notices it. Rank on countable things — calls, connects, conversions — until scoring is fixed.

### R23 — Outbound webhooks and Sheets export
**Decision:** D12 — webhooks and Sheets only; two-way sync is out.
**Shape:** signed outbound webhooks on lead created / verdict set / stage changed / closed won, with retry and a delivery log; plus a scheduled Sheets write-out.
**Entry condition:** none technically. Worth building when a prospect names it as a blocker — it is a sales unblocker, not a user-facing feature.
**Note:** the Sheets *export* here and the Sheets *import* in P0 R1a should share one credential and connection surface. Two separate Google connections in one settings page is a support burden.

### R24a — Consent, provenance and DND (minimum)
**Moved into P0/P1 by D9.** See §2. Not deferred.

### R24b — Full DPDP tooling
**Entry condition:** a client contractually requires it, or the consent surface from R24a has been live long enough to show what is actually asked for.
**Contents:** consent versioning and withdrawal, data-subject access and erasure, retention windows and automated purge, audit export.
**Note:** `app/config.py:61` already records the India-hosting reasoning behind the Sarvam-over-Gemini choice, so the data-residency posture is partly established and documented.

### R25 — iOS telecaller app
**Dropped by D11.** Not deferred — removed.
**Reasoning:** iOS permits neither call recording nor a caller-ID overlay, so the two features that *are* the product cannot exist there. A visibly lesser second app invites exactly the comparison that loses the deal. Android-only is a clearer sales position than a crippled iOS build.
**If this is revisited**, it should be scoped as a *companion* app (leads, follow-ups, dispositions, no calling intelligence), and named so nobody expects parity.
**Consequence:** settles P1 open question 1 — caller ID is Android-only, permanently.

---

## 4. Sequencing

P2 has no internal order, because each item is unlocked by a different external event. What
determines the order is which gate opens first:

| If this happens… | …this becomes buildable |
|---|---|
| A BSP contract is signed | R19, plus everything D4 blocked in P0/P1 (R12, real R8, WhatsApp R15) |
| The telephony layer ships | R20's first condition, plus R12 and the whole 09-09 Exotel plan |
| ~~Typed analysis columns land~~ — **already landed** | R21 — buildable now |
| A prospect blocks on integration | R23 |
| A regulated buyer appears | R24b |
| Nothing in particular | R22 — the only item with no gate |

**The pattern worth noticing:** two decisions (D3 telephony, D4 WhatsApp) gate the majority of
both P2 and the deferred parts of P0/P1. Neither is a feature; both are infrastructure. When
either is revisited, several roadmap items resolve at once — which is a far better argument for
taking them on than any single feature is on its own.

## 5. Open questions

1. **BSP selection**, if D4 is ever revisited: Gupshup, AiSensy, Interakt or Meta Cloud API direct. Pricing, template approval turnaround and India support differ enough to matter.
2. **R22 target-setting** — per telecaller, per team, or per org? The org already has `monthly_revenue_target`; a per-telecaller split needs a new surface.
3. **R23 webhook authentication** — HMAC signing is assumed. Confirm no customer needs mTLS before building.
4. **R24b retention window** — no data-retention policy exists today for transcripts or recordings, which are the most sensitive things the product holds.
