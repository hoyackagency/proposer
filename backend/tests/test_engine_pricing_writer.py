from app.services import engine_pricing
from tests.engine_run_fixtures import offer_view


def test_describe_keeps_known_ids_only(monkeypatch, db_session) -> None:
    from app.services import gov_writer_service

    view = offer_view()
    first = view.milestones[0]["id"]
    monkeypatch.setattr(gov_writer_service, "_call_json", lambda prompt, model, request, role, **_: model(items=[
        {"id": first, "scope": " Builds intake. "}, {"id": "M99", "scope": "x"}, {"id": view.milestones[-1]["id"], "scope": " "}]))
    assert engine_pricing.describe_milestones(view, None, session=db_session) == {first: "Builds intake."}


def test_describe_failure_falls_back(monkeypatch, db_session) -> None:
    from app.services import gov_writer_service

    monkeypatch.setattr(gov_writer_service, "_call_json", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert engine_pricing.describe_milestones(offer_view(), None, session=db_session) == {}


def test_facts_extend_the_context_only_when_given(monkeypatch) -> None:
    # Same pins as tests/test_golden_hoyack.py::test_hoyack_prompt_unchanged.
    from app.services import proposal_writer_service as pws
    from tests.test_golden_hoyack import FIXED_AGENT_SETTINGS, build_fixture_prompt

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_AGENT_SETTINGS)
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
from decimal import Decimal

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

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request, role="writer", **_: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    from app.services import engine_pricing as ep

    monkeypatch.setattr(ep, "describe_milestones", lambda view, request, **_: {})
    seen: dict = {}

    def fake_writer(*args, engine_facts=None, **kwargs):
        seen["facts"] = engine_facts
        return writer_draft()

    monkeypatch.setattr(pws, "_run_writer_tasks", fake_writer)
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
def fake_crew(monkeypatch, db_session):
    """The writer's task sequence as it would be sent: the tasks handed to llm_tasks.run_sequence (nothing is sent)."""
    from app.services import llm_tasks
    from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS, cost_model, writer_draft

    captured: dict = {}

    def run_sequence(profile, tasks, *, timeout, prior=None):
        # The pricing check splits the sequence around the pricing reply; the crew is every task sent, in order.
        crew = captured.setdefault("crew", SimpleNamespace(agents=[], tasks=[]))
        crew.agents.extend(t.persona for t in tasks)
        crew.tasks.extend(tasks)
        return {t.name: (cost_model() if t.name == "pricing" else writer_draft()).model_dump_json() for t in tasks}

    monkeypatch.setattr(llm_tasks, "run_sequence", run_sequence)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request, role="writer", **_: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    from tests.test_golden_hoyack import CLIENT_ID, FIXED_TIME, PROPOSAL_ID
    from app.models import Client, Proposal

    client = Client(id=CLIENT_ID, company_name="Golden Co", contact_name="Pat Golden", billing_rate=125, created_at=FIXED_TIME, updated_at=FIXED_TIME)
    proposal = Proposal(id=PROPOSAL_ID, client_id=CLIENT_ID, title="Golden Proposal", created_at=FIXED_TIME, updated_at=FIXED_TIME,
                        support_annual_percent=15.0)

    def crew(**kwargs):
        captured.pop("crew", None)
        pws._run_writer_tasks(proposal, client, [], None, ProposalWriterRequest(target_budget=5000), **kwargs, session=db_session)
        return captured["crew"]

    return crew


# sha256 of the writer crew's agent roles and task descriptions without engine facts, taken before the
# engine-path change and re-taken in WS8 (its only change: the agent settings in the prompt no longer show the
# LLM-routing keys): the no-offer crew must stay byte-identical. WS14 (CrewAI retired) keeps the same digest: the
# personas and task texts moved verbatim, and the context counts are those of the tasks that read earlier output.
# Re-taken for the Upwork hourly payment type (2026-10-30): its only change is the reworded Upwork payment policy.
# Re-taken for the first-person voice (2026-11-07): the writer task carries first_person_voice_rule(), says "my price"
# and "I am the right choice"; the personas and the other task texts are unchanged.
# Re-taken again the same day: the client's budget is a wish, not a constraint (estimator goal, pricing
# and writer budget sentences).
# Re-taken 2026-12-20 (Phase 11, FB-05): the rules heading and the past-performance line name no vendor.
# Re-taken 2026-12-23 (walk B4): the context carries PROMISE_RULE; without that paragraph the digest is the one before.
# Re-taken 2026-12-24 (recheck A6): the pace line ends with "In prose, name only the weekly pace the pricing model holds.";
# without that sentence the digest is the one before.
PACE_LINE = " In prose, name only the weekly pace the pricing model holds."
# 17-54: the brief names no budget any more (the request of this crew has one), so the hash is another one.
NO_FACTS_CREW_SHA = "abb2db8025792c8790651bf58b2e748f3c323689fa6c247a9e3d6c54fc1f3184"


