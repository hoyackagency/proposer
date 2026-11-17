from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from app.schemas.payment_terms import PaymentTerms


class ExperienceEntry(BaseModel):
    id: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]*$")
    title: str = Field(min_length=1, max_length=160)
    client_type: str = Field(min_length=1, max_length=160)
    client_name: str | None = None
    may_name_client: bool = False
    summary: str = Field(min_length=1, max_length=1200)
    outcomes: list[str] = []
    tags: list[str] = []
    active: bool = True
    # Offering keys this entry supports; a bid under one of them prefers its entries.
    offerings: list[str] = []


class CompanyProfile(BaseModel):
    """Hoyack-wide facts and policies the writer and exports follow (spec 2026-10-12-ws1)."""

    policies: list[str] = []
    past_performance: list[ExperienceEntry] = []
    # The vendor's own name, stated once (owner 2026-11-17): "Prepared by" on every cover and the version history's Author.
    prepared_by: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] = "Brandon Cross"
    default_support_annual_percent: float | None = Field(default=15.0, ge=0, le=100)
    default_payment_terms: PaymentTerms | None = None
    check_severities: dict[str, Literal["block", "warn", "off"]] = {}
    # Internal pricing settings (WS3a): never rendered in client text.
    upwork_fee_percent: float = Field(default=10.0, ge=0, lt=50)
    rate_floor: float = Field(default=175.0, ge=0)
    # Hoyack's own hourly labor cost per role (ECO-01): internal, distinct from the sell rate, never in client text.
    labor_cost_rates: dict[Literal["project_management", "senior", "engineer_qa", "devops"], float] | None = None

    @field_validator("check_severities")
    @classmethod
    def known_checks(cls, value: dict[str, str]) -> dict[str, str]:
        from app.services.export_check.checks import REGISTRY

        unknown = sorted(set(value) - set(REGISTRY))
        if unknown:
            raise ValueError(f"unknown export checks: {', '.join(unknown)}")
        return value

    @field_validator("labor_cost_rates")
    @classmethod
    def non_negative_rates(cls, value: dict[str, float] | None) -> dict[str, float] | None:
        if value is not None and any(rate < 0 for rate in value.values()):
            raise ValueError("labor_cost_rates must be 0 or more")
        return value

    @field_validator("policies")
    @classmethod
    def strip_policies(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item and item.strip()]

    @model_validator(mode="after")
    def unique_ids(self) -> "CompanyProfile":
        ids = [entry.id for entry in self.past_performance]
        if len(ids) != len(set(ids)):
            raise ValueError("past_performance ids must be unique")
        return self
