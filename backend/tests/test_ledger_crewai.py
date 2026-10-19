"""WS14: every model call of an LLM built by _build_crewai_llm writes one ledger row, from the HTTP response.

The gateway is the real local FakeGateway (an HTTP server on 127.0.0.1); the ledger writes to the per-test
in-memory engine the conftest installs on app.core.db.engine.
"""

import asyncio
import threading
from uuid import uuid4

import pytest
from pydantic import BaseModel
from sqlmodel import Session, select

import app.core.config as config
import app.services.planning_writer_service as planning_writer
import app.services.proposal_writer_service as pws
from app.core import db
from app.models.llm_call import LlmCall
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import hermes_client
from app.services.llm_ledger import attribution, current_handle
from tests.hermes_fakes import FakeGateway, completion

RUNTIME_MODEL = "moonshotai/kimi-k2-thinking"
SESSION_ID = "sess-123"


def reply(content: str = "pong", usage: bool = True) -> tuple[int, dict, dict]:
    body = completion(content)
    body["runtime"] = {"model": RUNTIME_MODEL}
    if not usage:
        del body["usage"]
    return 200, body, {"X-Hermes-Session-Id": SESSION_ID}


@pytest.fixture
def gateway(monkeypatch):
    holder = {"responder": lambda path, body: reply()}
    fake = FakeGateway(lambda path, body: holder["responder"](path, body))
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: {})
    monkeypatch.setenv("HERMES_API_BASE", fake.base)
    config.get_settings.cache_clear()
    fake.set = lambda fn: holder.__setitem__("responder", fn)
    yield fake
    fake.close()
    config.get_settings.cache_clear()


def build_llm():
    LLM = planning_writer._crewai()[0]
    cfg = pws._resolve_llm_config(ProposalWriterRequest(hermes_profile="ceo"))
    return pws._build_crewai_llm(LLM, cfg)


def rows() -> list[LlmCall]:
    with Session(db.engine) as session:
        return list(session.exec(select(LlmCall).order_by(LlmCall.started_at)))


MSGS = [{"role": "system", "content": "s"}, {"role": "user", "content": "ping"}]


def test_one_call_one_row(gateway) -> None:
    llm = build_llm()
    assert llm.call(MSGS) == "pong"
    [row] = rows()
    assert (row.total_tokens, row.http_status, row.effective_model, row.outcome) == (2, 200, RUNTIME_MODEL, "ok")
    assert (row.prompt_tokens, row.completion_tokens, row.usage_source) == (1, 1, "gateway")
    assert (row.profile, row.requested_model, row.session_id, row.caller) == ("ceo", "hermes-agent", SESSION_ID, "unattributed")
    assert row.request_chars == 5 and row.response_chars > 0 and row.error is None
    assert current_handle() is None  # the handle left the stack


def test_async_call_records_one_row(gateway) -> None:
    llm = build_llm()
    assert asyncio.run(llm.acall(MSGS)) == "pong"
    [row] = rows()
    assert (row.total_tokens, row.http_status, row.effective_model, row.session_id, row.outcome) == (
        2, 200, RUNTIME_MODEL, SESSION_ID, "ok")


def test_runtime_model_under_usage_is_read(gateway) -> None:
    def responder(path, body):
        payload = completion("pong")
        payload["usage"]["runtime"] = {"model": "usage-runtime-model"}
        return 200, payload

    gateway.set(responder)
    build_llm().call(MSGS)
    [row] = rows()
    assert row.effective_model == "usage-runtime-model" and row.session_id is None


def test_hook_without_usage_records_none(gateway) -> None:
    gateway.set(lambda path, body: reply(usage=False))
    build_llm().call(MSGS)
    [row] = rows()
    assert (row.usage_source, row.total_tokens, row.outcome, row.http_status) == ("none", None, "ok", 200)


