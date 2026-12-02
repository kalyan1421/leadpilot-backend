"""Cover for R3 — the assignment rule layer on top of least-loaded round-robin.

What these tests are really protecting:

  * **The fall-through.** An org with no rules must behave EXACTLY as it did
    before this feature existed. If `pick_assignee` ever stops delegating to
    `leads_intel.pick_telecaller_for_assignment`, every org that never opened
    the rules screen silently changes behaviour and nothing else would notice.
  * **Order is semantics.** First match wins, so `position` decides outcomes,
    not presentation. A reorder is a behaviour change and is tested as one.
  * **Eligibility.** "Nobody eligible" must produce a POOLED lead, never an
    arbitrary one — handing a lead to someone who is checked out is worse than
    handing it to nobody, because the pool is retried and a checked-out
    telecaller is not.
  * **Loop protection.** A rule whose action raises its own trigger has to be
    refused at save time; there is no safe runtime behaviour for it.
"""

import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models import Attendance, AutomationRule, Lead, User
from app.services import automation
from app.services.automation import RuleValidationError, pick_assignee
from app.utils.security import create_access_token, hash_password

IST = timezone(timedelta(hours=5, minutes=30))


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------

def _register_founder(client, email=None):
    res = client.post(
        "/api/auth/register",
        json={
            "org_name": "Acme Clinic",
            "name": "Founder",
            "email": email or f"{uuid.uuid4().hex[:8]}@example.com",
            "password": "FounderPass123!",
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def _telecaller(db, org_id, name="TC", is_active=True, user_id=None):
    user = User(
        id=user_id or str(uuid.uuid4()),
        org_id=org_id,
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=hash_password("TelecallerPass123!"),
        name=name,
        role="telecaller",
        is_active=is_active,
    )
    db.add(user)
    db.commit()
    return user


def _org(db, name="Other Org"):
    from app.models import Organization

    org = Organization(id=str(uuid.uuid4()), name=name, slug=f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:6]}")
    db.add(org)
    db.commit()
    return org


def _rule(db, org_id, *, name="rule", position=0, trigger="lead_created",
          match=None, action=None, guards=None, enabled=True):
    rule = AutomationRule(
        id=str(uuid.uuid4()), org_id=org_id, name=name, position=position,
        trigger=trigger, match=match, action=action or {"type": "assign", "mode": "round_robin"},
        guards=guards, enabled=enabled,
    )
    db.add(rule)
    db.commit()
    return rule


def _lead(db, org_id, *, assigned_to=None, name="Lead"):
    lead = Lead(
        id=str(uuid.uuid4()), org_id=org_id, contact_key=uuid.uuid4().hex[:10],
        name=name, phone=f"9{uuid.uuid4().int % 10**9:09d}", assigned_to=assigned_to,
        pipeline_stage="New",
    )
    db.add(lead)
    db.commit()
    return lead


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _check_in(db, org_id, user_id, now, *, minutes_ago=5, checked_out=False):
    db.add(Attendance(
        id=str(uuid.uuid4()), org_id=org_id, user_id=user_id,
        date=now.astimezone(IST).date(),
        check_in_at=now - timedelta(minutes=minutes_ago),
        check_out_at=now if checked_out else None,
    ))
    db.commit()


# ---------------------------------------------------------------------------
# Fall-through: an org with no rules must not change behaviour
# ---------------------------------------------------------------------------

def test_no_rules_falls_through_to_the_shipped_least_loaded_picker(client, db_session):
    """The single most important assertion in this file: with no rules,
    `pick_assignee` must agree with the helper that shipped before it, lead
    for lead — not merely "pick someone reasonable"."""
    from app.services.leads_intel import pick_telecaller_for_assignment

    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    busy = _telecaller(db_session, org_id, name="Busy", user_id="a-busy")
    idle = _telecaller(db_session, org_id, name="Idle", user_id="b-idle")
    for _ in range(3):
        _lead(db_session, org_id, assigned_to=busy.id)

    expected = pick_telecaller_for_assignment(db_session, org_id)
    assert expected == idle.id
    assert pick_assignee(db_session, org_id, None) == expected


def test_no_eligible_telecaller_at_all_pools_the_lead(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    _telecaller(db_session, org_id, name="Gone", is_active=False)

    assert pick_assignee(db_session, org_id, None) is None


def test_a_telecaller_creating_their_own_lead_still_keeps_it(client, db_session):
    """Unchanged from LEAD_ASSIGNMENT_SPEC P0-1, and deliberately ahead of the
    rules: a telecaller typing a number in front of a customer must not have
    it routed away by a rule they cannot see."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    owner = _telecaller(db_session, org_id, name="Owner")
    other = _telecaller(db_session, org_id, name="Other")
    _rule(db_session, org_id, action={"type": "assign", "mode": "specific", "user_id": other.id})

    assert pick_assignee(db_session, org_id, owner) == owner.id


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def test_a_source_rule_routes_to_its_named_telecaller(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    ads = _telecaller(db_session, org_id, name="Ads pod", user_id="z-ads")
    _telecaller(db_session, org_id, name="Everyone else", user_id="a-other")
    _rule(db_session, org_id, match={"source": "meta_lead_ads"},
          action={"type": "assign", "mode": "specific", "user_id": ads.id})

    assert pick_assignee(db_session, org_id, None, source="meta_lead_ads") == ads.id
    # A different source matches nothing and falls through to round-robin,
    # which (both idle) picks the lowest id.
    assert pick_assignee(db_session, org_id, None, source="walk_in") == "a-other"


def test_conditions_are_anded_so_a_half_match_is_no_match(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    telugu = _telecaller(db_session, org_id, name="Telugu", user_id="z-telugu")
    _telecaller(db_session, org_id, name="Pool", user_id="a-pool")
    _rule(db_session, org_id, match={"source": "meta_lead_ads", "language": "te"},
          action={"type": "assign", "mode": "specific", "user_id": telugu.id})

    assert pick_assignee(db_session, org_id, None, source="meta_lead_ads", language="te") == telugu.id
    assert pick_assignee(db_session, org_id, None, source="meta_lead_ads", language="hi") == "a-pool"
    # Unknown language is NOT a match — a rule for Telugu leads must not
    # swallow every lead whose language nobody recorded.
    assert pick_assignee(db_session, org_id, None, source="meta_lead_ads") == "a-pool"


def test_a_deal_value_band_matches_only_inside_the_band(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    closer = _telecaller(db_session, org_id, name="Senior", user_id="z-closer")
    _telecaller(db_session, org_id, name="Pool", user_id="a-pool")
    _rule(db_session, org_id, match={"value_min": 200000},
          action={"type": "assign", "mode": "specific", "user_id": closer.id})

    assert pick_assignee(db_session, org_id, None, deal_value=250000) == closer.id
    assert pick_assignee(db_session, org_id, None, deal_value=150000) == "a-pool"
    assert pick_assignee(db_session, org_id, None) == "a-pool"


def test_first_match_wins_and_reordering_changes_the_answer(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    first = _telecaller(db_session, org_id, name="First")
    second = _telecaller(db_session, org_id, name="Second")
    top = _rule(db_session, org_id, name="top", position=0, match={"source": "web"},
                action={"type": "assign", "mode": "specific", "user_id": first.id})
    bottom = _rule(db_session, org_id, name="bottom", position=1, match={"source": "web"},
                   action={"type": "assign", "mode": "specific", "user_id": second.id})

    assert pick_assignee(db_session, org_id, None, source="web") == first.id

    top.position, bottom.position = 1, 0
    db_session.commit()
    assert pick_assignee(db_session, org_id, None, source="web") == second.id


def test_a_disabled_rule_is_invisible_to_the_evaluator(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    named = _telecaller(db_session, org_id, name="Named", user_id="z-named")
    _telecaller(db_session, org_id, name="Pool", user_id="a-pool")
    _rule(db_session, org_id, match={"source": "web"}, enabled=False,
          action={"type": "assign", "mode": "specific", "user_id": named.id})

    assert pick_assignee(db_session, org_id, None, source="web") == "a-pool"


def test_round_robin_over_a_subset_stays_inside_the_subset(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    a = _telecaller(db_session, org_id, name="A", user_id="a")
    b = _telecaller(db_session, org_id, name="B", user_id="b")
    _telecaller(db_session, org_id, name="Outside", user_id="c")
    _rule(db_session, org_id, action={"type": "assign", "mode": "round_robin", "user_ids": [a.id, b.id]})

    _lead(db_session, org_id, assigned_to=a.id)
    assert pick_assignee(db_session, org_id, None) == b.id  # least loaded of the subset


# ---------------------------------------------------------------------------
# Percentage split
# ---------------------------------------------------------------------------

def test_a_percentage_split_converges_on_its_declared_split(client, db_session, monkeypatch):
    """The acceptance criterion is statistical, so the assertion is too: a
    seeded RNG keeps it deterministic while still exercising the real draw
    rather than a hand-rolled counter."""
    monkeypatch.setattr(automation, "_rng", random.Random(20260923))
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    senior = _telecaller(db_session, org_id, name="Senior", user_id="senior")
    junior = _telecaller(db_session, org_id, name="Junior", user_id="junior")
    _rule(db_session, org_id, action={
        "type": "assign", "mode": "percentage",
        "split": [{"user_id": senior.id, "percent": 70}, {"user_id": junior.id, "percent": 30}],
    })

    draws = [pick_assignee(db_session, org_id, None) for _ in range(500)]
    share = draws.count(senior.id) / len(draws)
    assert 0.66 <= share <= 0.74, share
    assert set(draws) == {senior.id, junior.id}

    # And over the 100 the PRD names, still recognisably the declared split.
    hundred = draws[:100]
    assert 0.60 <= hundred.count(senior.id) / 100 <= 0.80


def test_a_percentage_split_renormalises_over_whoever_is_eligible(client, db_session, monkeypatch):
    """One of three people going on a break must not push the lead into the
    pool — the remaining shares carry the whole stream."""
    monkeypatch.setattr(automation, "_rng", random.Random(7))
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    working = _telecaller(db_session, org_id, name="Working")
    gone = _telecaller(db_session, org_id, name="Gone", is_active=False)
    _rule(db_session, org_id, action={
        "type": "assign", "mode": "percentage",
        "split": [{"user_id": working.id, "percent": 20}, {"user_id": gone.id, "percent": 80}],
    })

    assert {pick_assignee(db_session, org_id, None) for _ in range(30)} == {working.id}


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------

def test_require_checked_in_never_assigns_a_checked_out_telecaller(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    now = datetime.now(timezone.utc)
    on_shift = _telecaller(db_session, org_id, name="On shift", user_id="z-on")
    off_shift = _telecaller(db_session, org_id, name="Off shift", user_id="a-off")
    _check_in(db_session, org_id, on_shift.id, now)
    _check_in(db_session, org_id, off_shift.id, now, checked_out=True)
    _rule(db_session, org_id, guards={"require_checked_in": True},
          action={"type": "assign", "mode": "round_robin"})

    # a-off sorts first and is the least loaded, so without the guard it wins.
    assert pick_assignee(db_session, org_id, None, now=now) == on_shift.id


def test_require_checked_in_pools_the_lead_when_nobody_is_on_shift(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    now = datetime.now(timezone.utc)
    _telecaller(db_session, org_id, name="Never checked in")
    _rule(db_session, org_id, guards={"require_checked_in": True},
          action={"type": "assign", "mode": "round_robin"})

    assert pick_assignee(db_session, org_id, None, now=now) is None


def test_outside_the_working_hours_window_nothing_is_assigned(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc = _telecaller(db_session, org_id, name="Day shift")
    _rule(db_session, org_id,
          guards={"timezone": "Asia/Kolkata", "working_hours": {"start": "09:00", "end": "18:00"}},
          action={"type": "assign", "mode": "round_robin"})

    inside = datetime(2026, 9, 23, 6, 0, tzinfo=timezone.utc)    # 11:30 IST
    outside = datetime(2026, 9, 23, 1, 0, tzinfo=timezone.utc)   # 06:30 IST
    assert pick_assignee(db_session, org_id, None, now=inside) == tc.id
    assert pick_assignee(db_session, org_id, None, now=outside) is None


def test_a_working_hours_window_can_wrap_midnight(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc = _telecaller(db_session, org_id, name="Night shift")
    _rule(db_session, org_id,
          guards={"timezone": "Asia/Kolkata", "working_hours": {"start": "20:00", "end": "02:00"}},
          action={"type": "assign", "mode": "round_robin"})

    late = datetime(2026, 9, 23, 17, 0, tzinfo=timezone.utc)   # 22:30 IST
    midday = datetime(2026, 9, 23, 6, 0, tzinfo=timezone.utc)  # 11:30 IST
    assert pick_assignee(db_session, org_id, None, now=late) == tc.id
    assert pick_assignee(db_session, org_id, None, now=midday) is None


def test_working_hours_days_are_read_in_the_rules_own_timezone(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc = _telecaller(db_session, org_id, name="Weekday")
    _rule(db_session, org_id,
          guards={"timezone": "Asia/Kolkata",
                  "working_hours": {"start": "00:00", "end": "23:59", "days": [0, 1, 2, 3, 4]}},
          action={"type": "assign", "mode": "round_robin"})

    monday = datetime(2026, 9, 21, 6, 0, tzinfo=timezone.utc)
    sunday = datetime(2026, 9, 20, 6, 0, tzinfo=timezone.utc)
    assert monday.astimezone(IST).weekday() == 0 and sunday.astimezone(IST).weekday() == 6
    assert pick_assignee(db_session, org_id, None, now=monday) == tc.id
    assert pick_assignee(db_session, org_id, None, now=sunday) is None


def test_exclusion_keeps_the_previous_owner_out_of_the_answer(client, db_session):
    """What re-churn is built on: the same rule set, minus one person."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    a = _telecaller(db_session, org_id, name="A", user_id="a")
    b = _telecaller(db_session, org_id, name="B", user_id="b")

    assert pick_assignee(db_session, org_id, None) == a.id
    assert pick_assignee(db_session, org_id, None, exclude={a.id}) == b.id
    assert pick_assignee(db_session, org_id, None, exclude={a.id, b.id}) is None


def test_rules_never_reach_across_organisations(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    mine = _telecaller(db_session, org_id, name="Mine")
    other_org = _org(db_session)
    theirs = _telecaller(db_session, other_org.id, name="Theirs")
    _rule(db_session, other_org.id, match={"source": "web"},
          action={"type": "assign", "mode": "specific", "user_id": theirs.id})

    assert pick_assignee(db_session, org_id, None, source="web") == mine.id


# ---------------------------------------------------------------------------
# Validation and loop protection (service level)
# ---------------------------------------------------------------------------

def test_a_rule_whose_action_raises_its_own_trigger_is_refused(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]

    with pytest.raises(RuleValidationError) as exc:
        automation.validate_rule(
            db_session, org_id, trigger="stage_changed",
            match=None, action={"type": "set_stage", "stage": "Contacted"}, guards=None,
        )
    assert "trigger itself" in str(exc.value)

    # The same action under a DIFFERENT trigger is legitimate and must save.
    automation.validate_rule(
        db_session, org_id, trigger="lead_created",
        match=None, action={"type": "set_stage", "stage": "Assigned"}, guards=None,
    )


def test_sla_breached_to_assign_is_allowed_because_that_is_re_churn(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc = _telecaller(db_session, org_id)
    clean = automation.validate_rule(
        db_session, org_id, trigger="sla_breached", match=None,
        action={"type": "assign", "mode": "specific", "user_id": tc.id}, guards=None,
    )
    assert clean["action"]["user_id"] == tc.id


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------

def test_founder_can_create_list_reorder_toggle_and_delete(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    headers = _auth(founder["access_token"])
    a = _telecaller(db_session, org_id, name="A")
    b = _telecaller(db_session, org_id, name="B")

    first = client.post("/api/automation-rules", headers=headers, json={
        "name": "Meta to A", "match": {"source": "meta"},
        "action": {"type": "assign", "mode": "specific", "user_id": a.id},
    })
    assert first.status_code == 201, first.text
    second = client.post("/api/automation-rules", headers=headers, json={
        "name": "Everything to B",
        "action": {"type": "assign", "mode": "specific", "user_id": b.id},
    })
    assert second.status_code == 201
    # New rules append, so the first one created still wins.
    assert [r["position"] for r in client.get("/api/automation-rules", headers=headers).json()["rules"]] == [0, 1]
    assert pick_assignee(db_session, org_id, None, source="meta") == a.id

    reordered = client.post("/api/automation-rules/reorder", headers=headers,
                            json={"ids": [second.json()["id"], first.json()["id"]]})
    assert reordered.status_code == 200
    db_session.expire_all()
    assert pick_assignee(db_session, org_id, None, source="meta") == b.id

    toggled = client.patch(f"/api/automation-rules/{second.json()['id']}", headers=headers,
                           json={"enabled": False})
    assert toggled.status_code == 200 and toggled.json()["enabled"] is False
    db_session.expire_all()
    assert pick_assignee(db_session, org_id, None, source="meta") == a.id

    deleted = client.delete(f"/api/automation-rules/{first.json()['id']}", headers=headers)
    assert deleted.status_code == 200
    assert len(client.get("/api/automation-rules", headers=headers).json()["rules"]) == 1


def test_the_api_refuses_a_self_triggering_rule(client, db_session):
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    res = client.post("/api/automation-rules", headers=headers, json={
        "name": "Loop", "trigger": "stage_changed",
        "action": {"type": "set_stage", "stage": "Contacted"},
    })
    assert res.status_code == 422
    assert "trigger itself" in res.json()["detail"]


def test_the_api_refuses_percentages_that_do_not_add_up(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    headers = _auth(founder["access_token"])
    a = _telecaller(db_session, org_id, name="A")
    b = _telecaller(db_session, org_id, name="B")
    res = client.post("/api/automation-rules", headers=headers, json={
        "name": "Bad split",
        "action": {"type": "assign", "mode": "percentage", "split": [
            {"user_id": a.id, "percent": 60}, {"user_id": b.id, "percent": 30}]},
    })
    assert res.status_code == 422
    assert "100" in res.json()["detail"]


def test_a_rule_cannot_name_another_orgs_telecaller(client, db_session):
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    other_org = _org(db_session)
    theirs = _telecaller(db_session, other_org.id, name="Theirs")
    res = client.post("/api/automation-rules", headers=headers, json={
        "name": "Cross-org", "action": {"type": "assign", "mode": "specific", "user_id": theirs.id},
    })
    assert res.status_code == 422


def test_another_orgs_rule_is_a_404_not_a_403(client, db_session):
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    other_org = _org(db_session)
    theirs = _rule(db_session, other_org.id, name="Theirs")

    assert client.patch(f"/api/automation-rules/{theirs.id}", headers=headers,
                        json={"enabled": False}).status_code == 404
    assert client.delete(f"/api/automation-rules/{theirs.id}", headers=headers).status_code == 404


def test_a_telecaller_cannot_read_or_write_routing_policy(client, db_session):
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    tc = _telecaller(db_session, org_id)
    token = create_access_token({"sub": tc.id, "org_id": org_id, "role": "telecaller"})

    assert client.get("/api/automation-rules", headers=_auth(token)).status_code == 403
    assert client.post("/api/automation-rules", headers=_auth(token), json={
        "name": "Mine", "action": {"type": "assign", "mode": "round_robin"}}).status_code == 403


def test_a_partial_reorder_is_refused(client, db_session):
    """With first-match-wins, a partial list leaves "which rule wins?" up to
    whatever the client happened to send."""
    founder = _register_founder(client)
    org_id = founder["user"]["org_id"]
    headers = _auth(founder["access_token"])
    one = _rule(db_session, org_id, name="one", position=0)
    _rule(db_session, org_id, name="two", position=1)

    res = client.post("/api/automation-rules/reorder", headers=headers, json={"ids": [one.id]})
    assert res.status_code == 422


def test_changing_only_the_trigger_is_still_checked_for_loops(client, db_session):
    """A one-field PATCH can turn a legal rule into a self-triggering one, so
    the whole rule is re-validated even when the action was not sent."""
    founder = _register_founder(client)
    headers = _auth(founder["access_token"])
    created = client.post("/api/automation-rules", headers=headers, json={
        "name": "Stage setter", "trigger": "lead_created",
        "action": {"type": "set_stage", "stage": "Assigned"},
    })
    assert created.status_code == 201

    res = client.patch(f"/api/automation-rules/{created.json()['id']}", headers=headers,
                       json={"trigger": "stage_changed"})
    assert res.status_code == 422
