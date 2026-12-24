"""The writer at a billing rate of 0: the owner does not show prices. The hours stay, no money is stored or printed, and
no prompt states a rate or a budget. No live model calls."""
import json
import re
from datetime import date
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlmodel import select

import app.services.proposal_writer_service as pws
from app.models import Campaign, Client, PricingModel
from app.schemas.payment_terms import PaymentTerms
from app.schemas.planning import PlanningProposalPricingRequest, PlanningScopeInputs
from app.schemas.pricing import TAndMPricingRequest
from app.schemas.proposal import ProposalCreate
from app.schemas.proposal_writer import ProposalDraft, ProposalDraftUpdate, ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services import commercial, gov_writer_service as gov, planning_writer_service as planning, write_jobs
from app.services.commercial import HIDDEN_PRICES_WRITER_RULE, PRICES_NOT_SHOWN, draft_hides_prices
from app.services.document_profiles import parse_draft
from app.services.engagement import from_pricing_model
from app.services.pricing.planning import PlanningPricesHidden
from app.services.pricing_service import create_planning_pricing, create_t_and_m_pricing
from app.services.quote_view import hide_source
from tests.settings_fixtures import ACME, HOYACK_SETTINGS, http, make_proposal, owner_client, signed_in  # noqa: F401
from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS, seed, writer_draft
from tests.test_fixed_price_pricing import milestones, reply_json, run_validated

METHODS = ("t_and_m", "fixed_price", "subscription")
SCOPE = PlanningScopeInputs(engagement_kind="greenfield", functional_areas=2, has_ux=False, rationale="Synthetic")


def priced_reply(**over) -> str:
    """A reply that ignores the instructions and prices the work."""
    work = milestones(24, 16)
    work[0] |= {"scope": "Map the intake. It costs $3,600.", "notes": "Two sites. Billed at $150 an hour.", "estimate": 3600}
    return reply_json(work, **{"total_hours": 40, "total_budget": 6000, "weekly_burn": 3000, "budget_gap_reason": "It needs more.",
                               "monthly_fee": 500, "term_months": 12, **over})


@pytest.fixture
def workspace(monkeypatch):
    """workspace(rate) sets the organization default. The settings schema refuses 0 until the setup change allows it."""
    def set_rate(rate):
        settings = HOYACK_SETTINGS.model_copy(update={
            "commercial": HOYACK_SETTINGS.commercial.model_copy(update={"default_billing_rate": rate})})
        for module in (commercial, pws, planning):
            monkeypatch.setattr(module, "get_org_settings", lambda *a, **k: settings)
    return set_rate


@pytest.fixture
def writer(db_session, monkeypatch, workspace):
    """A proposal whose client has no rate of its own, and the prompts of every model step, answered as if priced."""
    workspace(0)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda *a: {**FIXED_SETTINGS, "pricing_guidance": "Price it at $150."})
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda *a: None)
    proposal = seed(db_session)
    client = db_session.get(Client, proposal.client_id)
    client.billing_rate = None
    db_session.add(client)
    db_session.commit()
    prompts: dict[str, str] = {}
    pricing_replies = [priced_reply()]

    def run(profile, specs, *, prior=None, **kw):
        prompts.update({spec.name: spec.description for spec in specs})
        answers = {"estimate": "Facts.", "pricing": pricing_replies[-1], "writer": writer_draft().model_dump_json()}
        return {spec.name: answers[spec.name] for spec in specs}

    monkeypatch.setattr(pws.llm_tasks, "run_sequence", run)
    return db_session, proposal, prompts, pricing_replies


def write(session, proposal, **request) -> ProposalDraft:
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True, **request))
    assert run.status == "completed"
    return parse_draft(json.loads(run.output_json))


def assert_hidden(draft: ProposalDraft, hours: float = 40) -> None:
    model = draft.pricing_model
    assert draft_hides_prices(draft) and model.total_hours == hours
    assert (model.billing_rate, model.total_budget, model.weekly_burn, model.monthly_fee, model.budget_gap_reason) == (0, 0, 0, None, "")
    assert [m.estimate for m in model.milestones] == [0] * len(model.milestones)
    assert "$" not in draft.pricing and "Estimate |" not in draft.pricing and "Payment terms" not in draft.pricing
    assert draft.pricing.count(PRICES_NOT_SHOWN) == 1 and "| Milestone | Scope | Hours | Notes |" in draft.pricing
    assert f"| Total estimated hours | {hours:g} |" in draft.pricing and "125" not in draft.pricing


