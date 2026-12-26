"""R18 automations, the suggestions they leave, caller ID data and the founder's
view of calls and activity. Events go in through the real API."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models import (
    AudioCall, AutomationRule, CallLog, FollowUp, Lead, LeadAnalysis, LeadTouchpoint, MemoryBubble,
    Notification, WhatsappTemplate,
)
from app.services import automation, automation_run, dispositions
from app.services.analysis import AnalysisOutcome, write_outcome
from app.workers.tasks_ops import run_escalation_sweep
from tests.test_calling_workflow import _lead, _register, _telecaller


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    sent = []
    import app.utils.push_notifications as push

    monkeypatch.setattr(push, "send_push_to_user", lambda db, uid, *a, **kw: sent.append((uid, kw)))
    return sent


@pytest.fixture
def org(client, db_session):
    founder, org_id = _register(client)
    user, headers = _telecaller(client, db_session, org_id)

    class Org:
        id, f, tc, h = org_id, founder, user, headers

        @staticmethod
        def rule(trigger, action, match=None, **kw):
            res = client.post("/api/automation-rules", headers=founder, json={
                "name": kw.pop("name", "Rule"), "trigger": trigger, "action": action, "match": match, **kw})
            assert res.status_code == 201, res.text
            return res.json()

        @staticmethod
        def template(name="Hello"):
            res = client.post("/api/whatsapp-templates", headers=founder,
                              json={"name": name, "body": "Hi {{first_name}}"})
            assert res.status_code == 201, res.text
            return res.json()["id"]

        @staticmethod
        def runs():
            return client.get("/api/automation-rules/runs", headers=founder).json()

    return Org


def _now():
    return datetime.now(timezone.utc)


def _stage(client, org, lead, stage, headers=None):
    res = client.patch(f"/api/leads/by-contact/{lead.contact_key}/stage", headers=headers or org.h,
                       json={"stage": stage})
    assert res.status_code == 200, res.text


def _outcome(client, org, lead, outcome, device_id=None, **kw):
    res = client.post("/api/call-log/sync", headers=org.h, json={"entries": [{
        "device_call_id": device_id or uuid.uuid4().hex, "phone": lead.phone, "direction": "outbound",
        "called_at": _now().isoformat(), "disposition": outcome, **kw}]})
    assert res.status_code == 200, res.text


def test_the_two_outcome_lists_agree():
    assert automation.DISPOSITIONS == dispositions.DISPOSITIONS


def test_every_matching_automation_runs_not_only_the_first(client, db_session, org, pushes):
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("stage_changed", {"type": "notify"}, {"stage": "Interested"}, name="Interested!")
    org.rule("stage_changed", {"type": "schedule_follow_up", "in_hours": 48}, name="Chase")
    org.rule("stage_changed", {"type": "notify"}, {"stage": "Closed Lost"}, name="Lost")
    pushes.clear()

    _stage(client, org, lead, "Interested")

    names = {r["rule_name"] for r in org.runs()["runs"]}
    assert names == {"Interested!", "Chase"}
    row = db_session.query(FollowUp).filter(FollowUp.lead_id == lead.id).one()
    assert row.telecaller_id == org.tc.id
    note = db_session.query(Notification).filter(Notification.type == "automation").one()
    assert note.title == "Interested!" and "Moved to Interested" in note.message
    assert len([p for p in pushes if p[1]["title"] == "Interested!"]) == 1


def test_a_no_op_stage_change_sets_nothing_off(client, db_session, org):
    lead = _lead(db_session, org.id, org.tc.id, now=_now(), stage="Interested")
    org.rule("stage_changed", {"type": "notify"})
    _stage(client, org, lead, "Interested")
    assert org.runs()["runs"] == []


def test_value_condition_reads_the_closed_deal(client, db_session, org):
    org.rule("stage_changed", {"type": "notify"}, {"stage": "Closed Won", "value_min": 100000})
    for value in (50000, 150000):
        lead = _lead(db_session, org.id, org.tc.id, now=_now(), name=str(value))
        client.patch(f"/api/leads/{lead.id}/stage", headers=org.f, json={"stage": "Closed Won", "deal_value": value})
    assert [r["lead_name"] for r in org.runs()["runs"]] == ["150000"]


def test_marking_a_client_counts_as_closed_won(client, db_session, org):
    org.rule("stage_changed", {"type": "notify"}, {"stage": "Closed Won"})
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    res = client.patch(f"/api/leads/{lead.id}/details", headers=org.f, json={"is_client": True})
    assert res.status_code == 200, res.text
    assert len(org.runs()["runs"]) == 1


def test_a_prepared_message_waits_until_it_is_shared(client, db_session, org, pushes):
    template = org.template()
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("disposition_logged", {"type": "prepare_whatsapp", "template_id": template}, {"disposition": "connected"})
    _outcome(client, org, lead, "connected")
    _outcome(client, org, lead, "connected")  # a second call does not queue it twice

    detail = client.get(f"/api/leads/{lead.contact_key}", headers=org.h).json()
    assert [m["template_id"] for m in detail["suggested_messages"]] == [template]
    assert "shared" not in detail["activity"][0]["summary"].lower()
    results = [r["done"] for r in org.runs()["runs"]]
    assert sorted(results) == [False, True]
    # They tapped the outcome themselves, so their phone does not buzz.
    assert not [p for p in pushes if p[1].get("title") == "WhatsApp message ready"]

    res = client.post(f"/api/whatsapp-templates/{template}/share", headers=org.h, json={"lead_id": lead.id})
    assert res.status_code == 201, res.text
    assert client.get(f"/api/leads/{lead.contact_key}", headers=org.h).json()["suggested_messages"] == []


def test_the_queue_carries_the_waiting_message(client, db_session, org):
    template = org.template("Welcome")
    org.rule("lead_created", {"type": "prepare_whatsapp", "template_id": template})
    res = client.post("/api/leads", headers=org.f, json={"name": "Nia", "phone": "9811122233"})
    assert res.status_code in (200, 201), res.text
    item = client.get("/api/telecaller/queue", headers=org.h).json()["items"][0]
    assert item["suggested_message"]["template_name"] == "Welcome"


def test_an_offer_expires_and_a_removed_message_is_not_offered(client, db_session, org):
    template = org.template()
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("stage_changed", {"type": "prepare_whatsapp", "template_id": template})
    _stage(client, org, lead, "Contacted")
    offers = automation_run.open_offers
    assert offers(db_session, org.id, [lead.id])
    assert not offers(db_session, org.id, [lead.id], now=_now() + timedelta(days=8))
    client.delete(f"/api/whatsapp-templates/{template}", headers=org.f)
    assert not offers(db_session, org.id, [lead.id])
    _stage(client, org, lead, "Interested")
    assert "removed" in org.runs()["runs"][0]["result"]


def test_nothing_is_prepared_or_scheduled_for_do_not_call(client, db_session, org):
    lead = _lead(db_session, org.id, org.tc.id, now=_now(), dnd=True)
    org.rule("stage_changed", {"type": "prepare_whatsapp", "template_id": org.template()})
    org.rule("stage_changed", {"type": "schedule_follow_up", "in_hours": 2})
    _stage(client, org, lead, "Contacted")
    runs = org.runs()
    assert [r["done"] for r in runs["runs"]] == [False, False] and runs["counts"] == {}
    assert db_session.query(FollowUp).count() == 0
    assert client.get(f"/api/leads/{lead.contact_key}", headers=org.h).json()["suggested_messages"] == []


def test_a_follow_up_is_not_added_on_top_of_one(client, db_session, org):
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("disposition_logged", {"type": "schedule_follow_up", "in_hours": 5})
    _outcome(client, org, lead, "no_answer")  # schedules its own retry
    assert db_session.query(FollowUp).filter(FollowUp.completed_at.is_(None)).count() == 1


def test_resending_an_outcome_does_not_run_it_again(client, db_session, org):
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("disposition_logged", {"type": "notify"})
    for _ in range(3):
        _outcome(client, org, lead, "connected", device_id="same")
    assert len(org.runs()["runs"]) == 1


def test_turning_a_rule_off_stops_it_and_deleting_it_keeps_the_history(client, db_session, org):
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    rule = org.rule("stage_changed", {"type": "notify"}, name="Watch")
    _stage(client, org, lead, "Contacted")
    client.patch(f"/api/automation-rules/{rule['id']}", headers=org.f, json={"enabled": False})
    _stage(client, org, lead, "Interested")
    client.delete(f"/api/automation-rules/{rule['id']}", headers=org.f)
    assert [r["rule_name"] for r in org.runs()["runs"]] == ["Watch"]


def test_a_broken_automation_never_blocks_the_change(client, db_session, org, monkeypatch):
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("stage_changed", {"type": "notify"}, name="Breaks")
    org.rule("stage_changed", {"type": "schedule_follow_up", "in_hours": 1}, name="Works")
    monkeypatch.setitem(automation_run._ACTIONS, "notify", lambda *a: 1 / 0)
    _stage(client, org, lead, "Interested")
    db_session.expire_all()
    assert db_session.get(Lead, lead.id).pipeline_stage == "Interested"
    assert [r["rule_name"] for r in org.runs()["runs"]] == ["Works"]


def test_outside_its_hours_it_says_so(client, db_session, org):
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    today = datetime.now(automation.IST).weekday()
    org.rule("stage_changed", {"type": "notify"},
             guards={"working_hours": {"start": "00:00", "end": "23:59", "days": [(today + 3) % 7]}})
    _stage(client, org, lead, "Interested")
    run = org.runs()["runs"][0]
    assert run["done"] is False and "hours" in run["result"]


def _analysed(db, org, lead, verdict, at, previous=None, relevant=True):
    call = AudioCall(call_id=uuid.uuid4().hex, org_id=org.id, lead_id=lead.id, telecaller_id=org.tc.id, timestamp=at,
                     transcript={"turns": []}, audio_file_url="")
    record = LeadAnalysis(id=uuid.uuid4().hex, call_id=call.call_id, org_id=org.id, status="processing",
                          lead_verdict=previous)
    db.add_all([call, record])
    db.commit()
    outcome = AnalysisOutcome({"lead_verdict": verdict, "is_relevant": relevant}, None, _now())
    write_outcome(db, record, outcome)
    return record


def test_hot_fires_once_when_the_lead_turns_hot(client, db_session, org):
    org.rule("verdict_set", {"type": "notify"}, {"verdict": "Hot"})
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    count = lambda: len(org.runs()["runs"])  # noqa: E731
    _analysed(db_session, org, lead, "Warm", _now() - timedelta(hours=9))
    assert count() == 0
    _analysed(db_session, org, lead, "Hot", _now() - timedelta(hours=6))
    assert count() == 1
    _analysed(db_session, org, lead, "Hot", _now() - timedelta(hours=1))   # still hot
    _analysed(db_session, org, lead, "Hot", _now() - timedelta(days=30))   # an old call re-scored
    other = _lead(db_session, org.id, org.tc.id, now=_now())
    _analysed(db_session, org, other, "Hot", _now(), previous="Hot")       # re-scored, unchanged
    _analysed(db_session, org, other, "Hot", _now(), relevant=False)       # wrong number
    assert count() == 1


def test_an_uncalled_lead_nudges_its_owner_and_can_move(client, db_session, org, pushes):
    second, _ = _telecaller(client, db_session, org.id, name="Uma")
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("sla_breached", {"type": "notify", "to": "owner"}, name="Call them")
    org.rule("sla_breached", {"type": "assign", "mode": "round_robin"}, name="Move it")
    run_escalation_sweep(db_session, org_ids=[org.id])
    run_escalation_sweep(db_session, org_ids=[org.id])
    db_session.expire_all()
    assert db_session.get(Lead, lead.id).assigned_to == second.id
    assert [p[0] for p in pushes if p[1].get("title") == "Call them"] == [org.tc.id]


def test_a_new_lead_assign_rule_is_not_run_a_second_time(client, db_session, org):
    org.rule("lead_created", {"type": "assign", "mode": "specific", "user_id": org.tc.id})
    client.post("/api/leads", headers=org.f, json={"name": "Nia", "phone": "9811122233"})
    assert org.runs()["runs"] == []


def test_captured_leads_run_but_a_big_batch_does_not(client, db_session, org):
    from app.models import LeadSource
    from app.services.lead_notifications import notify_captured_leads
    from app.services.leads_intel import LeadCreateResult, LeadCreateStatus

    org.rule("lead_created", {"type": "notify"})
    org.rule("re_enquiry", {"type": "notify"})
    source = LeadSource(id=uuid.uuid4().hex, org_id=org.id, kind="google_sheets", label="Sheet")
    db_session.add(source)
    leads = [_lead(db_session, org.id, now=_now()) for _ in range(26)]
    results = [LeadCreateResult(LeadCreateStatus.CREATED, lead=l) for l in leads]
    notify_captured_leads(db_session, source, results, push=lambda *a, **k: None)
    assert org.runs()["runs"] == []
    results[1].status = LeadCreateStatus.RE_ENQUIRY
    notify_captured_leads(db_session, source, iter(results[:2]), push=lambda *a, **k: None)
    assert {r["why"] for r in org.runs()["runs"]} == {"New lead", "Enquired again"}


@pytest.mark.parametrize("trigger,match,action,says", [
    ("stage_changed", {"stage": "Nope"}, {"type": "notify"}, "stage must be"),
    ("lead_created", {"stage": "New"}, {"type": "notify"}, "unknown match"),
    ("lead_created", None, {"type": "notify", "to": "customer"}, "action.to"),
    ("lead_created", None, {"type": "prepare_whatsapp"}, "Choose which"),
    ("lead_created", None, {"type": "prepare_whatsapp", "template_id": "x"}, "no longer exists"),
    ("lead_created", None, {"type": "schedule_follow_up", "in_hours": 0}, "between 1 and"),
    ("lead_created", None, {"type": "schedule_follow_up"}, "how many hours"),
])
def test_bad_automations_are_refused(client, org, trigger, match, action, says):
    res = client.post("/api/automation-rules", headers=org.f,
                      json={"name": "x", "trigger": trigger, "match": match, "action": action})
    assert res.status_code == 422 and says in res.json()["detail"]


def test_another_orgs_message_cannot_be_used(client, db_session, org):
    template = org.template()
    other, _ = _register(client, "Other")
    res = client.post("/api/automation-rules", headers=other, json={
        "name": "x", "trigger": "lead_created", "action": {"type": "prepare_whatsapp", "template_id": template}})
    assert res.status_code == 422


def test_every_preset_saves_and_none_claims_to_send(client, org):
    template = org.template()
    presets = client.get("/api/automation-rules/presets", headers=org.f).json()["presets"]
    assert 8 <= len(presets) <= 10
    for p in presets:
        assert "send" not in p["title"].lower()
        action = {**p["action"], **{k: v for k, v in p["needs"].items() if k == "in_hours"}}
        if "template_id" in p["needs"]:
            action["template_id"] = template
        saved = org.rule(p["trigger"], action, p["match"], name=p["title"])
        assert saved["runs"] and saved["action"]["preset"] == p["key"]
    legacy = org.rule("lead_created", {"type": "set_stage", "stage": "Assigned"})
    assert legacy["runs"] is False
    assert client.get("/api/automation-rules/presets", headers=org.h).status_code == 403
    assert client.get("/api/automation-rules/runs", headers=org.h).status_code == 403


def test_caller_directory_is_only_my_leads(client, db_session, org):
    other, _ = _telecaller(client, db_session, org.id, name="Uma")
    mine = _lead(db_session, org.id, org.tc.id, name="Mine", phone="+91 98765 43210")
    _lead(db_session, org.id, other.id, name="Theirs")
    _lead(db_session, org.id, org.tc.id, name="Short", phone="12345")
    db_session.add(MemoryBubble(id="b", org_id=org.id, contact_key=mine.contact_key, running_verdict="Hot",
                                headline="Likes it", pending_commitments=["Send prices", "Visit " + "very " * 40]))
    db_session.commit()
    entries = client.get("/api/telecaller/caller-directory", headers=org.h).json()["entries"]
    assert [(e["name"], e["digits"], e["verdict"]) for e in entries] == [("Mine", "9876543210", "Hot")]
    assert entries[0]["line"].startswith("Visit") and len(entries[0]["line"]) <= 90


def test_the_founder_sees_every_call_with_a_lead(client, db_session, org):
    lead = _lead(db_session, org.id, org.tc.id, now=_now(), name="Nia")
    _outcome(client, org, lead, "busy")
    _outcome(client, org, lead, None)
    db_session.add(CallLog(id="personal", org_id=org.id, telecaller_id=org.tc.id, phone="9000000001",
                           direction="outbound", called_at=_now(), device_call_id="p"))
    db_session.commit()
    body = client.get("/api/call-log/org", headers=org.f).json()
    assert body["total"] == 2 and body["counts"] == {"busy": 1, "none": 1}
    assert {c["lead_name"] for c in body["calls"]} == {"Nia"} and body["calls"][0]["telecaller_name"] == "Tara"
    assert client.get("/api/call-log/org?outcome=busy", headers=org.f).json()["total"] == 1
    today = datetime.now(automation.IST).date()
    assert client.get(f"/api/call-log/org?start={today}&end={today}", headers=org.f).json()["total"] == 2
    assert client.get(f"/api/call-log/org?end={today - timedelta(days=1)}", headers=org.f).json()["total"] == 0
    assert client.get("/api/call-log/org", headers=org.h).status_code == 403
    other, _ = _register(client, "Other")
    assert client.get("/api/call-log/org", headers=other).json()["total"] == 0


def test_founder_lead_detail_lists_activity(client, db_session, org):
    template = org.template("Prices")
    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("stage_changed", {"type": "notify"}, name="Watch")
    _outcome(client, org, lead, "busy")
    client.post(f"/api/whatsapp-templates/{template}/share", headers=org.h, json={"lead_id": lead.id})
    _stage(client, org, lead, "Interested")
    rows = client.get(f"/api/leads/{lead.id}", headers=org.f).json()["activity"]
    assert [r["kind"] for r in rows] == ["automation", "whatsapp_shared", "call"]
    assert rows[1]["summary"] == "WhatsApp message shared: Prices" and rows[1]["by"] == "Tara"
    assert rows[2]["summary"] == "Outgoing call, busy"


def test_the_brief_does_not_read_automations_as_notes(db_session, client, org):
    from app.services.memory import recent_activity_text

    lead = _lead(db_session, org.id, org.tc.id, now=_now())
    org.rule("stage_changed", {"type": "notify"}, name="Watch")
    _stage(client, org, lead, "Interested")
    assert recent_activity_text(db_session, org.id, db_session.get(Lead, lead.id)) is None
