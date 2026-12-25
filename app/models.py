"""Database models for the Voice Summary application."""

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base


class Organization(Base):
    """A tenant. Every user and (eventually) every lead belongs to exactly one org."""

    __tablename__ = "organizations"

    id = Column(String(255), primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    slug = Column(String(255), nullable=False, unique=True, index=True)

    # Organisation Knowledge Base — grounds every AI decision (scoring relevance,
    # follow-up tone, script generation) in what this specific business actually
    # sells. Populated by the founder onboarding wizard; all nullable since no
    # existing org has these yet.
    industry = Column(String(100), nullable=True)
    website_url = Column(String(500), nullable=True)
    services = Column(JSON, nullable=True)          # [str, ...]
    pricing_min = Column(Integer, nullable=True)
    pricing_max = Column(Integer, nullable=True)
    target_audience = Column(Text, nullable=True)
    competitors = Column(JSON, nullable=True)        # [str, ...]
    brand_voice = Column(String(50), nullable=True)
    languages = Column(JSON, nullable=True)          # [str, ...]
    usps = Column(JSON, nullable=True)               # [str, ...]

    # Shown on the telecaller mobile app's Profile screen so a telecaller sees
    # who they work for, not just their own name. Set from the founder web
    # app's org settings page; nullable since no existing org has these yet.
    # TEXT, not VARCHAR: the founder onboarding/settings logo upload sends the
    # image inline as a base64 data URL (see leadpilot-web logo dropzone), which
    # for any real image is far larger than a 500-char cap. A narrow width here
    # rejected every logo upload — 422 at the schema, or a Postgres "value too
    # long" 500 if the schema cap were lifted alone.
    logo_url = Column(Text, nullable=True)
    address = Column(Text, nullable=True)

    # Revenue goal tracking — drives the Monthly Goal gauge and the revenue
    # target line on the founder dashboard. Nullable: an org with no target set
    # simply gets no target-based breakdown (never a fabricated number).
    monthly_revenue_target = Column(Integer, nullable=True)

    # Per-org rollout flag (LEAD_ASSIGNMENT_SPEC P0-4): gates per-telecaller
    # lead scoping in get_inbox/get_lead_detail. False (today's org-wide
    # visibility) until an org explicitly opts in, so no org's behavior
    # changes on deploy.
    strict_lead_scoping = Column(Boolean, nullable=False, default=False)

    # Country calling code (digits, no "+") used to read a bare local number
    # from a sheet, webhook or import, e.g. "1" for a US org. NULL = India
    # (91), the implicit default before this existed.
    default_country_code = Column(String(4), nullable=True)

    # Lead / client display-ID format (app/utils/lead_ids.py). NULL = derived
    # from the org name (VELVO-00001, VELVO-C-00001, 5 digits).
    lead_id_prefix = Column(String(20), nullable=True)
    client_id_prefix = Column(String(20), nullable=True)
    id_digits = Column(Integer, nullable=True)
    # Next sequence numbers. Claimed with UPDATE ... RETURNING, so two leads
    # created at the same moment can never get the same number.
    next_lead_number = Column(Integer, nullable=False, default=1, server_default="1")
    next_client_number = Column(Integer, nullable=False, default=1, server_default="1")

    # Founder-configurable alert thresholds (settings page → Alert Configuration).
    # JSON blob of {wastage_days, zombie_days, performance_gap, quality_floor};
    # nullable so existing orgs fall back to the engine's built-in defaults until
    # they set their own. Read by the insights/leakage engine in dashboard.py.
    alert_config = Column(JSON, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    users = relationship("User", back_populates="organization", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Organization(id='{self.id}', name='{self.name}')>"


class User(Base):
    """A person who can log in. `role` gates which portal(s) they can reach."""

    __tablename__ = "users"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)

    email = Column(String(255), nullable=False, unique=True, index=True)
    phone = Column(String(20), nullable=True, unique=True, index=True)
    hashed_password = Column(String(255), nullable=False)
    name = Column(String(255), nullable=False)
    role = Column(String(30), nullable=False, default="founder")  # founder / ad_manager / telecaller
    is_active = Column(Boolean, nullable=False, default=True)
    # True right after an invite/reset (temp password) until the user sets their
    # own password via POST /api/auth/change-password. False for register (the
    # founder already chose their own password at signup).
    must_reset_password = Column(Boolean, nullable=False, default=False)

    # FCM registration token for this user's device — one per user (the
    # telecaller app is single-device in practice; a fresh login/token refresh
    # simply overwrites it). Null until the app registers one. See
    # app/utils/push_notifications.py for how this gets used.
    fcm_token = Column(String(512), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    organization = relationship("Organization", back_populates="users")

    def __repr__(self):
        return f"<User(id='{self.id}', email='{self.email}', role='{self.role}')>"


class AudioCall(Base):
    """Model for storing audio call information."""

    __tablename__ = "audio_calls"

    call_id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=True, index=True)
    telecaller_id = Column(String(255), ForeignKey("users.id"), nullable=True, index=True)
    timestamp = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )
    transcript = Column(JSON, nullable=False)
    transcript_en = Column(JSON, nullable=True)  # once-persisted English translation ({turns:[...+content_translated], ...}); see app/utils/translation.py
    audio_file_url = Column(Text, nullable=False)
    processed_data = Column(JSON, nullable=True)
    # SHA-256 of the uploaded audio bytes — lets /upload detect a retry/double-tap
    # re-sending the exact same recording and return the existing call_id instead
    # of creating a duplicate Lead/AudioCall/ProcessingJob.
    content_hash = Column(String(64), nullable=True, index=True)
    # How this recording reached us: "app_call" (placed via the app's Call
    # button), "auto_detected_realtime" / "auto_detected_backfill" (a call the
    # telecaller made or took outside the app, matched to a lead by phone
    # number), or "manual_upload". Nullable: rows predating auto-detection have
    # no honest value to backfill, and a client that omits it still uploads fine.
    capture_source = Column(String(32), nullable=True, index=True)
    # The lead this call belongs to. Set on upload; older rows backfilled by
    # migration cc2v3w4x5y6z using the same call_id regex the read sites still
    # use (`contact_key_from_call_id`). Until every reader switches to this FK,
    # two different leads with the same name-slug share one contact_key — and
    # therefore one memory. String, not Integer: leads.id is a uuid string.
    # SET NULL, not CASCADE: a permanently deleted lead must not take its
    # calls, transcripts and analyses with it.
    lead_id = Column(
        String(255), ForeignKey("leads.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    # Two near-simultaneous uploads of the identical file (double-tap, or an
    # outbox retry racing a slow first attempt) used to both pass the
    # application-level "no existing hash" check in /upload and both create a
    # full row here — each dispatching its own paid transcribe+analyse
    # pipeline run. A NULL content_hash (rows predating the column, or a
    # client that failed to hash) is excluded from the constraint by Postgres
    # treating each NULL as distinct, same as the app-level check today.
    __table_args__ = (
        UniqueConstraint("org_id", "content_hash", name="uq_audio_calls_org_content_hash"),
        # Every list/aggregate in the founder dashboard is "this org, by date"
        # or "this org, this lead"; the single-column ix_audio_calls_org_id
        # leaves the second half as a sort/filter over the whole org.
        Index("ix_audio_calls_org_created_at", "org_id", "created_at"),
        Index("ix_audio_calls_org_lead_id", "org_id", "lead_id"),
    )

    # Relationships
    lead_analysis = relationship(
        "LeadAnalysis", back_populates="call", uselist=False, cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"<AudioCall(call_id='{self.call_id}', timestamp='{self.timestamp}')>"


class ProcessingJob(Base):
    """
    Durable record of the upload→transcribe→analyse→memory pipeline for one call.

    Persisted so a crash/restart/deploy never SILENTLY drops an in-flight call — the #1
    production risk the council flagged. Locally: stuck jobs are re-dispatched on startup.
    On AWS this table becomes the source of truth behind a real worker/queue (SQS/Celery),
    with no change to the rest of the code.
    """

    __tablename__ = "processing_jobs"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=True, index=True)
    call_id = Column(String(255), nullable=False, index=True)
    audio_path = Column(Text, nullable=True)
    stage = Column(String(20), default="queued")                 # queued/transcribe/analyse/memory/done
    status = Column(String(20), default="queued", index=True)    # queued/running/done/failed
    attempts = Column(Integer, default=0)
    max_attempts = Column(Integer, default=3)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    def __repr__(self):
        return f"<ProcessingJob(call_id='{self.call_id}', stage='{self.stage}', status='{self.status}')>"




class LeadAnalysis(Base):
    """Full post-call AI analysis: BANT, sentiment arc, intent tags, lead verdict, next action."""

    __tablename__ = "lead_analysis"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=True, index=True)
    call_id = Column(String(255), ForeignKey("audio_calls.call_id"), nullable=False, unique=True, index=True)

    # Core analysis outputs
    bant_score = Column(Float, nullable=True)
    bant_breakdown = Column(JSON, nullable=True)       # {budget, authority, need, timeline} each with score+reason
    lead_verdict = Column(String(20), nullable=True)   # Hot / Warm / Cold / Junk
    lead_verdict_reason = Column(Text, nullable=True)
    # Why the analyzer set status="not_relevant" (relevance filter) — previously
    # computed but discarded, so a not-relevant verdict was unexplainable later.
    relevance_reason = Column(Text, nullable=True)

    # Per-turn data
    sentiment_arc = Column(JSON, nullable=True)        # [{turn, role, score, label}]
    intent_tags = Column(JSON, nullable=True)          # [{turn, role, intent}]

    # Extracted entities
    entities = Column(JSON, nullable=True)             # {budget, authority, need, timeline, objections, ...}

    # Summary and action
    call_summary = Column(JSON, nullable=True)         # {headline, key_moments, objections_raised, commitments_made, overall_tone}
    key_points = Column(JSON, nullable=True)           # ["bullet 1", "bullet 2", ...]  (Figma AI Summary)
    next_steps = Column(JSON, nullable=True)           # [{step, text, action_type, action_label}]
    next_action = Column(JSON, nullable=True)          # {recommended_action, follow_up_script, channel, urgency}
    agent_debrief = Column(JSON, nullable=True)        # {strengths, improvements, 5 scores, total_score}

    # Status
    status = Column(String(20), default="pending", index=True)   # pending / processing / completed / not_relevant / failed
    error = Column(Text, nullable=True)

    # Typed projection of the JSON blobs above (Phase 4, migration hh7a8b9c0d1e)
    # so every dashboard aggregate can be a SQL aggregate over
    # `WHERE org_id = ? AND status = 'completed'`. Derived by
    # app.services.analysis.columns_from_payload and written alongside the
    # blobs on every persist; backfilled from the blobs once by the migration.
    # ALL of these are NULL on a failed analysis — a failure carries no score.
    from sqlalchemy import Numeric as _Numeric  # local: the class body is this phase's only edit here  # noqa: E402

    verdict = Column(String(20), nullable=True, index=True)          # = lead_verdict
    bant_total = Column(Integer, nullable=True)                      # = round(bant_score)
    budget_score = Column(Integer, nullable=True)                    # bant_breakdown.<axis>.score
    authority_score = Column(Integer, nullable=True)
    need_score = Column(Integer, nullable=True)
    timeline_score = Column(Integer, nullable=True)
    agent_total = Column(Integer, nullable=True)                     # agent_debrief.total_score
    opening_score = Column(Integer, nullable=True)                   # agent_debrief.<dim>_score
    discovery_score = Column(Integer, nullable=True)
    pitch_score = Column(Integer, nullable=True)
    objection_handling_score = Column(Integer, nullable=True)
    closing_score = Column(Integer, nullable=True)
    punctuality_score = Column(Integer, nullable=True)
    sentiment_mean = Column(Float, nullable=True)                    # mean of sentiment_arc[].score
    # Attribution, from the llm_generations ledger rows of the run that
    # produced this analysis (None when the ledger is off).
    model = Column(String(80), nullable=True)
    provider = Column(String(20), nullable=True)
    prompt_version = Column(String(20), nullable=True)
    rubric_version = Column(String(20), nullable=True)
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    cost_inr = Column(_Numeric(10, 4), nullable=True)
    latency_ms = Column(Integer, nullable=True)
    del _Numeric  # not a mapped attribute

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    # The dashboard aggregates read "this org's completed analyses".
    __table_args__ = (Index("ix_lead_analysis_org_status", "org_id", "status"),)

    call = relationship("AudioCall", back_populates="lead_analysis")

    def __repr__(self):
        return f"<LeadAnalysis(call_id='{self.call_id}', verdict='{self.lead_verdict}')>"


class Lead(Base):
    """
    Thin lead store so a saved lead appears in the inbox immediately (as 'New'),
    before any call is made. Enriched by AI once a call is analysed.

    BACKEND (Module 2) extends this with org_id, assigned_to, tags, notes, etc.
    `contact_key` is the join key to calls/memory (= phone in production; a name
    slug today to match the call_id convention).
    """

    __tablename__ = "leads"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=True, index=True)
    assigned_to = Column(String(255), ForeignKey("users.id"), nullable=True, index=True)

    # Provenance — who PUT this lead in the system, as distinct from
    # `assigned_to` above (who owns/works it). The two diverge whenever a
    # founder adds a lead and hands it to a telecaller, so `assigned_to` alone
    # could never answer "who added this?". `created_by_role` is a deliberate
    # snapshot rather than a join to User.role: a telecaller later promoted or
    # deactivated must not retroactively rewrite the history of leads they
    # added. NULL on both means "created before provenance was tracked" —
    # honest, unlike back-filling it from assigned_to.
    created_by = Column(String(255), ForeignKey("users.id"), nullable=True, index=True)
    created_by_role = Column(String(20), nullable=True)

    # Soft delete. A founder deleting a lead must not vaporise its calls,
    # transcripts, analysis or closed-won revenue — all of which key off
    # contact_key and would be orphaned by a row delete. Archiving hides the
    # lead everywhere while keeping that history joinable; a permanent delete
    # is still available as a separate, explicit API action.
    deleted_at = Column(DateTime(timezone=True), nullable=True, index=True)
    deleted_by = Column(String(255), ForeignKey("users.id"), nullable=True)
    # NOT globally unique: contact_key is only unique WITHIN an org (see
    # uq_leads_org_contact_key below). Two different orgs onboarding a lead with the
    # same contact_key (e.g. same phone/email-derived slug) must not collide.
    contact_key = Column(String(255), nullable=False, index=True)
    name = Column(String(255), nullable=True)
    phone = Column(String(40), nullable=True, index=True)
    reason = Column(Text, nullable=True)
    source = Column(String(50), nullable=True)
    status = Column(String(30), default="new")  # new/contacted/qualified/converted/lost
    pipeline_stage = Column(String(30), nullable=False, default="New", index=True)
    # kanban board position: New/Assigned/Contacted/Interested/Proposal Sent/
    # Negotiation/Closed Won/Closed Lost/Junk — distinct from `status` above,
    # which is the coarser AI-derived verdict category used by dedupe/inbox.

    # Revenue — set when a founder/telecaller moves a lead to "Closed Won" (see
    # the kanban stage-update endpoint). closed_at is cleared if the lead is
    # ever moved out of Closed Won again, so revenue reports never double-count
    # a lead that was reopened and hasn't re-closed.
    deal_value = Column(Integer, nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True, index=True)
    # Discount/margin tracking (PRD Layer 4-C) — list_price is the pre-discount
    # price; deal_value above is what actually closed. Margin = list_price -
    # deal_value. Both nullable: most closed deals won't have these until the
    # telecaller app starts collecting them at Closed Won.
    discount_pct = Column(Float, nullable=True)
    list_price = Column(Integer, nullable=True)

    # When this lead became a CUSTOMER — deliberately separate from both
    # `pipeline_stage` and `closed_at` above.
    #
    # Not a 10th kanban stage: every revenue/goal/leakage/zombie query in
    # dashboard.py tests `pipeline_stage == "Closed Won"`, so a lead parked in
    # a "Client" stage would silently drop out of revenue reporting.
    #
    # Not closed_at either: that tracks a won DEAL and is deliberately CLEARED
    # when a lead is reopened, so revenue can't double-count. Being a customer
    # isn't undone by reopening a deal — so moving out of Closed Won leaves
    # this alone. Only an explicit un-mark clears it.
    #
    # NULL = not a client. Set automatically on the first move into Closed Won,
    # or by hand from either app.
    client_since = Column(DateTime(timezone=True), nullable=True, index=True)
    # Per-org sequence numbers behind the display IDs (VELVO-00001 /
    # VELVO-C-00001). Allocated once by the hooks at the bottom of this file
    # and never reused; the client number is given the first time a lead
    # becomes a client and kept even if that is later undone.
    lead_number = Column(Integer, nullable=True)
    client_number = Column(Integer, nullable=True)

    # When this lead was last ASSIGNED to its current owner. Deliberately not
    # `updated_at`: that moves on every edit, enrichment, stage change and
    # analysis write, so it can never answer "how long has this sat unworked?"
    # — the question the speed-to-lead SLA and the re-churn sweep both ask.
    # NULL means "assigned before this column existed" (the migration backfills
    # from created_at) or "never assigned".
    assigned_at = Column(DateTime(timezone=True), nullable=True, index=True)

    # Ad-platform click identifiers captured at ingest: {lead_id, fbclid,
    # gclid, gbraid, wbraid}. Nothing reads this yet — it exists because an
    # offline conversion upload must say WHICH CLICK converted, and these
    # identifiers only ever exist at the moment of capture. Capturing them
    # late is impossible, so they are stored from the first inbound lead even
    # though the feature that consumes them ships a phase later.
    ad_click_ids = Column(JSON, nullable=True)

    # Do-not-disturb. A DND lead stays VISIBLE — hiding it invites someone to
    # re-add the same number from another source and call it anyway — but is
    # never served by the calling queue, and the UI says why. Survives
    # re-capture: a fresh enquiry for a DND number does not clear this.
    dnd = Column(Boolean, nullable=False, default=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("org_id", "contact_key", name="uq_leads_org_contact_key"),
        Index("ix_leads_org_pipeline_stage", "org_id", "pipeline_stage"),
        Index("ix_leads_org_assigned_to", "org_id", "assigned_to"),
    )

    def __repr__(self):
        return f"<Lead(contact_key='{self.contact_key}', name='{self.name}', status='{self.status}')>"


class MemoryBubble(Base):
    """
    Per-contact cumulative memory — the LeadPilot moat.

    Keyed by `contact_key` (phone number in production; a name-slug today).
    Rebuilt every time a new call for this contact finishes lead analysis.
    """

    __tablename__ = "memory_bubbles"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=True, index=True)
    # NOT globally unique: contact_key is only unique WITHIN an org (see
    # uq_memory_bubbles_org_contact_key below) — same reasoning as Lead.contact_key.
    # Two different orgs whose contacts happen to derive the same contact_key
    # (e.g. same phone/name slug) must not collide.
    contact_key = Column(String(255), nullable=False, index=True)  # phone in prod

    total_calls = Column(Integer, default=0)
    last_call_id = Column(String(255), nullable=True)
    last_call_at = Column(DateTime(timezone=True), nullable=True)

    facts = Column(JSON, nullable=True)               # [{category, text, call_index, confidence}]
    cumulative_bant = Column(JSON, nullable=True)     # {budget, authority, need, timeline}
    running_verdict = Column(String(20), nullable=True)   # Hot/Warm/Cold/Junk
    sentiment_trend = Column(String(20), nullable=True)   # improving/declining/flat/mixed
    open_objections = Column(JSON, nullable=True)
    pending_commitments = Column(JSON, nullable=True)
    next_call_strategy = Column(Text, nullable=True)
    headline = Column(Text, nullable=True)

    # Pre-Call screen brief — opening line/key points/script steps/objection
    # responses/checklist, generated from the org KB + the facts above (see
    # app/utils/precall_brief.py). Cached here (not regenerated every screen
    # open). pre_call_brief_total_calls snapshots total_calls as of generation
    # so get_lead_detail can tell it's stale (a new call landed since) without
    # relying on updated_at ordering, which the same commit that writes the
    # brief would otherwise also bump.
    pre_call_brief = Column(JSON, nullable=True)
    pre_call_brief_generated_at = Column(DateTime(timezone=True), nullable=True)
    pre_call_brief_total_calls = Column(Integer, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("org_id", "contact_key", name="uq_memory_bubbles_org_contact_key"),)

    def __repr__(self):
        return f"<MemoryBubble(contact_key='{self.contact_key}', calls={self.total_calls})>"