# The pricing reply

@pytest.mark.parametrize("method", METHODS)
def test_a_priced_reply_at_zero_keeps_its_hours_and_no_money(method, monkeypatch):
    checks = pws.PricingChecks(None, None, 20, None, (), method, None, None, 0.0, 15)
    model, corrections = run_validated(priced_reply(), priced_reply(), checks, monkeypatch)
    assert corrections == [] and model.prices_hidden
    assert (model.billing_rate, model.total_budget, model.weekly_burn, model.monthly_fee) == (0, 0, 0, None)
    assert [m.hours for m in model.milestones] == [24, 16] and [m.estimate for m in model.milestones] == [0, 0]
    assert model.milestones[0].scope == "Map the intake." and model.milestones[0].notes == "Two sites."


def test_a_plan_without_money_fields_needs_no_correction_but_one_without_hours_does(monkeypatch):
    checks = pws.PricingChecks(None, None, 20, None, (), "fixed_price", None, None, 0.0, 15)
    plan = json.loads(priced_reply())
    for key in ("billing_rate", "weekly_burn", "total_budget", "monthly_fee", "budget_gap_reason"):
        plan.pop(key)
    for milestone in plan["milestones"]:
        milestone.pop("estimate")
    model, corrections = run_validated(json.dumps(plan), priced_reply(), checks, monkeypatch)
    assert corrections == [] and model.prices_hidden and model.total_hours == 40
    empty = reply_json(milestones(0, 0))
    _, corrections = run_validated(empty, json.dumps(plan), checks, monkeypatch)
    assert len(corrections) == 1 and "total_hours is 0" in corrections[0] and "total_budget" not in corrections[0]


def test_only_code_sets_the_marker(monkeypatch):
    checks = pws.PricingChecks(None, None, 20, None, (), "t_and_m", None, None, 150.0, 15)
    model, _ = run_validated(priced_reply(prices_hidden=True), priced_reply(), checks, monkeypatch)
    assert not model.prices_hidden and model.total_budget == 6000


# A whole write

@pytest.mark.parametrize("method", METHODS)
def test_a_write_at_zero_stores_hours_and_the_sentence(writer, method):
    session, proposal, _, _ = writer
    draft = write(session, proposal, pricing_method=method, target_budget=5000, target_monthly_budget=700)
    assert_hidden(draft)
    assert "budget" not in draft.executive_summary
    row = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).one()
    assert (row.hourly_rate, row.total_project_budget, row.deposit_amount, row.estimated_hours) == (0, 0, 0, 40)


def test_the_prompts_at_zero_hold_no_rate_budget_or_saved_price(writer):
    session, proposal, prompts, _ = writer
    campaign = Campaign(name="Automation", default_billing_rate=999, pricing_schema_json=json.dumps({"hourly_rate": 998}),
                        default_pricing_table_json=json.dumps([{"milestone": "Pilot", "scope": "One site", "hours": 41, "estimate": 40959}]))
    session.add(campaign)
    session.add(PricingModel(proposal_id=proposal.id, model_type="t_and_m", hourly_rate=777, total_project_budget=36000))
    session.commit()
    proposal.campaign_ids_json, proposal.support_annual_percent = json.dumps([str(campaign.id)]), 17.5
    session.add(proposal)
    session.commit()
    write(session, proposal, pricing_method="fixed_price", target_budget=55001, target_monthly_budget=4321)
    for name in ("estimate", "pricing", "writer"):
        # A random id can hold "777", and a timestamp's fraction "998".
        text = re.sub(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|T\d\d:\d\d:\d\d\.\d+", "", prompts[name])
        assert not [n for n in ("999", "998", "40959", "777", "36000", "55001", "4321", "17.5", "$150", "billing_rate") if n in text], name
        assert "Client blended billing rate: not shown (owner's choice)" in text and "| Pilot | One site | 41 |" in text
        assert HIDDEN_PRICES_WRITER_RULE in text and "about $X" not in text and "Payment terms:" not in text
        assert "Ongoing support: offered as an option" in text
    assert pws.FIXED_PRICE_WRITER_RULE not in prompts["writer"] and "at the approved rate" not in prompts["writer"]


def test_an_engine_offer_is_never_hidden(writer):
    session, proposal, prompts, _ = writer
    client = session.get(Client, proposal.client_id)
    pws._run_writer_tasks(proposal, client, [], None, ProposalWriterRequest(), engine_facts="ENGINE FEE $9,000", session=session)
    assert "pricing" not in prompts and "ENGINE FEE $9,000" in prompts["writer"]
    assert HIDDEN_PRICES_WRITER_RULE not in prompts["writer"] and "owner's choice" not in prompts["writer"]


def test_a_formal_bid_context_is_never_hidden(writer):
    session, proposal, _, _ = writer
    proposal.proposal_template = "gov"
    text = pws._proposal_context(proposal, session.get(Client, proposal.client_id), [], None, ProposalWriterRequest(), session=session)
    assert HIDDEN_PRICES_WRITER_RULE not in text and "Client blended billing rate: not set" in text


def test_the_fallback_at_zero_ignores_an_older_priced_estimate(writer, monkeypatch):
    session, proposal, _, _ = writer
    session.add(PricingModel(proposal_id=proposal.id, model_type="t_and_m", hourly_rate=150, total_project_budget=15000))
    session.commit()
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gateway down")))
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(target_budget=9000))
    draft = parse_draft(json.loads(run.output_json))
    assert run.status == "fallback" and "$" not in run.output_json.replace("$.", "")
    assert_hidden(draft, hours=HOYACK_SETTINGS.commercial.weekly_pace_hours)


