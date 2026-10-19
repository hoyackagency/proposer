"""Hermes gateway as an OpenAI-compatible LLM provider (docs/hermes-llm-provider.md).

No network: config tests monkeypatch settings; wiring tests talk to a fake
OpenAI-compatible server bound to 127.0.0.1 inside the test process.
"""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine

import app.core.config as config
import app.services.planning_writer_service as planning_writer
import app.services.proposal_writer_service as pws
from app.models import Client, Proposal, QARecord
from app.schemas.proposal_writer import ProposalDraft, ProposalWriterRequest
from app.services import hermes_client

FAKE_KEY = "test-hermes-key"


@pytest.fixture
def hermes_env(monkeypatch, tmp_path):
    """Hermes configured through env vars; no agent config row."""
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: {})
    monkeypatch.setenv("HERMES_API_BASE", "http://gateway.test:8643")
    monkeypatch.setenv("HERMES_API_KEY", FAKE_KEY)
    monkeypatch.setenv("HERMES_API_KEY_FILE", str(tmp_path / "missing.env"))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.delenv("HERMES_MODEL_ALIAS", raising=False)
    config.get_settings.cache_clear()
    yield monkeypatch
    config.get_settings.cache_clear()


def hermes(**kwargs) -> ProposalWriterRequest:
    return ProposalWriterRequest(llm_provider="hermes", **kwargs)


def profile(name, **kwargs):
    return ProposalWriterRequest(hermes_profile=name, **kwargs)


def test_default_profile_uses_the_root_v1_path(hermes_env) -> None:
    cfg = pws._resolve_llm_config(profile("default"))
    assert cfg["provider"] == "hermes"
    assert cfg["model_string"] == "openai/hermes-agent"
    assert cfg["base_url"] == "http://gateway.test:8643/v1"
    assert cfg["api_key"] == FAKE_KEY
    assert cfg["hermes_profile"] == "default"
    assert cfg["model_name"] == "default"
    assert pws._llm_model_used(cfg) == "hermes/default"


def test_named_profile_uses_the_multiplexed_path(hermes_env) -> None:
    cfg = pws._resolve_llm_config(profile("ceo"))
    assert cfg["base_url"] == "http://gateway.test:8643/p/ceo/v1"
    assert pws._llm_model_used(cfg) == "hermes/ceo"


def test_trailing_slash_and_v1_suffix_on_the_base_are_tolerated(hermes_env) -> None:
    hermes_env.setenv("HERMES_API_BASE", "http://gateway.test:8643/v1/")
    config.get_settings.cache_clear()
    assert pws._resolve_llm_config(profile("ceo"))["base_url"] == "http://gateway.test:8643/p/ceo/v1"


def test_model_alias_is_configurable(hermes_env) -> None:
    hermes_env.setenv("HERMES_MODEL_ALIAS", "archon")
    config.get_settings.cache_clear()
    assert pws._resolve_llm_config(ProposalWriterRequest())["model_string"] == "openai/archon"


def test_profile_resolution_order(hermes_env) -> None:
    assert pws._resolve_llm_config(ProposalWriterRequest())["hermes_profile"] == "proposal-writer"  # the code default
    hermes_env.setenv("HERMES_PROFILE", "envprofile")
    config.get_settings.cache_clear()
    assert pws._resolve_llm_config(ProposalWriterRequest())["hermes_profile"] == "envprofile"
    hermes_env.setattr(pws, "_active_agent_settings", lambda _key: {"hermes_profile": "agentprofile", "llm_provider": "openai", "llm_model": "gpt-5.6-sol"})
    assert pws._resolve_llm_config(ProposalWriterRequest())["hermes_profile"] == "agentprofile"
    assert pws._resolve_llm_config(profile("ceo"))["hermes_profile"] == "ceo"
    assert pws._resolve_llm_config(hermes(llm_model="ceo"))["hermes_profile"] == "ceo"
    hermes_env.setattr(pws, "_active_agent_settings", lambda _key: {"llm_provider": "openai", "llm_model": "gpt-5.6-sol", "reasoning_effort": "medium"})
    assert pws._resolve_llm_config(ProposalWriterRequest())["hermes_profile"] == "envprofile"  # old keys are ignored


