<div align="center">

# 💰 LeadPilot — AI Processing Cost Analysis & Client Pricing
### All-in = speech-to-text (Sarvam, ₹45/hr) + AI scoring · real measured usage on our calls · **compiled 24 Aug 2026**

</div>

> This doc consolidates the cost research from [AI_ENGINE_DECISION.md](AI_ENGINE_DECISION.md) (engine
> selection) and this session's live API verification, and extends it one step further: **given what this
> actually costs us to run, how should we price it to clients?** Fills the dangling `COST_ANALYSIS.md`
> reference in [README.md](../README.md).

---

## ⭐ The recommendation in one line

> Our all-in AI cost per telecaller ranges **₹5,600–₹16,200/month** depending on reasoning engine — STT
> (₹45/hr) is fixed and unavoidable, the reasoning brain is the only lever. Don't price client seats by
> marking up the AI cost directly (that implies ₹17k–80k/seat/month at normal SaaS multiples — not viable
> for this market). Instead: **bundle Sarvam-tier scoring into the base seat price** (it's cheap enough to
> absorb, ~₹5,600/rep/month), and **sell Gemini-tier "defensible scoring" as a metered add-on** priced off
> the ₹10,600/month marginal delta, not off total AI cost. This turns the hybrid-routing cost-cutting idea
> from §3 directly into a pricing tier.

---

## 1) The cost formula being priced

```
All-in cost / telecaller / month  =  Speech-to-text (Sarvam, ₹45/hr, fixed)  +  AI scoring (variable, engine-dependent)
```

Workload assumption (unchanged from AI_ENGINE_DECISION.md): **5 hrs of calls/day × 6 days/week × ~24 working
days ≈ 120 hrs/month ≈ 3,600 calls/month per telecaller.**

**STT is not a pricing lever.** Every engine option pays the same ₹45/hr to Sarvam for transcription +
diarization — there's no cheaper way to get audio into text in this system (Sarvam is the sole integrated
STT provider; see [AI_ENGINE_DECISION.md §1](AI_ENGINE_DECISION.md)). The only variable is which model does
the reasoning/scoring pass on top of that transcript.

---

## 2) Real measured all-in cost, by engine (recap)

| Engine | Reasoning score | ₹/hour | ₹/telecaller/month (120hrs) | ₹/telecaller/year |
|---|:---:|---:|---:|---:|
| **Sarvam** (current default, confirmed live 24 Aug 2026) | ~18 | ₹47 | **₹5,600** | ₹67,000 |
| Gemini 2.5 Flash | 14 | ₹69 | ₹8,300 | ₹1,00,000 |
| **Gemini 3.5 Flash** (confirmed live 24 Aug 2026) | 50 | ₹135 | **₹16,200** | ₹1,94,000 |
| Premium (Claude/GPT) | 53–56 | ₹198–300 | ₹23,800–36,000 | ₹2,85,000–4,32,000 |

Source: [AI_ENGINE_DECISION.md §4](AI_ENGINE_DECISION.md), cross-checked against real Sarvam/Gemini API calls
this session — both engines confirmed functional on current keys (Sarvam: 26.6s/call, Gemini 3.5 Flash:
5.1s/call on a representative 6-turn transcript).

**Reasoning-only cost** (subtracting the common ₹45/hr STT charge) is the part that actually swings with
engine choice: Sarvam ≈ ₹2/hr, Gemini 3.5 Flash ≈ ₹90/hr. STT dominates the *total* bill, but the reasoning
choice dominates the *variable* cost — that distinction matters for the pricing model below.

---

## 3) Cutting cost without cutting quality — hybrid routing

Sarvam gets Hot/Warm/Cold *direction* right; its weakness (per AI_ENGINE_DECISION.md §3) is that fine 0–20
per-dimension coaching scores "wobble." Not every call needs the expensive engine — only calls that get
used for telecaller coaching or incentive decisions do.

**Proposed split**: route early-pipeline/triage calls (first contact, quick screen) through Sarvam; route
calls that progress in the pipeline (used for coaching/incentives) through Gemini 3.5 Flash.

