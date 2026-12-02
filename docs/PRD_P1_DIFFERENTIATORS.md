# LeadPilot — P1 Differentiators PRD (Memory at the Point of Contact)

**Status:** Drafted — 4 design forks locked, not yet implemented
**Owner:** AK
**Date:** 2026-09-23
**Phase:** P1 of the Feature Gap Roadmap (12 Sep 2026)
**Depends on:** `PRD_P0_PARITY.md` — R4 (`assigned_at`), R3 (rule engine), R6 (queue ranking), R1b (ad-platform capture)
**Related specs:** `CLOUD_TELEPHONY_INTEGRATION_PLAN.md` (still deferred), `LEAD_ASSIGNMENT_SPEC.md`

**Source files touched:**
`app/models.py` · `app/services/leads_board.py` · `app/api/client_records.py` ·
`app/services/dashboard_common.py` · `app/workers/beat.py` · `app/utils/push_notifications.py` ·
`leadpilot-web/apps/founder` · `leadpilot-telecaller-app` (incl. `android/.../MainActivity.kt`)

> R-numbers match the `#` column of the roadmap doc. **R12 is deliberately absent** — see §3.

---

## 0. Locked decisions

Carried forward from P0: **D3** (device-only, no telephony) and **D4** (`wa.me` deep-link, no BSP)
still hold and still constrain this phase. Four further forks were resolved for P1.

| # | Decision | Chosen | Consequence |
|---|---|---|---|
| D5 | Morning digest channel (R15) | **FCM push + in-app** | Ships on infrastructure already verified working. Not archivable or forwardable; no email provider is added in this phase. WhatsApp delivery waits for a BSP. |
| D6 | Appointment storage (R14) | **Extend `ClientVisit` with `status` + `scheduled_at`** | Fewer tables, but it overloads a row that today means "attended and paid". **Four existing query sites must gain a status filter or revenue and recall break silently.** Enumerated and made a hard requirement in §R14. |
| D7 | Conversion matching (R17) | **Click-id first, hashed contact as fallback** | Best accuracy for leads captured after R1b, plus retroactive value on the existing book. **Amends P0's R1b acceptance criteria** — see §2. |
| D8 | Ad-spend source (R16) | **Manual entry now, API later behind one `SpendSource` interface** | The Campaigns page becomes real in days with no OAuth. ROI maths is written against the interface so the API adapter slots in without touching it. |

---

## 1. Problem statement

P0 makes LeadPilot competitive. It does not make it *chosen*. Every feature in P0 is something
TeleCRM, Runo, Leadrat or Kylas already ships — closing those gaps removes reasons to say no,
but supplies no reason to say yes.

The reason to say yes is the thing LeadPilot already has and nobody else does: **per-contact
conversation memory**. Today that memory is only visible where it is least useful — in a
dashboard, after the fact, to a founder. The telecaller, at the moment they are actually
talking to the person, sees a phone number.

This phase moves memory to the point of contact, and closes the loop back to ad spend:

- **The telecaller** gets the memory on the incoming-call screen, a ranked day rather than a
  list, and knows when a prospect opened the brochure they sent.
- **The founder** gets a daily brief without opening anything, learns which source is worth
  money rather than which source is loud, and sends real buyers back to Meta and Google so
  the ad platforms optimise for revenue instead of form-fills.

## 2. Amendment to the P0 PRD (required, do not defer)

D7 creates a **backwards dependency that cannot be retrofitted.** An offline conversion upload
must identify which click converted. Those identifiers exist *only* at the moment of capture:

| Platform | Identifier | Where it arrives |
|---|---|---|
| Meta | `lead_id`, `fbclid` | Lead Ads webhook / landing-page query string |
| Google | `gclid`, `gbraid`, `wbraid` | Lead Form payload / landing-page query string |

If P0's R1b ships without persisting these, every lead captured in the interval is permanently
unattributable — there is no later job that can recover them.

**Therefore P0's R1 acceptance criteria gain one line**, applied to `PRD_P0_PARITY.md` in the
same change as this document:

