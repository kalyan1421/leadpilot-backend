"""The fact ledger: append-only rows with provenance, simple supersession, and
the memory bubble built from it (narrative-only model call)."""

import uuid

import app.utils.sarvam as sarvam
from app.ai import facts_ledger
from app.ai.extract import AxisFact, CallFacts, Commitment, Narrative, Objection
from app.models import AudioCall, Lead, Organization
from app.models_facts import LeadFact
from app.utils import memory_bubble
from app.utils.memory_bubble import build_memory_bubble


def _org(db):
    org = Organization(id=str(uuid.uuid4()), name="Clinic", slug=f"clinic-{uuid.uuid4().hex[:8]}")
    db.add(org)
    db.flush()
    return org


def _lead(db, org_id):
    lead = Lead(id=str(uuid.uuid4()), org_id=org_id, contact_key="9876543210", name="Ravi")
    db.add(lead)
    db.flush()
    return lead


def _call(db, org_id, call_id, lead_id):
    call = AudioCall(call_id=call_id, org_id=org_id, lead_id=lead_id,
                     transcript={"turns": []}, audio_file_url="local://x")
    db.add(call)
    db.flush()
    return call


def _facts(budget="2 lakh", strength="explicit", objections=(), commitments=(), location=None):
    return CallFacts(
        budget=AxisFact(discussed=True, value=budget, evidence_turn=4, strength=strength),
        objections=[Objection(text=o, turn=6, category="price") for o in objections],
        commitments=[Commitment(text=c, by="prospect", turn=8) for c in commitments],
        narrative=Narrative(location=location),
    )


# ---------------------------------------------------------------------------
# candidates + normalisation (pure)
# ---------------------------------------------------------------------------

def test_candidates_cover_axes_objections_commitments_and_preferences():
    facts = _facts(objections=["too costly"], commitments=["will visit"], location="Hyderabad")
    cands = facts_ledger.candidates_from_facts(facts)
    assert [(c.category, c.text, c.turn) for c in cands] == [
        ("budget", "2 lakh", 4),
        ("objection", "price: too costly", 6),
        ("commitment", "prospect: will visit", 8),
        ("preference", "location: Hyderabad", None),
    ]
    assert cands[0].confidence == facts_ledger.CONFIDENCE_EXPLICIT
    assert facts_ledger.candidates_from_facts(_facts(strength="weak"))[0].confidence == facts_ledger.CONFIDENCE_WEAK


def test_axis_without_a_value_is_not_a_fact():
    facts = CallFacts(budget=AxisFact(discussed=True, value=None, strength="weak"))
    assert facts_ledger.candidates_from_facts(facts) == []


def test_normalise_ignores_case_punctuation_and_spacing():
    assert facts_ledger.normalise("  2 Lakh!! ") == facts_ledger.normalise("2 lakh")


# ---------------------------------------------------------------------------
# record_facts + supersession (in-memory DB)
# ---------------------------------------------------------------------------

def test_record_facts_appends_rows_with_provenance(db_session):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    call = _call(db_session, org.id, "call_1", lead.id)

    rows = facts_ledger.record_facts(db_session, call, _facts(objections=["too costly"]))

    assert len(rows) == 2
    stored = facts_ledger.active_facts(db_session, lead.id)
    assert [(r.category, r.text, r.turn, r.call_id, r.org_id, r.status) for r in stored] == [
        ("budget", "2 lakh", 4, "call_1", org.id, "active"),
        ("objection", "price: too costly", 6, "call_1", org.id, "active"),
    ]


def test_same_fact_again_is_skipped_and_keeps_first_provenance(db_session):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    c1 = _call(db_session, org.id, "call_1", lead.id)
    c2 = _call(db_session, org.id, "call_2", lead.id)

    facts_ledger.record_facts(db_session, c1, _facts())
    inserted = facts_ledger.record_facts(db_session, c2, _facts(budget="2 LAKH"))

    assert inserted == []
    rows = facts_ledger.active_facts(db_session, lead.id)
    assert len(rows) == 1 and rows[0].call_id == "call_1"


