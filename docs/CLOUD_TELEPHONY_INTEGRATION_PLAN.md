<div align="center">

# ☁️ LeadPilot — Cloud Telephony Integration Plan
### Adding a provider-recorded call path alongside the existing on-device folder-scan · **drafted 24 Aug 2026**

</div>

> **Status: planning/design only.** No code has been written against this plan. It exists to get
> alignment on provider, architecture, migration sequencing, and cost before implementation starts.

---

## ⭐ The recommendation in one line

> **Exotel**, integrated as a **second recording source feeding the existing `/api/calls/upload` pipeline**
> (not a parallel pipeline) via a signed webhook, rolled out **per-org opt-in** alongside the current
> folder-scan (which stays as the fallback/legacy path, not a flag-day cutover). Adds a new
> **per-minute calling cost** on top of the already-documented ₹45/hr Sarvam STT cost — ballparked at
> **~₹3,000–5,000/telecaller/month** (get a real quote before committing budget; see §5).

---

## 1. Problem statement

`leadpilot-telecaller-app/lib/src/services/call_recording_service.dart` has no cloud telephony path today.
It works by:
1. Requesting `MANAGE_EXTERNAL_STORAGE` ("All files access").
2. Recursively scanning a hardcoded list of OEM dialer recording folders (`_candidateDirs`, lines 54–84 —
   MIUI/HyperOS, Samsung One UI, Oppo/Realme/OnePlus, Vivo/iQOO, Motorola, Huawei/Honor, Transsion).
3. Picking the newest file, preferring one whose filename contains the dialed number.

`call_capture.dart`'s `captureLatest()` drives this: `ensureStoragePermission()` → `findLatestRecording()` →
on success, fires `transcribe(leadId)`, which uploads via `lead_repository.dart`'s `uploadRecording()`
(multipart POST) to `POST /api/calls/upload`.

**This structurally cannot work on Pixel/stock Android or iPhone** — Android 10+ and the May 2022 Play
policy block any app from recording call audio itself; the only compliant path is reading what the phone's
*own* dialer saved, and Pixel/stock Android keep that in unreadable private storage. iOS has no
call-auto-record feature at all. It's also unreliable on any OEM outside the hardcoded folder list. This is
documented in detail in `LeadPilot_Numbers_and_Recording_Guide.md` §5, which already concluded that
**cloud telephony is the only approach that works on every phone** — this plan is the concrete design for
that conclusion.

**A prior Bolna integration existed and was fully removed** in the "production cleanup for `main`" pass —
per `leadpilot-backend/CHANGELOG.md`: *"Removed legacy Bolna/extraction endpoints from `calls.py`
(create/process-full/process-audio/analyze-agent/data-pipeline/extracted-data) + their utils +
`CallExtractedData` model/schemas."* That code is gone from `app/api/calls.py` (current file: 2,598 lines,
route list confirmed by grep — no Bolna/telephony routes present) and none of its implementation details
should be assumed still accurate. This plan proposes a fresh design, reusing only the *reasoning* from the
old guide, not its code.

---

## 2. Design constraints (from what the pipeline actually does today)

Read directly from `app/api/calls.py` (`upload_recording()`, line 2323, and `_process_uploaded_recording()`,
line 2113):

- **Auth-scoped**: `upload_recording()` requires a JWT (`current_user`) and derives `org_id` /
  `telecaller_id` from it. A provider webhook has no such session — it needs its own auth story (§4.2).
- **Dedup**: SHA-256 of the uploaded bytes (`content_hash`), checked against `AudioCall.content_hash` for
  that org before creating anything. A cloud-recorded file must flow through this same check.
- **Contact keying**: `contact_key` resolution priority is `contact_key_override` → normalized `phone`
  (`normalize_phone()`) → slugified `name` (lines 2416–2426). A cloud-telephony recording, which always
  carries a real phone number, should key on phone every time — this is actually a *strict improvement*
  over the folder-scan path's filename-guessing.
- **Storage**: `StorageManager.save_audio_file()` (`app/utils/s3.py`) — local / S3 / Supabase depending on
  `settings.storage_mode` (`app/config.py:48`). Storage-agnostic; a webhook-sourced file goes through the
  same call.