def _crew_fingerprint(crew, without: str = "") -> str:
    parts = [a.role for a in crew.agents] + [t.description for t in crew.tasks] + [str(len(t.context)) for t in crew.tasks if t.context]
    text = "\x00".join(parts)
    return hashlib.sha256((text.replace(without, "") if without else text).encode()).hexdigest()


def test_no_facts_crew_is_unchanged(fake_crew) -> None:
    crew = fake_crew()
    assert [a.role for a in crew.agents] == ["Adversarial Proposal Estimator", "Pricing Model Expert", "Hoyack Proposal Writer"]
    assert _crew_fingerprint(crew) == NO_FACTS_CREW_SHA
    assert _crew_fingerprint(crew, PACE_LINE) == "0e284a91e7a4743ea225a68becab5fa28c3b398c066125935d341a0ddf59f77d"


def test_facts_crew_skips_the_pricing_sizing_task(fake_crew) -> None:
    crew = fake_crew(engine_facts="FACTS LINE")
    assert "Pricing Model Expert" not in [a.role for a in crew.agents]
    assert len(crew.tasks) == 2 and not any("structured pricing cost model" in t.description for t in crew.tasks)
    writer = crew.tasks[-1].description
    assert "FACTS LINE" in writer
    assert "produced by the Pricing Model Expert" not in writer and "scope must fit it" not in writer
    assert "pricing_model must be null" in writer and crew.tasks[-1].context == ("estimate",)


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


def test_engine_fixed_terms_describe_each_milestone_advance(offered):
    s, proposal, _, _ = offered
    proposal.pricing_method = "fixed_price"
    proposal.proposal_template = "default"
    proposal.upwork_safe = False
    proposal.payment_terms_json = json.dumps({"type": "net", "advance_percent": 20, "net_days": 30})
    text = engine_pricing.payment_terms_text(s, proposal)
    assert "20% of each milestone at its start and the balance on acceptance" in text
    assert "due within 30 days" in text and "project deposit" not in text
    proposal.payment_terms_json = json.dumps({"type": "net", "advance_percent": 100, "net_days": 14, "review_days": 3})
    text = engine_pricing.payment_terms_text(s, proposal)
    assert "100% of each milestone" in text and "balance" not in text
    assert "within 14 days" in text and "3 business days" in text
    proposal.payment_terms_json = json.dumps({"type": "deposit_monthly", "advance_percent": 20})
    assert "invoice monthly" in engine_pricing.payment_terms_text(s, proposal)


def test_explicit_advance_change_preserves_engine_stale_offer_guard(offered, writer_stubs):
    from app.schemas.payment_terms import PaymentTerms
    from app.services.document_service import generate_markdown
    from app.services.export_check.model import ExportBlocked

    s, proposal, _, tmp_path = offered
    asked = PaymentTerms(type="net", advance_percent=0, net_days=30)
    run = pws.run_proposal_writer(s, proposal.id, ProposalWriterRequest(force_llm=True, payment_terms=asked))
    assert run.status == "completed"
    s.refresh(proposal)
    assert proposal.payment_terms == asked.model_dump()
    view, reason = engine_pricing.offer_status(s, proposal)
    assert view is None and "outdated advance_percent" in reason and "re-run the engines" in reason
    with pytest.raises(ExportBlocked) as caught:
        generate_markdown(s, proposal.id, output_dir=tmp_path / "out")
    assert "engine_stale" in {finding.id for finding in caught.value.report.blocking}