def test_refusal_recorded(gateway, monkeypatch) -> None:
    monkeypatch.setattr(hermes_client, "message_cap", lambda: (100, "override"))
    llm = build_llm()
    with pytest.raises(hermes_client.HermesMessageTooLarge):
        llm.call("x" * 101)
    with pytest.raises(hermes_client.HermesMessageTooLarge):
        asyncio.run(llm.acall("x" * 101))
    assert gateway.requests == []
    assert [(r.outcome, r.http_status, r.request_chars, r.usage_source) for r in rows()] == [
        ("refused", None, 101, "none")] * 2
    assert "user message #1 is 101" in rows()[0].error
    assert current_handle() is None


def test_http_500_recorded(gateway) -> None:
    gateway.set(lambda path, body: (500, {"error": {"message": "upstream failed", "type": "server_error"}}))
    llm = build_llm()
    with pytest.raises(Exception, match="(?i)500|upstream failed"):
        llm.call(MSGS)
    [row] = rows()
    assert (row.outcome, row.http_status, row.usage_source) == ("error", 500, "none")
    assert "upstream failed" in row.error
    assert current_handle() is None


def test_timeout_recorded(gateway, monkeypatch) -> None:
    import time

    def slow(path, body):
        time.sleep(1.0)
        return reply()

    gateway.set(slow)
    monkeypatch.setenv("HERMES_TIMEOUT_SECONDS", "0.2")
    config.get_settings.cache_clear()
    with pytest.raises(Exception):
        build_llm().call(MSGS)
    [row] = rows()
    assert (row.outcome, row.http_status) == ("timeout", None)


class Echo(BaseModel):
    answer: str


def test_parse_failure_after_response_records_ok_http(gateway) -> None:
    from app.services import gov_writer_service

    gateway.set(lambda path, body: reply("this is not json"))
    with pytest.raises(Exception):
        gov_writer_service._call_json("Say hi.", Echo, ProposalWriterRequest(hermes_profile="ceo"))
    [row] = rows()
    assert (row.outcome, row.http_status, row.total_tokens) == ("ok", 200, 2)  # parsing is the caller's problem


def test_concurrent_threads_keep_attribution(gateway, monkeypatch, tmp_path) -> None:
    # A file database: the conftest's in-memory StaticPool engine shares one sqlite connection across threads,
    # which concurrent writers cannot use (the live engine is a Postgres pool).
    from sqlmodel import SQLModel, create_engine

    engine = create_engine(f"sqlite:///{tmp_path / 'ledger.db'}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "engine", engine)
    llm = build_llm()
    runs = {"a": uuid4(), "b": uuid4()}
    barrier = threading.Barrier(2)
    errors = []

    def worker(name):
        try:
            with attribution("writer.crew", agent_run_id=runs[name]):
                barrier.wait()
                llm.call([{"role": "user", "content": name * 10}])
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in runs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    recorded = {row.agent_run_id: row for row in rows()}
    assert set(recorded) == set(runs.values())
    assert all(row.caller == "writer.crew" and row.request_chars == 10 and row.http_status == 200
               for row in recorded.values())


def test_gov_call_json_records(gateway) -> None:
    from app.services import gov_writer_service

    gateway.set(lambda path, body: reply('{"answer": "hi"}'))
    pid = uuid4()
    with attribution("gov.cost", proposal_id=pid):
        assert gov_writer_service._call_json("Say hi.", Echo, ProposalWriterRequest(hermes_profile="ceo")).answer == "hi"
    [row] = rows()
    assert (row.caller, row.proposal_id, row.outcome, row.total_tokens) == ("gov.cost", pid, "ok", 2)


def test_guard_class_name_unchanged(gateway) -> None:
    llm = build_llm()
    assert type(llm).__name__.startswith("Guarded")
    assert type(llm).__name__ == f"Guarded{type(llm).__mro__[1].__name__}"


def test_response_hook_never_raises(caplog) -> None:
    class Broken:
        def read(self):
            raise RuntimeError("stream gone")

    with caplog.at_level("WARNING", logger="app.proposal_writer"):
        pws._ledger_response_hook(Broken())
    assert "llm ledger response hook failed: RuntimeError: stream gone" in caplog.text
