import json
import math
from uuid import UUID

from sqlmodel import Session

from app.models import Client, PricingModel, Proposal
from app.schemas.planning import PlanningPricingTable, PlanningProposalPricingRequest
from app.schemas.pricing import LaborValuePricingRequest, TAndMPricingRequest
from app.services.pricing.money import money
from app.services.pricing.planning import DEPOSIT_PCT, PlanningPricingError, PlanningRules, price_planning_scope


def create_t_and_m_pricing(session: Session, proposal_id: UUID, request: TAndMPricingRequest) -> PricingModel:
    estimated_hours = request.sprint_blocks * 100
    total = estimated_hours * request.hourly_rate
    timeline_weeks = request.sprint_blocks * 2
    weekly_burn = total / timeline_weeks if timeline_weeks else total
    deposit = total * request.deposit_percentage
    record = PricingModel(
        proposal_id=proposal_id,
        model_type="t_and_m",
        hourly_rate=request.hourly_rate,
        estimated_hours=estimated_hours,
        sprint_blocks=request.sprint_blocks,
        deposit_amount=round(deposit, 2),
        deposit_percentage=request.deposit_percentage,
        weekly_burn=round(weekly_burn, 2),
        timeline_weeks=timeline_weeks,
        total_project_budget=round(total, 2),
        value_inputs_json=request.model_dump_json(),
        value_outputs_json=json.dumps({"sprint_cost": request.hourly_rate * 100}),
        pricing_rationale="T&M sprint blocks are recommended when scope is iterative or integration complexity is not fully known.",
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


def create_labor_value_pricing(session: Session, proposal_id: UUID, request: LaborValuePricingRequest) -> PricingModel:
    gross = (
        request.employees_impacted
        * request.average_hourly_cost
        * request.hours_saved_per_employee_per_week
        * request.weeks_per_year
    )
    realistic = gross * request.realization_confidence
    total = realistic * request.value_capture_percentage
    deposit = total * request.deposit_percentage
    outputs = {
        "annual_gross_labor_value": round(gross, 2),
        "realistic_annual_value": round(realistic, 2),
        "suggested_project_price": round(total, 2),
    }
    record = PricingModel(
        proposal_id=proposal_id,
        model_type="labor_value",
        deposit_amount=round(deposit, 2),
        deposit_percentage=request.deposit_percentage,
        weekly_burn=round(total / 4, 2),
        timeline_weeks=4,
        total_project_budget=round(total, 2),
        value_inputs_json=request.model_dump_json(),
        value_outputs_json=json.dumps(outputs),
        pricing_rationale="Labor value pricing is recommended when the project reduces repeated manual work or increases team throughput.",
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


def save_planning_pricing(session: Session, proposal_id: UUID, table: PlanningPricingTable) -> PricingModel:
    """Persist a planning table as a PricingModel row (model_type planning_fixed)."""
    sprint_hours = PlanningRules.from_settings().sprint_hours
    deposit = money(table.fixed_fee * DEPOSIT_PCT)
    record = PricingModel(
        proposal_id=proposal_id,
        model_type="planning_fixed",
        hourly_rate=table.billing_rate,
        estimated_hours=table.billed_hours,
        sprint_blocks=max(1, math.ceil(table.billed_hours / sprint_hours)),
        deposit_amount=deposit,
        deposit_percentage=DEPOSIT_PCT,
        weekly_burn=money(table.billed_hours / table.timeline_weeks * table.billing_rate),
        timeline_weeks=table.timeline_weeks,
        total_project_budget=table.fixed_fee,
        value_inputs_json=table.scope.model_dump_json(),
        value_outputs_json=table.model_dump_json(),
        pricing_rationale=f"{table.rounding_note} {table.implementation_pricing_note}",
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


def resolve_billing_rate(client: Client | None, proposal: Proposal, override: float | None = None) -> float:
    """The approved hourly rate for planning or Gov pricing: request override, then proposal override, then the client's rate.

    The calculator never picks a rate (spec 2.5), so a proposal with no rate anywhere is an error, not 125/hour.
    """
    if override:
        return float(override)
    if proposal.billing_rate_override:
        return float(proposal.billing_rate_override)
    if client is not None and client.billing_rate:
        return float(client.billing_rate)
    raise PlanningPricingError("no billing rate for this planning price: pass billing_rate_override or set the client's rate; the calculator never picks a rate")


resolve_planning_billing_rate = resolve_billing_rate


def create_planning_pricing(session: Session, proposal: Proposal, request: PlanningProposalPricingRequest) -> PricingModel:
    """Price a scope for a proposal using the request rate, else the proposal override, else the client rate."""
    client = session.get(Client, proposal.client_id)
    table = price_planning_scope(request.scope, resolve_planning_billing_rate(client, proposal, request.billing_rate))
    return save_planning_pricing(session, proposal.id, table)
