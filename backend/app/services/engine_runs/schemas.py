# backend/app/services/engine_runs/schemas.py
"""What a caller sends to an engine run. The judgment inputs (requirements, three identification runs,
classifications, maturity) come from an agent over MCP in WS3a; the numbers come only from the engines."""

import re
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.estimation.engine.schemas import FunctionList, ItemClassification, Requirement


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RequirementInput(_Strict):
    requirement: Requirement
    title: str = Field(min_length=1, max_length=500)
    depends_on: list[str] = []


class AdoptRun(_Strict):
    run: Literal[1, 2, 3]
    reason: str = Field(min_length=1)

    @field_validator("reason")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("adopting a single run needs a written reason")
        return value.strip()


class Maturity(_Strict):
    state: Literal["ic", "apd", "rc", "rc_on_signature", "uid"]
    evidence: str = Field(min_length=1)
    sources: list[str] = []


Activity = Literal["plan", "specify", "design", "build", "test", "implement"]
# Labels and notes are plain words: money, percentages and hour figures come only from the engine (WS6 spec A1).
FIGURES = re.compile(r"[$%]|\d[\s-]*(?:h|hrs?|hours?)\b", re.IGNORECASE)


def _distinct(value, what: str):
    if isinstance(value, list):
        if not value:
            raise ValueError(f"{what} must not be empty")
        if len(set(value)) != len(value):
            raise ValueError(f"{what} repeats an entry")
    return value


def _plain_text(value: str | None, limit: int, what: str) -> str | None:
    if value is None:
        return None
    text = " ".join(value.split())
    if not text:
        raise ValueError(f"{what} must not be blank")
    if len(text) > limit:
        raise ValueError(f"{what} must be at most {limit} characters")
    if FIGURES.search(text):
        raise ValueError(f"{what} must not carry money, percentages or hours; the engine supplies every figure")
    return text


class PlanLineInput(_Strict):
    """Named R-ids or "rest" x a list of activities or "all" (WS6 milestone plan)."""

    r_ids: list[str] | Literal["rest"]
    activities: list[Activity] | Literal["all"]

    @field_validator("r_ids")
    @classmethod
    def named(cls, value):
        return _distinct(value, "r_ids")

    @field_validator("activities")
    @classmethod
    def distinct_activities(cls, value):
        return _distinct(value, "activities")


class PlanMilestoneInput(_Strict):
    label: str | None = None
    note: str | None = None
    lines: list[PlanLineInput] = Field(min_length=1)

    @field_validator("label")
    @classmethod
    def label_text(cls, value):
        return _plain_text(value, 80, "label")

    @field_validator("note")
    @classmethod
    def note_text(cls, value):
        return _plain_text(value, 300, "note")


class PlanRuleInput(_Strict):
    rule: Literal[True]
    activities: list[Activity] | Literal["all"]

    @field_validator("activities")
    @classmethod
    def distinct_activities(cls, value):
        return _distinct(value, "activities")


class EstimateSettings(_Strict):
    development_type: Literal["new_development", "enhancement"] = "new_development"
    activities_excluded: list[str] = []
    include_optional: list[str] = []
    strike: list[str] = []
    milestone_plan: list[PlanMilestoneInput | PlanRuleInput] | None = None

    @field_validator("milestone_plan")
    @classmethod
    def one_rule(cls, value):
        if value is not None:
            if not value:
                raise ValueError("milestone_plan needs at least one entry")
            if sum(isinstance(entry, PlanRuleInput) for entry in value) > 1:
                raise ValueError("milestone_plan allows at most one rule entry")
        return value


class CapacitySettings(_Strict):
    start_date: date
    paces: list[Decimal] = Field(default_factory=lambda: [Decimal("30")], min_length=1)
    resources_min: int = Field(default=1, ge=1, le=10)
    resources_max: int = Field(default=6, ge=1, le=10)
    commitment: Literal["term", "none"] = "term"
    payment_terms: Literal["standard", "prepaid", "net30", "net45", "net60"] = "standard"
    holidays: list[date] = []
    target_date: date | None = None

    @field_validator("paces")
    @classmethod
    def positive_paces(cls, value: list[Decimal]) -> list[Decimal]:
        if any(pace <= 0 for pace in value):
            raise ValueError("every pace must be greater than 0")
        return value

    @model_validator(mode="after")
    def ordered_range(self) -> "CapacitySettings":
        if self.resources_min > self.resources_max:
            raise ValueError("resources_min must not exceed resources_max")
        return self


class Commercial(_Strict):
    """Stamped by the service from the proposal and the company profile at run time (never trusted from the caller)."""

    upwork_safe: bool = False
    upwork_fee_percent: Decimal = Decimal("10")
    rate_floor: Decimal = Decimal("175")
    advance_percent: Decimal = Decimal("20")


class EngineRunInput(_Strict):
    requirements: list[RequirementInput] = Field(min_length=1)
    runs: list[FunctionList] = Field(min_length=3, max_length=3)
    classifications: list[list[ItemClassification]] = Field(min_length=3, max_length=3)
    adopt: Literal["majority"] | AdoptRun = "majority"
    maturity: Maturity
    estimate: EstimateSettings = EstimateSettings()
    capacity: CapacitySettings
    commercial: Commercial = Commercial()
    baseline_id: UUID | None = None

    @model_validator(mode="after")
    def unique_requirements(self) -> "EngineRunInput":
        ids = [item.requirement.r_id for item in self.requirements]
        duplicates = sorted({r for r in ids if ids.count(r) > 1})
        if duplicates:
            raise ValueError(f"duplicate requirement ids: {', '.join(duplicates)}")
        return self