def test_invalid_profile_name_is_rejected(hermes_env) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="Hermes profile"):
        profile("../admin")
    hermes_env.setattr(pws, "_active_agent_settings", lambda _key: {"hermes_profile": "../admin"})
    with pytest.raises(RuntimeError, match="Hermes profile"):
        pws._resolve_llm_config(ProposalWriterRequest())


def test_missing_base_raises_a_clear_error(hermes_env) -> None:
    hermes_env.delenv("HERMES_API_BASE")
    config.get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="HERMES_API_BASE"):
        pws._resolve_llm_config(ProposalWriterRequest())


def test_missing_key_raises_a_clear_error(hermes_env, monkeypatch) -> None:
    hermes_env.delenv("HERMES_API_KEY")
    monkeypatch.setattr(config, "_dotenv_value", lambda names: None)
    with pytest.raises(RuntimeError, match="HERMES_API_KEY"):
        pws._resolve_llm_config(ProposalWriterRequest())


def test_key_falls_back_to_the_mounted_hermes_env_file(hermes_env, monkeypatch, tmp_path) -> None:
    secret_file = tmp_path / "hermes.env"
    secret_file.write_text("API_SERVER_KEY=from-file\nOTHER=x\n")
    hermes_env.delenv("HERMES_API_KEY")
    hermes_env.setenv("HERMES_API_KEY_FILE", str(secret_file))
    monkeypatch.setattr(config, "_dotenv_value", lambda names: None)
    config.get_settings.cache_clear()
    assert pws._resolve_llm_config(ProposalWriterRequest())["api_key"] == "from-file"


def test_env_key_beats_the_mounted_file(hermes_env, tmp_path) -> None:
    secret_file = tmp_path / "hermes.env"
    secret_file.write_text("API_SERVER_KEY=from-file\n")
    hermes_env.setenv("HERMES_API_KEY_FILE", str(secret_file))
    config.get_settings.cache_clear()
    assert pws._resolve_llm_config(ProposalWriterRequest())["api_key"] == FAKE_KEY


def test_kwargs_send_only_the_gateway_binding(hermes_env) -> None:
    kwargs = pws._crewai_llm_kwargs(pws._resolve_llm_config(profile("ceo")))
    assert kwargs == {
        "model": "hermes-agent",
        "provider": "openai",
        "base_url": "http://gateway.test:8643/p/ceo/v1",
        "api_key": FAKE_KEY,
        "timeout": 900.0,
        "max_retries": 0,
    }


def test_prepare_hermes_exports_nothing_and_validates(hermes_env, monkeypatch) -> None:
    import os

    monkeypatch.setattr(hermes_client, "preflight", lambda profile, **_: profile)
    cfg = pws._resolve_llm_config(profile("ceo"))
    pws._prepare_hermes(cfg)
    assert "OPENAI_API_KEY" not in os.environ
    hermes_env.delenv("HERMES_API_BASE")
    config.get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="HERMES_API_BASE"):
        pws._prepare_hermes(cfg)


# --- fake gateway -----------------------------------------------------------------


def default_get(path: str):
    """A served, tool-less profile: /models lists the profile name, /toolsets lists one disabled toolset."""
    profile = path.split("/p/")[1].split("/")[0] if "/p/" in path else "default"
    if path.endswith("/models"):
        return 200, {"data": [{"id": profile}]}
    if path.endswith("/toolsets"):
        return 200, {"data": [{"name": "terminal", "enabled": False}]}
    return 404, {"error": "no such route"}


