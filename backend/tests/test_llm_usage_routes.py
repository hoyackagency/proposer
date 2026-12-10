"""WS14: GET /llm/usage, /llm/usage/calls and /llm/status."""

import json
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.core import db
from app.core.config import get_settings
from app.main import app
from app.models.llm_call import LlmCall
from app.schemas.adversarial import default_reviewers
from app.services import llm_status

PROPOSAL, PANEL, RUN = uuid4(), uuid4(), uuid4()


def now() -> datetime:
    return datetime.now(timezone.utc)


def row(caller, profile, tokens, latency, outcome="ok", age_hours=1, model="m1", **ids) -> LlmCall:
    return LlmCall(
        caller=caller, profile=profile, requested_model="hermes-agent", effective_model=model,
        total_tokens=tokens, prompt_tokens=tokens - 1, completion_tokens=1, reasoning_tokens=0,
        latency_ms=latency, outcome=outcome, started_at=now() - timedelta(hours=age_hours), **ids,
    )


@pytest.fixture
def client():
    llm_status.cache_clear()
    yield TestClient(app)
    llm_status.cache_clear()


@pytest.fixture
def seeded():
    with Session(db.engine) as s:
        s.add_all([
            # A pre-WS18 caller nothing emits any more: history rows still group and filter by their stored string.
            row("writer.crew", "proposal-writer", 1000, 100, proposal_id=PROPOSAL, agent_run_id=RUN, age_hours=3),
            row("review.attempt", "adversary-ceo-sol", 400, 200, proposal_id=PROPOSAL, panel_id=PANEL, model="m2",
                age_hours=2),
            row("review.attempt", "adversary-cfo-sol", 300, 300, proposal_id=PROPOSAL, panel_id=PANEL, model="m2"),
            row("review.attempt", "adversary-cto-sol", 0, 999, outcome="error", proposal_id=PROPOSAL, panel_id=PANEL,
                model="m2", age_hours=0.5),
            row("visuals.scenes", "art-director", 50, 10, age_hours=24 * 30),
        ])
        s.commit()


def test_usage_totals_grouping_and_percentiles(client, seeded) -> None:
    body = client.get("/api/v1/llm/usage").json()
    assert body["truncated"] is False
    t = body["totals"]
    assert (t["calls"], t["total_tokens"], t["errors"]) == (4, 1700, 1)
    assert t["latency_ms"] == {"p50": 200, "p95": 300}  # ok rows only: 100, 200, 300
    assert [g["caller"] for g in body["by_caller"]] == ["writer.crew", "review.attempt"]
    review = body["by_caller"][1]
    assert (review["calls"], review["total_tokens"], review["errors"], review["latency_ms_p50"]) == (3, 700, 1, 200)
    assert [g["profile"] for g in body["by_profile"]][0] == "proposal-writer"
    assert {g["model"] for g in body["by_model"]} == {"m1", "m2"}


def test_usage_window_and_proposal_filter(client, seeded) -> None:
    assert client.get("/api/v1/llm/usage", params={"since": "60d"}).json()["totals"]["calls"] == 5
    assert client.get("/api/v1/llm/usage", params={"since": "90m"}).status_code == 422
    one = client.get("/api/v1/llm/usage", params={"proposal_id": str(PROPOSAL), "since": "2h"}).json()
    assert one["totals"]["calls"] == 2 and one["window"]["proposal_id"] == str(PROPOSAL)
    iso = (datetime.now(timezone.utc) - timedelta(hours=2.5)).isoformat()
    assert client.get("/api/v1/llm/usage", params={"since": iso}).json()["totals"]["calls"] == 3


def test_empty_window_is_zeros(client) -> None:
    body = client.get("/api/v1/llm/usage").json()
    assert body["totals"]["calls"] == 0 and body["totals"]["latency_ms"] == {"p50": 0, "p95": 0}
    assert body["by_caller"] == [] and body["truncated"] is False


@pytest.mark.parametrize("bad", ["yesterday", "7w", "", "-1d", "99999999d", "999999999999h"])
def test_bad_since_is_422(client, bad) -> None:
    assert client.get("/api/v1/llm/usage", params={"since": bad}).status_code == 422
    assert client.get("/api/v1/llm/usage", params={"until": bad or "x"}).status_code == 422


def test_usage_truncates_at_the_row_bound(client, seeded, monkeypatch) -> None:
    monkeypatch.setattr("app.api.routes.llm.USAGE_ROW_LIMIT", 2)
    body = client.get("/api/v1/llm/usage").json()
    assert body["truncated"] is True and body["totals"]["calls"] == 2


