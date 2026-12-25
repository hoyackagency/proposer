"""GET /ai/status: whether the AI service can write and review, for anyone signed in and with no profile or model name."""

import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core import auth
from app.core.config import get_settings
from app.main import app
from app.schemas.adversarial import default_reviewers
from app.services import llm_status, runtime_resolver
from tests.test_recordings_internal_only import REFUSAL, env  # noqa: F401
from tests.settings_fixtures import CLIENT_ORG

STATUS = "/api/v1/ai/status"
SEATS = [reviewer.profile for reviewer in default_reviewers()]


@pytest.fixture
def client(monkeypatch):
    llm_status.cache_clear()
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    yield TestClient(app)
    llm_status.cache_clear()


def attest(tmp_path, monkeypatch, *names) -> None:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"verified_at": time.time(), "profiles": {name: {"model": "secret-model"} for name in names}}))
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(path))


def words(client) -> tuple[str, str]:
    llm_status.cache_clear()
    body = client.get(STATUS).json()
    assert set(body) == {"writing", "reviews", "checked_at"}
    return body["writing"], body["reviews"]


def test_writing_needs_the_writer_and_reviews_need_one_reviewer_that_is_not_on_hold(client, tmp_path, monkeypatch):
    attest(tmp_path, monkeypatch, "proposal-writer", SEATS[0])
    assert words(client) == ("ready", "ready")
    monkeypatch.setattr(llm_status, "_quarantined", lambda session: [{"profile": SEATS[0], "slots": 1, "since": None}])
    assert words(client) == ("ready", "unavailable")
    attest(tmp_path, monkeypatch, SEATS[1])
    assert words(client) == ("unavailable", "ready")
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: "ConnectError")
    assert words(client) == ("unavailable", "unavailable")


def test_a_runtime_whose_manifest_was_not_read_lately_is_no_outage(client, db_session, monkeypatch):
    """Runtime-gateway mode: status() only looks at a manifest some call fetched minutes ago, so most of the time there
    is none. Only the gateway and the reviewers on hold count then."""
    monkeypatch.setattr(get_settings(), "runtime_gateway_url", "https://runtimes.test")
    with runtime_resolver.bind_membership(uuid4(), uuid4()):
        llm_status.cache_clear()
        assert llm_status.status(db_session)["profiles"]["writer"]["attested"] is False
        answer = llm_status.for_people(db_session)
        assert (answer["writing"], answer["reviews"]) == ("ready", "ready")
        llm_status.cache_clear()
        monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 503)
        answer = llm_status.for_people(db_session)
        assert (answer["writing"], answer["reviews"]) == ("unavailable", "unavailable")


def test_a_customer_reads_it_and_learns_no_name(env, monkeypatch, tmp_path):  # noqa: F811
    sign_in, _, _ = env
    llm_status.cache_clear()
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    monkeypatch.setattr(auth, "is_member", lambda *args: True)
    attest(tmp_path, monkeypatch, "proposal-writer", *SEATS)
    http = sign_in(CLIENT_ORG)
    answer = http.get(STATUS)
    assert answer.status_code == 200 and answer.json()["writing"] == "ready"
    assert not any(name in answer.text for name in ("proposal-writer", "secret-model", *SEATS))
    refused = http.get("/api/v1/llm/status")
    assert refused.status_code == 403 and REFUSAL in refused.text
    llm_status.cache_clear()
