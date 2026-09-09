"""Phase 1 of the architecture plan: the pipeline runs as Celery tasks.

Everything here runs in EAGER mode (no broker — see conftest), which is also
the dev/no-Redis mode the app must keep working in. What is pinned:

  - POST /upload still returns 202 first and the job still reaches "done"
    without Redis: eager dispatch from a request handler goes through
    BackgroundTasks, not inline (app.workers.dispatch.enqueue).
  - The upload writes straight to storage — no temp file (audit finding #10).
  - process_recording is idempotent: a redelivery for a completed call never
    re-bills STT/LLM.
  - recover_stuck_jobs ENQUEUES (routing memory/brief rows by prefix) instead
    of running pipelines inline; in broker mode it leaves fresh running rows
    alone (they may be executing on a live worker).
  - The memory and brief tasks write their own processing_jobs rows and the
    brief releases its lock / sets its cooldown.
  - The lock abstraction: in-process fallback expires; the Redis one uses
    SET NX PX.
  - Eager retries actually re-run the task (the autoretry policy the tasks
    rely on).
"""

import os
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import tempfile

import app.utils.sarvam as sarvam
from app.models import AudioCall, LeadAnalysis, ProcessingJob
from app.services import memory, pipeline
from app.storage import resolve
from app.workers import dispatch, locks
from app.workers.celery_app import celery_app, is_eager
from app.workers.tasks import (
    brief_job_key,
    build_precall_brief,
    memory_job_key,
    process_recording,
    rebuild_memory,
)
from test_upload_pipeline_integration import (
    _GOOD_TRANSCRIPT,
    _canned_sarvam_extract,
    _redirect_local_storage,
    _register_founder,
    _upload,
)


# ---------------------------------------------------------------------------
# Upload contract survives without Redis
# ---------------------------------------------------------------------------

def test_eager_upload_returns_202_and_job_reaches_done(client, db_session, monkeypatch, tmp_path):
    assert is_eager(), "suite must run without a broker"
    _redirect_local_storage(monkeypatch, tmp_path)
    token = _register_founder(client)["access_token"]

    # The upload used to round-trip through a temp file that leaked; now the
    # bytes go straight to the storage backend. Record any temp file created.
    created = []
    real_ntf = tempfile.NamedTemporaryFile

    def _recording_ntf(*a, **kw):
        f = real_ntf(*a, **kw)
        created.append(f.name)
        return f

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", _recording_ntf)

    with patch.object(sarvam, "transcribe_file", return_value=dict(_GOOD_TRANSCRIPT)), \
         patch.object(sarvam, "sarvam_extract", side_effect=_canned_sarvam_extract):
        res = _upload(client, token, content=b"ID3phase1 eager", phone="+919876511001")

    assert res.status_code == 202, res.text
    call_id = res.json()["call_id"]

    # BackgroundTasks ran the task after the response, in-process.
    job = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first()
    assert job is not None and (job.stage, job.status) == ("done", "done"), (job.stage, job.status, job.error)
    assert job.org_id, "upload stamps org_id on the job row"
    la = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    assert la is not None and la.status == "completed"

    # The existing poll endpoint still reports the pipeline as finished.
    status_res = client.get(f"/api/calls/{call_id}/processing-status", headers={"Authorization": f"Bearer {token}"})
    assert status_res.status_code == 200, status_res.text
    assert status_res.json()["current_stage"] == "done" and status_res.json()["failed"] is False

    assert created == [], "upload must write to storage directly, not via a temp file"
    stored = db_session.query(AudioCall).filter(AudioCall.call_id == call_id).one().audio_file_url
    assert stored.startswith("local://") and resolve(stored).exists()

    # The memory rebuild was enqueued as its own task with its own row, and the
    # recording's row stayed "done" whatever happened to it (every live LLM
    # call is blocked in tests, so it fails).
    assert dispatch.drain_eager(timeout=15.0)
    mem = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == memory_job_key(call_id)).first()
    assert mem is not None and mem.stage == "memory" and mem.status in ("done", "failed")
    db_session.expire_all()
    job = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first()
    assert (job.stage, job.status) == ("done", "done")


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

def _seed_completed_call(db_session, call_id="call_phase1_idem_0001", org_id="org-p1"):
    db_session.add(AudioCall(call_id=call_id, org_id=org_id, transcript={"turns": [{"role": "AGENT", "content": "hi"}]},
                             audio_file_url="local://x"))
    db_session.add(LeadAnalysis(id="la-" + call_id, call_id=call_id, org_id=org_id, status="completed",
                                lead_verdict="Hot", bant_score=70))
    db_session.commit()
    return call_id


