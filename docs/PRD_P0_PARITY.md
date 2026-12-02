# LeadPilot — P0 Parity PRD (Capture · Route · Dial)

**Status:** Drafted — 4 design forks locked, not yet implemented
**Owner:** AK
**Date:** 2026-09-23
**Phase:** P0 of the Feature Gap Roadmap (12 Sep 2026)
**Source docs:** `LeadPilot_Feature_Gap_Roadmap_.docx` (12 Sep), `LeadPilot_Feature_Reference_2026-09-11.html` (baseline), `LeadPilot_Exotel_Competitive_Feature_Plan_2026-09-09.md`
**Related specs:** `LEAD_ASSIGNMENT_SPEC.md` (R3/R4 extend it), `CLOUD_TELEPHONY_INTEGRATION_PLAN.md` (deferred by this phase)

**Source files touched:**
`app/services/leads_intel.py` · `app/api/lead_import.py` · `app/api/calls.py` · `app/models.py` ·
`app/workers/beat.py` · `app/workers/tasks_ops.py` · `app/services/dashboard_common.py` ·
`app/services/notifications.py` · `leadpilot-web/apps/founder` · `leadpilot-telecaller-app`

> **R-numbers match the `#` column of the roadmap doc**, deliberately, so the client-facing
> doc and this spec stay cross-referenceable. They are *not* the same numbering as
> `LEAD_ASSIGNMENT_SPEC.md`'s own P0-1…P0-4, which refer to a different, already-shipped change.

---

## 0. Locked decisions

Four forks were resolved before drafting. Each one changes the build materially, so they are
recorded here rather than buried in the requirement that depends on them.

| # | Decision | Chosen | Consequence |
|---|---|---|---|
| D1 | Duplicate phone behaviour | **Merge for captured sources, keep the hard 409 for manual entry** | Preserves the 2026-09-03 guard-rail that stops a telecaller re-adding a teammate's lead, while letting auto-capture attach repeat enquiries. Two code paths through `create_lead_row`, not one. |
| D2 | Lead-source scope | **All four groups**: generic webhook + Sheets + web forms; Meta Lead Ads + Google Lead Forms; 99acres/MagicBricks/Housing; IndiaMart/JustDial | R1 becomes the largest item in the phase by a wide margin. It is sub-phased into R1a/R1b/R1c/R1d below so it cannot block R2–R9. |
| D3 | Telephony layer | **Device-only for P0** | The OEM dialer stays the call path. R6 is a "next lead served instantly" queue, **not** an auto-dialer. Roadmap R12 (missed-call auto-WhatsApp) leaves P0 entirely. Recording capture stays best-effort on some Android handsets — an accepted, stated cost of this phase. |
| D4 | WhatsApp transport | **Deep-link (`wa.me`) only** | R8 ships in days at zero cost and needs no Meta approval. Auto-send, delivery receipts, two-way inbox, the 9 AM founder digest (R15) and drips (R19) are all **impossible** on this transport and wait for a BSP. |
| D9 | Consent / DND | **Minimum pulled forward into this phase** (added 2026-09-23; defined in `PRD_P2_DEFERRED.md` §0) | Automated capture creates a lawful-basis obligation the day it ships, and it cannot be evidenced retroactively. Adds **R24a** below. Full DPDP tooling stays in P2 as R24b. |

---

## 1. Problem statement

LeadPilot's analysis layer — transcripts, BANT scoring, the memory bubble — is ahead of the
telecalling CRMs it is sold against. The product loses demos on either side of that strength:

- **Before the call.** Leads do not arrive on their own. Today the only ways in are manual
  `POST /api/leads`, a CSV upload (`app/api/lead_import.py`), and auto-detection from the
  device call log. Every competitor in the category ingests from ad platforms and portals
  automatically. And once a lead is in, nothing enforces that it gets called — there is no
  SLA timer anywhere in the codebase.
- **During the call.** A telecaller works a list by tapping back and forth between the lead
  list and the dialer. There is no queue, and outcomes are captured only as free-form stage
  moves — there is no disposition vocabulary, so "no answer" and "wrong number" and "call me
  next week" are indistinguishable in the data.