def test_new_axis_value_supersedes_the_old_one(db_session):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    c1 = _call(db_session, org.id, "call_1", lead.id)
    c2 = _call(db_session, org.id, "call_2", lead.id)

    facts_ledger.record_facts(db_session, c1, _facts(budget="50 lakh"))
    new = facts_ledger.record_facts(db_session, c2, _facts(budget="80 lakh to 1 crore"))

    active = facts_ledger.active_facts(db_session, lead.id)
    assert [r.text for r in active] == ["80 lakh to 1 crore"]
    old = db_session.query(LeadFact).filter(LeadFact.text == "50 lakh").one()
    assert old.status == "superseded" and old.superseded_by == new[0].id
    assert db_session.query(LeadFact).count() == 2, "append-only: nothing is deleted"


def test_objections_accumulate_rather_than_supersede(db_session):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    c1 = _call(db_session, org.id, "call_1", lead.id)
    c2 = _call(db_session, org.id, "call_2", lead.id)

    facts_ledger.record_facts(db_session, c1, _facts(objections=["too costly"]))
    facts_ledger.record_facts(db_session, c2, _facts(objections=["no parking"]))

    assert [r.text for r in facts_ledger.active_facts(db_session, lead.id) if r.category == "objection"] == [
        "price: too costly", "price: no parking"]


def test_call_without_a_lead_records_nothing(db_session):
    org = _org(db_session)
    call = _call(db_session, org.id, "call_orphan", None)
    assert facts_ledger.record_facts(db_session, call, _facts()) == []
    assert db_session.query(LeadFact).count() == 0


def test_explicit_lead_id_wins_over_the_call_row(db_session):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    call = _call(db_session, org.id, "call_orphan", None)
    facts_ledger.record_facts(db_session, call, _facts(), lead_id=lead.id)
    assert len(facts_ledger.active_facts(db_session, lead.id)) == 1


# ---------------------------------------------------------------------------
# memory bubble over the ledger
# ---------------------------------------------------------------------------

def _analysis(verdict="Warm", budget=16, arc_score=0.5):
    return {
        "lead_verdict": verdict, "bant_score": budget + 30,
        "bant_breakdown": {"budget": {"score": budget, "reason": "stated"}, "authority": {"score": 10, "reason": ""},
                           "need": {"score": 10, "reason": ""}, "timeline": {"score": 10, "reason": ""}},
        "call_summary": {"headline": "h"}, "entities": {},
        "sentiment_arc": [{"turn": 1, "role": "USER", "score": arc_score, "label": "interested"}],
    }


def _narrative_stub(seen):
    def stub(_messages, *, schema, tool_name, **kw):
        seen.append((tool_name, _messages[-1]["content"]))
        assert tool_name == "memory_narrative"
        return {"headline": "Serious buyer, budget confirmed", "next_call_strategy": "Confirm the Saturday visit.",
                "open_objections": ["parking"], "pending_commitments": ["prospect will visit Saturday"]}
    return stub


def test_memory_bubble_is_built_from_the_ledger_when_facts_exist(db_session, monkeypatch):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    c1 = _call(db_session, org.id, "call_1", lead.id)
    c2 = _call(db_session, org.id, "call_2", lead.id)
    facts_ledger.record_facts(db_session, c1, _facts(budget="50 lakh", objections=["no parking"]))
    facts_ledger.record_facts(db_session, c2, _facts(budget="80 lakh", commitments=["will visit Saturday"]))
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_extract", _narrative_stub(seen))
    calls = [{"call_id": "call_1", "timestamp": "2026-01-01T00:00:00Z", "analysis": _analysis(budget=8, arc_score=0.0)},
             {"call_id": "call_2", "timestamp": "2026-01-08T00:00:00Z", "analysis": _analysis(budget=16, arc_score=0.5)}]

    bubble = build_memory_bubble("9876543210", calls, org_id=org.id)

    assert bubble["memory_source"] == "ledger"
    assert bubble["headline"] == "Serious buyer, budget confirmed"
    assert bubble["next_call_strategy"] == "Confirm the Saturday visit."
    assert bubble["open_objections"] == ["parking"] and bubble["pending_commitments"] == ["prospect will visit Saturday"]
    # facts come from the ledger rows, with call attribution, not from the model
    assert [(f["category"], f["text"], f["call_index"], f["confidence"]) for f in bubble["facts"]] == [
        ("objection", "price: no parking", 1, "high"),
        ("budget", "80 lakh", 2, "high"),
        ("commitment", "prospect: will visit Saturday", 2, "high"),
    ]
    assert bubble["cumulative_bant"]["budget"] == {"score": 16, "note": "80 lakh"}
    assert bubble["running_verdict"] == "Warm"
    assert bubble["sentiment_trend"] == "improving"
    assert bubble["total_calls"] == 2 and bubble["last_call_id"] == "call_2"
    # the model saw the ledger and the recent calls, and was asked for narrative only
    tool, prompt = seen[0]
    assert "[budget] 80 lakh (call 2, turn 4" in prompt and "[objection] price: no parking (call 1" in prompt
    assert "50 lakh" not in prompt, "superseded facts are not in the record shown"
    assert "--- CALL 2" in prompt


