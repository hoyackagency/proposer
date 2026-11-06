# backend/app/estimation/methods/packages.py
"""Work-package input schemas (Phase 2): runs may carry packages, each with one estimating method.
Checks here are syntactic only; coverage keys are validated against the catalog by the coverage ledger."""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from app.estimation.engine.estimate import ROLES
from app.estimation.methods.plain import Strict, plain_text
from app.estimation.trace import EvidenceStatus

Role = Literal["project_management", "senior", "engineer_qa", "devops"]
MethodName = Literal["sfp_parametric", "bottom_up", "analogy", "expert_judgment"]
PackageClass = Literal["functional", "nfr", "delivery", "ai_oversight"]

assert set(ROLES) == {"project_management", "senior", "engineer_qa", "devops"}  # Role must track the engine's roles

PositiveDecimal = Annotated[Decimal, Field(gt=0)]


def _text(limit: int, what: str):
    def check(value):
        return plain_text(value, limit, what)
    return check


class Basis(Strict):
    status: EvidenceStatus
    note: str
    source_id: str | None = None
    locator: str | None = None

    _note = field_validator("note")(_text(300, "note"))


class RejectedMethod(Strict):
    method: MethodName
    reason: str

    _reason = field_validator("reason")(_text(300, "reason"))


class IncrementalClaim(Strict):
    coverage_key: str
    reason: str

    _reason = field_validator("reason")(_text(300, "reason"))


class BottomUpLine(Strict):
    coverage_key: str
    role: Role
    quantity: PositiveDecimal
    unit: str = Field(min_length=1, max_length=40)
    hours_per_unit: PositiveDecimal
    basis: Basis


class Adjustment(Strict):
    description: str
    delta_hours: Decimal
    basis: Basis

    _description = field_validator("description")(_text(300, "description"))


class Comparable(Strict):
    project_ref: str
    version: str
    actual_hours: PositiveDecimal | None = None
    actuals_status: Literal["reviewed", "unreviewed", "missing"]
    scope_note: str
    adjustments: list[Adjustment] = []

    _scope_note = field_validator("scope_note")(_text(300, "scope_note"))


class JudgmentBasis(Strict):
    estimator: str
    assumptions: list[str] = Field(min_length=1)
    low_hours: PositiveDecimal
    likely_hours: PositiveDecimal
    high_hours: PositiveDecimal
    validation_action: str

    _estimator = field_validator("estimator")(_text(120, "estimator"))
    _validation_action = field_validator("validation_action")(_text(300, "validation_action"))

    @field_validator("assumptions")
    @classmethod
    def plain_assumptions(cls, value: list[str]) -> list[str]:
        return [plain_text(item, 300, "assumption") for item in value]

    @model_validator(mode="after")
    def ordered(self) -> "JudgmentBasis":
        if not self.low_hours <= self.likely_hours <= self.high_hours:
            raise ValueError("judgment hours must satisfy low <= likely <= high")
        return self


class WorkPackageInput(Strict):
    package_id: str = Field(pattern=r"^WP-\d{3,}$")
    title: str
    package_class: PackageClass
    method: MethodName
    rationale: str
    alternatives_rejected: list[RejectedMethod] = Field(min_length=1)
    r_ids: list[str] = []
    covers: list[str] = []
    incremental_over: list[IncrementalClaim] = []
    depends_on: list[str] = []
    wait_weeks: Decimal = Field(default=Decimal(0), ge=0)
    premium: bool = False
    role_split: dict[Role, Decimal] | None = None
    boundary: str | None = None
    cohort_id: str | None = None
    lines: list[BottomUpLine] = []
    comparables: list[Comparable] = []
    judgment: JudgmentBasis | None = None

    _title = field_validator("title")(_text(120, "title"))
    _rationale = field_validator("rationale")(_text(500, "rationale"))
    _boundary = field_validator("boundary")(_text(300, "boundary"))

    @field_validator("role_split")
    @classmethod
    def split_sums_to_one(cls, value):
        if value is None:
            return value
        if not value or any(share <= 0 for share in value.values()):
            raise ValueError("every role_split share must be greater than 0")
        if sum(value.values(), Decimal(0)) != Decimal(1):
            raise ValueError("role_split must sum to exactly 1")
        return value

    @model_validator(mode="after")
    def method_requirements(self) -> "WorkPackageInput":
        who = self.package_id
        if self.cohort_id is not None and self.method != "sfp_parametric":
            raise ValueError(f"{who}: cohort_id is only allowed on an sfp_parametric package")
        if self.package_class == "functional" and not self.r_ids:
            raise ValueError(f"{who}: a functional package needs at least one r_id")
        if self.method == "sfp_parametric":
            if not self.boundary:
                raise ValueError(f"{who}: an sfp_parametric package needs a boundary")
            if not self.r_ids:
                raise ValueError(f"{who}: an sfp_parametric package needs at least one r_id")
            if self.covers or self.lines or self.comparables or self.judgment is not None:
                raise ValueError(f"{who}: an sfp_parametric package takes no covers, lines, comparables or judgment")
            if self.role_split is not None:
                raise ValueError(f"{who}: an sfp_parametric package takes no role_split")
            if self.wait_weeks:
                raise ValueError(f"{who}: an sfp_parametric package takes no wait_weeks (waits apply to the other methods' packages)")
            return self
        if not self.covers:
            raise ValueError(f"{who}: a {self.method} package needs at least one covers entry")
        if (self.lines and self.method != "bottom_up") or (self.comparables and self.method != "analogy") \
                or (self.judgment is not None and self.method != "expert_judgment"):
            raise ValueError(f"{who}: evidence of another method is not allowed on a {self.method} package")
        if self.method == "bottom_up":
            if not self.lines:
                raise ValueError(f"{who}: a bottom_up package needs at least one line")
            if self.role_split is not None:
                raise ValueError(f"{who}: a bottom_up package takes roles from its lines, not a role_split")
            for n, line in enumerate(self.lines, start=1):
                if line.coverage_key not in self.covers:
                    raise ValueError(f"{who}: line {n} coverage_key {line.coverage_key} is not in covers")
        elif self.method == "analogy":
            if not self.comparables:
                raise ValueError(f"{who}: an analogy package needs at least one comparable")
            if self.role_split is None:
                raise ValueError(f"{who}: an analogy package needs a role_split")
        else:
            if self.judgment is None:
                raise ValueError(f"{who}: an expert_judgment package needs a judgment")
            if self.role_split is None:
                raise ValueError(f"{who}: an expert_judgment package needs a role_split")
        return self


class Exclusion(Strict):
    coverage_key: str
    r_ids: list[str] = []
    responsibility: Literal["client", "third_party", "out_of_scope", "not_applicable"]
    reason: str

    _reason = field_validator("reason")(_text(300, "reason"))


class CostItem(Strict):
    label: str
    amount: Decimal = Field(ge=0)
    basis: Basis

    _label = field_validator("label")(_text(120, "label"))


class CostInputs(Strict):
    external: list[CostItem] = []
    allowances: list[CostItem] = []


class LaborCostBasis(Strict):
    rates: dict[Role, Decimal] | None = None