- **After the call.** The most common follow-up action in the Indian market — sending a
  brochure, a price sheet or a location pin on WhatsApp — happens entirely outside the
  product and is invisible to the founder.

Separately, six fully-built founder pages ship in every deploy and cannot be reached from the
navigation, so work already paid for returns nothing.

This phase closes the parity gap. It does not attempt the differentiators (P1) or the
telephony-dependent features (deferred by D3).

## 2. Goals

1. A lead created anywhere — ad platform, portal, website form, spreadsheet — lands in
   LeadPilot without a human copying it, and arrives through the **same** creation path that
   already handles dedupe, assignment and notification.
2. A repeat enquiry from a known number **enriches** the existing lead instead of being
   rejected, without weakening the protection against manual duplicate entry.
3. Assignment respects who is actually working: rules by source/language/service, working
   hours, and the attendance state the product already collects.
4. A lead that is assigned and never called is **detected and reassigned automatically**,
   and the founder is told when the clock is breached.
5. A telecaller can work a prioritised queue end-to-end without leaving a calling screen,
   and every call ends in a one-tap outcome that schedules its own retry.
6. Post-call WhatsApp sends are one tap and are recorded on the lead.
7. Nothing that is already built is unreachable.

## 3. Non-goals (this phase)

- **Any telephony provider integration.** No virtual number, no call leg we control, no
  auto-callback, no listen/whisper/barge, no IVR. Locked by D3; `CLOUD_TELEPHONY_INTEGRATION_PLAN.md`
  remains the plan of record for when this is picked up.
- **Roadmap R12 (missed-call auto-WhatsApp).** Needs both a telephony leg *and* API-based
  sending. Blocked twice over by D3 and D4. Explicitly removed from P0.
- **Official WhatsApp Business API, template registration, DLT, two-way inbox.** D4.
- **Real-time transport (SSE/WebSocket).** Every founder number stays poll-on-refresh. The
  escalation alerts in R5 are push notifications from a scheduled sweep, not a live stream.
- **A general workflow/automation builder.** Roadmap R18 is P1 and stays there.
- **Changing the scoring engine.** The 2026-09-07 audit found scoring is still not repeatable
  (identical input scored Cold/Hot/Warm across runs). Nothing in this phase depends on score
  stability, and nothing in this phase should be blamed for it. Fixing it is its own workstream.
- **Bulk reassignment tooling.** Single-lead reassign already exists; drag-and-drop rebalancing
  is still out of scope, as in `LEAD_ASSIGNMENT_SPEC.md`.

---

## 4. Scope corrections — roadmap vs. verified code

Checked against the three repos on 2026-09-23. The roadmap is right about the gaps; it is
wrong about three sizings, in ways that change the plan.

| Roadmap claim | Verified reality | Effect |
|---|---|---|
| R9: "the 4 hidden pages" (Wastage, Zombie, Attendance, Coaching) | **Six** built pages are unreachable from `Sidebar.tsx` — those four plus **Team** (500 lines) and **Comparison** (246 lines). Additionally `/dashboard/campaigns` is a 35-line "coming soon" stub, and `/dashboard/calls` has a `detail/` route with **no index page**. | R9 is still XS, but it is 6 links + 2 decisions, not 4 links. |
| R3: "Auto-assignment rules" sized M, implied greenfield | `pick_telecaller_for_assignment()` and `default_assignee()` at `app/services/leads_intel.py:380` already implement **least-loaded round-robin** over active telecallers, and both lead-create and CSV import already call them. | R3 drops to **S/M**. The work is the rule layer, working hours and the attendance check — not the distribution algorithm. |
| R2: "Today, a duplicate phone number is refused" | Correct, and it is refused **deliberately** (2026-09-03). But `create_lead_row()` already returns typed `DUPLICATE` / `RESTORED` / `INVALID` / `CREATED` outcomes rather than raising, and archived leads already revive automatically. | The merge path plugs into **one** existing branch. Confirms R2 = S. |

Two further findings that help:

- **Celery + beat are live** (`app/workers/beat.py`, currently one weekly job). R4, R5 and R7
  all need a scheduler and do not have to build one.
