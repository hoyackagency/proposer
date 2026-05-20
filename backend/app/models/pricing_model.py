from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


class PricingModel(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", index=True)
    model_type: str = Field(index=True)
    hourly_rate: float = 125
    estimated_hours: float | None = None
    sprint_blocks: int | None = None
    deposit_amount: float = 0
    deposit_percentage: float = 0.25
    weekly_burn: float = 0
    timeline_weeks: int = 0
    total_project_budget: float = 0
    value_inputs_json: str = "{}"
    value_outputs_json: str = "{}"
    pricing_rationale: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