class Attendance(Base):
    """Telecaller check-in/check-out attendance — timestamp only (no geolocation, no
    photo; that's an explicit product decision). One row per user per calendar day."""

    __tablename__ = "attendance"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    user_id = Column(String(255), ForeignKey("users.id"), nullable=False, index=True)
    date = Column(Date, nullable=False, index=True)
    check_in_at = Column(DateTime(timezone=True), nullable=True)
    check_out_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("user_id", "date", name="uq_attendance_user_date"),)

    def __repr__(self):
        return f"<Attendance(user_id='{self.user_id}', date='{self.date}')>"


class FollowUp(Base):
    """A scheduled follow-up on a lead (call/WhatsApp/email), logged by the
    telecaller app. Feeds the PRD's 'missed follow-up rate' leakage metric —
    previously this data only ever lived in on-device SharedPreferences."""

    __tablename__ = "follow_ups"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=True, index=True)
    telecaller_id = Column(String(255), ForeignKey("users.id"), nullable=False, index=True)
    note = Column(Text, nullable=True)
    due_at = Column(DateTime(timezone=True), nullable=False, index=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (Index("ix_follow_ups_org_due_at", "org_id", "due_at"),)

    def __repr__(self):
        return f"<FollowUp(id='{self.id}', due_at='{self.due_at}')>"


class CallLog(Base):
    """One entry per raw phone call from the telecaller's device call log —
    every inbound/outbound/missed call, synced from the phone's native dialer
    history, not just calls placed through this app's own Call button.

    Deliberately separate from AudioCall: most call-log entries never get a
    recording or AI analysis (personal calls, missed calls, calls to numbers
    that aren't leads yet) — AudioCall models "a call that was recorded and
    analyzed", this models "a call that happened", and `audio_call_id` links
    the two when both exist for the same call.
    """

    __tablename__ = "call_logs"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    telecaller_id = Column(String(255), ForeignKey("users.id"), nullable=False, index=True)
    phone = Column(String(40), nullable=False, index=True)
    # "inbound" | "outbound" | "missed" — missed is its own bucket (an unanswered
    # inbound call) since a 0-duration "call" reads very differently from one
    # that connected.
    direction = Column(String(20), nullable=False)
    duration_seconds = Column(Integer, nullable=False, default=0)
    called_at = Column(DateTime(timezone=True), nullable=False, index=True)
    # The device-native call-log row id (Android CallLog.Calls._ID), scoped per
    # telecaller — lets a re-sync (app relaunch, retry) upsert idempotently
    # instead of duplicating the same call. Nullable so a manually-created
    # entry (no device source) is still representable.
    device_call_id = Column(String(128), nullable=True, index=True)
    audio_call_id = Column(String(255), ForeignKey("audio_calls.call_id"), nullable=True, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=True, index=True)

    # One-tap outcome the telecaller picked when the call ended:
    # no_answer / busy / switched_off / wrong_number / call_back / connected.
    # NULLABLE and never back-filled: the overwhelming majority of existing
    # rows predate the concept, and inventing a disposition for them would be
    # a guess dressed as data. NULL honestly means "nobody said".
    disposition = Column(String(30), nullable=True, index=True)
    disposition_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "telecaller_id", "device_call_id", name="uq_call_logs_telecaller_device_call"
        ),
        Index("ix_call_logs_org_telecaller_called_at", "org_id", "telecaller_id", "called_at"),
    )

    def __repr__(self):
        return f"<CallLog(id='{self.id}', phone='{self.phone}', direction='{self.direction}')>"


