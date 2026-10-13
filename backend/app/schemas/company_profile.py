from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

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


class CompanyProfile(BaseModel):
    """Hoyack-wide facts and policies the writer and exports follow (spec 2026-10-12-ws1)."""

    policies: list[str] = []
    past_performance: list[ExperienceEntry] = []
    default_support_annual_percent: float | None = Field(default=15.0, ge=0, le=100)
    default_payment_terms: PaymentTerms | None = None
    check_severities: dict[str, Literal["block", "warn", "off"]] = {}
    # Internal pricing settings (WS3a): never rendered in client text.
    upwork_fee_percent: float = Field(default=10.0, ge=0, lt=50)
    rate_floor: float = Field(default=175.0, ge=0)

    @field_validator("check_severities")
    @classmethod
    def known_checks(cls, value: dict[str, str]) -> dict[str, str]:
        from app.services.export_check.checks import REGISTRY

        unknown = sorted(set(value) - set(REGISTRY))
        if unknown:
            raise ValueError(f"unknown export checks: {', '.join(unknown)}")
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