def test_process_recording_is_idempotent_on_a_completed_analysis(db_session, monkeypatch):
    call_id = _seed_completed_call(db_session)

    def _must_not_transcribe(*a, **kw):
        raise AssertionError("STT must not run again for a completed call")

    monkeypatch.setattr(sarvam, "transcribe_file", _must_not_transcribe)
    monkeypatch.setattr(pipeline, "enqueue", lambda *a, **kw: None)  # no memory follow-up here

    for _ in range(2):  # a redelivery looks exactly like the first delivery
        result = process_recording.apply(args=[call_id, "/nonexistent/audio.mp3"])
        assert result.successful(), result.result

    job = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first()
    assert job is not None and (job.stage, job.status) == ("done", "done")
    la = db_session.query(LeadAnalysis).filter(LeadAnalysis.call_id == call_id).first()
    assert la.lead_verdict == "Hot" and la.bant_score == 70, "existing analysis untouched"


# ---------------------------------------------------------------------------
# Recovery enqueues
# ---------------------------------------------------------------------------

def test_recover_stuck_jobs_enqueues_instead_of_executing(db_session, monkeypatch):
    now = datetime.now(timezone.utc)
    db_session.add_all([
        ProcessingJob(id="j1", call_id="call_stuck_1", audio_path="/tmp/a.mp3", stage="transcribe",
                      status="running", attempts=1, max_attempts=3, updated_at=now),
        ProcessingJob(id="j2", call_id=memory_job_key("call_done_2"), org_id="org-p1", stage="memory",
                      status="failed", attempts=1, max_attempts=3, updated_at=now),
        ProcessingJob(id="j3", call_id=brief_job_key("org-p1", "9063290012"), org_id="org-p1", stage="brief",
                      status="running", attempts=0, max_attempts=3, updated_at=now),
        ProcessingJob(id="j4", call_id="call_exhausted_4", audio_path="/tmp/d.mp3", stage="analyse",
                      status="running", attempts=3, max_attempts=3, updated_at=now),
        ProcessingJob(id="j5", call_id="call_finished_5", audio_path="/tmp/e.mp3", stage="done",
                      status="done", attempts=1, max_attempts=3, updated_at=now),
    ])
    db_session.commit()

    enqueued = []
    monkeypatch.setattr(pipeline, "enqueue", lambda task, *args, **kw: enqueued.append((task.name, args)))

    def _never_inline(*a, **kw):
        raise AssertionError("recovery must not run the pipeline inline")

    monkeypatch.setattr(pipeline, "run_pipeline", _never_inline)
    monkeypatch.setattr(memory, "rebuild_memory_job", _never_inline)

    assert pipeline.recover_stuck_jobs() == 2
    assert sorted(enqueued) == [
        ("leadpilot.process_recording", ("call_stuck_1", "/tmp/a.mp3")),
        ("leadpilot.rebuild_memory", ("call_done_2", "org-p1")),
    ]

    db_session.expire_all()
    by_key = {j.call_id: j for j in db_session.query(ProcessingJob).all()}
    brief = by_key[brief_job_key("org-p1", "9063290012")]
    assert brief.status == "failed" and "interrupted" in brief.error, "briefs are lazy: fail, don't replay"
    exhausted = by_key["call_exhausted_4"]
    assert (exhausted.stage, exhausted.status) == ("failed", "failed")
    assert by_key["call_finished_5"].status == "done"


def test_recovery_in_broker_mode_leaves_fresh_running_rows_alone(db_session, monkeypatch):
    """With a real worker, a row that is 'running' at web-process startup may be
    executing right now on a worker that did not restart. Only rows older than
    the task hard time limit (or explicitly failed) are re-enqueued."""
    now = datetime.now(timezone.utc)
    old = now - timedelta(seconds=pipeline.RECOVERY_STALE_AFTER_SECONDS + 60)
    db_session.add_all([
        ProcessingJob(id="f1", call_id="call_fresh", audio_path="/tmp/f.mp3", stage="transcribe",
                      status="running", attempts=1, max_attempts=3, updated_at=now),
        ProcessingJob(id="f2", call_id="call_stale", audio_path="/tmp/s.mp3", stage="transcribe",
                      status="running", attempts=1, max_attempts=3, updated_at=old),
        ProcessingJob(id="f3", call_id="call_failed_fresh", audio_path="/tmp/g.mp3", stage="analyse",
                      status="failed", attempts=1, max_attempts=3, updated_at=now),
    ])
    db_session.commit()

    monkeypatch.setattr(pipeline, "is_eager", lambda: False)
    enqueued = []
    monkeypatch.setattr(pipeline, "enqueue", lambda task, *args, **kw: enqueued.append(args[0]))

    assert pipeline.recover_stuck_jobs() == 2
    assert sorted(enqueued) == ["call_failed_fresh", "call_stale"]


