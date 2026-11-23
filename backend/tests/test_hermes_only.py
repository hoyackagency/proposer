"""WS8: Hermes profiles are the only way Proposer reaches a language model.

Spec: docs/superpowers/specs/2026-10-17-ws8-hermes-only-llm-design.md. The shared conftest fixture configures a fake
gateway (base http://gateway.test:8643, key test-hermes-key) for every test.
"""

import json
import os
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlmodel import Session

import app.core.config as config
import app.core.db as db
import app.services.proposal_writer_service as pws
from app.models import AgentRun, Client, Proposal, QARecord
from app.schemas.proposal_writer import DIRECT_PROVIDERS_DISABLED, ProposalWriterRequest
from app.services import hermes_client


@pytest.fixture
def no_agent_config(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {})


# --- the request ------------------------------------------------------------------


def test_a_direct_provider_is_refused_with_the_disabled_message() -> None:
    with pytest.raises(ValidationError, match="Direct model providers are disabled"):
        ProposalWriterRequest(llm_provider="openai", llm_model="gpt-5.6-sol")
    with pytest.raises(ValidationError, match="Direct model providers are disabled"):
        ProposalWriterRequest(llm_provider="anthropic")


def test_llm_model_alone_is_refused() -> None:
    with pytest.raises(ValidationError, match="only accepted together with llm_provider"):
        ProposalWriterRequest(llm_model="gpt-5.6-sol")


def test_the_hermes_alias_fills_the_profile_and_the_new_field_wins() -> None:
    assert ProposalWriterRequest(llm_provider="hermes", llm_model="ceo").hermes_profile == "ceo"
    assert ProposalWriterRequest(llm_provider="HERMES", llm_model="ceo", hermes_profile="writer").hermes_profile == "writer"
    assert ProposalWriterRequest(llm_provider=" hermes ", llm_model="").hermes_profile is None
    assert ProposalWriterRequest(llm_provider="", llm_model="").hermes_profile is None


def test_old_tuning_fields_are_ignored_not_rejected() -> None:
    request = ProposalWriterRequest(reasoning_effort="max", thinking_mode="adaptive", thinking_budget_tokens=4096)
    assert request.hermes_profile is None
    assert not hasattr(request, "reasoning_effort") and not hasattr(request, "thinking_mode")


def test_an_invalid_profile_name_is_refused() -> None:
    with pytest.raises(ValidationError, match="Invalid Hermes profile name"):
        ProposalWriterRequest(hermes_profile="../admin")
    with pytest.raises(ValidationError, match="Invalid Hermes profile name"):
        ProposalWriterRequest(llm_provider="hermes", llm_model="gpt-5.6-sol")


def test_the_api_returns_422_for_a_direct_provider() -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    response = TestClient(app).post(
        f"/api/v1/proposals/{uuid4()}/agents/write-from-input",
        json={"input_text": "Notes.", "llm_provider": "openai", "llm_model": "gpt-5.6-sol"},
    )
    assert response.status_code == 422
    assert DIRECT_PROVIDERS_DISABLED in json.dumps(response.json())


# --- stored runs ------------------------------------------------------------------


def _run(**data) -> AgentRun:
    return AgentRun(proposal_id=uuid4(), agent_name="proposal_writer", input_json=json.dumps(data), output_json="{}")


def test_a_run_written_through_a_direct_provider_resolves_to_the_default_profile() -> None:
    run = _run(llm_provider="openai", llm_model="gpt-5.6-sol", reasoning_effort="medium", target_budget=5000)
    request = pws._writer_request_from_run(run)
    assert request.hermes_profile is None and request.target_budget == 5000


def test_a_run_written_through_the_hermes_alias_keeps_its_profile() -> None:
    assert pws._writer_request_from_run(_run(llm_provider="hermes", llm_model="ceo")).hermes_profile == "ceo"


def test_a_run_written_after_ws8_keeps_its_profile() -> None:
    run = _run(hermes_profile="writer-2", llm_provider="hermes", llm_model="ceo")
    assert pws._writer_request_from_run(run).hermes_profile == "writer-2"


def test_a_stored_profile_that_is_not_a_valid_name_is_dropped() -> None:
    assert pws._writer_request_from_run(_run(hermes_profile="../x")).hermes_profile is None


# --- the resolver -----------------------------------------------------------------


def test_the_resolver_knows_only_hermes(no_agent_config, db_session) -> None:
    cfg = pws._resolve_llm_config(ProposalWriterRequest(), session=db_session)
    assert cfg["provider"] == "hermes" and cfg["hermes_profile"] == "proposal-writer"
    assert cfg["base_url"] == "http://gateway.test:8643/p/proposal-writer/v1"
    assert cfg["model_used"] == "hermes/proposal-writer" and cfg["timeout"] == 1800.0
    assert set(cfg) == {"provider", "hermes_profile", "model_name", "model_string", "base_url", "api_key", "timeout", "model_used"}