- **`alert_config`** (JSON on `organizations`, merged through `ALERT_DEFAULTS` in
  `app/services/dashboard_common.py:41`) is an established, founder-editable threshold store
  with a settings page already shipped at `/dashboard/settings/alerts`. R5 extends it rather
  than inventing a second config surface.

And one tension that must be surfaced to the client, not silently overridden:

> **R4 contradicts a confirmed client decision.** `LEAD_ASSIGNMENT_SPEC.md` records under
> Non-Goals: *"Telecaller self-claim of unassigned leads. Confirmed with the client:
> assignment is automatic/random at creation time, not a claimable pool."* R4 introduces a
> pool. This PRD resolves it by making the pool **system-owned, not claimable** — a lead
> returns to the pool and is *immediately re-assigned by the engine*; it is never left sitting
> for a telecaller to grab. That keeps the client's decision intact. If the client actually
> wants a claimable pool, that is a separate decision and this requirement changes shape.

---

## 5. Requirements

### R1 — Lead source hub
**Who it helps:** Founder · **Effort:** L (sub-phased) · **Depends on:** nothing

Inbound leads create themselves. Every source, without exception, funnels into
`create_lead_row()` so dedupe (R2), assignment (R3) and notification come for free and are
impossible to bypass.

**Data model**

```
lead_sources
  id, org_id, kind, label, enabled,
  config          JSON   -- per-adapter: page id, sheet id, portal credentials
  secret_hash            -- for signed inbound webhooks
  field_map       JSON   -- source field -> lead field, seeded from the CSV aliases
  last_sync_at, last_error, last_error_at
  created_at, updated_at
```

**Sub-phases** (ship in this order; each is independently releasable)

- **R1a — Generic signed webhook + field mapping + Google Sheets.**
  `POST /api/ingest/{source_token}`, HMAC-verified, rate-limited, always 200 on a duplicate
  so senders do not retry-storm. The mapping UI seeds itself from the header aliases already
  in `app/api/lead_import.py:49` (`phone|mobile|mobileno|contact|number|whatsapp` → `phone`).
  Sheets is a beat-scheduled pull with a watermark column. **This is the foundation every
  later adapter plugs into and must land first.**
- **R1b — Meta Lead Ads + Google Lead Forms.** Meta is a project, not a connector: app review,
  page subscription, long-lived token refresh, and a Graph fetch per `leadgen_id` because the
  webhook payload carries only the id. Google Lead Form Extensions is a signed POST and is
  much closer to R1a.
- **R1c — IndiaMart + JustDial.** Pull APIs, broad-ICP. Sequenced ahead of the property
  portals because they apply to the current client base.
- **R1d — 99acres + MagicBricks + Housing.** Each is a separate email-parse or API contract
  and serves a real-estate ICP the current live org (a cosmetic-surgery clinic) is not part of.
  Build against a signed real-estate client, not speculatively.

**Acceptance criteria**
- [ ] A source can be created, given a field map, toggled on/off, and shows `last_sync_at` and the last error in the founder UI.
- [ ] A POST to `/api/ingest/{token}` with a valid signature creates a lead visible in the inbox, with `source` set to the source's `kind`.
- [ ] An invalid or missing signature is rejected 401 and is **not** counted as a sync.
- [ ] A malformed payload is stored verbatim against the source's error log and never creates a half-populated lead.
- [ ] A disabled source rejects inbound payloads without creating anything.
- [ ] Every ingest path calls `create_lead_row()` — verified by test, not by convention.
- [ ] A source whose adapter throws does not affect any other source's sync.
- [ ] Any ad-platform identifier present on an inbound payload (`lead_id`, `fbclid`, `gclid`, `gbraid`, `wbraid`) is persisted on `lead_enquiries.payload` **and** promoted to typed columns on the lead (`leads.ad_click_ids`), even though nothing in P0 reads them. **Added 2026-09-23 per `PRD_P1_DIFFERENTIATORS.md` §2** — P1's R17 (closed-won → Meta/Google) cannot work without it, and it cannot be retrofitted: the identifier exists only at the moment of capture. Cheap here, impossible later.

