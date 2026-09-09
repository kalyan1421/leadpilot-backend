"""Phase 6 — the weekly drift check (audit §5.5: "compares this week's verdict
distribution and mean BANT per org to the trailing 8 weeks; alerts on a shift").

Covers the pure comparison (drift_from_counts), the windowed SQL (drift),
the Celery task writing a founder notification only for orgs that drifted,
the beat registration, and the CLI wrapper.
"""

import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.models import AudioCall, LeadAnalysis, Notification, Organization
from app.services import ai_metrics
from app.services.ai_metrics import drift_from_counts

NOW = datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc)


def _counts(**verdicts):
    """{'Hot': (n, mean_bant), ...} -> the shape _verdict_counts returns."""
    return {v: {"n": n, "bant_sum": n * mean, "bant_n": n} for v, (n, mean) in verdicts.items()}


# ---------------------------------------------------------------------------
# pure comparison
# ---------------------------------------------------------------------------

def test_a_stable_week_raises_no_flags():
    baseline = _counts(Hot=(20, 75), Warm=(40, 55), Cold=(30, 35), Junk=(10, 10))
    recent = _counts(Hot=(3, 74), Warm=(5, 56), Cold=(4, 33), Junk=(1, 12))   # 23/38/31/8 %
    r = drift_from_counts(recent, baseline)
    assert r["drifted"] is False and r["flags"] == [] and r["insufficient_data"] is False
    assert r["baseline"]["shares"] == {"Hot": 20.0, "Warm": 40.0, "Cold": 30.0, "Junk": 10.0, "Other": 0.0}
    assert r["baseline"]["mean_bant"] == 48.5   # (20*75 + 40*55 + 30*35 + 10*10) / 100
    assert abs(r["deltas"]["mean_bant"]) < 10


def test_a_verdict_share_moving_more_than_15_points_is_flagged():
    baseline = _counts(Hot=(20, 70), Warm=(40, 50), Cold=(40, 30))
    recent = _counts(Hot=(8, 70), Warm=(6, 50), Cold=(6, 30))            # Hot 20% -> 40%
    r = drift_from_counts(recent, baseline)
    assert r["drifted"] is True
    assert [f["metric"] for f in r["flags"]] == ["share:Hot"]
    flag = r["flags"][0]
    assert (flag["baseline"], flag["recent"], flag["delta"], flag["threshold"]) == (20.0, 40.0, 20.0, 15.0)


def test_mean_bant_moving_more_than_10_points_is_flagged_even_with_stable_shares():
    baseline = _counts(Hot=(50, 60), Cold=(50, 40))    # mean 50
    recent = _counts(Hot=(5, 72), Cold=(5, 52))         # same shares, mean 62
    r = drift_from_counts(recent, baseline)
    assert [f["metric"] for f in r["flags"]] == ["mean_bant"]
    assert r["flags"][0]["delta"] == 12.0


def test_exactly_at_threshold_is_not_drift():
    baseline = _counts(Hot=(50, 50), Cold=(50, 50))
    recent = _counts(Hot=(65, 60), Cold=(35, 60))       # +15 pts share, +10 BANT: not "more than"
    r = drift_from_counts(recent, baseline)
    assert r["drifted"] is False


def test_an_empty_window_is_insufficient_data_not_drift():
    baseline = _counts(Hot=(50, 50), Cold=(50, 50))
    r = drift_from_counts({}, baseline)
    assert r["insufficient_data"] is True and r["drifted"] is False and r["flags"] == []
    assert r["recent"]["n"] == 0 and r["recent"]["mean_bant"] is None
    assert "Not enough data" in ai_metrics.drift_message(r)


def test_unknown_verdict_spellings_are_normalised_or_bucketed():
    counts = ai_metrics._window_summary({"Hot": {"n": 1, "bant_sum": 0, "bant_n": 0}})
    assert counts["shares"]["Hot"] == 100.0
    assert ai_metrics._normalise_verdict(" hot ") == "Hot"
    assert ai_metrics._normalise_verdict("WARM") == "Warm"
    assert ai_metrics._normalise_verdict("Lukewarm") == "Other"
    assert ai_metrics._normalise_verdict(None) == "Other"


