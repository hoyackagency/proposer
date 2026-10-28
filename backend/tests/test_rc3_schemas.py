"""rc.3 Task 1: the new optional draft and request fields. Old JSON loads and dumps unchanged, the writer's schema does not
move, and every dump is JSON-safe (drafts are stored with json.dumps(draft.model_dump()), PWS:865)."""

import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import (ClientDates, DateRange, EngagementTerm, FasterOption, PricingCostModel,
                                         PricingMilestoneEstimate, ProposalDraft, ProposalWriterRequest)
from app.services import engagement
from app.services.engagement import Band

GOLDEN = Path(__file__).parent / "golden"
NEW_COST_MODEL_KEYS = {"client_budget", "client_monthly_budget", "budget_gap_reason", "monthly_fee", "term_months",
                       "payment_terms", "start_date", "start_date_assumed", "blackouts", "faster_option", "engagement_term",
                       "client_dates"}


def _milestone(name: str, hours: float) -> dict:
    return {"milestone": name, "scope": "Scope of " + name, "tasks": [], "hours": hours, "estimate": hours * 150.0, "notes": None}


OLD_DRAFT = {   # a stored pre-rc3 draft, exactly as ProposalDraft dumps it at da8fa99
    "overview_objectives": "Acme needs a pilot.", "issues_you_face": "Manual entry.", "solutions_that_define_success": "Approval first.",
    "scope_limitations": ["Buyer supplies access."], "pricing": "Total $9,000.", "executive_summary": "Summary.",
    "adversarial_estimate_notes": [], "research_plan": [],
    "pricing_model": {"billing_rate": 150.0, "recommended_weekly_hours": 15.0, "weekly_burn": 2250.0, "timeline_weeks": 4,
                      "total_hours": 60.0, "total_budget": 9000.0, "milestones": [_milestone("Build", 30.0), _milestone("Launch", 30.0)],
                      "deferred_items": [], "constraint_rationale": ""},
}


def test_pre_rc3_draft_round_trips_unchanged() -> None:
    assert ProposalDraft.model_validate(OLD_DRAFT).model_dump() == OLD_DRAFT


def test_new_draft_fields_stay_out_of_the_writer_schema() -> None:
    assert ProposalDraft.model_json_schema() == json.loads((GOLDEN / "hoyack_draft_schema.json").read_text())
    assert not NEW_COST_MODEL_KEYS & set(PricingCostModel.model_json_schema()["properties"])
    assert set(PricingMilestoneEstimate.model_json_schema()["properties"]) == {"milestone", "scope", "tasks", "hours", "estimate", "notes"}
    assert "short_bid" not in ProposalDraft.model_json_schema()["properties"]


def test_date_range_orders_its_ends() -> None:
    assert DateRange(start=date(2027, 2, 5), end=date(2027, 2, 19)).label == "Blackout"
    assert DateRange(start=date(2027, 5, 15), end=date(2027, 5, 15), label="Freeze").label == "Freeze"
    with pytest.raises(ValidationError, match="end must not be before start"):
        DateRange(start=date(2027, 2, 19), end=date(2027, 2, 5))
    with pytest.raises(ValidationError):
        DateRange(start=date(2027, 2, 5), end=date(2027, 2, 19), label="Holiday")


def test_request_fields_default_to_todays_behaviour() -> None:
    request = ProposalWriterRequest()
    assert (request.target_monthly_budget, request.start_date, request.target_date, request.target_milestone, request.blackouts,
            request.weekly_hours, request.engagement_term, request.short_bid) == (None, None, None, None, [], None, None, None)
    with pytest.raises(ValidationError):
        ProposalWriterRequest(weekly_hours=0)
    assert ProposalWriterRequest(engagement_term={"initial_months": 3}).engagement_term == EngagementTerm(initial_months=3,
                                                                                                         then="month_to_month")


def test_request_dump_is_json_safe() -> None:
    request = ProposalWriterRequest(start_date=date(2027, 1, 4), target_date=date(2027, 4, 1),
                                    blackouts=[DateRange(start=date(2027, 2, 5), end=date(2027, 2, 19))])
    data = json.loads(json.dumps(request.model_dump()))
    assert (data["start_date"], data["target_date"]) == ("2027-01-04", "2027-04-01")
    assert data["blackouts"] == [{"start": "2027-02-05", "end": "2027-02-19", "label": "Blackout"}]
    assert ProposalWriterRequest.model_validate(data) == request


def test_cost_model_fields_dump_json_safe_and_omit_defaults() -> None:
    model = PricingCostModel(
        client_budget=55000, client_monthly_budget=25000, budget_gap_reason="The second site needs its own rollout.",
        monthly_fee=22750, term_months=6,
        payment_terms=PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=22750, term_months=6),
        start_date=date(2027, 1, 4), start_date_assumed=True,
        blackouts=[DateRange(start=date(2027, 2, 5), end=date(2027, 2, 19))],
        faster_option=FasterOption(weekly_hours=30, weeks=8, end_date=date(2027, 3, 1), meets=date(2027, 4, 1)),
        engagement_term=EngagementTerm(initial_months=6), client_dates=ClientDates(target_date=date(2027, 4, 1), target_milestone="Launch"),
        milestones=[PricingMilestoneEstimate(milestone="Build", scope="s", hours=30, estimate=4500, start_week=0, end_week=2,
                                             blackout_safe=True)])
    data = json.loads(json.dumps(model.model_dump()))
    assert data["start_date"] == "2027-01-04" and data["start_date_assumed"] is True
    assert data["faster_option"] == {"weekly_hours": 30, "weeks": 8, "end_date": "2027-03-01", "meets": "2027-04-01"}
    assert data["client_dates"] == {"start_date": None, "target_date": "2027-04-01", "target_milestone": "Launch", "blackouts": []}
    assert (data["milestones"][0]["start_week"], data["milestones"][0]["end_week"], data["milestones"][0]["blackout_safe"]) == (0, 2, True)
    assert PricingCostModel.model_validate(data) == model
    assert not NEW_COST_MODEL_KEYS & set(PricingCostModel().model_dump())
    assert not {"start_week", "end_week", "blackout_safe"} & set(PricingMilestoneEstimate(milestone="m", scope="s", hours=1, estimate=1).model_dump())
    assert PricingCostModel(client_budget=0).model_dump()["client_budget"] == 0   # only None, False, "" and [] are omitted


def test_faster_option_without_a_pace_means_a_reduced_first_phase() -> None:
    option = FasterOption(weekly_hours=None, weeks=None, end_date=None, meets=date(2027, 4, 1))
    assert option.model_dump() == {"weekly_hours": None, "weeks": None, "end_date": None, "meets": "2027-04-01"}


def test_draft_short_bid_is_hidden_and_omitted_when_false() -> None:
    draft = ProposalDraft.model_validate(OLD_DRAFT)
    assert draft.short_bid is False and "short_bid" not in draft.model_dump()
    assert ProposalDraft.model_validate({**OLD_DRAFT, "short_bid": True}).model_dump()["short_bid"] is True


def test_schedule_gains_basis_and_bands_with_old_defaults() -> None:
    band = Band(2.0, 4.0, "Blackout")
    assert (band.start_week, band.end_week, band.label) == (2.0, 4.0, "Blackout")
    schedule = engagement.from_pricing_model(PricingCostModel.model_validate(OLD_DRAFT["pricing_model"]), None)
    assert (schedule.phase_basis, schedule.bands) == ("derived", ())