### R2 — Re-enquiry merge
**Who it helps:** Both · **Effort:** S · **Depends on:** R1a · **Decision:** D1

**Data model**

```
lead_enquiries
  id, org_id, lead_id, source, received_at,
  payload JSON,          -- the raw inbound body, for audit
  created_at
```

**Behaviour** — on `LeadCreateStatus.DUPLICATE`:

| Origin | Behaviour |
|---|---|
| Captured (webhook / Meta / portal / Sheets) | Append a `lead_enquiries` row, bump the lead, notify the assigned owner, surface an enquiry count on lead detail. **Never** an error to the sender. |
| Manual (founder or telecaller typing a number) | Unchanged: hard **409** with the existing "open existing lead" affordance. |

A re-enquiry does **not** move the pipeline stage backwards — a lead in Negotiation that
re-enquires stays in Negotiation and simply gains an enquiry and a notification. Stage moves
remain a human act, which keeps `LeadStageChange` meaningful.

**Acceptance criteria**
- [ ] Given an active lead for +91XXXXXXXXXX, a captured enquiry for the same number creates a `lead_enquiries` row and returns success.
- [ ] The same number typed manually into the founder UI still returns 409.
- [ ] Lead detail shows "Nth enquiry · {source} · {date}" with the full enquiry history.
- [ ] The assigned telecaller receives a push on re-enquiry; if the lead is unassigned, the founder does.
- [ ] A re-enquiry never changes `pipeline_stage`, `deal_value`, `closed_at` or `client_since`.
- [ ] An **archived** lead receiving a captured enquiry still follows the existing `RESTORED` revive path, and additionally logs the enquiry.

### R3 — Auto-assignment rules
**Who it helps:** Founder · **Effort:** S/M · **Extends:** `LEAD_ASSIGNMENT_SPEC.md` P0-1

Extends `default_assignee()`; does not replace it. Rules are evaluated in order; the first
match wins; no match falls through to today's least-loaded round-robin.

**Rule shape** — ordered list on a new **`automation_rules`** table (not a JSON blob on the org:
these need per-rule enable/disable and an audit trail).

> **Named `automation_rules`, not `assignment_rules`** (decided at implementation, 2026-09-23).
> R18 requires assignment and the founder's preset automations to share one table and one
> evaluator. A table called "assignment" that also fires notifications would mislead every
> future reader, so assignment is simply the rule whose trigger is `lead_created` and whose
> action is `assign`. The PRD's original name is recorded here so the two documents do not
> silently disagree with the schema.

```
match:   source | language | service | deal-value band     (any subset, ANDed)
action:  specific telecaller | round-robin over a subset | percentage split
guards:  working_hours window (per-org tz), require_checked_in
```

**Eligibility** is the new part: a telecaller is assignable only if `is_active`, **and** —
when `require_checked_in` is on — currently checked in per the `Attendance` table and not on
a break (`break_threshold_min` already exists in `ALERT_DEFAULTS`).

**When nobody is eligible**, the lead is created `assigned_to = NULL` and enters the pool
(R4), which retries on its next sweep. This is the documented behaviour for an org with zero
active telecallers in `LEAD_ASSIGNMENT_SPEC.md` P0-1, extended to "zero *eligible*".

**Acceptance criteria**
- [ ] Rules can be created, reordered, enabled/disabled and deleted by a founder.
- [ ] A lead matching a source rule goes to that rule's target; a lead matching nothing goes to least-loaded round-robin, exactly as today.
- [ ] A percentage-split rule converges on its declared split over ≥100 leads.
- [ ] With `require_checked_in` on, a checked-out telecaller is never assigned.
- [ ] Outside the working-hours window, no assignment occurs and the lead enters the pool.
- [ ] A telecaller creating their own lead still self-assigns (unchanged from `LEAD_ASSIGNMENT_SPEC.md`).
- [ ] Deactivating a telecaller mid-day does not strand their unworked leads — they are swept by R4.

### R4 — Lead pool and re-churn
**Who it helps:** Founder · **Effort:** M · **Depends on:** R3

