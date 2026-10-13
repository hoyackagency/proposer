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