class LeadStageChange(Base):
    """Audit trail for every pipeline-stage move — logged for forward moves
    too (note optional there), but a backward move (see
    dashboard._apply_stage_update) is rejected unless it carries a note, so
    'why was this lead reopened / moved back' is always answerable here."""

    __tablename__ = "lead_stage_changes"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=False, index=True)
    telecaller_id = Column(String(255), ForeignKey("users.id"), nullable=True, index=True)
    from_stage = Column(String(50), nullable=False)
    to_stage = Column(String(50), nullable=False)
    note = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self):
        return f"<LeadStageChange(lead_id='{self.lead_id}', {self.from_stage!r}->{self.to_stage!r})>"


class Notification(Base):
    """Persistent founder-facing activity notification.

    Notifications are org-scoped rather than user-scoped because a founder
    dashboard is an organisation control room: every founder/admin sees the
    same lead and telecaller events, while read state stays per notification
    until per-user preferences are needed.
    """

    __tablename__ = "notifications"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    type = Column(String(50), nullable=False, index=True)
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    severity = Column(String(20), nullable=False, default="info")
    entity_type = Column(String(50), nullable=True)
    entity_id = Column(String(255), nullable=True)
    actor_name = Column(String(255), nullable=True)
    read_at = Column(DateTime(timezone=True), nullable=True)
    # Escalations only: when the breach was closed, and by whom if a person
    # closed it. Separate from read_at so "mark all read" closes nothing.
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolved_by = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)

    __table_args__ = (Index("ix_notifications_org_type_resolved", "org_id", "type", "resolved_at"),)

    def __repr__(self):
        return f"<Notification(type='{self.type}', title='{self.title}')>"