**Data model**

```
leads.assigned_at              DateTime, nullable, indexed   -- NEW: updated_at is too noisy to use
lead_assignment_changes
  id, org_id, lead_id, from_user_id, to_user_id,
  reason,                       -- 'rule' | 'rechurn' | 'manual' | 'pool_retry'
  created_at
```

**Sweep** — a beat task every N minutes: leads that are assigned, have `assigned_at` older
than the org's `first_call_sla_minutes`, and have **no `CallLog` row for the lead's phone by
the assigned telecaller** since assignment → unassign, re-run R3 excluding the previous
owner, log a `lead_assignment_changes` row, notify both the old owner and the founder.

The pool is **system-owned** (see §4). A pooled lead is re-assigned by the engine on the next
sweep; it is never left for a telecaller to claim.

**Acceptance criteria**
- [ ] `assigned_at` is stamped on every assignment, including the initial one and every re-churn.
- [ ] A lead called within the SLA is never re-churned, including when the call was placed outside the app and matched by phone.
- [ ] A re-churned lead is never handed back to the telecaller who just lost it, unless they are the only eligible telecaller.
- [ ] Every reassignment appears in the lead's history with a reason.
- [ ] A lead that cannot be assigned (nobody eligible) stays pooled and is retried, not dropped.
- [ ] Re-churn is capped — after K cycles the lead escalates to the founder instead of looping forever.
- [ ] The sweep is idempotent and safe to run concurrently (reuses `app/workers/locks.py`).

### R5 — Escalations centre
**Who it helps:** Founder · **Effort:** M · **Depends on:** R4 (`assigned_at`)

Extends `alert_config` / `ALERT_DEFAULTS` with `speed_to_lead_minutes` and
`missed_call_minutes`; the settings page at `/dashboard/settings/alerts` gains two fields.
A beat sweep raises a `Notification` + FCM push (`send_push_to_user`) on breach.

**Suppression is a first-class requirement, not a detail:** one breached lead raises **one**
escalation. It does not re-fire on every sweep, and a per-org hourly ceiling prevents an
import of 500 uncalled leads from emitting 500 pushes.

**Acceptance criteria**
- [ ] A lead uncalled past `speed_to_lead_minutes` raises exactly one escalation.
- [ ] Resolving the breach (the call happens) closes the escalation.
- [ ] Escalations are listable and filterable in the founder UI, with a link to the lead.
- [ ] A bulk import cannot emit more than the per-org hourly ceiling.
- [ ] Thresholds set to 0 / null disable that escalation type cleanly.

### R6 — Power dialer queue
**Who it helps:** Telecaller · **Effort:** M · **Constraint:** D3

`GET /api/telecaller/queue` returns a prioritised list — commitments due → hot verdict →
fresh/unworked → re-enquiry (R2) → everything else — and the Flutter app gains a full-screen
calling mode that, on call-end, shows the R7 disposition sheet and then advances.

> **Must be stated to the client in these words:** without a telephony leg, Android cannot
> dial the next number automatically. The telecaller taps Call each time. This ships "the next
> lead is already on screen," not an auto-dialer. Calling it an auto-dialer in a demo will
> create an expectation the current architecture cannot meet.

**Acceptance criteria**
- [ ] The queue respects per-telecaller lead scoping and never returns another telecaller's leads.
- [ ] Ordering is deterministic and explained in the UI ("Due today", "Hot", "New").
- [ ] Leaving and re-entering calling mode resumes at the right position.
- [ ] A lead re-assigned away mid-session drops out of the queue rather than being called anyway.
- [ ] The queue works offline against the local sqflite store and reconciles on reconnect.
- [ ] Recording capture and call detection behave exactly as they do from the normal lead screen.

### R7 — Quick dispositions and auto-retry
**Who it helps:** Telecaller · **Effort:** S · **Depends on:** R6 (shares the sheet)

**Data model:** `call_logs.disposition` (nullable string) + `call_logs.disposition_at`.
Nullable because the overwhelming majority of existing rows predate the concept and must not
be back-filled with a guess.

