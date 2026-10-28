import json
import logging
import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core import db
from app.core.config import get_settings
from app.models.llm_call import LlmCall
from app.services import llm_tasks
from app.services.llm_tasks import Persona, TaskSpec
from tests.test_llm_tasks import fake_gateway  # noqa: F401
from app.services.llm_ledger import attribution, close_call, current, open_call, usage_fields

P, R = uuid4(), uuid4()


@pytest.fixture
def ledger_db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "engine", engine)
    return engine


def get(engine, rid) -> LlmCall:
    with Session(engine) as s:
        return s.get(LlmCall, rid)


def new_call(**kw):
    return open_call(profile="proposal-writer", requested_model="hermes-agent", request_chars=10, **kw)


def write_manifest(tmp_path, monkeypatch, age=0.0, effort="max"):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"verified_at": time.time() - age,
                                "profiles": {"proposal-writer": {"reasoning_effort": effort}}}))
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(path))


def test_open_close_writes_row(ledger_db):
    h = new_call()
    h.usage = {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
    h.http_status = 200
    row = get(ledger_db, close_call(h, outcome="ok"))
    assert (row.total_tokens, row.usage_source, row.outcome, row.caller) == (12, "gateway", "ok", "unattributed")
    assert row.latency_ms >= 0 and row.completed_at is not None and row.http_status == 200


def test_attribution_applies(ledger_db):
    with attribution("writer.draft", proposal_id=P, agent_run_id=R):
        h = new_call()
        rid = close_call(h, outcome="ok")
    row = get(ledger_db, rid)
    assert (row.caller, row.proposal_id, row.agent_run_id) == ("writer.draft", P, R)
    assert current().caller == "unattributed"


def test_attribution_unknown_caller_rejected():
    with pytest.raises(ValueError):
        attribution("nope").__enter__()


def test_close_call_survives_engine_failure(monkeypatch, caplog):
    class Broken:
        def connect(self, *a, **k):
            raise RuntimeError("db down")
        raw_connection = connect

    monkeypatch.setattr(db, "engine", Broken())
    h = new_call()
    with caplog.at_level(logging.WARNING):
        assert close_call(h, outcome="ok") is None
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_error_redacted_and_truncated(ledger_db):
    h = new_call()
    row = get(ledger_db, close_call(h, outcome="error", error="Bearer sk-abc " + "x" * 900))
    assert "sk-abc" not in row.error and len(row.error) <= 500


def test_response_overrides_and_idempotency_key(ledger_db):
    h = new_call()
    row = get(ledger_db, close_call(h, outcome="ok", idempotency_key="k1", http_status=200, session_id="s1",
                                    effective_model="m", response_chars=9))
    assert (row.idempotency_key, row.http_status, row.session_id, row.effective_model, row.response_chars) == (
        "k1", 200, "s1", "m", 9)


def test_reasoning_effort_from_fresh_manifest(ledger_db, tmp_path, monkeypatch):
    write_manifest(tmp_path, monkeypatch)
    assert get(ledger_db, close_call(new_call(), outcome="ok")).reasoning_effort == "max"


def test_reasoning_effort_null_when_manifest_stale(ledger_db, tmp_path, monkeypatch):
    write_manifest(tmp_path, monkeypatch, age=10**7)
    assert get(ledger_db, close_call(new_call(), outcome="ok")).reasoning_effort is None


def test_the_ledger_records_the_requested_effort_over_the_profiles(ledger_db, tmp_path, monkeypatch):
    write_manifest(tmp_path, monkeypatch)  # the profile's attested effort: "max"
    asked = get(ledger_db, close_call(new_call(reasoning_effort="high"), outcome="ok"))
    unasked = get(ledger_db, close_call(new_call(), outcome="ok"))
    blank = get(ledger_db, close_call(new_call(reasoning_effort=""), outcome="ok"))  # "" is no override
    assert (asked.reasoning_effort, unasked.reasoning_effort, blank.reasoning_effort) == ("high", "max", "max")


def test_the_requested_effort_is_recorded_without_a_usable_manifest(ledger_db, tmp_path, monkeypatch):
    write_manifest(tmp_path, monkeypatch, age=10**7)  # stale: the profile's effort is unknown
    assert get(ledger_db, close_call(new_call(reasoning_effort="high"), outcome="ok")).reasoning_effort == "high"


def test_usage_fields_reasoning_tokens():
    assert usage_fields({"total_tokens": 3, "completion_tokens_details": {"reasoning_tokens": 2}})["reasoning_tokens"] == 2
    assert usage_fields(None) == {"usage_source": "none"}
    assert usage_fields({}) == {"usage_source": "none"}


def test_current_handle_is_innermost_and_popped(ledger_db):
    from app.services.llm_ledger import current_handle
    assert current_handle() is None
    a, b = new_call(), new_call()
    assert current_handle() is b
    close_call(b, outcome="ok")
    assert current_handle() is a
    close_call(a, outcome="ok")
    assert current_handle() is None


def test_attribution_does_not_cross_threads():
    seen = []
    with attribution("writer.draft"):
        t = threading.Thread(target=lambda: seen.append(current().caller))
        t.start()
        t.join()
    assert seen == ["unattributed"]


def test_a_pricing_task_is_ledgered_at_effort_high(ledger_db, fake_gateway):  # noqa: F811
    llm_tasks.run_sequence("proposal-pricing", [TaskSpec("pricing", Persona("R", "G", "B"), "Do X.", "JSON.", reasoning_effort="high")], timeout=5)
    with Session(ledger_db) as s:
        (row,) = s.exec(select(LlmCall)).all()
    assert (row.profile, row.reasoning_effort) == ("proposal-pricing", "high")