def test_an_agent_config_with_only_the_old_keys_falls_to_the_settings_default(monkeypatch, db_session) -> None:
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"llm_provider": "openai", "llm_model": "gpt-5.6-sol", "reasoning_effort": "medium"})
    assert pws._resolve_llm_config(ProposalWriterRequest(), session=db_session)["hermes_profile"] == "proposal-writer"
    assert pws.default_hermes_profile(session=db_session) == "proposal-writer"


def test_a_blank_agent_config_profile_falls_to_the_settings_default(monkeypatch, db_session) -> None:
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"hermes_profile": "  "})
    assert pws.default_hermes_profile(session=db_session) == "proposal-writer"
    assert pws._resolve_llm_config(ProposalWriterRequest(), session=db_session)["hermes_profile"] == "proposal-writer"


def test_prepare_hermes_exports_no_provider_key(no_agent_config, monkeypatch, db_session) -> None:
    from app.services import hermes_client

    monkeypatch.setattr(hermes_client, "preflight", lambda profile, **_: profile)
    pws._prepare_hermes(pws._resolve_llm_config(ProposalWriterRequest(), session=db_session))
    assert "OPENAI_API_KEY" not in os.environ and "ANTHROPIC_API_KEY" not in os.environ


# --- the writer-profile allowlist -------------------------------------------------


@pytest.fixture
def strict_allowlist(monkeypatch, no_agent_config):
    """The shipped allowlist (the conftest fixture allows every profile name the suite resolves)."""
    monkeypatch.setenv("HERMES_WRITER_PROFILES", "proposal-writer")
    config.get_settings.cache_clear()
    return monkeypatch


def test_the_shipped_allowlist_is_proposal_writer(monkeypatch) -> None:
    monkeypatch.delenv("HERMES_WRITER_PROFILES")
    assert config.Settings(_env_file=None).hermes_writer_profiles == "proposal-writer"


# The writer-family role profiles (Ruling W: never art-director or a reviewer).
ROLE_PROFILES = frozenset({"proposal-estimator", "proposal-pricing", "proposal-writer", "planning-sizer", "gov-writer",
                           "revision-editor", "commitment-auditor", "layout-editor"})


def test_a_profile_outside_the_allowlist_is_refused(strict_allowlist, db_session) -> None:
    with pytest.raises(RuntimeError, match="not an allowed writer profile") as refused:
        pws._resolve_llm_config(ProposalWriterRequest(hermes_profile="ceo"), session=db_session)
    assert str(refused.value) == (
        "Hermes profile 'ceo' (role writer) is not an allowed writer profile; allowed: "
        f"{', '.join(sorted(ROLE_PROFILES))}. Add it to HERMES_WRITER_PROFILES once it is provisioned tool-less."
    )
    assert pws._resolve_llm_config(ProposalWriterRequest(), session=db_session)["hermes_profile"] == "proposal-writer"
    # The resolved profile is checked, wherever it came from.
    strict_allowlist.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"hermes_profile": "ceo"})
    with pytest.raises(RuntimeError, match="'ceo' [(]role writer[)] is not an allowed writer profile"):
        pws._resolve_llm_config(ProposalWriterRequest(), session=db_session)
    strict_allowlist.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"role_profiles": {"auditor": "ceo"}})
    with pytest.raises(RuntimeError, match="'ceo' [(]role auditor[)] is not an allowed writer profile"):
        pws._resolve_llm_config(ProposalWriterRequest(), role="auditor", session=db_session)


def test_the_allowlist_is_comma_separated_and_stripped(strict_allowlist, db_session) -> None:
    strict_allowlist.setenv("HERMES_WRITER_PROFILES", "proposal-writer, kimi-writer")
    config.get_settings.cache_clear()
    assert config.writer_profiles() == ROLE_PROFILES | {"kimi-writer"}
    assert pws._resolve_llm_config(ProposalWriterRequest(hermes_profile="kimi-writer"), session=db_session)["base_url"] == "http://gateway.test:8643/p/kimi-writer/v1"
    with pytest.raises(RuntimeError, match="'ceo' [(]role writer[)] is not an allowed writer profile; allowed: commitment-auditor, "):
        pws._resolve_llm_config(ProposalWriterRequest(hermes_profile="ceo"), session=db_session)


def test_the_art_director_is_not_a_writer_profile(strict_allowlist, db_session) -> None:
    assert "art-director" not in config.writer_profiles()
    with pytest.raises(RuntimeError, match="'art-director' [(]role writer[)] is not an allowed writer profile"):
        pws._resolve_llm_config(ProposalWriterRequest(hermes_profile="art-director"), session=db_session)


