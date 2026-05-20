import json
from uuid import UUID

from sqlmodel import Session

from app.models import PricingModel
from app.schemas.pricing import LaborValuePricingRequest, TAndMPricingRequest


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
