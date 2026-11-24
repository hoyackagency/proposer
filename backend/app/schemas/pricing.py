from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class TAndMPricingRequest(BaseModel):
    sprint_blocks: int = 1
    hourly_rate: float | None = None  # None: the resolved billing rate (proposal override, client, organization default)
    deposit_percentage: float = 0.25


class LaborValuePricingRequest(BaseModel):
    employees_impacted: int
    average_hourly_cost: float
    hours_saved_per_employee_per_week: float
    weeks_per_year: int = 52
    realization_confidence: float = 0.75
    value_capture_percentage: float = 0.25
    deposit_percentage: float = 0.25


class PricingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    proposal_id: UUID
    model_type: str
    hourly_rate: float
    estimated_hours: float | None
    sprint_blocks: int | None
    deposit_amount: float
    deposit_percentage: float
    weekly_burn: float
    timeline_weeks: int
    total_project_budget: float
    value_inputs_json: str
    value_outputs_json: str
    pricing_rationale: str
    created_at: datetime
    updated_at: datetime