class CaptureTelemetry(Base):
    """One row per on-device call-recording capture attempt (found /
    not-found / permission-denied / etc.), tagged with the device that made
    it — so failure rate can be broken down by manufacturer/model.

    On-device capture (see call_recording_service.dart) scans the phone's own
    dialer folder for a recording; there is no cloud-telephony fallback yet,
    and the team previously had zero production data on how often that scan
    fails or on which OEMs, which blocks prioritizing a cloud-telephony fix.
    This table is that missing signal — deliberately minimal (no PII beyond
    coarse device identifiers already surfaced by the OS, no call content).
    """

    __tablename__ = "capture_telemetry"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    # Nullable: a capture attempt could in principle be reported before full
    # session state is available; the org is what matters for aggregation.
    telecaller_id = Column(String(255), ForeignKey("users.id"), nullable=True, index=True)
    # "found" | "not_found" | "permission_denied" | "permission_blocked" |
    # "unsupported" | "error" — mirrors CaptureStatus in call_capture.dart.
    outcome = Column(String(30), nullable=False, index=True)
    device_manufacturer = Column(String(100), nullable=True, index=True)
    device_model = Column(String(150), nullable=True)
    os_version = Column(String(50), nullable=True)
    # "auto" = a real capture attempt after a call; "diagnostic" = the user ran
    # the in-app Recording Check by hand. Kept apart so a support session
    # re-running the check ten times can't distort the real-world failure rate
    # that capture-stats reports.
    source = Column(String(20), nullable=False, server_default="auto", index=True)
    # Android API level (24, 33, 35…). The OS *name* isn't enough to reason
    # about the storage-permission model: the rules change at 29/30/33, and
    # "which API level does this fail from" is exactly the question the
    # sideloaded-app All-files-access restriction poses.
    sdk_int = Column(Integer, nullable=True, index=True)
    # What storage access the app actually ended up with: "all_files"
    # (MANAGE_EXTERNAL_STORAGE) | "media_audio" (READ_MEDIA_AUDIO) |
    # "legacy" (READ_EXTERNAL_STORAGE) | "none". A scan that finds nothing
    # means something completely different at each level.
    access_level = Column(String(20), nullable=True, index=True)
    # Free-form diagnostic snapshot (folders probed + whether each existed /
    # was readable / held audio, permission states, counts). Deliberately
    # carries NO filenames — OEM dialers put the contact's name and number in
    # them, and this table is documented as PII-free.
    details = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)

    def __repr__(self):
        return f"<CaptureTelemetry(outcome='{self.outcome}', device='{self.device_manufacturer} {self.device_model}')>"