def test_stored_monthly_terms_neither_block_the_write_nor_print(writer):
    session, proposal, _, _ = writer
    terms = PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=500, term_months=12)
    proposal.payment_terms_json = json.dumps(terms.model_dump())
    session.add(proposal)
    session.commit()
    draft = write(session, proposal, pricing_method="subscription")
    assert_hidden(draft)
    assert draft.pricing_model.payment_terms.monthly_amount == 500  # they return with the price
    schedule = from_pricing_model(draft.pricing_model, draft.pricing_model.payment_terms)
    # Hours and weeks for the glance page and the timeline, and no money.
    assert schedule.prices_hidden and schedule.total_hours == 40 and len(schedule.phases) == 2
    assert schedule.invoices == [] and schedule.billing_rate is None
    assert schedule.total_price == schedule.weekly_burn == 0 and {p.price for p in schedule.phases} == {0}


def test_a_monthly_cap_asked_for_saves_and_loads(writer):
    session, proposal, _, _ = writer
    draft = write(session, proposal, pricing_method="t_and_m", target_monthly_budget=2000)
    assert_hidden(draft)
    assert draft.pricing_model.payment_terms.monthly_ceiling is None


def test_the_faster_option_keeps_its_hours_without_dollars(writer):
    session, proposal, _, _ = writer
    draft = write(session, proposal, pricing_method="t_and_m", weekly_hours=10, start_date=date(2027, 1, 4), target_date=date(2027, 1, 22))
    option = draft.pricing_model.faster_option
    assert option.weekly_hours > 10 and f"| Faster option | {option.weekly_hours} hrs/week, " in draft.pricing
    assert_hidden(draft)


# Edits and regeneration

def regenerate(session, proposal, section) -> ProposalDraft:
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key=section))
    return parse_draft(json.loads(run.output_json))


def test_a_zero_sent_with_the_write_survives_an_edit_and_a_pricing_regeneration(writer, workspace):
    session, proposal, prompts, _ = writer
    workspace(150)
    assert_hidden(write(session, proposal, billing_rate_override=0))
    pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited by the owner."))
    for _ in range(2):
        draft = regenerate(session, proposal, "pricing")
        assert_hidden(draft)
    assert draft.overview_objectives == "Edited by the owner." and "Existing pricing text" not in prompts["pricing"]


def test_a_rate_above_zero_sent_with_the_write_is_not_carried_as_before(writer, workspace):
    session, proposal, _, _ = writer
    workspace(150)
    write(session, proposal, billing_rate_override=90)
    run = pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited."))
    assert "billing_rate_override" not in json.loads(run.input_json)