def test_memory_bubble_falls_back_to_analyses_without_ledger_rows(db_session, monkeypatch):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    _call(db_session, org.id, "call_1", lead.id)
    seen = []

    def legacy_stub(_messages, *, schema, tool_name, **kw):
        seen.append(tool_name)
        return {"facts": [{"category": "budget", "text": "80L"}], "running_verdict": "Hot", "headline": "Ready"}
    monkeypatch.setattr(sarvam, "sarvam_extract", legacy_stub)

    bubble = build_memory_bubble("9876543210", [{"call_id": "call_1", "timestamp": "t", "analysis": _analysis()}])

    assert seen == ["record_memory"] and bubble["memory_source"] == "analyses"
    assert bubble["facts"] == [{"category": "budget", "text": "80L", "call_index": 1, "confidence": "medium"}]


def test_memory_bubble_accepts_facts_rows_directly(monkeypatch):
    rows = [LeadFact(id="f1", lead_id="L", call_id="call_1", category="need", text="hair transplant",
                     turn=2, confidence=0.9, status="active")]
    seen = []
    monkeypatch.setattr(sarvam, "sarvam_extract", _narrative_stub(seen))

    bubble = build_memory_bubble("k", [{"call_id": "call_1", "timestamp": "t", "analysis": _analysis()}],
                                 facts=rows, call_id="call_1", org_id="o")

    assert bubble["facts"][0] == {"category": "preference", "text": "hair transplant", "call_index": 1,
                                  "confidence": "high", "turn": 2, "fact_id": "f1"}
    assert seen and seen[0][0] == "memory_narrative"