- **Background pipeline**: `_process_uploaded_recording()` — transcribe (Sarvam `saaras:v3`) → analyze
  (`app/utils/lead_analyzer.py`, provider selected by `settings.reasoning_provider`) → rebuild memory bubble
  (`_build_and_store_memory`) → `ProcessingJob` stage tracking, polled via
  `GET /api/calls/{call_id}/processing-status`. **This must not be duplicated.** A cloud-telephony recording
  should become just another call of `_process_uploaded_recording(call_id, audio_path)` — same function,
  same job table, same app-side polling UI, zero new client code for the stepper.
- **Extension allow-list + 200MB cap** (`_ALLOWED_UPLOAD_EXTENSIONS`, `_read_upload_capped`) — a downloaded
  provider recording must pass the same gate.

**Conclusion: the correct integration shape is *not* a new parallel ingestion pipeline.** It's a new
*source* for the same `call_id` → audio bytes → `_process_uploaded_recording()` contract that
`upload_recording()` already builds. Concretely, that means factoring the body of `upload_recording()`
(from `content_hash` dedup through `AudioCall` row creation and the `_process_uploaded_recording` dispatch)
into a shared internal function — e.g. `_ingest_call_recording(org_id, telecaller_id, file_bytes, filename,
name, phone, source, call_date, contact_key_override, db, background_tasks)` — that both:
1. `upload_recording()` calls after resolving `org_id`/`telecaller_id` from the JWT (unchanged behavior), and
2. a new `POST /api/webhooks/telephony/{provider}` calls after resolving `org_id`/`telecaller_id` from the
   provider's callback payload (§4.2).

---

## 3. Provider comparison

Compared for: outbound call mechanism, per-minute INR pricing (**ballpark from public/industry knowledge —
not a live quote; verify with vendor sales before budgeting**), recording retrieval model, and fit for an
India-based B2B telecalling SaaS (data residency, DND/regulatory posture, local support).

| | **Exotel** | **Knowlarity** (Cloud​Phone) | **Twilio** | **Plivo** |
|---|---|---|---|---|
| **Call mechanism** | Click-to-call (backend-initiated, bridges telecaller's phone leg → prospect's number) or SIP/app-based calling via their Voice SDK | Click-to-call, virtual number masking, SIP trunk | Programmable Voice — click-to-call, SIP trunk, or in-app SDK (needs custom dialer build) | Similar to Twilio — click-to-call, SIP trunk, in-app SDK |
| **Number masking** | Yes — virtual number hides both real numbers from each other | Yes | Yes (needs manual proxy/masking logic on top) | Yes (similar to Twilio) |
| **Per-minute INR (outbound, India mobile)** | ~₹0.35–₹0.50/min (ballpark) | ~₹0.40–₹0.60/min (ballpark) | USD-priced, ~$0.01–0.02/min *plus* India termination surcharges — historically 3–5x Indian providers when converted | USD-priced, similar band to Twilio |
| **Number rental** | ~₹500–₹1,500/mo per virtual number | Similar band | $1–2/mo but India numbers/porting is a separate, often-restricted product | Similar to Twilio |
| **Recording retrieval** | Webhook (`ExoPhone` callback) posts call metadata + recording URL after call ends; recording also fetchable via REST API by call SID | Webhook + REST API, similar shape | Webhook (`RecordingStatusCallback`) + REST API — very well-documented, mature | Webhook + REST API, comparable to Twilio |
| **India presence / local support** | India-headquartered, India data centers, INR billing, local sales/support — built for Indian SMB/BPO telecalling | India-headquartered (India + APAC focus), INR billing, similar support model | US company; India entity exists but support/billing defaults to global; USD billing standard | US company; thinner India presence than Twilio |
| **DND / regulatory fit** | Purpose-built for Indian telecalling — TRAI/DLT-aware tooling, existing patterns for outbound sales calling | Same category — built for Indian call-center use cases | Generic global platform; India DND/TRAI compliance is the customer's responsibility to build | Same as Twilio |
| **Data residency (DPDP fit)** | India-hosted by default | India-hosted by default | Data can be routed to non-India regions unless explicitly configured | Same caveat as Twilio |

### Why not Twilio/Plivo as primary

They're the most mature APIs and the best documentation, but for this specific product — an India-only B2B
SMB telecalling CRM already committed to India-hosted, rupee-priced infra everywhere else (Sarvam over
Gemini/Claude/GPT specifically for INR billing + no forex risk + India data residency, per
`docs/AI_ENGINE_DECISION.md`) — layering a USD-priced, non-India-default-residency telephony vendor on top
reintroduces exactly the forex/compliance friction that decision deliberately avoided. Keep Twilio/Plivo
as a documented fallback only if LeadPilot expands outside India.