@pytest.mark.parametrize(("written", "now"), [(0, 150), (150, 0)])
def test_another_section_keeps_the_drafts_own_choice_and_pricing_follows_the_live_one(writer, workspace, written, now):
    session, proposal, prompts, replies = writer
    replies.append(priced_reply(billing_rate=written or 150))
    workspace(written)
    before = write(session, proposal, pricing_method="t_and_m")
    workspace(now)
    after = regenerate(session, proposal, "executive_summary")
    assert after.pricing == before.pricing and draft_hides_prices(after) is (written == 0)
    assert (HIDDEN_PRICES_WRITER_RULE in prompts["writer"]) is (written == 0)
    assert ("Client blended billing rate: $150.00/hour" in prompts["writer"]) is (written == 150)
    final = regenerate(session, proposal, "pricing")
    assert draft_hides_prices(final) is (now == 0)
    assert ("$6,000" in final.pricing) is (now == 150)


# Requests, saved estimates, planning and bids

def test_a_proposal_takes_zero_and_refuses_a_negative_rate(owner_client, db_session):
    url = f"/api/v1/proposals/{make_proposal(db_session, ACME).id}"
    saved = owner_client.patch(url, json={"billing_rate_override": 0})
    assert saved.status_code == 200 and saved.json()["billing_rate_override"] == 0
    assert owner_client.patch(url, json={"billing_rate_override": -1}).status_code == 422
    new = {"client_id": str(uuid4()), "title": "Pilot"}
    assert ProposalCreate(**new, billing_rate_override=0).billing_rate_override == 0
    for refused in (lambda: ProposalCreate(**new, billing_rate_override=-1), lambda: ProposalWriterRequest(billing_rate_override=-1)):
        with pytest.raises(ValidationError):
            refused()


def test_a_saved_hours_estimate_at_zero_has_no_total(writer):
    session, proposal, _, _ = writer
    record = create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest())
    assert (record.hourly_rate, record.estimated_hours, record.total_project_budget) == (0, 100, 0)
    assert json.loads(record.value_outputs_json)["prices_hidden"] is True


def test_planning_at_zero_asks_for_a_rate_before_any_model_call(writer, monkeypatch):
    session, proposal, _, _ = writer
    with pytest.raises(PlanningPricesHidden, match="Enter a rate on the proposal"):
        create_planning_pricing(session, proposal, PlanningProposalPricingRequest(scope=SCOPE))
    monkeypatch.setattr(planning, "_size_scope_with_llm", lambda *a, **k: pytest.fail("the plan was sized"))
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    assert run.status == "failed"
    assert run.error_message == "Prices are hidden for this proposal. Enter a rate on the proposal to price a planning engagement."


def bid(session, proposal, pricing=None, method="fixed_price"):
    client = session.get(Client, proposal.client_id)
    return gov._price(session, proposal, client, [], [], pricing, ProposalWriterRequest(pricing_method=method), {})


def test_a_bid_at_zero_asks_for_a_rate_or_amounts_and_keeps_typed_amounts(writer, monkeypatch):
    session, proposal, _, _ = writer
    monkeypatch.setattr(gov, "_call_json", lambda *a, **k: pytest.fail("gov.cost was called"))
    hidden = create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest())
    proposal.pricing_method = "fixed_price"
    for saved in (None, hidden):
        with pytest.raises(gov.BidNeedsPrice, match="This bid needs a price schedule"):
            bid(session, proposal, saved)
    saved = PricingModel(proposal_id=proposal.id, model_type="t_and_m", hourly_rate=150, estimated_hours=100, total_project_budget=15000)
    assert "$15,000.00" in bid(session, proposal, saved)[0].content
    proposal.bid_context_json = json.dumps({"price_items": [{"item_id": "Item 1", "amount": 1200}, {"item_id": "Item 2", "amount": 800, "hours": 6}]})
    section, snapshot, _, _ = bid(session, proposal)
    assert "Total: $2,000.00" in section.content
    assert [m["hours"] for m in snapshot["cost_model"]["milestones"]] == [0, 6] and "prices_hidden" not in snapshot["cost_model"]


