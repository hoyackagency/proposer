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


# The four rules are defined once, here, and attached to CompanyProfile and to the settings group models (app.schemas.org_settings).
def known_checks(value: dict[str, str]) -> dict[str, str]:
    from app.services.export_check.checks import REGISTRY

    unknown = sorted(set(value) - set(REGISTRY))
    if unknown:
        raise ValueError(f"unknown export checks: {', '.join(unknown)}")
    return value


def non_negative_rates(value: dict[str, float] | None) -> dict[str, float] | None:
    if value is not None and any(rate < 0 for rate in value.values()):
        raise ValueError("labor_cost_rates must be 0 or more")
    return value


def strip_policies(value: list[str]) -> list[str]:
    return [item.strip() for item in value if item and item.strip()]


MAX_FACTS = 50
MAX_FACT_CHARS = 300


def clean_facts(value: list[str]) -> list[str]:
    """The facts list stripped, blank lines dropped, then bounded: at most MAX_FACTS of at most MAX_FACT_CHARS each."""
    facts = strip_policies(value)
    if len(facts) > MAX_FACTS:
        raise ValueError(f"at most {MAX_FACTS} facts")
    if any(len(fact) > MAX_FACT_CHARS for fact in facts):
        raise ValueError(f"a fact has at most {MAX_FACT_CHARS} characters")
    return facts


def unique_ids(self):
    ids = [entry.id for entry in self.past_performance]
    if len(ids) != len(set(ids)):
        raise ValueError("past_performance ids must be unique")
    return self


def _seed_prepared_by() -> str:
    # Imported here: the seed builds CompanyProfile values at import time.
    from app.services.org_settings_seed import SEED_PREPARED_BY
    return SEED_PREPARED_BY


class CompanyProfile(BaseModel):
    """The workspace's company profile: the rules and facts the writer follows and may state, the past performance it
    picks from, and the defaults exports use (spec 2026-10-12-ws1). The internal pricing fields are owner-only."""

    policies: list[str] = []
    # Statements the writer may use where relevant (OD-5); unlike policies they never override the input or the rules.
    facts: list[str] = []
    past_performance: list[ExperienceEntry] = []
    # The vendor's own name, stated once (owner 2026-11-17): "Prepared by" on every cover and the version history's Author.
    prepared_by: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)] = Field(
        default_factory=lambda: _seed_prepared_by())
    default_support_annual_percent: float | None = Field(default=15.0, ge=0, le=100)
    default_payment_terms: PaymentTerms | None = None
    check_severities: dict[str, Literal["block", "warn", "off"]] = {}
    # Internal pricing settings (WS3a): never rendered in client text.
    upwork_fee_percent: float = Field(default=10.0, ge=0, lt=50)
    rate_floor: float = Field(default=175.0, ge=0)
    # Hoyack's own hourly labor cost per role (ECO-01): internal, distinct from the sell rate, never in client text.
    labor_cost_rates: dict[Literal["project_management", "senior", "engineer_qa", "devops"], float] | None = None

    known_checks = field_validator("check_severities")(known_checks)
    non_negative_rates = field_validator("labor_cost_rates")(non_negative_rates)
    strip_policies = field_validator("policies")(strip_policies)
    clean_facts = field_validator("facts")(clean_facts)
    unique_ids = model_validator(mode="after")(unique_ids)