class OrgService(Base):
    """One treatment an org offers — "Hair PRP", "Botox", "Laser Hair Removal".

    LeadPilot's orgs are clinics, so what a client received after converting is
    the thing the founder actually wants to report on. Free-text service names
    would make "Hair PRP", "hair prp" and "PRP hair" three different rows and
    make that reporting impossible, so visits pick from this list instead.
    """

    __tablename__ = "org_services"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)

    name = Column(String(160), nullable=False)
    # The usual price. Overridable per visit — clinics discount, bundle and
    # run offers constantly, so this is a default, never the truth about what
    # someone actually paid (that lives on ClientVisit.amount).
    default_price = Column(Integer, nullable=True)
    # "Hair" / "Skin" / "Beauty" — free-form grouping for the picker.
    category = Column(String(60), nullable=True)

    # Retire rather than delete: a discontinued treatment must not vanish from
    # the visits that recorded it. Same reasoning as Lead's soft delete.
    is_active = Column(Boolean, nullable=False, default=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_org_services_org_name"),)

    def __repr__(self):
        return f"<OrgService(name='{self.name}', org_id='{self.org_id}')>"


class ClientVisit(Base):
    """One appointment a CLIENT actually attended.

    Keyed to a Lead, not a separate client entity: a client IS a lead with
    `client_since` set (see Lead.client_since), and splitting them would strand
    the phone number, call history, memory bubble and recordings on the other
    record.
    """

    __tablename__ = "client_visits"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=False, index=True)

    # scheduled | confirmed | attended | no_show | cancelled.
    #
    # This table used to mean exactly one thing: "a visit that happened, and
    # was paid for". Booking now lives here too, which means every reader that
    # sums money or asks "when were they last in" MUST filter to 'attended' —
    # see app/services/leads_board.py's money-per-lead query. An unfiltered
    # scheduled visit would both inflate lifetime_value and push last_visit_at
    # into the FUTURE, which silences the recall engine for that client.
    #
    # Defaulted to 'attended' and backfilled as 'attended' precisely so the
    # legacy meaning of every existing row is preserved exactly.
    status = Column(String(20), nullable=False, default="attended", index=True)

    # When the visit is BOOKED for. NULL for rows created the old way (logged
    # after the fact). `visited_at` remains the record of when it actually
    # happened, so a visit booked for Tuesday and attended on Wednesday tells
    # the truth about both.
    scheduled_at = Column(DateTime(timezone=True), nullable=True, index=True)

    # R14 reminder bookkeeping. Each is claimed in the same UPDATE that picks
    # the row, so a reminder fires once even across overlapping beat runs.
    reminder_24h_sent_at = Column(DateTime(timezone=True), nullable=True)
    reminder_2h_sent_at = Column(DateTime(timezone=True), nullable=True)

    # For an attended visit: when it happened. For a booking: equal to
    # scheduled_at until the outcome is logged (the column is NOT NULL and
    # predates bookings). Never read it without filtering on `status`.
    visited_at = Column(DateTime(timezone=True), nullable=False, index=True)
    # What they ACTUALLY paid, which routinely isn't the sum of the list prices
    # — packages, discounts, part payments. Nullable: a consultation or a
    # follow-up within a package may cost nothing.
    amount = Column(Integer, nullable=True)
    notes = Column(Text, nullable=True)

    created_by = Column(String(255), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    services = relationship(
        "ClientVisitService", back_populates="visit", cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"<ClientVisit(lead_id='{self.lead_id}', visited_at='{self.visited_at}')>"


class ClientPackage(Base):
    """A prepaid block of sessions a client bought — "6 PRP sessions for
    ₹40,000", which clinics sell constantly and which does not fit one visit.

    The money is recorded ONCE here, at purchase. Each later session is a visit
    line item pointing back at this row with no price, so the client's lifetime
    value counts the ₹40,000 a single time instead of either six times or not
    at all — and "how many sessions are left?", the question reception actually
    gets asked, is answerable.
    """

    __tablename__ = "client_packages"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=False, index=True)

    # Which treatment the sessions are for. Snapshot name for the same reason
    # ClientVisitService does it: renaming the service later must not rewrite
    # what was sold.
    service_id = Column(String(255), ForeignKey("org_services.id"), nullable=True, index=True)
    service_name = Column(String(160), nullable=False)

    total_sessions = Column(Integer, nullable=False)
    amount = Column(Integer, nullable=True)
    purchased_at = Column(DateTime(timezone=True), nullable=False, index=True)
    notes = Column(Text, nullable=True)

    created_by = Column(String(255), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    def __repr__(self):
        return f"<ClientPackage(lead_id='{self.lead_id}', service='{self.service_name}', sessions={self.total_sessions})>"


class ClientVisitService(Base):
    """A line item on a visit: one treatment given, at the price charged."""

    __tablename__ = "client_visit_services"

    id = Column(String(255), primary_key=True, index=True)
    visit_id = Column(String(255), ForeignKey("client_visits.id"), nullable=False, index=True)
    # Nullable so a service retired (or hard-deleted in some future cleanup)
    # doesn't take the visit's history with it.
    service_id = Column(String(255), ForeignKey("org_services.id"), nullable=True, index=True)

    # A deliberate SNAPSHOT, not a join. Renaming "Botox" to "Botox (Forehead)"
    # next year must not silently rewrite what last year's visits say was done
    # — same reasoning as Lead.created_by_role.
    service_name = Column(String(160), nullable=False)
    price = Column(Integer, nullable=True)

    # Set when this session was drawn from a prepaid package rather than paid
    # for on the day. Sessions used = the count of line items pointing here, so
    # a deleted visit correctly gives the session back.
    package_id = Column(String(255), ForeignKey("client_packages.id"), nullable=True, index=True)

    visit = relationship("ClientVisit", back_populates="services")

    def __repr__(self):
        return f"<ClientVisitService(name='{self.service_name}', visit_id='{self.visit_id}')>"


# ---------------------------------------------------------------------------
# Lead capture, routing and consent  (PRD_P0_PARITY R1-R5, R24a)
# ---------------------------------------------------------------------------


class LeadSource(Base):
    """One configured inbound channel for an org — a webhook, a spreadsheet,
    an ad platform, a portal.

    Every source, without exception, funnels into `create_lead_row()`. That is
    a deliberate constraint rather than an implementation detail: dedupe,
    round-robin assignment, provenance and notification all live there, so a
    source that wrote leads directly would silently bypass every one of them.
    """

    __tablename__ = "lead_sources"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)

    # 'webhook' | 'google_sheets' | 'meta_lead_ads' | 'google_lead_forms' |
    # 'indiamart' | 'justdial' | '99acres' | 'magicbricks' | 'housing'
    kind = Column(String(40), nullable=False)
    label = Column(String(160), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)

    config = Column(JSON, nullable=True)      # per-adapter: page id, sheet id, credentials
    # Inbound webhook secret, stored HASHED. A source token is a credential:
    # anyone holding it can create leads in this org.
    secret_hash = Column(String(255), nullable=True)
    # Public, non-secret identifier that appears in the ingest URL.
    ingest_token = Column(String(64), nullable=True, unique=True, index=True)

    # {source field: lead field}. Seeded from the CSV importer's header
    # aliases so a founder rarely has to map anything by hand.
    field_map = Column(JSON, nullable=True)

    # Observability the founder can actually act on. A source that quietly
    # stopped delivering is the single worst failure mode here — it looks
    # exactly like "business is slow".
    last_sync_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    last_error_at = Column(DateTime(timezone=True), nullable=True)
    # Watermark for pull-based adapters (Sheets row cursor, portal page token).
    sync_cursor = Column(String(255), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (Index("ix_lead_sources_org_kind", "org_id", "kind"),)

    def __repr__(self):
        return f"<LeadSource(kind='{self.kind}', label='{self.label}', enabled={self.enabled})>"


class LeadEnquiry(Base):
    """One inbound enquiry attached to a lead — including the 2nd, 3rd and 9th
    time the same person fills in a form.

    Why a child table and not a counter on the lead: a re-enquiry carries its
    own source, its own timestamp and its own payload. "Came from Meta in
    March, then from the website in September" is the answer a founder wants,
    and a counter cannot give it. `payload` is also the stored evidence of how
    the person was obtained, which is what makes lawful basis answerable
    rather than assumed.
    """

    __tablename__ = "lead_enquiries"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=False, index=True)
    source_id = Column(String(255), ForeignKey("lead_sources.id"), nullable=True, index=True)

    source = Column(String(50), nullable=True)     # snapshot; survives source deletion
    received_at = Column(DateTime(timezone=True), nullable=False, index=True)
    payload = Column(JSON, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (Index("ix_lead_enquiries_lead_received", "lead_id", "received_at"),)

    def __repr__(self):
        return f"<LeadEnquiry(lead_id='{self.lead_id}', source='{self.source}')>"


class AutomationRule(Base):
    """One ordered match-then-act rule. Serves BOTH lead assignment and the
    founder's preset automations.

    Named `automation_rules`, not `assignment_rules`, deliberately: the spec
    requires assignment and automation to share one evaluator, and a table
    called "assignment" that also sends notifications would mislead every
    future reader. Assignment is simply the rule whose trigger is
    `lead_created` and whose action is `assign`.

    Building a second rule engine beside this one is the documented way to end
    up with two half-working rule systems that disagree.
    """

    __tablename__ = "automation_rules"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)

    name = Column(String(160), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    # First match wins, so order is semantics, not presentation.
    position = Column(Integer, nullable=False, default=0)

    # 'lead_created' | 'verdict_set' | 'stage_changed' | 'disposition_logged' |
    # 're_enquiry' | 'sla_breached'
    trigger = Column(String(40), nullable=False, default="lead_created")
    # ANDed conditions: {source, language, service, value_min, value_max, ...}
    match = Column(JSON, nullable=True)
    # {type: assign|notify|prepare_whatsapp|schedule_follow_up|tag, ...}
    #
    # NOTE `prepare_whatsapp`, never `send_whatsapp`. On the current transport
    # a rule can only PREPARE a message for a one-tap send; naming it "send"
    # would have founders believing messages go out on their own.
    action = Column(JSON, nullable=False)

    # Guards evaluated before the action: {working_hours: {...},
    # require_checked_in: bool, timezone: str}
    guards = Column(JSON, nullable=True)

    created_by = Column(String(255), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_automation_rules_org_trigger_position", "org_id", "trigger", "position"),
    )

    def __repr__(self):
        return f"<AutomationRule(name='{self.name}', trigger='{self.trigger}', enabled={self.enabled})>"


class LeadAssignmentChange(Base):
    """Audit trail for ownership, mirroring what LeadStageChange does for the
    pipeline.

    Without this, a re-churn is indistinguishable from a founder reassigning by
    hand, and "why is this lead suddenly mine?" has no answer. `reason` is what
    makes an automated reassignment defensible to the telecaller who lost the
    lead.
    """

    __tablename__ = "lead_assignment_changes"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=False, index=True)

    from_user_id = Column(String(255), ForeignKey("users.id"), nullable=True)
    to_user_id = Column(String(255), ForeignKey("users.id"), nullable=True)
    # 'rule' | 'rechurn' | 'manual' | 'pool_retry' | 'self'
    reason = Column(String(30), nullable=False)
    rule_id = Column(String(255), ForeignKey("automation_rules.id"), nullable=True)
    note = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (Index("ix_lead_assignment_changes_lead_created", "lead_id", "created_at"),)

    def __repr__(self):
        return f"<LeadAssignmentChange(lead_id='{self.lead_id}', reason='{self.reason}')>"


class OrgDndEntry(Base):
    """A number this org must not call, keyed on the same normalised phone form
    used for lead contact_key so a DND match cannot be defeated by formatting.

    Kept org-scoped rather than global: a DND request is made to a business,
    not to the platform, and one org's suppression list is not another's.
    """

    __tablename__ = "org_dnd_entries"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)

    phone = Column(String(40), nullable=False, index=True)
    reason = Column(String(160), nullable=True)
    source = Column(String(40), nullable=True)     # 'manual' | 'request' | 'import'

    created_by = Column(String(255), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("org_id", "phone", name="uq_org_dnd_org_phone"),)

    def __repr__(self):
        return f"<OrgDndEntry(org_id='{self.org_id}', phone='{self.phone}')>"


