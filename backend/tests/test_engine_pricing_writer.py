from app.services import engine_pricing
from tests.engine_run_fixtures import offer_view


def test_describe_keeps_known_ids_only(monkeypatch) -> None:
    from app.services import gov_writer_service

    view = offer_view()
    first = view.milestones[0]["id"]
    monkeypatch.setattr(gov_writer_service, "_call_json", lambda prompt, model, request: model(items=[
        {"id": first, "scope": " Builds intake. "}, {"id": "M99", "scope": "x"}, {"id": view.milestones[-1]["id"], "scope": " "}]))
    assert engine_pricing.describe_milestones(view, None) == {first: "Builds intake."}


def test_describe_failure_falls_back(monkeypatch) -> None:
    from app.services import gov_writer_service

    monkeypatch.setattr(gov_writer_service, "_call_json", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert engine_pricing.describe_milestones(offer_view(), None) == {}


def test_facts_extend_the_context_only_when_given(monkeypatch) -> None:
    # Same pins as tests/test_golden_hoyack.py::test_hoyack_prompt_unchanged.
    from app.services import company_profile
    from app.services import proposal_writer_service as pws
    from tests.test_golden_hoyack import FIXED_AGENT_SETTINGS, build_fixture_prompt

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: FIXED_AGENT_SETTINGS)
    monkeypatch.setattr(company_profile, "load", lambda: company_profile.DEFAULT_PROFILE)
    base = build_fixture_prompt()
    original = pws._proposal_context
    monkeypatch.setattr(pws, "_proposal_context", lambda *a, **k: original(*a, **{**k, "engine_facts": "FACTS LINE"}))
    assert build_fixture_prompt() == base + "\nFACTS LINE\n"


def test_milestone_scope_is_stored_but_not_in_the_writer_schema() -> None:
    from app.schemas.proposal_writer import ProposalDraft

    draft = ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=[],
                          pricing="p", executive_summary="e", adversarial_estimate_notes=[], milestone_scope={"M1": "Builds."})
    assert ProposalDraft.model_validate_json(draft.model_dump_json()).milestone_scope == {"M1": "Builds."}
    assert "milestone_scope" not in ProposalDraft.model_json_schema()["properties"]
    assert "engine_contract" not in draft.model_copy(update={"engine_contract": {"fees": "x"}}).model_dump()


# --- master revision: facts in the writer context, engine amounts as the money guard (WS3c fix) ---
import json

from app.schemas.proposal_writer import ProposalWriterRequest
from app.services.adversarial import revision as revision_module
from tests.test_engine_pricing_standard import fee, offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401


def _raw(s, proposal):
    import app.services.document_service as docs

    return docs.latest_proposal_draft(s, proposal.id).model_dump(mode="json")  # the bound fixture's stored draft


def _context(s, proposal, raw):
    from app.models import Client

    return revision_module.writer_context(s, proposal, s.get(Client, proposal.client_id), [], None, ProposalWriterRequest(), raw, None).text


def test_revision_context_carries_the_facts_only_with_an_offer(offered) -> None:
    from app.services import engine_pricing, engine_pricing_render

    s, proposal, run, _ = offered
    raw = _raw(s, proposal)
    facts = engine_pricing_render.facts_block(engine_pricing.engine_offer_view(s, proposal), engine_pricing.payment_terms_text(s, proposal)).strip()
    assert facts in _context(s, proposal, raw)
    proposal.engine_offer_json = None
    s.add(proposal); s.commit(); s.refresh(proposal)
    assert facts not in _context(s, proposal, raw)


def test_revision_money_guard_uses_the_engine_offer(offered) -> None:
    s, proposal, run, _ = offered
    raw = _raw(s, proposal)
    raw["pricing_model"] = {"total_budget": 99999.0, "billing_rate": 150.0, "milestones": []}
    raw["pricing"] = "Total $99,999."
    engine_raw = revision_module._engine_raw(s, proposal, ProposalWriterRequest(), raw)
    assert engine_raw is not None
    allowed = revision_module.authoritative_money(raw, engine_raw)
    assert "99999" not in allowed and "$99,999" not in allowed
    assert revision_module.unexpected_amounts("Total $99,999.", allowed) == ["$99,999"]
    assert revision_module.unexpected_amounts(f"Fee {fee(run)}.", allowed) == []
    # No offer: unchanged behaviour.
    assert revision_module.authoritative_money(raw) == revision_module.authoritative_money(raw, None)