def test_narrative_failure_returns_none_so_the_stored_bubble_survives(monkeypatch):
    rows = [LeadFact(id="f1", lead_id="L", call_id="call_1", category="budget", text="2 lakh",
                     turn=4, confidence=0.9, status="active")]
    monkeypatch.setattr(sarvam, "sarvam_extract", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert build_memory_bubble("k", [{"call_id": "call_1", "timestamp": "t", "analysis": _analysis()}],
                               facts=rows) is None


def test_sentiment_trend_is_deterministic():
    f = memory_bubble.MemoryBubbleBuilder._sentiment_trend
    assert f([_analysis(arc_score=0.0)]) == "flat"
    assert f([_analysis(arc_score=0.0), _analysis(arc_score=0.5)]) == "improving"
    assert f([_analysis(arc_score=0.5), _analysis(arc_score=0.0)]) == "declining"
    assert f([_analysis(arc_score=0.2), _analysis(arc_score=0.25)]) == "flat"
    assert f([_analysis(arc_score=0.6), _analysis(arc_score=0.0), _analysis(arc_score=0.3)]) == "mixed"


def test_lead_fact_table_is_registered_and_tenant_scoped():
    from app.db.tenancy import tenant_enforced_classes
    assert LeadFact in tenant_enforced_classes()
    assert LeadFact.__tablename__ == "lead_facts"


def test_a_value_restated_after_supersession_takes_the_axis_back(db_session):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    c1 = _call(db_session, org.id, "call_1", lead.id)
    c2 = _call(db_session, org.id, "call_2", lead.id)
    c3 = _call(db_session, org.id, "call_3", lead.id)

    facts_ledger.record_facts(db_session, c1, _facts(budget="50 lakh"))
    facts_ledger.record_facts(db_session, c2, _facts(budget="80 lakh"))
    again = facts_ledger.record_facts(db_session, c3, _facts(budget="50 lakh"))

    assert len(again) == 1 and again[0].call_id == "call_3"
    active = facts_ledger.active_facts(db_session, lead.id)
    assert [(r.text, r.call_id) for r in active] == [("50 lakh", "call_3")]
    assert db_session.query(LeadFact).count() == 3


def test_active_facts_keep_insertion_order_within_one_call(db_session):
    """Rows written in one transaction must read back in the order they were
    written — a server-side created_at ties them and a uuid tiebreak would
    shuffle the memory bubble's fact list between rebuilds."""
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    call = _call(db_session, org.id, "call_1", lead.id)
    facts = _facts(objections=["a", "b", "c"], commitments=["d", "e"], location="Hyderabad")

    facts_ledger.record_facts(db_session, call, facts)

    db_session.expire_all()
    texts = [r.text for r in facts_ledger.active_facts(db_session, lead.id)]
    assert texts == ["2 lakh", "price: a", "price: b", "price: c", "prospect: d", "prospect: e",
                     "location: Hyderabad"]


# ---------------------------------------------------------------------------
# The pipeline's entry point: what analyze_call returns
# ---------------------------------------------------------------------------

def test_record_analysis_facts_reads_the_facts_key(db_session):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    call = _call(db_session, org.id, "call_analysis_facts", lead.id)
    analysis = {"lead_verdict": "Warm", "facts": {
        "budget": {"discussed": True, "value": "2 lakh", "evidence_turn": 3, "strength": "explicit"},
        "objections": [{"text": "too costly", "turn": 3, "category": "price"}],
    }}

    rows = facts_ledger.record_analysis_facts(db_session, call, analysis)

    assert [(r.category, r.text, r.turn) for r in rows] == [
        ("budget", "2 lakh", 3), ("objection", "price: too costly", 3)]


def test_record_analysis_facts_ignores_an_llm_mode_or_failed_analysis(db_session):
    org = _org(db_session)
    lead = _lead(db_session, org.id)
    call = _call(db_session, org.id, "call_no_facts", lead.id)
    assert facts_ledger.record_analysis_facts(db_session, call, {"lead_verdict": "Cold"}) == []
    assert facts_ledger.record_analysis_facts(db_session, call, None) == []
    assert facts_ledger.record_analysis_facts(db_session, call, {"facts": "not a dict"}) == []


def test_a_facts_mode_analysis_flows_straight_into_the_ledger(db_session, monkeypatch):
    """The seam Phase 5 exists for: analyze_call (facts mode) → the `facts`
    key → ledger rows with call + turn provenance, no hand-shaping in
    between."""
    from app.utils.lead_analyzer import analyze_call

    payload = {
        "budget": {"discussed": True, "value": "2 lakh", "evidence_turn": 2, "strength": "explicit"},
        "need": {"discussed": True, "value": "hair transplant", "evidence_turn": 2, "strength": "explicit"},
        "agent": {"open_questions": [1], "greeting": "personalised"},
        "commitments": [{"text": "will visit Saturday", "by": "prospect", "turn": 4}],
        "objections": [{"text": "too costly", "turn": 3, "category": "price"}],
        "narrative": {"headline": "Interested", "location": "Hyderabad"},
    }

    def stub(_messages, *, schema, tool_name, **kw):
        if tool_name == "extract":
            return dict(payload)
        if tool_name == "record_sentiment":
            return {"turns": [{"turn": t, "score": 1, "label": "interested", "intent": "neutral"}
                              for t in range(1, 5)]}
        raise AssertionError(f"unexpected tool {tool_name}")

    monkeypatch.setenv("SCORING_MODE", "facts")
    monkeypatch.setattr(sarvam, "sarvam_extract", stub)

    org = _org(db_session)
    lead = _lead(db_session, org.id)
    call = _call(db_session, org.id, "call_seam", lead.id)
    transcript = {"turns": [{"role": "AGENT" if t % 2 else "USER", "content": f"line {t}",
                             "timestamp": f"0:{t * 5:02d}"} for t in range(1, 5)]}

    analysis = analyze_call(transcript, None, call_id="call_seam", org_id=org.id)
    rows = facts_ledger.record_analysis_facts(db_session, call, analysis)

    assert analysis["scoring_mode"] == "facts"
    assert [(r.category, r.text, r.turn) for r in rows] == [
        ("budget", "2 lakh", 2),
        ("need", "hair transplant", 2),
        ("objection", "price: too costly", 3),
        ("commitment", "prospect: will visit Saturday", 4),
        ("preference", "location: Hyderabad", None),
    ]
    assert {r.call_id for r in rows} == {"call_seam"}
    assert {r.status for r in rows} == {"active"}