# --- an approved rate: the writer run stores the engine's fee table as pricing_model (Updraft's fixed-price check) ---
@pytest.fixture
def offered_at_rate(bound):
    from app.models import Client
    from app.services.engine_runs import service
    from tests.engine_run_fixtures import synthetic_input

    http, s, proposal, draft, tmp_path = bound
    client = s.get(Client, proposal.client_id)
    client.entity_type, client.formation_jurisdiction, client.contact_title = "corporation", "Ohio", "President"
    s.add(client)
    proposal.billing_rate_override = 150
    proposal.pricing_method = "fixed_price"
    s.add(proposal); s.commit()
    run = service.create_run(s, proposal.id, synthetic_input(resources_max=3))
    service.adopt(s, proposal.id, run.id)
    service.set_offer(s, proposal.id, run.id, "R2@30")
    s.refresh(proposal)
    return s, proposal, run, tmp_path


def test_approved_rate_draft_stores_an_exact_fee_table(offered_at_rate, writer_stubs) -> None:
    s, proposal, run, _ = offered_at_rate
    out = json.loads(pws.run_proposal_writer(s, proposal.id, ProposalWriterRequest(force_llm=True)).output_json)
    model = out["pricing_model"]
    assert model["pricing_method"] == "fixed_price" and model["billing_rate"] == 150
    assert model["milestones"] and all(m["hours"] > 0 for m in model["milestones"])
    for m in model["milestones"]:
        assert m["estimate"] == round(m["hours"] * model["billing_rate"], 2)
    assert Decimal(str(model["total_hours"])) == sum((Decimal(str(m["hours"])) for m in model["milestones"]), Decimal(0))
    assert Decimal(str(model["total_budget"])) == sum((Decimal(str(m["estimate"])) for m in model["milestones"]), Decimal(0))
    assert _cost_models(s, proposal) == []  # still no LLM cost model row


def test_the_stored_model_matches_the_offer_row_figure_for_figure(offered_at_rate, writer_stubs) -> None:
    """Checked against the engine run's own offer row, not against another build of the same model, so a writer that
    stored a model built any other way (schema defaults, an LLM table, a different rate) would fail."""
    from app.services.pricing.money import money, round_half_up

    s, proposal, run, _ = offered_at_rate
    model = json.loads(pws.run_proposal_writer(s, proposal.id, ProposalWriterRequest(force_llm=True)).output_json)["pricing_model"]
    row = next(r for r in run.outputs["client"]["menu"] if r["row_id"] == "R2@30")
    hours = {m["id"]: Decimal(m["hours"]) for m in run.outputs["client"]["milestones"]}
    assert [m["milestone"] for m in model["milestones"]] == list(row["milestone_amounts"])
    assert [Decimal(str(m["hours"])) for m in model["milestones"]] == [hours[mid] for mid in row["milestone_amounts"]]
    assert [Decimal(str(m["estimate"])) for m in model["milestones"]] == [Decimal(a) for a in row["milestone_amounts"].values()]
    assert Decimal(str(model["total_budget"])) == Decimal(row["fee"]) and model["billing_rate"] == 150
    assert Decimal(str(model["total_hours"])) == sum(hours.values()) == Decimal(row["billed_hours"])
    weeks = Decimal(row["weeks"])  # the schedule figures come from the offer row, not the schema's defaults
    weekly = round_half_up(sum(hours.values()) / weeks, 2)
    assert (model["timeline_weeks"], model["recommended_weekly_hours"], model["weekly_burn"]) == (
        max(int(round_half_up(weeks, 0)), 1), weekly, money(Decimal(str(weekly)) * 150))
    assert (model["recommended_weekly_hours"], model["weekly_burn"], model["timeline_weeks"]) != (15, 1875, 1)


def test_without_an_approved_rate_the_writer_still_stores_no_pricing_model(offered, writer_stubs) -> None:
    s, proposal, run, _ = offered
    out = json.loads(pws.run_proposal_writer(s, proposal.id, ProposalWriterRequest(force_llm=True)).output_json)
    assert out["pricing_model"] is None


def test_the_rendered_pricing_names_one_rate_only(offered_at_rate, writer_stubs) -> None:
    import app.services.document_service as docs

    s, proposal, run, tmp_path = offered_at_rate
    pws.run_proposal_writer(s, proposal.id, ProposalWriterRequest(force_llm=True))
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out")
    text = open(tmp_path / "out" / record.storage_key, encoding="utf-8").read()
    assert "| Rate | $150.00/hour |" in text and "Rate for specialized items" not in text and "includes team coordination" not in text
    sliding = {r["engine_unit"] for r in run.outputs["internal"]["rows"] if "engine_unit" in r} | {"175"}  # the engine's units, the floor
    for unit in sliding - {"150"}:
        assert f"${Decimal(unit):,.2f}/hour" not in text