# ---------------------------------------------------------------------------
# windowed SQL over lead_analysis
# ---------------------------------------------------------------------------

def _org(db, name="Acme"):
    org = Organization(id=str(uuid.uuid4()), name=name, slug=f"{name.lower()}-{uuid.uuid4().hex[:6]}")
    db.add(org)
    db.commit()
    return org


def _analysis(db, org_id, verdict, bant, when, status="completed"):
    call_id = f"call_{uuid.uuid4().hex[:10]}"
    db.add(AudioCall(call_id=call_id, org_id=org_id, transcript={"turns": []}, audio_file_url="local://x.mp3",
                     created_at=when, timestamp=when))
    db.add(LeadAnalysis(id=str(uuid.uuid4()), org_id=org_id, call_id=call_id, bant_score=bant,
                        lead_verdict=verdict, status=status, created_at=when))
    db.commit()


def _seed_stable_org(db, org_id):
    """8 baseline weeks of 50/50 Hot/Cold at BANT 70/30, then the same last week."""
    for week in range(1, 9):
        when = NOW - timedelta(days=7 * week + 1)
        _analysis(db, org_id, "Hot", 70, when)
        _analysis(db, org_id, "Cold", 30, when)
    for day in (1, 3):
        _analysis(db, org_id, "Hot", 70, NOW - timedelta(days=day))
        _analysis(db, org_id, "Cold", 30, NOW - timedelta(days=day))


def _seed_shifted_org(db, org_id):
    """Same baseline, but last week went all Hot."""
    for week in range(1, 9):
        when = NOW - timedelta(days=7 * week + 1)
        _analysis(db, org_id, "Hot", 70, when)
        _analysis(db, org_id, "Cold", 30, when)
    for day in (1, 2, 3, 4):
        _analysis(db, org_id, "Hot", 80, NOW - timedelta(days=day))


def test_drift_windows_use_the_last_7_days_against_the_8_weeks_before(db_session):
    org = _org(db_session)
    _seed_stable_org(db_session, org.id)
    # Rows the windows must ignore: not completed, older than 63 days, in the future.
    _analysis(db_session, org.id, "Junk", 0, NOW - timedelta(days=2), status="failed")
    _analysis(db_session, org.id, "Junk", 0, NOW - timedelta(days=2), status="not_relevant")
    _analysis(db_session, org.id, "Junk", 0, NOW - timedelta(days=70))
    _analysis(db_session, org.id, "Junk", 0, NOW + timedelta(days=1))

    r = ai_metrics.drift(db_session, org.id, now=NOW)

    assert r["recent"]["n"] == 4 and r["baseline"]["n"] == 16
    assert r["recent"]["shares"]["Junk"] == 0.0 and r["baseline"]["shares"]["Junk"] == 0.0
    assert r["recent"]["mean_bant"] == 50.0 and r["baseline"]["mean_bant"] == 50.0
    assert r["drifted"] is False
    assert r["recent"]["from"] == (NOW - timedelta(days=7)).isoformat()
    assert r["baseline"]["from"] == (NOW - timedelta(days=63)).isoformat()
    assert r["baseline"]["to"] == r["recent"]["from"]
    assert r["org_id"] == org.id and r["computed_at"] == NOW.isoformat()


def test_drift_flags_a_shifted_week_and_not_a_stable_one(db_session):
    stable, shifted = _org(db_session, "Stable"), _org(db_session, "Shifted")
    _seed_stable_org(db_session, stable.id)
    _seed_shifted_org(db_session, shifted.id)

    assert ai_metrics.drift(db_session, stable.id, now=NOW)["drifted"] is False

    r = ai_metrics.drift(db_session, shifted.id, now=NOW)
    assert r["drifted"] is True
    metrics = {f["metric"] for f in r["flags"]}
    assert metrics == {"share:Hot", "share:Cold", "mean_bant"}     # 50->100, 50->0, 50->80
    assert "Hot share 50% -> 100% (+50 pts)" in ai_metrics.drift_message(r)
    assert "mean BANT 50 -> 80 (+30)" in ai_metrics.drift_message(r)