# ---------------------------------------------------------------------------
# Outbound touchpoints and file sharing  (R8, R13)
# ---------------------------------------------------------------------------


class WhatsappTemplate(Base):
    """A reusable message body the telecaller can fire in one tap.

    On the current transport this builds a wa.me deep link — WhatsApp opens
    pre-filled and the human presses send. That is why nothing here models
    approval status or delivery: neither exists without a Business API
    provider, and modelling them would imply guarantees we cannot make.
    """

    __tablename__ = "whatsapp_templates"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)

    name = Column(String(160), nullable=False)
    body = Column(Text, nullable=False)            # supports {{lead_name}} style placeholders
    attachment_url = Column(Text, nullable=True)
    position = Column(Integer, nullable=False, default=0)
    archived_at = Column(DateTime(timezone=True), nullable=True)

    created_by = Column(String(255), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    def __repr__(self):
        return f"<WhatsappTemplate(name='{self.name}')>"


class LeadTouchpoint(Base):
    """A non-call interaction with a lead, for the unified timeline.

    `kind='whatsapp_shared'` is named for exactly what we know: the telecaller
    opened WhatsApp with this message prepared. We do NOT know they pressed
    send, and there is no delivery or read receipt on this transport. Anything
    surfacing this count must say "Shared" — calling it "Sent" or "Delivered"
    turns an honest number into a false one.
    """

    __tablename__ = "lead_touchpoints"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=False, index=True)
    user_id = Column(String(255), ForeignKey("users.id"), nullable=True, index=True)

    # 'whatsapp_shared' | 'sms_shared' | 'file_shared' | 'file_opened' | 'note'
    kind = Column(String(40), nullable=False)
    channel = Column(String(20), nullable=True)
    summary = Column(Text, nullable=True)
    extra = Column(JSON, nullable=True)
    occurred_at = Column(DateTime(timezone=True), nullable=False, index=True)

    template_id = Column(String(255), ForeignKey("whatsapp_templates.id"), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (Index("ix_lead_touchpoints_lead_occurred", "lead_id", "occurred_at"),)

    def __repr__(self):
        return f"<LeadTouchpoint(lead_id='{self.lead_id}', kind='{self.kind}')>"


class OrgFile(Base):
    """A brochure, price list or location pin an org shares with prospects."""

    __tablename__ = "org_files"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)

    label = Column(String(160), nullable=False)
    kind = Column(String(40), nullable=True)       # 'brochure' | 'price_list' | 'location' | ...
    url = Column(Text, nullable=False)
    archived_at = Column(DateTime(timezone=True), nullable=True)

    created_by = Column(String(255), ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    def __repr__(self):
        return f"<OrgFile(label='{self.label}', kind='{self.kind}')>"


class FileShare(Base):
    """One file sent to one lead, with its own token.

    A token per share — never per file — is what makes "Ravi opened the
    brochure" attributable. A shared token would only ever tell us that
    somebody, somewhere, opened something.

    Note the asymmetry this table records honestly: the SEND is untracked (the
    human presses send inside WhatsApp), but the OPEN is fully tracked, because
    the link is ours.
    """

    __tablename__ = "file_shares"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=False, index=True)
    file_id = Column(String(255), ForeignKey("org_files.id"), nullable=False, index=True)
    telecaller_id = Column(String(255), ForeignKey("users.id"), nullable=True, index=True)

    token = Column(String(64), nullable=False, unique=True, index=True)
    shared_at = Column(DateTime(timezone=True), nullable=False, index=True)
    first_opened_at = Column(DateTime(timezone=True), nullable=True)
    last_opened_at = Column(DateTime(timezone=True), nullable=True)
    open_count = Column(Integer, nullable=False, default=0)
    revoked_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self):
        return f"<FileShare(lead_id='{self.lead_id}', file_id='{self.file_id}', opens={self.open_count})>"