def test_recovery_runs_through_the_bounded_eager_pool(db_session, monkeypatch):
    """Eager mode: recovered jobs run detached (recover_stuck_jobs returns at
    once) and never more than EAGER_CONCURRENCY at a time."""
    import threading

    running, peak, mutex = {"n": 0}, {"n": 0}, threading.Lock()

    def fake_pipeline(call_id, audio_path):
        with mutex:
            running["n"] += 1
            peak["n"] = max(peak["n"], running["n"])
        time.sleep(0.1)
        with mutex:
            running["n"] -= 1

    monkeypatch.setattr(pipeline, "run_pipeline", fake_pipeline)
    n = dispatch.EAGER_CONCURRENCY + 3
    db_session.add_all(
        ProcessingJob(id=f"p{i}", call_id=f"call_pool_{i}", audio_path=f"/tmp/{i}.mp3", stage="transcribe",
                      status="running", attempts=0, max_attempts=3)
        for i in range(n)
    )
    db_session.commit()

    started = time.monotonic()
    assert pipeline.recover_stuck_jobs() == n
    assert time.monotonic() - started < 0.1, "must enqueue and return, not wait for the jobs"
    assert dispatch.drain_eager(timeout=10.0)
    assert 1 < peak["n"] <= dispatch.EAGER_CONCURRENCY


# ---------------------------------------------------------------------------
# Memory and brief tasks own a job row
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ok, status", [(True, "done"), (False, "failed")])
def test_rebuild_memory_task_writes_its_own_job_row(db_session, monkeypatch, ok, status):
    call_id = _seed_completed_call(db_session, call_id="call_phase1_mem_0001")
    monkeypatch.setattr(memory, "rebuild_memory_job", lambda cid, org: ok)

    result = rebuild_memory.apply(args=[call_id, "org-p1"])
    assert result.successful()

    row = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == memory_job_key(call_id)).first()
    assert row is not None
    assert (row.stage, row.status, row.org_id, row.attempts) == ("memory", status, "org-p1", 1)
    assert (row.error is None) is ok
    assert db_session.query(ProcessingJob).filter(ProcessingJob.call_id == call_id).first() is None, \
        "the recording's own row is never touched by the memory task"


def test_build_precall_brief_task_writes_job_row_and_releases_lock(db_session, monkeypatch):
    org, key = "org-p1", "9063290012"
    inflight = memory.brief_lock_key("inflight", org, key)
    cooldown = memory.brief_lock_key("cooldown", org, key)

    # Scheduling takes the in-flight lock and enqueues exactly once.
    enqueued = []
    monkeypatch.setattr(memory, "enqueue", lambda task, *args, **kw: enqueued.append(args))
    assert memory.schedule_precall_brief(org, key, "Kalyan", "hot") is True
    assert memory.schedule_precall_brief(org, key, "Kalyan", "hot") is False, "second open must not enqueue"
    assert len(enqueued) == 1 and locks.get_lock().is_held(inflight)

    # A successful generation: row done, lock released, no cooldown.
    monkeypatch.setattr(memory, "build_precall_brief", lambda *a, **kw: {"status": "ready", "brief": {"opening_line": "hi"}})
    assert build_precall_brief.apply(args=[org, key, "Kalyan", "hot"]).successful()
    row = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == brief_job_key(org, key)).first()
    assert row is not None and (row.stage, row.status, row.org_id) == ("brief", "done", org)
    assert not locks.get_lock().is_held(inflight) and not locks.get_lock().is_held(cooldown)

    # A failed generation: row failed, lock released, cooldown set so the
    # next screen open does not start another doomed job.
    assert memory.schedule_precall_brief(org, key, "Kalyan", "hot") is True
    monkeypatch.setattr(memory, "build_precall_brief", lambda *a, **kw: {"status": "error"})
    assert build_precall_brief.apply(args=[org, key, "Kalyan", "hot"]).successful()
    db_session.expire_all()
    row = db_session.query(ProcessingJob).filter(ProcessingJob.call_id == brief_job_key(org, key)).first()
    assert row.status == "failed" and row.error
    assert not locks.get_lock().is_held(inflight) and locks.get_lock().is_held(cooldown)
    assert memory.schedule_precall_brief(org, key, "Kalyan", "hot") is False
    assert memory.schedule_precall_brief(org, key, "Kalyan", "hot", force=True) is True, "force clears the cooldown"