> - [ ] Any ad-platform identifier present on an inbound payload (`lead_id`, `fbclid`, `gclid`,
>   `gbraid`, `wbraid`) is persisted on `lead_enquiries.payload` **and** promoted to typed
>   columns on the lead, even though nothing in P0 reads them yet.

This is cheap in P0 and impossible after it.

## 3. Non-goals (this phase)

- **R12 — missed-call auto-WhatsApp. Removed from the roadmap's P1 entirely.** It requires a
  telephony leg (blocked by D3) *and* API-based auto-send (blocked by D4). Two independent
  blockers, and no reduced version is worth shipping — a missed-call feature that cannot
  detect missed calls is not a feature. It moves wholesale into the telephony phase.
- **Email as a channel.** D5 chose push. No transactional email provider is introduced here,
  which also means the digest cannot be forwarded to a co-founder or archived.
- **Two-way conversation anywhere.** Still no inbox, still no replies, still no delivery
  receipts. D4.
- **Real-time anything.** R15 is a scheduled push, not a live feed.
- **A visual workflow builder.** R18 is a fixed preset list on the existing rule engine.
- **Scoring determinism.** Unchanged and still outstanding (2026-09-07 audit). Note that R11's
  ranking *does* read verdicts, so its ordering inherits whatever instability the scorer has —
  called out explicitly in §R11 rather than discovered later.

---

## 4. Requirements

### R10 — Smart caller ID with memory
**Who it helps:** Telecaller · **Effort:** M · **Constraint:** Android only

**What already exists** (the expensive half): `SYSTEM_ALERT_WINDOW` is declared in
`AndroidManifest.xml`; `AppPermission.overlay` is already requested with its grant state
tracked through `app_permissions.dart`; `hasOverlayPermission()` is implemented in
`MainActivity.kt`; `overlayPermissionGranted` already flows through `call_actions.dart`; and
phone-state detection already runs always-on.

**What does not exist:** an actual overlay window. `pre_call_screen.dart` is an *in-app*
briefing shown before an **outbound** call — it is not drawn over the OEM incoming-call UI and
does not fire on inbound.

**Build:** a native foreground service that, on `RINGING`, normalises the number, looks it up,
and — only on a match — draws a compact card: name, pipeline stage, last verdict, and one line
from the memory bubble. The lookup must hit the **local sqflite store** (already present from
the low-RAM work) rather than the network, because the card has roughly one second to appear.

**Acceptance criteria**
- [ ] On an inbound call from a known lead, the card appears before or with the OEM ring UI.
- [ ] On an unknown number, **nothing is drawn** — no empty card, no flash.
- [ ] The card is dismissible and never blocks the answer/decline controls.
- [ ] With overlay permission denied, the feature degrades to a notification and never crashes.
- [ ] The lookup is local; airplane mode or a dead network still produces the card.
- [ ] The memory line is truncated to fit without reflow, and is the most recent commitment where one exists.
- [ ] No overlay is drawn for a lead assigned to a different telecaller.

### R11 — AI "Today's call plan"
**Who it helps:** Telecaller · **Effort:** S when merged with R6 · **Depends on:** P0 R6

**One ranking service, two presentations.** R6 answers "what do I call next"; R11 answers "what
does my day look like". `GET /api/telecaller/queue?view=plan|next` serves both from the same
ordering. Two independent rankers would drift, and a telecaller seeing different orders on two
screens loses confidence in both.

Ranked by: commitments due today → hot verdict → fresh/unworked → re-enquiry (P0 R2) → ageing.
Opens on check-in, which is already gated.

> **Inherited risk, stated up front:** the ranking reads AI verdicts, and verdicts are not yet
> repeatable (2026-09-07). A lead may legitimately appear at a different rank tomorrow on
> unchanged data. Do not present the ordering as deterministic in the UI, and do not add a
> "why is this #1" explainer that implies more rigour than the scorer currently has.

**Acceptance criteria**
- [ ] `view=plan` and `view=next` return the same ordering over the same data.
- [ ] The plan caps at a workable number (~20) and says how many remain beyond it.
- [ ] Each entry shows *why* it is there ("Promised callback", "Hot", "New today").
- [ ] Completing a call updates the plan without a manual refresh.
- [ ] The plan respects lead scoping and the R3 eligibility rules.
- [ ] It renders from local storage when offline.