@pytest.mark.parametrize("amount", ["$3,600", "3,600 US dollars", "six thousand dollars", "€3,600", "CAD 3,600", "3,600 euros", "3.6k"])
def test_names_scope_notes_and_deferred_items_lose_a_price_in_any_wording(writer, amount):
    session, proposal, _, replies = writer
    work = milestones(24, 16)
    work[0] |= {"milestone": f"Discovery ({amount})", "scope": f"Migrate the database (about {amount}), then train staff.",
                "notes": "Two sites. Billed at 150/hour.",
                "tasks": [{"task": f"Load the data, {amount}", "hours": 24, "notes": f"One run. It costs {amount}."}]}
    work[1] |= {"milestone": amount, "scope": "Route invoices over $5,000 to the finance lead for approval."}
    replies.append(priced_reply(milestones=work, deferred_items=[f"Mobile app, about {amount} more", "Second site"]))
    draft = write(session, proposal)
    first, second = draft.pricing_model.milestones
    assert (first.milestone, first.scope, first.notes) == ("Discovery", "Migrate the database, then train staff.", "Two sites.")
    assert (first.tasks[0].task, first.tasks[0].notes) == ("Load the data", "One run.")
    assert (second.milestone, second.scope) == ("Milestone 2", "Route invoices over $5,000 to the finance lead for approval.")
    assert draft.pricing_model.deferred_items == ["Mobile app", "Second site"]
    assert amount not in draft.pricing


def test_a_service_at_zero_states_no_rate_to_the_writer():
    services = [Campaign(name="Free", default_billing_rate=0), Campaign(name="Paid", default_billing_rate=175)]
    free, paid = (pws._campaign_context_block([service]) for service in services)
    assert "$0" not in free and "175" in paid


def test_a_rate_sent_over_a_zero_holds_until_a_level_rate_changes(writer, workspace):
    session, proposal, _, _ = writer
    assert not draft_hides_prices(write(session, proposal, billing_rate_override=150))
    assert hide_source(session, proposal) is None  # the owner chose this price while the workspace rate was already 0
    assert not draft_hides_prices(regenerate(session, proposal, "executive_summary"))
    assert not draft_hides_prices(regenerate(session, proposal, "pricing"))
    assert hide_source(session, proposal) is None
    proposal.billing_rate_override = 0
    session.commit()
    assert hide_source(session, proposal) == "proposal"
    assert_hidden(regenerate(session, proposal, "pricing"))


def test_a_queued_write_keeps_the_rates_of_the_moment_it_was_sent(writer, workspace):
    session, proposal, _, _ = writer
    sent = {"notes": "Client wants intake automation.", "billing_rate_override": 0}
    payload = json.loads(write_jobs.enqueue(session, proposal.id, "write_proposal", sent).payload_json)
    assert payload[pws.RATE_AT_WRITE] is None
    proposal.billing_rate_override = 175  # changed while the write waited, so this newer choice wins over the 0
    session.commit()
    run = write_jobs.run_write(session, proposal.id, "write_proposal", payload, background=True)
    assert json.loads(run.input_json)[pws.RATE_AT_WRITE] is None
    assert not draft_hides_prices(regenerate(session, proposal, "pricing"))


@pytest.mark.parametrize("level", ["proposal", "client", "workspace"])
def test_a_zero_set_while_a_priced_write_waits_hides_its_prices(writer, workspace, level):
    session, proposal, _, _ = writer
    workspace(150)
    sent = {"notes": "Client wants intake automation.", "billing_rate_override": 150}
    payload = json.loads(write_jobs.enqueue(session, proposal.id, "write_proposal", sent).payload_json)
    assert pws.LEVEL_RATES_AT_WRITE not in payload  # no rate of 0 stood against the 150 when it was sent
    if level == "proposal":
        proposal.billing_rate_override = 0
    elif level == "client":
        session.get(Client, proposal.client_id).billing_rate = 0
    else:
        workspace(0)
    session.commit()
    run = write_jobs.run_write(session, proposal.id, "write_proposal", payload, background=True)
    assert pws.LEVEL_RATES_AT_WRITE not in json.loads(run.input_json)
    assert hide_source(session, proposal, pws.latest_proposal_draft(session, proposal.id)) == level


def test_a_rate_changed_during_the_write_is_newer_than_the_write(writer, workspace, monkeypatch):
    session, proposal, _, _ = writer
    run_sequence = pws.llm_tasks.run_sequence

    def changed(*args, **kwargs):
        proposal.billing_rate_override = 175
        session.add(proposal)
        session.commit()
        return run_sequence(*args, **kwargs)

    monkeypatch.setattr(pws.llm_tasks, "run_sequence", changed)
    write(session, proposal, billing_rate_override=0)
    monkeypatch.setattr(pws.llm_tasks, "run_sequence", run_sequence)
    stored = json.loads(pws._latest_writer_run(session, proposal.id).input_json)
    assert stored[pws.RATE_AT_WRITE] is None
    assert not draft_hides_prices(regenerate(session, proposal, "pricing"))