# ---------------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------------

def test_local_lock_is_exclusive_and_expires():
    lock = locks.LocalLock()
    assert lock.acquire("k", ttl_seconds=0.05)
    assert lock.is_held("k")
    assert not lock.acquire("k", ttl_seconds=0.05), "held keys are exclusive"
    time.sleep(0.08)
    assert not lock.is_held("k"), "expired keys read as free"
    assert lock.acquire("k", ttl_seconds=10)
    lock.release("k")
    assert not lock.is_held("k") and lock.acquire("k", ttl_seconds=10)


class _FakeRedis:
    """Just enough of redis-py for RedisLock: SET NX PX, DELETE, EXISTS."""

    def __init__(self):
        self.store = {}
        self.calls = []

    def set(self, name, value, nx=False, px=None, **kw):
        self.calls.append(("set", name, nx, px))
        if nx and name in self.store:
            return None
        self.store[name] = value
        return True

    def delete(self, name):
        return int(self.store.pop(name, None) is not None)

    def exists(self, name):
        return int(name in self.store)


def test_redis_lock_uses_set_nx_with_ttl():
    fake = _FakeRedis()
    lock = locks.RedisLock(client=fake)
    assert lock.acquire("brief:inflight:o:c", ttl_seconds=1.5)
    assert fake.calls == [("set", "leadpilot:lock:brief:inflight:o:c", True, 1500)]
    assert not lock.acquire("brief:inflight:o:c", ttl_seconds=1.5)
    assert lock.is_held("brief:inflight:o:c")
    lock.release("brief:inflight:o:c")
    assert not lock.is_held("brief:inflight:o:c")


def test_get_lock_picks_redis_only_for_a_redis_url(monkeypatch):
    locks.use(None)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("CELERY_BROKER_URL", "amqp://guest@localhost//")
    assert isinstance(locks.get_lock(), locks.LocalLock), "a non-Redis broker cannot back SET NX"

    locks.use(None)
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(locks, "RedisLock", lambda url=None, client=None: ("redis", url))
    assert locks.get_lock() == ("redis", "redis://localhost:6379/0")
    locks.use(None)


# ---------------------------------------------------------------------------
# Dispatch + retry mechanics
# ---------------------------------------------------------------------------

class _FakeTask:
    name = "leadpilot.fake"

    def __init__(self):
        self.delayed = []

    def delay(self, *args, **kwargs):
        self.delayed.append((args, kwargs))
        return type("R", (), {"id": "fake-id"})()

    def apply(self, args=None, kwargs=None):
        raise AssertionError("broker mode must not apply() in-process")


def test_enqueue_uses_delay_when_a_broker_is_configured(monkeypatch):
    monkeypatch.setattr(dispatch, "is_eager", lambda: False)
    task = _FakeTask()
    dispatch.enqueue(task, "call_1", "/tmp/a.mp3")
    assert task.delayed == [(("call_1", "/tmp/a.mp3"), {})]


def test_enqueue_in_eager_mode_defers_to_background_tasks_when_given():
    from fastapi import BackgroundTasks

    ran = []
    task = _FakeTask()
    task.apply = lambda args=None, kwargs=None: ran.append(tuple(args)) or type("R", (), {"failed": lambda self: False})()
    bt = BackgroundTasks()
    assert dispatch.enqueue(task, "call_1", "/tmp/a.mp3", background_tasks=bt) is None
    assert ran == [], "must not run inline in the request"
    assert len(bt.tasks) == 1
    bt.tasks[0].func(*bt.tasks[0].args)
    assert ran == [("call_1", "/tmp/a.mp3")]


def test_eager_autoretry_reruns_a_failing_task():
    attempts = []

    @celery_app.task(bind=True, name="leadpilot.test_flaky", autoretry_for=(RuntimeError,),
                     retry_backoff=True, max_retries=3)
    def flaky(self):
        attempts.append(self.request.retries)
        if len(attempts) < 3:
            raise RuntimeError("transient")
        return "ok"

    result = flaky.apply()
    assert result.successful() and result.result == "ok"
    assert attempts == [0, 1, 2]