# ---------------------------------------------------------------------------
# Ad spend and conversion attribution  (R16, R17)
# ---------------------------------------------------------------------------


class CampaignSpend(Base):
    """What an org spent on a source over a period.

    Entered by hand today and read through a SpendSource interface, so an API
    adapter can replace manual entry later without touching a single line of
    the ROI arithmetic. Audit-stamped because a cost-per-acquisition figure is
    only as trustworthy as the provenance of its denominator.
    """

    __tablename__ = "campaign_spend"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)

    source = Column(String(50), nullable=False, index=True)     # matches Lead.source
    campaign_label = Column(String(160), nullable=True)
    period_start = Column(Date, nullable=False, index=True)
    period_end = Column(Date, nullable=False)
    amount = Column(Integer, nullable=False)
    currency = Column(String(8), nullable=False, default="INR")
    entered_by = Column(String(255), ForeignKey("users.id"), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (Index("ix_campaign_spend_org_source_period", "org_id", "source", "period_start"),)

    def __repr__(self):
        return f"<CampaignSpend(source='{self.source}', amount={self.amount})>"


class ConversionUpload(Base):
    """One attempt to report a closed-won lead back to an ad platform.

    A row per (lead, platform) rather than a flag on the lead, because the two
    platforms succeed and fail independently, and because an upload needs its
    own retry state.

    `payload_hash` is what makes this idempotent: reopening and re-closing a
    lead must never double-report a conversion. `matched_by` records whether we
    had a real click id or fell back to hashed contact data, which is the
    difference between good attribution and approximate attribution — and the
    founder deserves to know which they are looking at.

    No plaintext PII is ever stored here or sent: contact data is SHA-256
    hashed after normalisation.
    """

    __tablename__ = "conversion_uploads"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    lead_id = Column(String(255), ForeignKey("leads.id"), nullable=False, index=True)

    platform = Column(String(20), nullable=False)               # 'meta' | 'google'
    status = Column(String(20), nullable=False, default="pending")  # pending/sent/failed/skipped
    matched_by = Column(String(20), nullable=True)              # 'click_id' | 'hashed_contact'
    skip_reason = Column(String(60), nullable=True)             # 'dnd' | 'no_basis' | 'disabled'

    attempt_count = Column(Integer, nullable=False, default=0)
    payload_hash = Column(String(64), nullable=True, index=True)
    last_error = Column(Text, nullable=True)
    uploaded_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("lead_id", "platform", "payload_hash", name="uq_conversion_lead_platform_payload"),
    )

    def __repr__(self):
        return f"<ConversionUpload(lead_id='{self.lead_id}', platform='{self.platform}', status='{self.status}')>"



