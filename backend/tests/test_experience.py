import json

from app.schemas.company_profile import CompanyProfile, ExperienceEntry
from app.schemas.proposal_writer import ProposalDraft
from app.services import experience as xp
from app.services.company_profile import DEFAULT_PROFILE


def draft(ids) -> ProposalDraft:
    return ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=[], pricing="p",
                         executive_summary="e", adversarial_estimate_notes=[], relevant_experience_ids=ids)


def entry(i, **kw) -> ExperienceEntry:
    base = dict(id=i, title=i.title(), client_type="a utility", summary=f"Worked for a utility on {i}.")
    base.update(kw)
    return ExperienceEntry(**base)


PROFILE = CompanyProfile(past_performance=[entry("a"), entry("b"), entry("c"), entry("d"), entry("e"), entry("off", active=False)])


def ids(d) -> list[str]:
    return [item.id for item in d.relevant_experience]


def test_writer_ids_kept_in_order_unknown_and_inactive_ignored() -> None:
    result = xp.apply_experience(draft(["c", "zzz", "off", "a"]), PROFILE, {})
    assert ids(result) == ["c", "a"] and result.relevant_experience_ids == []


def test_pins_first_never_dropped_excludes_never_shown_and_cap() -> None:
    result = xp.apply_experience(draft(["a", "b", "c", "d", "e"]), PROFILE, {"pinned": ["e"], "excluded": ["b"]})
    assert ids(result) == ["e", "a", "c", "d"]
    many = xp.apply_experience(draft([]), PROFILE, {"pinned": ["a", "b", "c", "d", "e"]})
    assert ids(many) == ["a", "b", "c", "d", "e"]


def test_text_is_anonymous_unless_naming_is_allowed() -> None:
    profile = CompanyProfile(past_performance=[entry("x", client_name="Acme Power", outcomes=["Cut close time 40%"]), entry("y", client_name="Beta Grid", may_name_client=True)])
    result = xp.apply_experience(draft(["x", "y"]), profile, {})
    x, y = result.relevant_experience
    assert "Acme" not in x.text and "a utility" in x.text and "Cut close time 40%" in x.text
    assert "Beta Grid" in y.text and "a utility" not in y.text


def test_prompt_blocks_list_policies_and_active_non_excluded_entries() -> None:
    block = xp.prompt_block(PROFILE.model_copy(update={"policies": ["No warranty."]}), {"pinned": ["a"], "excluded": ["b"]})
    assert "No warranty." in block and "- a: A" in block and "- b:" not in block and "- off:" not in block
    assert "Pinned (always included): a" in block


def test_empty_experience_is_left_out_of_serialized_drafts() -> None:
    dumped = json.loads(draft([]).model_dump_json())
    assert "relevant_experience" not in dumped and "relevant_experience_ids" not in dumped


def test_default_profile_entries_render_without_names() -> None:
    result = xp.apply_experience(draft(["pharma-dea-automation"]), DEFAULT_PROFILE, {})
    assert result.relevant_experience[0].text.startswith("Built automation that moves DEA")


import pytest
from sqlmodel import Session, SQLModel, create_engine

import app.services.proposal_writer_service as pws
from app.models import Client, Proposal, QARecord
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import company_profile


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: {"llm_provider": "openai", "llm_model": "m", "reasoning_effort": "medium", "default_weekly_hours": 15})
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _r: {"provider": "openai", "model_name": "fake", "model_string": "openai/fake", "reasoning_effort": "medium", "anthropic_effort": "high", "supports_reasoning_effort": False, "thinking": None})
    monkeypatch.setattr(pws, "_configure_crewai_provider_env", lambda _p: None)
    monkeypatch.setattr(company_profile, "load", lambda: DEFAULT_PROFILE)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def seed(s, **kw) -> Proposal:
    c = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
    s.add(c); s.commit()
    p = Proposal(client_id=c.id, title="Pilot", **kw)
    s.add(p); s.commit()
    s.add(QARecord(proposal_id=p.id, section="discovery", question_key="meeting_notes", question="Notes", answer="Sage intake pilot."))
    s.commit()
    return p


def test_writer_run_renders_selected_and_pinned_experience(session, monkeypatch) -> None:
    monkeypatch.setattr(pws, "_run_crewai_writer", lambda *a, **k: draft(["sage-expertise", "made-up"]))
    p = seed(session, experience_json='{"pinned": ["fintech-platform"]}')
    output = json.loads(pws.run_proposal_writer(session, p.id, ProposalWriterRequest(force_llm=True)).output_json)
    assert [e["id"] for e in output["relevant_experience"]] == ["fintech-platform", "sage-expertise"]
    assert "relevant_experience_ids" not in output


def test_context_carries_policies_and_library(session) -> None:
    p = seed(session, experience_json='{"excluded": ["sage-expertise"]}')
    context = pws._proposal_context(p, session.get(Client, p.client_id), [], None, ProposalWriterRequest())
    assert "Hoyack policies" in context and "pharma-dea-automation" in context and "- sage-expertise:" not in context
    assert "experience_json" not in context