# --- final-review fixes: stamp at write time, no LLM sizing on the engine path, review packet (WS3c) ---
import hashlib
import sys
import types
from types import SimpleNamespace

import pytest
from sqlmodel import select

import app.services.proposal_writer_service as pws
from app.models import PricingModel


@pytest.fixture
def writer_stubs(monkeypatch):
    from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS, writer_draft

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    from app.services import engine_pricing as ep

    monkeypatch.setattr(ep, "describe_milestones", lambda view, request: {})
    seen: dict = {}

    def fake_writer(*args, engine_facts=None, **kwargs):
        seen["facts"] = engine_facts
        return writer_draft()

    monkeypatch.setattr(pws, "_run_crewai_writer", fake_writer)
    return seen


def _cost_models(s, proposal):
    return s.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id, PricingModel.model_type == "ai_cost_model")).all()


def test_engine_priced_draft_is_stamped_and_keeps_the_stamp(offered, writer_stubs) -> None:
    from app.schemas.proposal_writer import ProposalDraftUpdate, ProposalSectionRegenerateRequest

    s, proposal, run, _ = offered
    out = json.loads(pws.run_proposal_writer(s, proposal.id, ProposalWriterRequest(force_llm=True)).output_json)
    assert writer_stubs["facts"] and out["engine_run_id"] == str(run.id)
    edited = pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(executive_summary="Pat, thank you."))
    assert json.loads(edited.output_json)["engine_run_id"] == str(run.id)
    proposal.engine_offer_json = None  # a regeneration without an offer must not lose the stamp
    s.add(proposal); s.commit()
    regenerated = pws.regenerate_proposal_section(s, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
    assert json.loads(regenerated.output_json)["engine_run_id"] == str(run.id)


def test_engine_path_saves_no_llm_cost_model(offered, writer_stubs) -> None:
    s, proposal, run, _ = offered
    out = json.loads(pws.run_proposal_writer(s, proposal.id, ProposalWriterRequest(force_llm=True)).output_json)
    assert not out.get("pricing_model") and _cost_models(s, proposal) == []


def test_no_offer_draft_is_unstamped_and_saves_the_cost_model(bound, writer_stubs) -> None:
    http, s, proposal, draft, tmp_path = bound
    out = json.loads(pws.run_proposal_writer(s, proposal.id, ProposalWriterRequest(force_llm=True)).output_json)
    assert writer_stubs["facts"] is None and "engine_run_id" not in out and out["pricing_model"]
    assert len(_cost_models(s, proposal)) == 1


def test_facts_block_names_the_weeks() -> None:
    from app.services import engine_pricing_render as render

    view = offer_view()
    team_line = next(line for line in render.facts_block(view, "").splitlines() if line.startswith("- Team:"))
    assert f"{view.row['weeks']} weeks" in team_line


class _Rec:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


@pytest.fixture
def fake_crew(monkeypatch):
    from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS, writer_draft

    captured: dict = {}

    class Crew(_Rec):
        def kickoff(self):
            captured["crew"] = self
            return SimpleNamespace(raw=writer_draft().model_dump_json())

    module = types.ModuleType("crewai")
    module.Agent, module.Task, module.Crew, module.LLM = _Rec, _Rec, Crew, object
    module.Process = SimpleNamespace(sequential="sequential")
    monkeypatch.setitem(sys.modules, "crewai", module)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    monkeypatch.setattr(pws, "_build_crewai_llm", lambda _llm, _config: None)
    from app.services import company_profile

    monkeypatch.setattr(company_profile, "load", lambda: company_profile.DEFAULT_PROFILE)
    from tests.test_golden_hoyack import CLIENT_ID, FIXED_TIME, PROPOSAL_ID
    from app.models import Client, Proposal

    client = Client(id=CLIENT_ID, company_name="Golden Co", contact_name="Pat Golden", billing_rate=125, created_at=FIXED_TIME, updated_at=FIXED_TIME)
    proposal = Proposal(id=PROPOSAL_ID, client_id=CLIENT_ID, title="Golden Proposal", created_at=FIXED_TIME, updated_at=FIXED_TIME)

    def crew(**kwargs):
        pws._run_crewai_writer(proposal, client, [], None, ProposalWriterRequest(target_budget=5000), **kwargs)
        return captured["crew"]

    return crew


# sha256 of the writer crew's agent roles and task descriptions without engine facts, taken before the
# engine-path change and re-taken in WS8 (its only change: the agent settings in the prompt no longer show the
# LLM-routing keys): the no-offer crew must stay byte-identical.
NO_FACTS_CREW_SHA = "5fb7e7734834fd5a11192981ac76ad8e89faf1ecf8c838aa76881e9cbf7fabcf"


def _crew_fingerprint(crew) -> str:
    parts = [a.role for a in crew.agents] + [t.description for t in crew.tasks] + [str(len(t.context or [])) for t in crew.tasks if hasattr(t, "context")]
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def test_no_facts_crew_is_unchanged(fake_crew) -> None:
    crew = fake_crew()
    assert [a.role for a in crew.agents] == ["Adversarial Proposal Estimator", "Pricing Model Expert", "Hoyack Proposal Writer"]
    assert _crew_fingerprint(crew) == NO_FACTS_CREW_SHA


class _Stop(Exception):
    """The stub crew's kickoff: every agent has been built and recorded, and nothing is sent."""


@pytest.fixture
def recorded_agents(monkeypatch):
    from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS

    agents: list[_Rec] = []

    class Agent(_Rec):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            agents.append(self)

    class Crew(_Rec):
        def kickoff(self):
            raise _Stop

    module = types.ModuleType("crewai")
    module.Agent, module.Task, module.Crew, module.LLM = Agent, _Rec, Crew, object
    module.Process = SimpleNamespace(sequential="sequential")
    monkeypatch.setitem(sys.modules, "crewai", module)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    monkeypatch.setattr(pws, "_build_crewai_llm", lambda _llm, _config: None)
    from app.services import company_profile

    monkeypatch.setattr(company_profile, "load", lambda: company_profile.DEFAULT_PROFILE)
    return agents


def test_every_writer_agent_makes_a_single_attempt(recorded_agents) -> None:
    """CrewAI re-runs a failed task twice by default, and the gateway keeps running each abandoned request."""
    from app.models import Client, Proposal
    from app.services import planning_writer_service as planning, thunderstaff_writer_service as thunderstaff
    from tests.test_exhibits_writer import writer_draft
    from tests.test_golden_hoyack import CLIENT_ID, FIXED_TIME, PROPOSAL_ID

    client = Client(id=CLIENT_ID, company_name="Golden Co", contact_name="Pat Golden", billing_rate=125, created_at=FIXED_TIME, updated_at=FIXED_TIME)
    proposal = Proposal(id=PROPOSAL_ID, client_id=CLIENT_ID, title="Golden Proposal", created_at=FIXED_TIME, updated_at=FIXED_TIME)
    request = ProposalWriterRequest(target_budget=5000)
    crews = [
        lambda: pws._run_crewai_writer(proposal, client, [], None, request),
        lambda: pws._run_crewai_pricing_modeler(proposal, client, [], None, writer_draft(), request),
        lambda: planning._size_scope_with_llm("Discovery.", request, "greenfield"),
        lambda: planning._write_narrative_with_llm("Discovery.", request),
        lambda: thunderstaff._stage_one("Discovery.", request, pws._resolve_llm_config, pws._prepare_hermes, pws._build_crewai_llm, pws._extract_json),
    ]
    for build in crews:
        with pytest.raises(_Stop):
            build()
    assert [a.role for a in recorded_agents] == [
        "Adversarial Proposal Estimator", "Hoyack Proposal Writer", "Pricing Model Expert",  # the writer crew
        "Pricing Model Expert",  # pricing regeneration
        "Planning Scope Sizer", "Adversarial Planning Estimator", "Hoyack Planning Proposal Writer",
        "ThunderStaff Subscription Proposal Writer",
    ]
    assert [getattr(a, "max_retry_limit", "unset") for a in recorded_agents] == [0] * 8


def test_facts_crew_skips_the_pricing_sizing_task(fake_crew) -> None:
    crew = fake_crew(engine_facts="FACTS LINE")
    assert "Pricing Model Expert" not in [a.role for a in crew.agents]
    assert len(crew.tasks) == 2 and not any("structured pricing cost model" in t.description for t in crew.tasks)
    writer = crew.tasks[-1].description
    assert "FACTS LINE" in writer
    assert "produced by the Pricing Model Expert" not in writer and "scope must fit it" not in writer
    assert "pricing_model must be null" in writer and not crew.tasks[-1].context[1:]


def test_review_packet_renders_the_engine_pricing(offered) -> None:
    from app.services.adversarial.packet import build_packet, digest

    s, proposal, run, _ = offered
    raw = _raw(s, proposal)
    packet = build_packet(s, proposal, raw, "rev")
    assert fee(run) in packet["documents"][0]["text"] and packet["documents"][0]["version"] == digest(raw)
    proposal.engine_offer_json = None
    s.add(proposal); s.commit(); s.refresh(proposal)
    assert fee(run) not in build_packet(s, proposal, raw, "rev")["documents"][0]["text"]


ENGINE_INTERNAL_WORDS = ("utilization", "margin", "floor", "loaded_floor", "gross", "engine unit", "engine_unit", "isbsg",
                         "cost rate", "cost_rate")


def _engine_raw(s, proposal, run):
    """An engine-priced standard draft as the writer stores it: no pricing_model, stamped with its run."""
    raw = _raw(s, proposal)
    raw.update(pricing_model=None, engine_run_id=str(run.id))
    return raw


def test_review_packet_carries_the_engine_offer_as_calculator_evidence(offered) -> None:
    import re

    from app.services.adversarial.packet import build_packet

    s, proposal, run, _ = offered
    packet = build_packet(s, proposal, _engine_raw(s, proposal, run), "rev")
    calculators = [d for d in packet["documents"] if d["kind"] == "calculator"]
    assert [d["document_id"] for d in calculators] == ["engine-offer"]
    text = calculators[0]["text"]
    assert fee(run) in text and "P50" in text and "P70" in text and "P80" in text and "advance" in text.lower()
    assert "engine-offer" in packet["source_policy"]["authoritative_document_ids"]
    assert not any("calculator" in m for m in packet["source_policy"]["missing_evidence"])
    lowered = text.lower()
    assert not [w for w in ENGINE_INTERNAL_WORDS if w in lowered]
    assert not re.search(r"\bARE\b", text)


def test_review_packet_without_an_offer_has_no_engine_calculator(offered) -> None:
    from app.services.adversarial.packet import build_packet

    s, proposal, run, _ = offered
    raw = _engine_raw(s, proposal, run)
    proposal.engine_offer_json = None
    s.add(proposal); s.commit(); s.refresh(proposal)
    packet = build_packet(s, proposal, raw, "rev")
    assert not any(d["kind"] == "calculator" for d in packet["documents"])
    assert "An authoritative pricing/calculator snapshot is missing." in packet["source_policy"]["missing_evidence"]


def test_review_packet_client_section_omits_deal_source(offered) -> None:
    from app.models import Client
    from app.services.adversarial.packet import build_packet

    s, proposal, _run, _ = offered
    client = s.get(Client, proposal.client_id)
    client.source, client.source_id = "upwork", "~021234567890"
    s.add(client); s.commit()
    packet = build_packet(s, proposal, _raw(s, proposal), "rev")
    text = next(d["text"] for d in packet["documents"] if d["document_id"] == "client")
    assert "source" not in text and "~021234567890" not in text