from app.models_llm import LlmGeneration  # noqa: E402,F401

from app.models_auth import RefreshToken  # noqa: E402,F401
from app.models_facts import LeadFact  # noqa: E402,F401


class AdPlatformConnection(Base):
    """An org's link to one ad platform, for R17 conversion uploads.

    `enabled` is the founder's per-platform off switch, and the upload queue
    reads it (not just the UI). `config` holds non-secret identifiers (Meta
    dataset/pixel id; Google customer id and conversion action). The access
    token lives only in `secret_encrypted`, Fernet-encrypted with
    INTEGRATION_SECRET_KEY, and is never returned by any API.
    """

    __tablename__ = "ad_platform_connections"

    id = Column(String(255), primary_key=True, index=True)
    org_id = Column(String(255), ForeignKey("organizations.id"), nullable=False, index=True)
    platform = Column(String(20), nullable=False)               # 'meta' | 'google'
    enabled = Column(Boolean, nullable=False, default=False)
    config = Column(JSON, nullable=True)
    secret_encrypted = Column(Text, nullable=True)
    updated_by = Column(String(255), ForeignKey("users.id"), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (UniqueConstraint("org_id", "platform", name="uq_ad_platform_connections_org_platform"),)

    def __repr__(self):
        return f"<AdPlatformConnection(org_id='{self.org_id}', platform='{self.platform}', enabled={self.enabled})>"


# ---------------------------------------------------------------------------
# Lead.assigned_at bookkeeping
# ---------------------------------------------------------------------------
#
# R4 (re-churn), R5 (speed-to-lead escalation) and R16 (speed-to-lead report)
# all measure from `assigned_at`, but only the automation engine stamped it.
# Leads created by hand, imported from CSV, created from a call, revived, or
# reassigned by a founder carried an owner and a NULL `assigned_at`, so they
# were invisible to the speed-to-lead report and fell back to `created_at`
# in the sweeps. Stamping it here, on the attribute, covers every path.

from sqlalchemy import event as _sa_event  # noqa: E402
from sqlalchemy.orm.base import NO_VALUE as _NO_VALUE  # noqa: E402


def _stamp_assigned_at(target, value, oldvalue, initiator):
    if value == oldvalue:
        return
    if value is None:
        target.assigned_at = None
        return
    # A brand-new row given an explicit assigned_at (backfills, tests,
    # automation) keeps it.
    if oldvalue in (None, _NO_VALUE) and target.__dict__.get("assigned_at") is not None:
        return
    from datetime import datetime as _dt, timezone as _tz

    target.assigned_at = _dt.now(_tz.utc)


_sa_event.listen(Lead.assigned_to, "set", _stamp_assigned_at, active_history=True)


# ---------------------------------------------------------------------------
# Lead / client number allocation
# ---------------------------------------------------------------------------

from sqlalchemy import update as _sa_update  # noqa: E402


def _claim_number(connection, org_id: str, column_name: str):
    table = Organization.__table__
    col = table.c[column_name]
    claimed = connection.execute(
        _sa_update(table).where(table.c.id == org_id).values({column_name: col + 1}).returning(col)
    ).scalar()
    return None if claimed is None else claimed - 1


def _allocate_numbers(mapper, connection, target):
    if not target.org_id:
        return
    if target.lead_number is None:
        target.lead_number = _claim_number(connection, target.org_id, "next_lead_number")
    if target.client_since is not None and target.client_number is None:
        target.client_number = _claim_number(connection, target.org_id, "next_client_number")


_sa_event.listen(Lead, "before_insert", _allocate_numbers)
_sa_event.listen(Lead, "before_update", _allocate_numbers)
