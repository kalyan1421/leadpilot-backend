"""Phase 6 — the founder-facing AI ops endpoints (app/api/admin_ai.py).

Role gate (telecaller 403, founder 200), tenant scoping through a real
request (another org's ledger rows invisible), and the drift endpoint's
shape. The numbers themselves are pinned in test_w2_ops_metrics.py; here
the contract is the HTTP surface.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models import AudioCall, LeadAnalysis, User
from app.models_llm import LlmGeneration
from app.utils.security import create_access_token, hash_password

ENDPOINTS = [
    "/api/admin/ai/cost",
    "/api/admin/ai/cost?days=7",
    "/api/admin/ai/calls/call_x/generations",
    "/api/admin/ai/projection",
    "/api/admin/ai/drift",
]


def _register_founder(client, email="founder@example.com", org_name="Acme"):
    res = client.post("/api/auth/register", json={
        "org_name": org_name, "name": "Founder", "email": email, "password": "FounderPass123!"})
    assert res.status_code == 201, res.text
    body = res.json()
    return body["user"]["org_id"], {"Authorization": f"Bearer {body['access_token']}"}


def _telecaller_headers(db_session, org_id):
    user = User(id=str(uuid.uuid4()), org_id=org_id, email=f"{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=hash_password("TelecallerPass123!"), name="TC", role="telecaller", is_active=True)
    db_session.add(user)
    db_session.commit()
    token = create_access_token({"sub": user.id, "org_id": org_id, "role": "telecaller"})
    return {"Authorization": f"Bearer {token}"}


def _gen(db, org_id, call_id="call_x", cost="1.0", stage="score"):
    db.add(LlmGeneration(
        org_id=org_id, call_id=call_id, stage=stage, provider="sarvam", model="sarvam-105b",
        prompt_name="scoring", prompt_version="v3", prompt_sha256="0" * 64, temperature=0.1,
        max_output_tokens=8000, prompt_tokens=100, completion_tokens=50, latency_ms=1000,
        cost_inr=Decimal(cost), finish_reason="stop", raw_response="{}",
        created_at=datetime.now(timezone.utc) - timedelta(hours=1)))
    db.commit()


@pytest.mark.parametrize("path", ENDPOINTS)
def test_telecaller_gets_403(client, db_session, path):
    org_id, _ = _register_founder(client)
    res = client.get(path, headers=_telecaller_headers(db_session, org_id))
    assert res.status_code == 403, f"{path}: {res.status_code} {res.text}"


@pytest.mark.parametrize("path", ENDPOINTS)
def test_anonymous_gets_401(client, db_session, path):
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("path", ENDPOINTS)
def test_founder_gets_200(client, db_session, path):
    _, headers = _register_founder(client)
    res = client.get(path, headers=headers)
    assert res.status_code == 200, f"{path}: {res.status_code} {res.text}"


def test_cost_days_is_validated(client, db_session):
    _, headers = _register_founder(client)
    assert client.get("/api/admin/ai/cost?days=0", headers=headers).status_code == 422
    assert client.get("/api/admin/ai/cost?days=400", headers=headers).status_code == 422
    assert client.get("/api/admin/ai/cost?days=90", headers=headers).json()["days"] == 90


def test_cost_and_generations_are_scoped_to_the_callers_org(client, db_session):
    org_a, headers_a = _register_founder(client, "a@example.com", "Org A")
    org_b, headers_b = _register_founder(client, "b@example.com", "Org B")
    _gen(db_session, org_a, call_id="call_x", cost="1.0")
    _gen(db_session, org_b, call_id="call_x", cost="50.0")      # same call_id, other tenant
    _gen(db_session, org_b, call_id="call_b_only", cost="7.0")

    cost_a = client.get("/api/admin/ai/cost", headers=headers_a).json()
    cost_b = client.get("/api/admin/ai/cost", headers=headers_b).json()
    assert cost_a["org_id"] == org_a and cost_a["totals"] == {"calls": 1, "cost_inr": 1.0,
                                                               "by_stage": {"score": {"calls": 1, "cost_inr": 1.0}}}
    assert cost_b["totals"]["calls"] == 2 and cost_b["totals"]["cost_inr"] == 57.0

    gens_a = client.get("/api/admin/ai/calls/call_x/generations", headers=headers_a).json()
    assert gens_a["totals"]["generations"] == 1 and gens_a["totals"]["cost_inr"] == 1.0
    assert client.get("/api/admin/ai/calls/call_b_only/generations", headers=headers_a).json()["generations"] == []


def test_projection_is_scoped_to_the_callers_org(client, db_session):
    org_a, headers_a = _register_founder(client, "a@example.com", "Org A")
    org_b, _ = _register_founder(client, "b@example.com", "Org B")
    now = datetime.now(timezone.utc)
    db_session.add(AudioCall(call_id="call_b1", org_id=org_b, transcript={"turns": [{"timestamp": "60:00"}]},
                             audio_file_url="local://b.mp3", created_at=now - timedelta(days=1), timestamp=now))
    db_session.commit()
    _gen(db_session, org_b, call_id="call_b1", cost="10.0")

    body = client.get("/api/admin/ai/projection", headers=headers_a).json()
    assert body["org_id"] == org_a
    assert body["telecallers"] == [] and body["totals"]["projected_30d_inr"] == 0.0


def test_drift_endpoint_returns_the_report_with_a_message(client, db_session):
    org_a, headers_a = _register_founder(client, "a@example.com", "Org A")
    org_b, _ = _register_founder(client, "b@example.com", "Org B")
    now = datetime.now(timezone.utc)
    # only org B has analyses; org A must see an insufficient-data report, not B's
    db_session.add(AudioCall(call_id="call_b1", org_id=org_b, transcript={"turns": []},
                             audio_file_url="local://b.mp3", created_at=now, timestamp=now))
    db_session.add(LeadAnalysis(id=str(uuid.uuid4()), org_id=org_b, call_id="call_b1", bant_score=80,
                                lead_verdict="Hot", status="completed", created_at=now - timedelta(days=1)))
    db_session.commit()

    body = client.get("/api/admin/ai/drift", headers=headers_a).json()
    assert body["org_id"] == org_a
    assert body["insufficient_data"] is True and body["drifted"] is False and body["flags"] == []
    assert body["recent"]["n"] == 0 and body["baseline"]["n"] == 0
    assert "Not enough data" in body["message"]
    assert set(body["thresholds"]) == {"share_points", "bant_points"}