| Split (Sarvam / Gemini) | Blended ₹/telecaller/month | vs. always-Gemini | vs. always-Sarvam |
|---|---:|---:|---:|
| 100% / 0% (today's default) | ₹5,600 | −65% | — |
| 80% / 20% | **₹7,752** | **−52%** | +38% |
| 60% / 40% | ₹9,880 | −39% | +76% |
| 0% / 100% | ₹16,200 | — | +189% |

This is **not built today** — `REASONING_PROVIDER` is a single global switch, not per-call/per-stage. It
would need a routing rule keyed on lead pipeline stage. Flagged as an open build item, not yet scoped.

---

## 4) Cost at scale (monthly, org-wide)

| Team size | Sarvam-only | 80/20 hybrid | Gemini-only |
|---|---:|---:|---:|
| 1 telecaller | ₹5,600 | ₹7,752 | ₹16,200 |
| 10 telecallers | ₹56,000 | ₹77,520 | ₹1.62 lakh |
| 50 telecallers | ₹2.8 lakh | ₹3.88 lakh | ₹8.1 lakh |

---

## 5) Turning this into what we charge clients

### 5a) Two ways to price it — and why one of them doesn't work here

**Option A — cost-plus markup on the AI cost itself.** Standard SaaS practice marks infra/COGS up 3–5×.
Applied directly to our AI cost, that produces seat prices of **₹17,000–₹81,000/telecaller/month** just for
the AI-scoring feature, before any base CRM/dashboard/platform value is added. That's not a viable price
point for an Indian SMB telecalling tool — it would make the AI feature cost more than most competitors'
entire product. **Rule this out.**

**Option B — tiered/metered, priced off the marginal delta, not total cost.** Bundle the cheap tier into
the base subscription (it's cheap enough to absorb as a cost of doing business), and charge separately only
for the *incremental* cost of the expensive tier. This is the same shape as the hybrid-routing idea in §3,
turned into a product decision instead of a purely technical one.

### 5b) Recommended packaging

| Tier | What it includes | AI cost basis | Suggested position |
|---|---|---:|---|
| **Base** (bundled in every seat) | Sarvam-tier scoring — Hot/Warm/Cold triage, native-language summaries | ₹5,600/rep/mo | Absorbed into the base platform seat price, not itemized — cheap enough that breaking it out as a line item would confuse buyers more than it protects margin |
| **"Verified Scoring" / Coaching Pro** (add-on) | Gemini-tier defensible per-dimension scoring, for orgs that coach/incentivize on quality scores | +₹10,600/rep/mo marginal cost | Metered add-on, priced at a margin *on the delta* (see below), opt-in per telecaller or per team |

### 5c) Add-on margin scenarios (priced off the ₹10,600/rep/month marginal delta, not total AI cost)

| Target margin on the add-on | Suggested add-on price/telecaller/month |
|---:|---:|
| 40% | ₹17,700 |
| 30% | ₹15,100 |
| 20% | ₹13,250 |
| Break-even + small buffer | ₹11,500–₹12,000 |

These are still meaningfully above typical Indian per-seat SaaS pricing on their own — which is expected,
since Gemini-tier reasoning is genuinely the expensive part. In practice this add-on likely only makes sense
sold at the **team or org level** (e.g. "Coaching Pro" unlocked for a manager's whole team, priced as a flat
monthly fee scaled to team size) rather than an unbundled per-seat toggle, so the price reads as a coaching/
analytics feature rather than a raw AI-compute surcharge.

---

## 6) What's needed to finalize an actual list price

This document gives the **cost floor** — everything below it is a business decision this doc can't make on
its own:

1. **Current base seat price** for LeadPilot's platform subscription (not provided in this research pass) —
   needed to know how much room the base tier has to absorb the ₹5,600/rep/mo Sarvam cost before it eats
   into product margin.
2. **Competitor pricing** for comparable Indian telecalling/CRM-with-AI-scoring tools — needed to sanity-check
   whether a "Coaching Pro" add-on at ₹12k–18k/rep/month is even in the realistic band for this market, or
   needs to be restructured (e.g. sold per-team rather than per-seat, or bundled at a higher base tier).
3. **Target gross margin** for the platform overall vs. specifically for AI-heavy features — SaaS convention
   (70–80%) doesn't transfer cleanly to compute-heavy features; most AI-native products accept thinner
   margins (20–40%) on the AI line specifically and make it up elsewhere.
4. **Expected attach rate** for a premium scoring tier — changes whether it should be priced to maximize
   margin per user (few will buy) or priced near cost to maximize adoption (feature becomes a retention/
   differentiation play instead of a margin center).

---

## 7) The decision

| Priority | Approach | Why |
|---|---|---|
| 🏅 **Recommended** | Bundle Sarvam-tier into base seat price; sell Gemini-tier as a team-level "Coaching Pro" add-on | Matches real cost structure (STT fixed, reasoning variable); avoids the unworkable direct-markup price point in §5a |
| 🇮🇳 **If margin pressure is severe** | Stay Sarvam-only platform-wide, no premium tier | Cheapest to run (₹5,600/rep/mo), zero forex risk, but gives up defensible per-dimension coaching scores as a sellable feature |
| ❌ **Not recommended** | Cost-plus markup applied directly to full AI cost | Produces ₹17k–81k/seat/month — priced out of the market for this product category |

**Open build item:** per-lead-stage reasoning-provider routing (§3) doesn't exist yet — it's the technical
prerequisite for the recommended packaging in §5b/§5c. Scope this before committing to the tiered pricing
model externally.

---

<div align="center">

*Compiled 24 Aug 2026 from AI_ENGINE_DECISION.md's verified cost table (1 Jul 2026, ₹95/US$) plus this
session's live Sarvam/Gemini API verification. Pricing-framework figures in §5 are cost-basis scenarios, not
confirmed list prices — see §6 for what's needed to finalize.*

</div>