@pytest.mark.parametrize("name", ["adversary-cfo-astra", "art-director"])
def test_hermes_writer_profiles_rejects_art_and_reviewer_profiles(strict_allowlist, name, caplog, db_session) -> None:
    strict_allowlist.setenv("HERMES_WRITER_PROFILES", f"proposal-writer, {name}, kimi-writer")
    config.get_settings.cache_clear()
    assert config.writer_profiles() == ROLE_PROFILES | {"kimi-writer"}
    assert f"ignored: {name}" in caplog.text
    with pytest.raises(RuntimeError, match=f"'{name}' [(]role writer[)] is not an allowed writer profile"):
        pws._resolve_llm_config(ProposalWriterRequest(hermes_profile=name), session=db_session)


@pytest.mark.parametrize("blank", ["", " , "])
def test_a_blank_allowlist_allows_the_role_profiles(strict_allowlist, blank, db_session) -> None:
    strict_allowlist.setenv("HERMES_WRITER_PROFILES", blank)
    config.get_settings.cache_clear()
    assert config.writer_profiles() == ROLE_PROFILES
    assert pws._resolve_llm_config(ProposalWriterRequest(), session=db_session)["hermes_profile"] == "proposal-writer"
    with pytest.raises(RuntimeError, match="not an allowed writer profile"):
        pws._resolve_llm_config(ProposalWriterRequest(hermes_profile="ceo"), session=db_session)


# --- the prompt -------------------------------------------------------------------


def test_the_prompt_carries_no_llm_routing_keys(monkeypatch) -> None:
    settings = {
        "hermes_profile": "proposal-writer", "llm_provider": "openai", "llm_model": "gpt-5.6-sol", "reasoning_effort": "medium",
        "thinking_mode": "adaptive", "thinking_budget_tokens": 4096, "default_weekly_hours": 15,
    }
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: settings)
    client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=125)
    proposal = Proposal(client_id=client.id, title="Golden Proposal")
    qa_records = [
        QARecord(
            proposal_id=proposal.id,
            section="overview",
            question_key="what_need_to_accomplish",
            question="What do they need to accomplish?",
            answer="Automate manual intake and reporting.",
        )
    ]
    with Session(db.engine) as session:
        context = pws._proposal_context(proposal, client, qa_records, None, ProposalWriterRequest(), session=session)
    for key in ("hermes_profile", "llm_provider", "llm_model", "reasoning_effort", "thinking_mode", "thinking_budget_tokens", "gpt-5.6-sol", "proposal-writer"):
        assert key not in context
    assert "default_weekly_hours" in context


# --- the config module and the writer module --------------------------------------


@pytest.mark.parametrize("name", ["get_openai_api_key", "configure_llm_provider_env", "get_llm_api_key", "LLM_PROVIDER_ENV_KEYS", "LLM_PROVIDER_ENV_EXPORTS"])
def test_direct_provider_helpers_are_gone(name) -> None:
    assert not hasattr(config, name)


def test_writer_settings_carry_no_direct_model() -> None:
    settings = config.Settings(_env_file=None)
    assert settings.hermes_profile == "proposal-writer" and settings.hermes_timeout_seconds == 1800.0
    assert not hasattr(settings, "proposal_writer_model") and not hasattr(settings, "proposal_writer_reasoning_effort")


@pytest.mark.parametrize("name", [
    "get_openai_api_key", "configure_llm_provider_env", "get_llm_api_key", "DEFAULT_LLM_PROVIDER", "LITELLM_PROVIDER_PREFIX",
    "_build_crewai_llm", "_crewai_llm_kwargs", "_configure_crewai_provider_env", "_resolve_hermes_config", "_anthropic_thinking_config", "_attach_anthropic_output_config",
    "_normalized_reasoning_effort", "_normalized_anthropic_effort", "_thinking_budget_from_effort", "ANTHROPIC_ADAPTIVE_ONLY_RE",
    "OPENAI_EXTENDED_EFFORT_RE",
])
def test_the_writer_module_has_no_direct_provider_code(name) -> None:
    assert not hasattr(pws, name)


def test_seeded_writer_configs_name_a_hermes_profile_and_no_direct_model(monkeypatch) -> None:
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine, select

    import app.core.db as db
    from app.models import AgentConfig

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(db, "engine", engine)
    db._ensure_default_agent_configs()
    db._ensure_thunderstaff_seeds()
    with Session(engine) as session:
        for key in ("proposal_writer", "thunderstaff_writer"):
            row = session.exec(select(AgentConfig).where(AgentConfig.agent_key == key)).one()
            settings = json.loads(row.settings_json)
            assert settings["hermes_profile"] == "proposal-writer"
            assert not {"llm_provider", "llm_model", "reasoning_effort"} & set(settings)