def test_drift_is_org_scoped(db_session):
    a, b = _org(db_session, "Org A"), _org(db_session, "Org B")
    _seed_shifted_org(db_session, b.id)
    r = ai_metrics.drift(db_session, a.id, now=NOW)
    assert r["recent"]["n"] == 0 and r["insufficient_data"] is True


# ---------------------------------------------------------------------------
# the Celery task, the beat schedule, the CLI
# ---------------------------------------------------------------------------

def test_weekly_task_notifies_founders_of_drifted_orgs_only(db_session, monkeypatch):
    from app.workers.tasks_ops import run_drift_report, weekly_drift_report

    stable, shifted, empty = _org(db_session, "Stable"), _org(db_session, "Shifted"), _org(db_session, "Empty")
    _seed_stable_org(db_session, stable.id)
    _seed_shifted_org(db_session, shifted.id)
    monkeypatch.setattr(ai_metrics, "utcnow", lambda: NOW)

    result = weekly_drift_report.apply()
    assert result.successful(), result.result
    summary = result.result

    assert summary["orgs"] == 3 and summary["drifted"] == [shifted.id]
    assert set(summary["reports"]) == {stable.id, shifted.id, empty.id}
    assert summary["reports"][empty.id]["insufficient_data"] is True
    json.dumps(summary)   # the result backend serialises JSON

    notes = db_session.query(Notification).all()
    assert len(notes) == 1
    note = notes[0]
    assert (note.org_id, note.type, note.severity, note.entity_id) == (shifted.id, "ai_drift", "warning", shifted.id)
    assert "Hot share 50% -> 100%" in note.message

    # Running it again with notifications off adds nothing.
    run_drift_report(db_session, now=NOW, notify=False)
    assert db_session.query(Notification).count() == 1


def test_beat_schedule_registers_the_weekly_drift_task():
    import app.workers.beat as beat
    from app.workers.celery_app import celery_app

    assert beat.app is celery_app
    entry = celery_app.conf.beat_schedule["weekly-drift-report"]
    assert entry["task"] == "leadpilot.weekly_drift_report"
    assert entry["options"] == {"queue": "default"}
    sched = entry["schedule"]
    # Monday 03:00 IST is Sunday 21:30 UTC (the app runs Celery in UTC).
    assert (sched.minute, sched.hour, sched.day_of_week) == ({30}, {21}, {0})
    assert "leadpilot.weekly_drift_report" in celery_app.tasks
    assert celery_app.conf.timezone == "UTC"


def _load_script(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"scripts_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_drift_report_script_prints_one_org_or_all(db_session, capsys):
    script = _load_script("drift_report")
    stable, shifted = _org(db_session, "Stable"), _org(db_session, "Shifted")
    _seed_stable_org(db_session, stable.id)
    _seed_shifted_org(db_session, shifted.id)

    assert script.run(["--org", shifted.id, "--now", NOW.isoformat()], db=db_session) == 0
    out = capsys.readouterr().out
    assert "DRIFTED" in out and "Hot share 50% -> 100%" in out

    assert script.run(["--all", "--json", "--now", NOW.isoformat()], db=db_session) == 0
    reports = json.loads(capsys.readouterr().out)
    assert reports[stable.id]["drifted"] is False and reports[shifted.id]["drifted"] is True
    assert db_session.query(Notification).count() == 0      # no --notify, no writes

    assert script.run(["--org", shifted.id, "--now", NOW.isoformat(), "--notify"], db=db_session) == 0
    assert db_session.query(Notification).filter(Notification.org_id == shifted.id).count() == 1