| Disposition | Automatic consequence |
|---|---|
| No answer | `FollowUp` at +2h, then +1d if still unanswered |
| Busy | `FollowUp` at +2h |
| Switched off | `FollowUp` at +1d |
| Wrong number | Sets the existing not-relevant path; **no** retry; lead flagged for review |
| Call back | Telecaller picks the time; `FollowUp` at that time |
| Connected | No automatic retry — the analysis pipeline takes over |

`FollowUp` already exists and already fires 3-stage reminders, so the retry engine is
configuration, not new machinery.

**Acceptance criteria**
- [ ] Every disposition is one tap from the call-end sheet, reachable with a thumb.
- [ ] Choosing a disposition writes exactly one `FollowUp` per the table, never duplicates on a re-tap.
- [ ] "Wrong number" marks not-relevant and the call is excluded from score history and `latest_call`, matching the 2026-09-06 behaviour.
- [ ] Dispositions are visible to the founder on the lead timeline and in call listings.
- [ ] Dispositions sync from offline storage without loss.
- [ ] Skipping the sheet is allowed and leaves `disposition` NULL — no forced taxonomy.

### R8 — One-tap WhatsApp templates
**Who it helps:** Telecaller · **Effort:** S · **Decision:** D4

A per-org template library (name, body with `{{lead_name}}`-style placeholders, optional
attachment URL). Tapping one opens WhatsApp via `wa.me` with the body pre-filled and logs a
`lead_touchpoints` row of kind `whatsapp_shared`, which flows into the lead timeline and the
memory bubble.

> **Honest limitation, to be written into the client-facing doc:** on this transport the send
> is logged **optimistically**. We record that the telecaller opened WhatsApp with that
> message prepared. We cannot know they pressed send, and we get no delivery or read receipt.
> That is the price of shipping without a BSP, and the founder-facing UI must say "Shared"
> rather than "Delivered" so the number is never mistaken for a delivery metric.

**Acceptance criteria**
- [ ] Founder can create, edit, reorder and archive templates.
- [ ] Placeholders resolve against the lead before the deep link is built.
- [ ] Tapping a template opens WhatsApp with the message ready and logs one touchpoint.
- [ ] The touchpoint appears on the lead timeline and is included in the memory bubble rebuild.
- [ ] The UI says "Shared", never "Sent" or "Delivered", anywhere this count surfaces.
- [ ] A device without WhatsApp installed fails gracefully with a clear message.

### R9 — Link the built-but-unreachable pages
**Who it helps:** Founder · **Effort:** S (was XS before the call-index decision)

Add to `Sidebar.tsx`: **Team**, **Attendance**, **Comparison**, **Coaching**, **Wastage**,
**Zombie** — six pages that exist, are wired to real data, and ship in every deploy today
without a route in.

Two adjacent items, both **decided 2026-09-23**:
- **`/dashboard/campaigns` is linked and stays visible with its stub.** It signals the roadmap to the founder rather than hiding it. (Note the naming collision with *calling* campaigns; see the 09-09 plan §2.4 — this page is about **ad** spend and its copy should say so.)
- **`/dashboard/calls` gains a real call-list index** — org-wide, filterable by telecaller and date, linking into the existing `detail/` route. This makes R9 an **S**, not an XS.

**Acceptance criteria**
- [ ] All six pages are reachable in ≤2 clicks and highlight correctly in the nav (`isActive` already handles nested-route precedence).
- [ ] No page 500s or renders empty for an org with no data — each shows a real empty state.
- [ ] Nav grouping stays legible; the sidebar does not become a flat list of thirteen links.
- [ ] `/dashboard/calls` lists org calls with telecaller, lead, date, duration and score, filterable, paginated, and each row opens the existing detail route.