### Recommendation: **Exotel**

Slightly better documented India-specific outbound-calling patterns and marginally cheaper per-minute
pricing in most published comparisons than Knowlarity, India-hosted, INR-billed, mature webhook model that
maps cleanly onto the existing upload pipeline. **Knowlarity is a reasonable second option** if Exotel's
sales/onboarding terms don't work out — the integration shape below is nearly identical for either.

---

## 4. Architecture

### 4.1 Call flow (backend-initiated click-to-call, recommended over telecaller self-dialing)

Two ways to place the call through the provider:

- **A. Click-to-call (recommended)**: telecaller taps "Call" in the LeadPilot app → app calls a new
  backend endpoint (e.g. `POST /api/calls/dial`) → backend calls Exotel's Click-to-Call API with
  `(telecaller's registered number, lead's number)` → Exotel rings the telecaller's own phone first, then
  bridges to the lead once answered. The telecaller still uses their normal phone to talk — only the
  *dialing trigger* moves into the app. Minimal UX change, no new SDK/dialer UI required.
- **B. In-app SIP/VoIP calling** (Exotel Voice SDK): the call is placed entirely inside the app over data,
  no cellular minutes used by the telecaller's carrier plan. Bigger UX change (needs an in-app dialer
  screen, mic permission, and reliable connectivity), but avoids per-telecaller SIM/plan dependency
  entirely. Worth evaluating for phase 2+, not the initial rollout.

Start with **A** — it's the smallest change to telecaller behavior and the smallest new client surface.

### 4.2 Webhook → existing pipeline (sequence)

```mermaid
sequenceDiagram
    participant TC as Telecaller app
    participant BE as LeadPilot backend
    participant EX as Exotel
    participant LEAD as Lead's phone

    TC->>BE: POST /api/calls/dial {lead_id, lead_phone}
    BE->>BE: resolve org_id, telecaller_id, telecaller's registered number
    BE->>EX: Click-to-Call API (telecaller_number, lead_phone, custom_field=call_ref)
    EX-->>TC: rings telecaller's phone
    TC->>EX: answers
    EX->>LEAD: bridges call
    Note over EX: Exotel records the call server-side (recording=true)
    LEAD-->>EX: call ends
    EX->>BE: POST /api/webhooks/telephony/exotel {call_ref, recording_url, duration, ...}
    Note over BE: verify shared-secret/signature on the webhook request
    BE->>BE: resolve org_id/telecaller_id/lead from call_ref (stored at dial time)
    BE->>EX: GET recording_url (download audio bytes)
    BE->>BE: _ingest_call_recording(org_id, telecaller_id, bytes, phone=lead_phone, ...)
    Note over BE: same content_hash dedup, same contact_key resolution,<br/>same AudioCall row + ProcessingJob as manual upload
    BE->>BE: _process_uploaded_recording(call_id, audio_path)  [UNCHANGED]
    Note over BE: transcribe (Sarvam) -> analyze (lead_analyzer) -> memory bubble
    TC->>BE: GET /api/calls/{call_id}/processing-status  (existing polling, unchanged)
    BE-->>TC: stepper updates: Upload -> Transcribe -> Analyse -> Done
```

Key point: **everything below the "same `AudioCall` row" line already exists and is untouched.** The only
new backend surface is (a) the `/calls/dial` endpoint that starts the call and records `call_ref → {org_id,
telecaller_id, lead_id}` in a short-lived table/cache, and (b) the `/webhooks/telephony/exotel` endpoint
that receives the callback, resolves that mapping, downloads the recording, and calls the same shared
`_ingest_call_recording()` helper described in §2.

### 4.3 New pieces required