class FakeGateway:
    def __init__(self, responder):
        self.requests: list[dict] = []
        self.gets: list[str] = []
        self.responder = responder
        self.get_responder = default_get
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                gateway.gets.append(self.path)
                status, payload = gateway.get_responder(self.path)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                gateway.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                status, payload = gateway.responder(self.path, body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def completion(content: str) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "hermes-agent",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@pytest.fixture
def gateway(hermes_env):
    holder = {"responder": lambda path, body: (200, completion("pong"))}
    fake = FakeGateway(lambda path, body: holder["responder"](path, body))
    hermes_env.setenv("HERMES_API_BASE", fake.base)
    config.get_settings.cache_clear()
    fake.set = lambda fn: holder.__setitem__("responder", fn)
    fake.set_get = lambda fn: setattr(fake, "get_responder", fn)
    yield fake
    fake.close()


def _real_llm(request: ProposalWriterRequest):
    """The CrewAI LLM exactly as the writer builds it (its binding sends max_retries=0)."""
    LLM = planning_writer._crewai()[0]
    cfg = pws._resolve_llm_config(request)
    pws._prepare_hermes(cfg)
    return pws._build_crewai_llm(LLM, cfg)


def test_crewai_llm_calls_the_profile_endpoint_with_the_key(gateway) -> None:
    llm = _real_llm(profile("ceo"))
    assert llm.call("ping") == "pong"
    sent = gateway.requests[-1]
    assert sent["path"] == "/p/ceo/v1/chat/completions"
    assert sent["auth"] == f"Bearer {FAKE_KEY}"
    assert sent["body"]["model"] == "hermes-agent"
    for banned in ("reasoning_effort", "thinking", "temperature"):
        assert banned not in sent["body"]


def test_the_real_crewai_llm_refuses_a_message_over_the_cap_before_sending(gateway, hermes_env) -> None:
    """crewai.LLM(...) is a factory that hands back a native provider instance, so the guard must sit on what it built."""
    hermes_env.setattr(hermes_client, "message_cap", lambda: (100, "override"))
    llm = _real_llm(profile("ceo"))
    concrete = type(llm).__mro__[1]  # the native provider class (OpenAICompletion), not crewai.LLM
    assert type(llm).__name__ == f"Guarded{concrete.__name__}" and concrete.__name__ != "LLM"
    with pytest.raises(hermes_client.HermesMessageTooLarge, match="user message #1 is 101"):
        llm.call("x" * 101)
    assert gateway.requests == []  # nothing left the backend
    assert llm.call("x" * 100) == "pong" and len(gateway.requests) == 1  # at the cap is sent whole


def test_the_real_crewai_llm_guards_its_async_call_too(gateway, hermes_env) -> None:
    """crewai's async paths (kickoff_async, async flows) reach the provider through acall, which must apply the
    same cap check before anything is sent."""
    import asyncio

    hermes_env.setattr(hermes_client, "message_cap", lambda: (100, "override"))
    llm = _real_llm(profile("ceo"))

    async def scenario():
        with pytest.raises(hermes_client.HermesMessageTooLarge, match="user message #1 is 101"):
            await llm.acall("x" * 101)
        assert gateway.requests == []  # nothing left the backend
        return await llm.acall("x" * 100)  # at the cap is sent whole

    assert asyncio.run(scenario()) == "pong" and len(gateway.requests) == 1


def test_gateway_401_surfaces_as_an_error(gateway) -> None:
    gateway.set(lambda path, body: (401, {"error": {"message": "Invalid API key", "type": "invalid_request_error"}}))
    llm = _real_llm(profile("ceo"))
    with pytest.raises(Exception, match="(?i)401|auth|api key"):
        llm.call("ping")


def test_a_gateway_5xx_is_not_retried(gateway) -> None:
    """The gateway keeps running an abandoned request, so a client retry would start a second run."""
    gateway.set(lambda path, body: (500, {"error": {"message": "upstream failed", "type": "server_error"}}))
    llm = _real_llm(profile("ceo"))
    with pytest.raises(Exception, match="(?i)500|upstream failed"):
        llm.call("ping")
    assert len(gateway.requests) == 1


def test_prepare_hermes_preflights_the_profile(gateway) -> None:
    cfg = pws._resolve_llm_config(profile("ceo"))
    pws._prepare_hermes(cfg)
    assert gateway.gets == ["/p/ceo/v1/models", "/p/ceo/v1/toolsets"]
    gateway.set_get(lambda path: (200, {"data": [{"name": "terminal", "enabled": True}]}) if path.endswith("/toolsets") else (200, {"data": [{"id": "ceo"}]}))
    with pytest.raises(RuntimeError, match="has tools enabled"):
        pws._prepare_hermes(cfg)
    gateway.set_get(lambda path: (404, {"error": "unknown profile"}))
    with pytest.raises(RuntimeError, match="not served by the gateway"):
        pws._prepare_hermes(cfg)


# --- full planning writer run through the fake gateway ---------------------------

SCOPE_JSON = json.dumps({
    "engagement_kind": "greenfield", "tier": None, "functional_areas": 8, "has_ux": True, "ux_views": 12,
    "prototype": True, "external_integrations": 3, "research_items": 2, "compliance_or_nfr": True,
    "repos_or_locations": 0, "approx_loc_k": 0, "client_hard_specs": False, "rationale": "Eight areas named in the brief.",
})
NARRATIVE_JSON = ProposalDraft(
    overview_objectives="Plan the portal before any build is priced.",
    issues_you_face="Orders are retyped by hand.",
    solutions_that_define_success="FRD, UX spec, prototype, code planning.",
    scope_limitations=["Implementation is scoped and priced after planning."],
    pricing="Rendered from the planning table.",
    executive_summary="Pat, thank you. Hoyack is the right partner. The next step is to approve this proposal.",
    adversarial_estimate_notes=["internal"],
    research_plan=[],
).model_dump_json()


def test_planning_run_through_hermes_completes_and_records_the_profile(gateway, hermes_env) -> None:
    def respond(path, body):
        prompt = json.dumps(body.get("messages"))
        return 200, completion("Sure. " + (SCOPE_JSON if "functional_areas" in prompt and "Planning Scope Sizer" in prompt else NARRATIVE_JSON))

    gateway.set(respond)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Planning")
        session.add(proposal)
        session.commit()
        session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes", question="Notes", answer="Build a portal."))
        session.commit()
        run = pws.run_proposal_writer(session, proposal.id, hermes(llm_model="ceo", engagement_kind="greenfield", force_llm=True))
    assert run.status == "completed", run.error_message
    assert run.model_used == "hermes/ceo"
    assert json.loads(run.output_json)["planning_table"]["fixed_fee"] == 15000
    assert {r["path"] for r in gateway.requests} == {"/p/ceo/v1/chat/completions"}
    assert gateway.gets.count("/p/ceo/v1/toolsets") == 2  # one preflight per planning stage, none per crew task
    stored = json.loads(run.input_json)
    assert stored["hermes_profile"] == "ceo" and "llm_provider" not in stored


def test_standard_write_through_hermes_completes_with_one_call_per_task(gateway, hermes_env) -> None:
    """The standard writer goes straight to hermes_client (WS14): estimate, pricing, writer, one POST each."""
    from tests.test_exhibits_writer import cost_model, writer_draft

    def respond(path, body):
        system = body["messages"][0]["content"]
        if system.startswith("You are Pricing Model Expert."):
            return 200, completion(cost_model().model_dump_json())
        if system.startswith("You are Hoyack Proposal Writer."):
            return 200, completion("Sure. " + writer_draft().model_dump_json())
        return 200, completion("Estimate memo.")

    gateway.set(respond)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Pilot")
        session.add(proposal)
        session.commit()
        session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes", question="Notes", answer="Intake pilot."))
        session.commit()
        run = pws.run_proposal_writer(session, proposal.id, profile("ceo", force_llm=True))
    assert run.status == "completed", run.error_message
    assert run.model_used == "hermes/ceo"
    assert [r["path"] for r in gateway.requests] == ["/p/ceo/v1/chat/completions"] * 3
    assert [r["body"]["messages"][0]["content"].split(".")[0] for r in gateway.requests] == [
        "You are Adversarial Proposal Estimator", "You are Pricing Model Expert", "You are Hoyack Proposal Writer",
    ]
    for sent in gateway.requests:
        assert sent["auth"] == f"Bearer {FAKE_KEY}" and sent["body"]["tools"] == [] and sent["body"]["tool_choice"] == "none"
        for banned in ("reasoning_effort", "thinking", "temperature"):
            assert banned not in sent["body"]
    assert gateway.gets.count("/p/ceo/v1/toolsets") == 1  # one preflight per write, none per task


def test_a_standard_write_gateway_5xx_is_not_retried(gateway, hermes_env) -> None:
    gateway.set(lambda path, body: (500, {"error": {"message": "upstream failed"}}))
    with pytest.raises(hermes_client.HermesError, match="HTTP 500"):
        pws._run_writer_tasks(Proposal(title="Pilot"), None, [], None, profile("ceo"))
    assert len(gateway.requests) == 1


def test_a_gateway_error_is_stored_without_credentials(gateway, hermes_env, caplog) -> None:
    caplog.set_level(logging.INFO, logger=pws.LOGGER.name)
    gateway.set(lambda path, body: (401, {"error": {"message": "Bearer sk-live-secret rejected"}}))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Planning")
        session.add(proposal)
        session.commit()
        session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes", question="Notes", answer="Build a portal."))
        session.commit()
        run = pws.run_proposal_writer(session, proposal.id, profile("ceo", engagement_kind="greenfield", force_llm=True))
    assert run.status == "failed" and run.error_message
    assert len(gateway.requests) == 1  # one attempt: the sizer agent does not re-run its failed task
    assert "sk-live-secret" not in run.error_message
    # The generation log (error_message and traceback). Only the writer's own logger: CrewAI and OpenAI also log the raw 401
    # body on the root logger, which Proposer does not control.
    generation_log = "\n".join(r.getMessage() for r in caplog.records if r.name == pws.LOGGER.name)
    assert "planning_writer.error" in generation_log
    assert "sk-live-secret" not in generation_log


def test_gateway_timeout_surfaces_as_an_error(gateway, hermes_env) -> None:
    import time

    hermes_env.setenv("HERMES_TIMEOUT_SECONDS", "0.5")
    config.get_settings.cache_clear()

    def slow(path, body):
        time.sleep(2)
        return 200, completion("too late")

    gateway.set(slow)
    llm = _real_llm(profile("ceo"))
    with pytest.raises(Exception, match="(?i)time"):
        llm.call("ping")
    assert len(gateway.requests) == 1  # a timed-out call is not sent again


# --- GET /api/v1/llm/hermes/health ------------------------------------------------


def _health_probe(seen, models_status=200, toolsets=None, models=None, models_body=None, toolsets_body=None):
    """A fake _probe. models and toolsets are the entries served under "data"; models_body and toolsets_body replace the 200 body."""

    def fake_probe(url, api_key, timeout=10.0):
        seen.append((url, api_key))
        if url.endswith("/health"):
            return 200, {"status": "ok"}, None
        if url.endswith("/toolsets"):
            body = toolsets_body if toolsets_body is not None else {"data": toolsets if toolsets is not None else [{"name": "terminal", "enabled": False}]}
            return 200, body, None
        body = models_body if models_body is not None else {"data": models if models is not None else [{"id": "ceo"}]}
        return models_status, (body if models_status == 200 else None), None

    return fake_probe


def test_health_route_reports_reachability_without_the_key(hermes_env) -> None:
    from fastapi.testclient import TestClient

    import app.api.routes.llm as llm_routes
    from app.main import app

    seen = []
    hermes_env.setattr(llm_routes, "_probe", _health_probe(seen))
    body = TestClient(app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()
    assert body["ok"] is True and body["models"] == ["ceo"] and body["tools_enabled"] == 0
    assert body["default_profile"] == "proposal-writer" and body["profile"] == "ceo"
    assert body["profile_url"] == "http://gateway.test:8643/p/ceo/v1"
    assert seen == [
        ("http://gateway.test:8643/health", None),
        ("http://gateway.test:8643/p/ceo/v1/models", FAKE_KEY),
        ("http://gateway.test:8643/p/ceo/v1/toolsets", FAKE_KEY),
    ]
    assert FAKE_KEY not in json.dumps(body)


def test_health_route_defaults_to_the_configured_profile(hermes_env) -> None:
    from fastapi.testclient import TestClient

    import app.api.routes.llm as llm_routes
    from app.main import app

    hermes_env.setattr(llm_routes, "_probe", _health_probe([]))
    body = TestClient(app).get("/api/v1/llm/hermes/health").json()
    assert body["profile"] == "proposal-writer" and body["profile_url"] == "http://gateway.test:8643/p/proposal-writer/v1"


def test_health_route_explains_an_unserved_profile(hermes_env) -> None:
    from fastapi.testclient import TestClient

    import app.api.routes.llm as llm_routes
    from app.main import app

    hermes_env.setattr(llm_routes, "_probe", _health_probe([], models_status=404))
    body = TestClient(app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()
    assert body["ok"] is False and body["models_status"] == 404
    assert any("does not serve this profile" in e for e in body["errors"])
    assert TestClient(app).get("/api/v1/llm/hermes/health", params={"profile": "../x"}).status_code == 422


def test_health_route_flags_a_profile_with_tools_enabled(hermes_env) -> None:
    from fastapi.testclient import TestClient

    import app.api.routes.llm as llm_routes
    from app.main import app

    hermes_env.setattr(llm_routes, "_probe", _health_probe([], toolsets=[{"name": "terminal", "enabled": True}, {"name": "web", "enabled": False}]))
    body = TestClient(app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()
    assert body["ok"] is False and body["tools_enabled"] == 1
    assert any("has tools enabled" in e for e in body["errors"])


NOT_A_WRITER = "This profile is not an allowed writer profile (HERMES_WRITER_PROFILES)."


def test_health_route_reports_whether_the_profile_is_an_allowed_writer(hermes_env) -> None:
    """The gateway's /toolsets never lists a profile's MCP servers, so only the allowlist keeps ceo from looking green."""
    from fastapi.testclient import TestClient

    import app.api.routes.llm as llm_routes
    from app.main import app

    hermes_env.setenv("HERMES_WRITER_PROFILES", "proposal-writer")
    config.get_settings.cache_clear()
    hermes_env.setattr(llm_routes, "_probe", _health_probe([]))
    allowed = TestClient(app).get("/api/v1/llm/hermes/health").json()
    assert allowed["profile"] == "proposal-writer" and allowed["writer_allowed"] is True and allowed["ok"] is True
    assert "errors" not in allowed
    keys = list(allowed)
    assert keys.index("writer_allowed") == keys.index("tools_enabled") + 1
    refused = TestClient(app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()
    assert refused["tools_enabled"] == 0 and refused["models"] == ["ceo"]  # the live checks alone would pass it
    assert refused["writer_allowed"] is False and refused["ok"] is False
    assert refused["errors"] == [NOT_A_WRITER]


def test_health_route_without_a_gateway_base_still_reports_the_allowlist(hermes_env) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    hermes_env.setenv("HERMES_WRITER_PROFILES", "proposal-writer")
    hermes_env.delenv("HERMES_API_BASE")
    config.get_settings.cache_clear()
    body = TestClient(app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()
    assert body["ok"] is False and body["writer_allowed"] is False
    assert body["errors"] == ["HERMES_API_BASE is not set.", NOT_A_WRITER]
    body = TestClient(app).get("/api/v1/llm/hermes/health").json()
    assert body["writer_allowed"] is True and body["errors"] == ["HERMES_API_BASE is not set."]


@pytest.mark.parametrize(
    ("served", "models", "tools_enabled", "message"),
    [
        pytest.param({"toolsets": [{"name": "terminal", "enabled": False}, "web"]}, ["ceo"], 1, "has tools enabled", id="toolset-entry-that-is-not-an-object"),
        pytest.param({"models": []}, [], 0, "advertises no model", id="no-model-listed"),
        pytest.param({"models": [{"object": "model"}]}, [], 0, "advertises no model", id="model-entry-without-an-id"),
        pytest.param({"models_body": {"data": None}}, [], 0, "advertises no model", id="models-data-is-null"),
        pytest.param({"models_body": {"data": 5}}, [], 0, "advertises no model", id="models-data-is-not-a-list"),
        pytest.param({"toolsets_body": {"unexpected": True}}, ["ceo"], None, "did not report its toolsets", id="toolsets-body-without-a-data-list"),
    ],
)
def test_health_route_is_never_greener_than_the_writer_preflight(hermes_env, served, models, tools_enabled, message) -> None:
    """Check gateway must not show green for a profile hermes_client.preflight refuses: same predicates, same answers."""
    from fastapi.testclient import TestClient

    import app.api.routes.llm as llm_routes
    from app.main import app

    probe = _health_probe([], **served)
    hermes_env.setattr(llm_routes, "_probe", probe)
    body = TestClient(app).get("/api/v1/llm/hermes/health", params={"profile": "ceo"}).json()
    assert body["ok"] is False
    assert body["models"] == models and body["tools_enabled"] == tools_enabled
    assert any(message in e for e in body["errors"])

    def gateway(request: httpx.Request) -> httpx.Response:
        status, payload, _ = probe(str(request.url), None)
        return httpx.Response(status, json=payload)

    with pytest.raises(hermes_client.HermesError):
        hermes_client.preflight("ceo", transport=httpx.MockTransport(gateway))


def test_health_reports_the_message_cap(hermes_env) -> None:
    from fastapi.testclient import TestClient

    import app.api.routes.llm as llm_routes
    from app.main import app

    hermes_env.setattr(llm_routes, "_probe", _health_probe([]))
    hermes_env.setattr(hermes_client, "message_cap", lambda: (1_048_576, "manifest"))
    hermes_env.setattr(hermes_client, "manifest_cap", lambda: (1_048_576, "fresh"))
    body = TestClient(app).get("/api/v1/llm/hermes/health").json()
    assert body["message_cap_chars"] == 1_048_576 and body["message_cap_source"] == "manifest"
    assert body["message_cap_manifest"] == "fresh"
    # (F8) A default cap says why: the manifest state tells a lost attestation from an unpatched gateway.
    hermes_env.setattr(hermes_client, "message_cap", lambda: (65_536, "default"))
    hermes_env.setattr(hermes_client, "manifest_cap", lambda: (1_048_576, "stale"))
    body = TestClient(app).get("/api/v1/llm/hermes/health").json()
    assert body["message_cap_source"] == "default" and body["message_cap_manifest"] == "stale"
    # Reported even when the gateway base is unset: the cap is a backend fact, not a probe result.
    hermes_env.delenv("HERMES_API_BASE")
    config.get_settings.cache_clear()
    body = TestClient(app).get("/api/v1/llm/hermes/health").json()
    assert body["message_cap_chars"] == 65_536 and body["message_cap_source"] == "default"
    assert body["message_cap_manifest"] == "stale"