> **Built 2026-09-23, with a known limitation that is the backend's fault, not the page's.**
> There is **no org-wide call-list endpoint**. `GET /api/calls/` returns whole `AudioCall` rows
> (full transcript + `processed_data` per call) with no telecaller name, lead name, score, date
> filter or total — unusable as a table. The only endpoint returning the right row shape is
> `GET /api/telecallers/performance/{id}/calls`, which is **one telecaller at a time**.
>
> The page therefore assembles "All telecallers" client-side by merging each telecaller's own
> top N — correct rather than approximate, since the global top N is always a subset of that
> union — but it costs one request per telecaller per page and is capped at 250 rows, with the
> ceiling stated in the UI rather than hidden. Selecting a single telecaller drops to one
> properly-paginated request.
>
> **Follow-up (not yet done): add a real `GET /api/calls/list`** — org-scoped, joined to
> telecaller and lead, with typed score columns (available since `hh7a8b9c0d1e`), date filter
> and a total. One function in the page changes when it lands. Deferred only because
> `app/api/calls.py` was being concurrently edited.
>
> Also note `telecallers.call_log` filters strictly on `role == "telecaller"`, so a call
> attributed to a founder/admin account is invisible in this list. Surfaced in the page's InfoTip.
- [ ] `/dashboard/campaigns` is reachable and its stub copy states it covers **ad** spend and what will appear there.

### R24a — Consent, provenance and DND (minimum)
**Who it helps:** the business · **Effort:** S · **Decision:** D9 · **Depends on:** R1a