| Piece | Shape | Notes |
|---|---|---|
| `calls_dial_requests` (or similar) table | `call_ref` (Exotel's call SID or our own token) → `org_id`, `telecaller_id`, `lead_id`, `dialed_at` | Short TTL is fine; only needed to bridge the webhook back to a lead/org. Could reuse `ProcessingJob`-style table conventions. |
| `POST /api/calls/dial` | JWT-authenticated (existing `_get_current_user` pattern), calls Exotel API, returns immediately | New telecaller-facing endpoint. |
| `POST /api/webhooks/telephony/{provider}` | **Not** JWT-authenticated — verify via shared secret in the URL path/query + Exotel's account SID, or HMAC if Exotel supports request signing | New unauthenticated-but-verified endpoint; needs its own rate limiting / IP-range check if available. |
| `_ingest_call_recording()` helper | Refactor of `upload_recording()`'s body (lines ~2357–2530ish) | Shared by both the existing multipart endpoint and the new webhook. This is the only touch to existing code this plan requires, and it's a refactor (extract function), not a behavior change. |
| `Organization.telephony_config` (JSON, nullable) | `{ "provider": "exotel", "enabled": true, "exophone": "...", "api_key_ref": "..." }` | Mirrors the existing `Organization` KB-style nullable JSON columns (`services`, `competitors`, `usps`) — per-org config, not a global env var, since this needs to be toggleable per org during migration (§5). |
| `User.telephony_number` (String, nullable) | The telecaller's registered number for click-to-call bridging | New nullable column on `users`, same pattern as the existing `User.phone`. |

No changes needed to: `_process_uploaded_recording()`, `ProcessingJob`, `MemoryBubble` logic, `/score`,
`/processing-status`, the Flutter `CallCaptureController` state machine, or the app's stepper UI — a
cloud-recorded call is indistinguishable from a manually-uploaded one once it has a `call_id` and lands in
`_process_uploaded_recording()`.

---

## 5. Migration strategy — no flag-day cutover

Telecallers already relying on folder-scan can't be broken. Proposed phases, gated by
`Organization.telephony_config.enabled` (per-org, not global):

**Phase 0 — Pilot (1 org, 2–3 telecallers).** Cloud telephony wired end-to-end, folder-scan untouched and
still primary for everyone else. Validate call quality, webhook reliability, recording completeness, and
that `_ingest_call_recording()` produces identical downstream results (score, memory bubble) to a
folder-scanned upload of the same call.

**Phase 1 — Opt-in per org.** Founders can toggle cloud telephony on for their org in the org settings
(same screen family as the existing KB profile fields). When on: the app's "Call" button routes through
`/calls/dial` (path A in §4.1) instead of the native dialer; `captureLatest()`'s folder-scan is skipped for
that org (or kept as a fallback if the webhook doesn't land within N minutes — belt-and-suspenders). When
off: today's behavior, unchanged.

**Phase 2 — Default for new telecallers, folder-scan stays for existing ones.** Any telecaller invited
after a cutover date gets cloud telephony by default (assuming their org has it enabled and a number
provisioned); existing telecallers keep folder-scan until they're individually migrated (manual
`User.telephony_number` provisioning + a toggle, not automatic).

**Phase 3 — Optional, only once Phase 1/2 data supports it.** Consider deprecating folder-scan entirely.
Not scoped here — depends entirely on how Phase 1 goes. Do not commit to a deprecation date up front.

At every phase, the **folder-scan fallback path in `call_capture.dart`/`call_recording_service.dart`
requires zero code changes** — it keeps working exactly as documented in
`LeadPilot_Numbers_and_Recording_Guide.md` for any telecaller/org not opted into cloud telephony.

---

## 6. Cost impact

From `docs/AI_ENGINE_DECISION.md`: the existing workload assumption is **5 hrs of calls/day × 6 days/wk ×
~24 working days ≈ 120 hrs/month ≈ 3,600 calls/month per telecaller** (≈2 min/call average),
with **Sarvam STT at ₹45/hr fixed** as the dominant, forex-proof cost, plus a reasoning-provider cost that
ranges ₹5,600/mo (Sarvam-only) to ₹16,200/mo (Gemini 3.5 Flash) per telecaller.

Cloud telephony adds a **third, new cost axis**: the provider's per-minute calling charge, which the
existing AI cost stack has never had to account for (folder-scan calls happen over the telecaller's own
SIM/carrier plan, at zero marginal cost to LeadPilot).

**Rough blended estimate per telecaller/month** (⚠️ ballpark only — get an actual Exotel quote before this
number goes into any client-facing budget):

| Cost component | Basis | ₹/telecaller/month |
|---|---|---:|
| Exotel calling minutes | 120 hrs × 60 = 7,200 min × ~₹0.40/min (ballpark) | **~₹2,880** |
| Exotel virtual number rental | 1 ExoPhone per telecaller (ballpark) | **~₹500–1,500** |
| Sarvam STT (unchanged, existing) | ₹45/hr × 120 hrs | ₹5,600 |
| Reasoning (existing, pick one) | Sarvam-only vs. Gemini 3.5 Flash | ₹0 extra (Sarvam) / +₹10,600 (Gemini) |
| **New telephony delta over today** | Exotel minutes + number rental | **≈ ₹3,400–4,400/telecaller/month** |
| **Total, Sarvam-only reasoning + cloud telephony** | | **≈ ₹9,000–10,000/telecaller/month** |
| **Total, Gemini 3.5 Flash reasoning + cloud telephony** | | **≈ ₹19,600–20,600/telecaller/month** |

At the fleet sizes already modeled in `AI_ENGINE_DECISION.md` (10 / 50 telecallers), the telephony delta
alone scales linearly to roughly **₹34,000–44,000/month at 10 telecallers** and
**₹1.7–2.2 lakh/month at 50 telecallers**, on top of the existing AI cost lines in that doc. This is a
material enough addition that it should be quoted properly (Exotel has volume-based pricing tiers that
could move these numbers meaningfully) before being presented to the client as a firm figure.

---

## 7. Risks and open questions

| # | Risk | Notes |
|---|---|---|
| 1 | **Number provisioning/porting** | Does each telecaller get a new Exotel virtual number, or does the org keep its telecallers' existing personal numbers and only *route* dialing through Exotel (click-to-call bridges to their real number, no porting)? Click-to-call (§4.1 path A) avoids porting entirely — recommended for exactly this reason. Porting/BYOC should be out of scope for phase 0/1. |
| 2 | **Telecaller UX change** | Click-to-call still means the telecaller taps "Call" in the app instead of the phone's native dialer — a habit change that needs explicit rollout comms/training, even though the actual talking happens on their normal phone. Path B (in-app SIP) is a bigger change and should not be phase-0 scope. |
| 3 | **DND / regulatory compliance** | LeadPilot's calls are 1:1 outbound sales calls to leads who've engaged with the business (not bulk telemarketing blasts), which is generally a lower-risk category than mass promotional calling — but this needs a real compliance check (TRAI/TCCCPR, DLT registration if applicable) before go-live, not an assumption. `GOVERNANCE.md` already mandates IVR consent for recording+AI-analysis under DPDP — cloud telephony should carry that same consent announcement (Exotel supports call-start IVR messages, which can serve this purpose). |
| 4 | **Webhook security** | The new `/webhooks/telephony/{provider}` endpoint is unauthenticated by JWT by necessity — needs a shared-secret token in the URL/header (checked against `Organization.telephony_config`) at minimum, ideally Exotel account-SID + signature verification if their API supports it, plus basic rate limiting so it can't be used to spray fake recordings into the pipeline. |
| 5 | **Call quality / rollback** | If Exotel's audio quality, latency, or webhook reliability proves poor in the pilot, the rollback is trivial *by design*: flip `Organization.telephony_config.enabled` back off for that org, the app's "Call" button reverts to the native dialer, and folder-scan resumes as the sole path — no data migration needed since cloud-sourced calls already live in the same `AudioCall` table as folder-scanned ones. |
| 6 | **Vendor lock-in** | The `_ingest_call_recording()` refactor plus a `provider` field on the webhook route keeps a second provider (Knowlarity, or Twilio for international expansion) addable later without touching the ingestion/analysis pipeline again — worth confirming this abstraction holds before hardcoding Exotel-specific payload shapes too deep into the webhook handler. |
| 7 | **Missed/failed webhook** | If Exotel's webhook never fires (network blip, misconfigured callback URL), the call is silently lost — unlike folder-scan's `local_upload_outbox.dart` retry queue on the client. Needs either a periodic reconciliation job (poll Exotel's call-list API for calls not yet ingested) or accept this as a known gap for phase 0 and revisit before Phase 2. |

---

<div align="center">

*Planning document only — no implementation performed. Pricing figures throughout are ballpark industry
estimates, not vendor quotes; verify with Exotel sales before committing to a client-facing budget. Grounded
against the live codebase 24 Aug 2026 (`app/api/calls.py`, `app/config.py`, `app/models.py`,
`leadpilot-telecaller-app/lib/src/state/call_capture.dart`,
`leadpilot-telecaller-app/lib/src/services/call_recording_service.dart`, `GOVERNANCE.md`, `CHANGELOG.md`,
`docs/AI_ENGINE_DECISION.md`).*

</div>