def test_calls_filters_and_orders_newest_first(client, seeded) -> None:
    rows = client.get("/api/v1/llm/usage/calls", params={"proposal_id": str(PROPOSAL)}).json()
    assert len(rows) == 4
    starts = [r["started_at"] for r in rows]
    assert starts == sorted(starts, reverse=True)
    assert len(client.get("/api/v1/llm/usage/calls", params={"panel_id": str(PANEL)}).json()) == 3
    only = client.get("/api/v1/llm/usage/calls", params={"agent_run_id": str(RUN)}).json()
    assert [r["caller"] for r in only] == ["writer.crew"]
    assert "error" in only[0]
    assert len(client.get("/api/v1/llm/usage/calls", params={"limit": 2}).json()) == 2


def write_manifest(tmp_path, monkeypatch, age=0.0, drop=()):
    profiles = {r.profile: {"model": "x", "reasoning_effort": "high"} for r in default_reviewers()}
    profiles["proposal-writer"] = {"model": "gpt-w", "reasoning_effort": "max"}
    for name in drop:
        profiles.pop(name)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({
        "verified_at": time.time() - age, "profiles": profiles,
        "gateway": {"api_server_max_normalized_text_length": 1_048_576},
    }))
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(path))


def test_status_fresh_manifest(client, tmp_path, monkeypatch) -> None:
    write_manifest(tmp_path, monkeypatch, age=7200)
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    body = client.get("/api/v1/llm/status").json()
    assert body["gateway"] == {"ok": True, "health_status": 200}
    assert body["manifest"]["present"] and body["manifest"]["fresh"] and 7190 <= body["manifest"]["age_seconds"] <= 7300
    assert body["message_cap"] == {"chars": 1_048_576, "source": "manifest"}
    writer = body["profiles"]["writer"]
    assert writer == {"name": "proposal-writer", "attested": True, "model": "gpt-w", "reasoning_effort": "max"}
    assert body["profiles"]["art_director"]["attested"] is False
    assert body["profiles"]["reviewers"] == {"attested": 16, "expected": 16, "missing": [], "quarantined": []}
    assert body["checked_at"]


def test_status_lists_a_missing_reviewer(client, tmp_path, monkeypatch) -> None:
    write_manifest(tmp_path, monkeypatch, drop=("adversary-coo-grok",))
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    reviewers = client.get("/api/v1/llm/status").json()["profiles"]["reviewers"]
    assert reviewers == {"attested": 15, "expected": 16, "missing": ["adversary-coo-grok"], "quarantined": []}


def test_status_stale_manifest_is_not_fresh_and_attests_nothing(client, tmp_path, monkeypatch) -> None:
    write_manifest(tmp_path, monkeypatch, age=3 * 86_400)
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    body = client.get("/api/v1/llm/status").json()
    assert body["manifest"]["present"] is True and body["manifest"]["fresh"] is False
    assert body["message_cap"]["source"] == "default"
    assert body["profiles"]["reviewers"]["attested"] == 0 and body["profiles"]["writer"]["attested"] is False


def test_status_missing_manifest_and_gateway_down(client, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(tmp_path / "none.json"))
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: "ConnectError")
    body = client.get("/api/v1/llm/status")
    assert body.status_code == 200
    body = body.json()
    assert body["manifest"] == {"present": False, "age_seconds": None, "fresh": False, "verified_at": None}
    assert body["gateway"] == {"ok": False, "health_status": "ConnectError"}


def test_status_is_cached_for_a_minute(client, tmp_path, monkeypatch) -> None:
    write_manifest(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: calls.append(1) or 200)
    client.get("/api/v1/llm/status")
    client.get("/api/v1/llm/status")
    assert len(calls) == 1
    llm_status.cache_clear()
    client.get("/api/v1/llm/status")
    assert len(calls) == 2


def test_lifespan_does_not_wait_for_the_status_log(monkeypatch) -> None:
    started = time.monotonic()
    monkeypatch.setattr(llm_status, "status", lambda: time.sleep(3) or {})
    with TestClient(app):
        assert time.monotonic() - started < 2


def test_status_survives_a_database_failure_in_the_writer_profile(client, tmp_path, monkeypatch) -> None:
    write_manifest(tmp_path, monkeypatch)
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)

    def broken():
        raise RuntimeError("database is down")

    monkeypatch.setattr(llm_status, "default_hermes_profile", broken)
    response = client.get("/api/v1/llm/status")
    assert response.status_code == 200
    body = response.json()
    assert body["profiles"]["writer"] == {"name": None, "attested": False, "model": None, "reasoning_effort": None}
    assert body["gateway"] == {"ok": True, "health_status": 200}
    assert body["manifest"]["present"] is True and body["profiles"]["reviewers"]["attested"] == 16


def test_status_cache_is_scoped_to_the_bound_member(db_session, monkeypatch):
    from app.services import runtime_resolver

    monkeypatch.setattr(llm_status, "_build", lambda _: {"member": runtime_resolver.current_binding().membership_id})
    organization = uuid4()
    for member in (uuid4(), uuid4()):
        with runtime_resolver.bind_membership(organization, member):
            assert llm_status.status(db_session)["member"] == member