Roadmap R24 sits in P2, framed as a sales unlock ("needed before selling to larger or regulated
buyers"). That framing is wrong in a way worth correcting rather than inheriting: this is an
**operating obligation that begins the moment R1 captures its first lead automatically**, and
`grep` finds *zero* consent, DND or DPDP code anywhere in the backend today.

The minimum that must ship with capture, not after it:

- **Provenance is evidence, not metadata.** Every captured lead retains source, timestamp and
  the raw inbound payload. `lead_enquiries.payload` (R2) already carries this — R24a's
  requirement is that it is retained deliberately and is queryable, rather than incidental.
- **`leads.dnd`** (boolean) plus an **org-level DND list** (`org_dnd_entries`, keyed on
  normalised phone), checked before a lead can enter the R6 calling queue.

A DND lead stays **visible** — hiding it invites someone to re-add it from another source — but
is not callable, and the UI says why.

**Acceptance criteria**
- [ ] Every captured lead can answer "where did this come from, and when" from stored data, not inference.
- [ ] A number on the org DND list is never served by the R6 queue.
- [ ] A DND lead renders with the call action disabled and a stated reason, in both apps.
- [ ] DND survives re-capture: a re-enquiry (R2) for a DND number does not clear the flag.
- [ ] A founder can add to and remove from the DND list, and each change is audit-stamped.
- [ ] Marking DND never deletes the lead or its history.

---

## 6. Migration summary

Ordered. Each is additive and independently deployable; none rewrites existing rows.

1. `lead_sources` + `leads.ad_click_ids` (R1 — the latter is written but unread in this phase; see §5 R1 criteria)
2. `lead_enquiries` (R2)
3. `automation_rules` (R3, shared with P1's R18)
4. `leads.assigned_at` + `lead_assignment_changes` (R4) — **backfill `assigned_at` from
   `created_at`** for already-assigned leads, so the first R4 sweep does not treat the entire
   existing book as SLA-breached and re-churn the whole database on deploy day.
5. `alert_config` key additions (R5) — no DDL; defaults live in `ALERT_DEFAULTS`.
6. `call_logs.disposition`, `call_logs.disposition_at` (R7)
7. `whatsapp_templates`, `lead_touchpoints` (R8)
8. `leads.dnd` + `org_dnd_entries` (R24a)

> The backfill in (4) is the one genuinely dangerous step in this phase. It must run **before**
> the R4 beat task is enabled, and the task must ship behind an org-level flag, in that order.

## 7. Delivery order

Sequenced by dependency and by risk, not by roadmap number.

| Wave | Contents | Why here |
|---|---|---|
| 1 | **R9**, **R7** | Both are near-zero risk and immediately visible. R9 returns already-paid-for work the same day; R7's disposition vocabulary is a prerequisite for R6's sheet. |
| 2 | **R1a**, **R2**, **R24a** | The ingest foundation, the merge behaviour that makes ingest safe, and the consent/DND floor that must not lag behind either. R2 without R1a has almost nothing to merge; R1a without R2 generates duplicate-lead noise; R1a without R24a captures people with no recorded basis — which cannot be fixed later. |
| 3 | **R3**, **R4**, **R5** | The routing spine. R4 needs R3's eligibility logic; R5 needs R4's `assigned_at`. Ship the migration + backfill before the sweep. |
| 4 | **R6**, **R8** | Telecaller-side surface. Both depend on Flutter work and are best batched into one release build. |
| 5 | **R1b → R1c → R1d** | Each named platform, one at a time, against the foundation from wave 2. Meta first (it closes the ad loop and feeds P1's R16/R17). |

Waves 1–4 are the demo-parity story. Wave 5 continues after, without blocking.

## 8. Open questions

1. **The "3 planned features."** The roadmap says P0 ships "alongside the 3 planned features"
   and references them as F1/F2/F3 — but no document defining F1–F3 exists in any of the three
   repos or the project root. From context I read them as: **F1** = Meta/Google/WhatsApp lead
   capture, **F2** = the missed-call/founder alert, **F3** = the memory bubble (which already
   ships). **This needs confirming**, because F1 overlaps R1b almost entirely and F2 overlaps
   R5 — if they are the same work, this phase is smaller than it looks; if they are not, there
   is a scope collision to resolve before anyone estimates.
2. ~~**`/dashboard/campaigns`**~~ — **RESOLVED 2026-09-23: leave visible with the stub.** It is linked in the sidebar now, ahead of P1's R16 giving it real content.
3. ~~**`/dashboard/calls`**~~ — **RESOLVED 2026-09-23: build a call-list index.** R9 therefore includes a new org-wide call list page, not only nav links. Sized S, not XS.
4. **R4 re-churn cap `K`** and the default `first_call_sla_minutes` — both need a number the
   client recognises as reasonable for their floor. **Implemented 2026-09-23 with placeholder
   defaults chosen by the engineer, NOT by the client**: `first_call_sla_minutes: 60`,
   `rechurn_max_cycles: 2`, `speed_to_lead_minutes: 30`, `missed_call_minutes: 15`,
   `escalation_hourly_max: 20`. These are live in `ALERT_DEFAULTS` and must be confirmed
   before R4 is enabled for a real org.
6. **BLOCKER — the R4/R5 thresholds are not founder-settable yet.** `PATCH /api/auth/org`
   serialises through `schemas_auth.AlertConfig`, a closed pydantic model that silently drops
   unknown keys, so `rechurn_enabled` and the other new thresholds can only be written to
   `organizations.alert_config` directly. Six optional fields on `AlertConfig` closes it, and
   `merge_alert_config` already honours them once stored. **Until that lands, a founder cannot
   turn re-churn on from the UI.**
7. **Escalation "closed" is a stamped `read_at`**, because `Notification` has no status column
   and this phase added no migration for one. Consequence to accept or fix: a founder who
   manually marks an escalation as read un-suppresses that lead for a future breach.
5. ~~**Claimable pool**~~ — **RESOLVED 2026-09-23: confirmed system-owned.** The client still wants automatic assignment, not a claimable pool, even though auto-capture makes pooling routine. R4 stands as written: a pooled lead is re-assigned by the engine and is never left for a telecaller to grab.

## 9. What this phase explicitly leaves broken

Stated plainly so it is not discovered in a demo:

- **Recording capture stays unreliable on some Android handsets.** It is an OEM-dialer folder
  scan with no cloud fallback. D3 defers the only real fix. `capture_telemetry` exists precisely
  to measure this and should be read before the next client conversation.
- **There is no auto-dialer.** R6 serves the next lead; the human taps Call. (§R6)
- **WhatsApp sends are optimistically logged**, with no delivery or read confirmation, and
  nothing can be sent automatically. (§R8)
- **No missed-call capture.** A prospect who rings and hangs up is still invisible unless a
  telecaller's device call log happens to catch it.
- **Nothing is real-time.** Escalations arrive by push from a periodic sweep; every founder
  figure is still as-of-last-refresh.
- **Scoring is still not repeatable** (2026-09-07 audit). Unchanged by this phase, and no
  requirement here depends on it.