### R13 — Tracked brochure sharing
**Who it helps:** Telecaller · **Effort:** M · **Works fully under D4**

Worth stating explicitly because it is counter-intuitive: **the deep-link decision does not
weaken this feature.** The `wa.me` message carries *our* short link, so while the send is
untracked, the **open is tracked completely**.

**Data model**

```
org_files          id, org_id, label, kind, url, created_by, created_at
file_shares        id, org_id, lead_id, file_id, telecaller_id, token,
                   shared_at, first_opened_at, open_count, last_opened_at
```

Tapping a file builds a signed short link, logs a `file_shares` row, and opens WhatsApp
pre-filled (reusing P0 R8's template mechanism). An open pushes to the telecaller and appends
to the memory bubble.

**Acceptance criteria**
- [ ] Founder can upload/label files and archive them; telecaller sees only the active set.
- [ ] Each share produces a unique token — two leads never share a link.
- [ ] The first open pushes to the sharing telecaller within seconds; subsequent opens increment a counter but do **not** re-push.
- [ ] The open event appears on the lead timeline and in the memory-bubble rebuild.
- [ ] A share is attributable to a telecaller for coaching, without exposing the raw file URL.
- [ ] An expired or revoked token fails closed with a neutral page, not a 500.

### R14 — Site visit and meeting scheduler
**Who it helps:** Telecaller · **Effort:** M · **Decision:** D6

**Schema change**

```
client_visits.status        String, NOT NULL, default 'attended'   -- backfill: every existing row IS attended
client_visits.scheduled_at  DateTime, nullable, indexed
   status ∈ scheduled | confirmed | attended | no_show | cancelled
```

Backfilling every existing row to `attended` is what makes this safe: the legacy meaning of a
`ClientVisit` row is preserved exactly, and only new rows can carry another status.

> #### Mandatory query audit — this is the whole risk of D6
>
> `ClientVisit` currently means "attended and paid". Adding future-dated, unpaid rows to the
> same table changes what every existing reader returns. These are **all** the call sites, and
> each must be handled before `scheduled_at` can be written by any UI:
>
> | Site | Today | Required change |
> |---|---|---|
> | `app/services/leads_board.py:244` | Sums `amount` and takes `MAX(visited_at)` for `lifetime_value` and `last_visit_at` | **Filter to `status = 'attended'`.** Without it a scheduled visit inflates lifetime value, **and** `last_visit_at` moves into the future — which silences the recall engine for that client. The docstring immediately above this query already defends against precisely this failure mode for packages; the same reasoning applies here and must not be re-litigated. |
> | `app/api/client_records.py:294` | Lists visit history for a lead | Must show status, and must not present a scheduled visit as history |
> | `app/api/client_records.py:250` (`_visit_json`) | Serialises a visit | Must emit `status` and `scheduled_at` |
> | `app/api/client_records.py:480`, `:510` | Update / delete by id | Id-scoped, safe — but must reject illegal status transitions |
>
> The recall filter on the Clients page reads `last_visit_at` and is therefore covered by the
> first row. **An acceptance test must assert that a scheduled future visit changes neither
> `lifetime_value` nor `last_visit_at`.**

**Reminders** go out as push (D4/D5: no WhatsApp). T-24h and T-2h via the existing beat
scheduler. The telecaller logs the outcome, which transitions the row to `attended` or
`no_show` — and only then does it enter revenue.

**Acceptance criteria**
- [ ] A visit can be booked for a **prospect** (no `client_since`), not only an existing client.
- [ ] A scheduled visit contributes **nothing** to `lifetime_value` and does **not** move `last_visit_at` — asserted by test.
- [ ] Marking attended moves it into revenue exactly once and allows service line items.
- [ ] `no_show` is recorded distinctly from `cancelled` and is reportable.
- [ ] T-24h and T-2h reminders fire once each; cancelling stops pending reminders.
- [ ] Every existing row reads as `attended` after migration, with no behaviour change anywhere.
- [ ] Illegal transitions (e.g. `cancelled` → `attended`) are rejected.

### R15 — Morning digest
**Who it helps:** Founder · **Effort:** S · **Decision:** D5

A beat task at 09:00 org-local composing: revenue vs target, leads in, leads uncalled, calls
missed, follow-ups overdue, and who needs a nudge. Every figure already exists in the dashboard
services — this is composition and delivery, not new analytics. Delivered as an FCM push
(`send_push_to_user`) plus a persistent in-app entry, each line deep-linking into the dashboard.

**Acceptance criteria**
- [ ] Fires once per founder per day at 09:00 in the org's timezone, not UTC.
- [ ] An org with no activity yesterday gets an honest quiet digest, never a fabricated one.
- [ ] Every line deep-links to the page that proves it.
- [ ] A failed push does not lose the in-app copy.
- [ ] A founder can turn it off in settings; it does not go to telecallers.
- [ ] Re-running the task the same day does not double-send.

### R16 — Speed-to-lead and source ROI
**Who it helps:** Founder · **Effort:** M · **Decision:** D8 · **Depends on:** P0 R4

Speed-to-lead comes free from R4's `assigned_at` plus the first matching `CallLog` — median and
p90 time-to-first-call, split by source and by telecaller. ROI needs spend: a `campaign_spend`
table (source, campaign label, period, amount, entered_by) written by hand, read through a
`SpendSource` interface so an API adapter can replace manual entry without touching the maths.

This is what finally gives `/dashboard/campaigns` real content — and it resolves the naming
collision flagged in the 09-09 plan §2.4, since this page is unambiguously about **ad** spend.

**Acceptance criteria**
- [ ] Time-to-first-call is computed from `assigned_at`, never from `created_at`, and excludes leads never assigned.
- [ ] Sources with too few closed-won leads show "not enough data" rather than a noisy cost-per-close.
- [ ] Manual spend is editable and audit-stamped with who entered it and when.
- [ ] ROI maths reads `SpendSource` only — swapping the adapter changes no calculation code.
- [ ] Calls placed outside the app (matched by phone) count toward first-call, consistent with P0 R4.
- [ ] The page is linked in the sidebar only once it has real content (P0 R9 leaves it hidden).

### R17 — Send closed-won back to Meta and Google
**Who it helps:** Founder · **Effort:** M · **Decision:** D7 · **Hard dependency:** §2

On a lead entering Closed Won with a `deal_value`, queue an upload: Meta Conversions API, and
Google offline conversion import / Enhanced Conversions for Leads. Click-id where captured;
hashed phone/email otherwise.

**Data model**

```
leads.ad_click_ids       JSON, nullable    -- {lead_id, fbclid, gclid, gbraid, wbraid}
conversion_uploads       id, org_id, lead_id, platform, status, attempt_count,
                         matched_by ('click_id' | 'hashed_contact'), payload_hash,
                         last_error, uploaded_at
```

**Privacy is a requirement, not a footnote:** contact data leaves our system hashed
(SHA-256, normalised) and never in the clear, uploads happen only for leads whose source is
that platform or which carry its click id, and the founder must be able to turn the whole
thing off per platform.

**Acceptance criteria**
- [ ] A Closed Won lead with a click id uploads with `matched_by = 'click_id'`.
- [ ] One without falls back to hashed contact, recorded as `matched_by = 'hashed_contact'`.
- [ ] Phone/email are SHA-256 hashed after normalisation; **no plaintext PII appears in any request body or log**.
- [ ] Uploads are idempotent — reopening and re-closing a lead never double-reports.
- [ ] A failed upload retries with backoff and surfaces a readable error to the founder.
- [ ] Reverting a lead out of Closed Won does not retract the conversion (neither platform supports it cleanly); this is documented in the UI rather than faked.
- [ ] Per-platform off switch, respected by the queue, not just the UI.
- [ ] A lead flagged DND, or lacking a recorded capture basis, is **skipped** and the skip is recorded with a reason (**added 2026-09-23 per D9**; see `PRD_P0_PARITY.md` R24a).

### R18 — Simple automation rules
**Who it helps:** Founder · **Effort:** S/M · **Reuses:** P0 R3's rule engine

**Do not build a second rule engine.** R3 already ships ordered match→action rules with guards
and an audit trail, on a table deliberately named **`automation_rules`** rather than
`assignment_rules` precisely so this requirement can reuse it without the name lying. R18 widens both ends of the same evaluator:

| Triggers (new) | Actions (new) |
|---|---|
| lead created · verdict set · stage changed · disposition logged · re-enquiry received · SLA breached | assign · notify founder/owner · offer a WhatsApp template (D4: offer, never auto-send) · schedule a follow-up · tag |

Shipped as **8–10 presets** the founder toggles and parameterises — not a blank canvas.

> D4 constrains this precisely: a rule may *prepare* a WhatsApp message for one tap. It cannot
> send one. Any preset phrased as "send…" must be labelled "prepare…" in the UI, or the founder
> will believe messages are going out when they are not.

**Acceptance criteria**
- [ ] Presets are backed by the same table and evaluator as R3, verified by test.
- [ ] A rule that would loop (an action re-triggering its own trigger) is rejected at save time.
- [ ] Every rule firing is logged against the lead with the rule that caused it.
- [ ] Disabling a rule stops it immediately without deleting its history.
- [ ] No preset claims to send a WhatsApp message automatically.
- [ ] Rule evaluation failure never blocks the lead operation that triggered it.

---

## 5. Migration summary

1. `leads.ad_click_ids` (§2 — **ships in P0**, read in P1)
2. `client_visits.status` + `client_visits.scheduled_at` (R14) — **backfill every existing row to `attended`**, then apply the §R14 query audit, then expose booking in any UI. Strictly in that order.
3. `org_files`, `file_shares` (R13)
4. `campaign_spend` (R16)
5. `conversion_uploads` (R17)
6. Rule triggers/actions widened in place (R18) — no new table

## 6. Delivery order

| Wave | Contents | Why here |
|---|---|---|
| 1 | **R11**, **R15** | Both ride entirely on things P0 already built (the queue ranker, the dashboard services, push). Fastest visible value in the phase. |
| 2 | **R14** | Gated on the query audit, which is the single riskiest change in P1. Do it while attention is high, not at the end. |
| 3 | **R13**, **R10** | The two telecaller-device features; batch into one release build. R13 first — it is lower-risk and reuses P0 R8. |
| 4 | **R16**, **R18** | Founder surface. R16 gives Campaigns content so P0 R9 can finally link it. |
| 5 | **R17** | Last, because its value depends on R1b having been live long enough to have captured click ids on real closed-won leads. |

## 7. Open questions

1. ~~**R10 on iOS**~~ — **RESOLVED 2026-09-23 by D11** (`PRD_P2_DEFERRED.md`): no iOS telecaller
   app will be built, so caller ID is Android-only permanently and by decision, not by omission.
2. **R15 send time** — 09:00 org-local assumes a timezone field that organisations do not have
   today. Add one, or hardcode IST? (Every current client is IST; a field is ~an hour's work.)
3. **R17 platform accounts** — who owns the Meta Business and Google Ads accounts, the client or
   the agency? Upload credentials and consent both follow that answer.
4. **R14 double-booking** — should two visits at the same time for the same telecaller be
   blocked, warned, or allowed? Clinics routinely overlap deliberately.
5. **R13 file hosting** — reuse the existing audio storage path, or a separate public-read
   bucket? Brochures are shared with people who are not users.

## 8. What this phase still leaves broken

- **Everything in P0 §9 remains true** — no auto-dialer, no missed-call capture, optimistically
  logged WhatsApp sends, unreliable recording capture on some handsets, nothing real-time.
- **R12 is not built and is not reduced** — missed-call auto-WhatsApp does not exist.
- **The digest cannot be forwarded or archived** (D5: push only, no email).
- **No two-way conversation** on any channel.
- **Caller ID is Android-only.**
- **Scoring is still not repeatable**, and R11's ranking visibly inherits that.
