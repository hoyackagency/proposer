from decimal import Decimal
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.estimation.methods.packages import Basis
from app.estimation.methods.plain import Strict, plain_text


def _text(limit: int, what: str):
    def check(value):
        return plain_text(value, limit, what)
    return check


def _allocations(value: list["RiskAllocation"]) -> list["RiskAllocation"]:
    ids = [entry.package_id for entry in value]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate package allocation")
    if sum((entry.share for entry in value), Decimal(0)) != Decimal(1):
        raise ValueError("risk allocations must sum to exactly 1")
    return value


class PackageUncertainty(Strict):
    package_id: str = Field(pattern=r"^WP-\d{3,}$")
    distribution: Literal["point_mass", "split_lognormal"]
    p50: Decimal = Decimal(1)
    p10: Decimal | None = Field(default=None, gt=0)
    p90: Decimal | None = Field(default=None, gt=0)
    rationale: str | None = None
    basis: Basis
    driver_id: str | None = Field(default=None, min_length=1, max_length=120)
    loading: Decimal = Field(default=Decimal(0), ge=-1, le=1)

    _rationale = field_validator("rationale")(_text(500, "rationale"))

    @model_validator(mode="after")
    def distribution_shape(self) -> "PackageUncertainty":
        if self.p50 != Decimal(1):
            raise ValueError("split_lognormal p50 must be exactly 1")
        if self.distribution == "point_mass":
            if not self.rationale:
                raise ValueError("point_mass requires a rationale")
            if self.p10 is not None or self.p90 is not None:
                raise ValueError("point_mass takes no p10 or p90")
            if self.driver_id is not None or self.loading != Decimal(0):
                raise ValueError("point_mass takes no shared driver or loading")
            return self
        if self.p10 is None or self.p90 is None:
            raise ValueError("split_lognormal requires p10 and p90")
        if not self.p10 < self.p50 < self.p90:
            raise ValueError("split_lognormal must satisfy p10 < p50 < p90")
        if self.driver_id is None and self.loading != Decimal(0):
            raise ValueError("a nonzero shared loading requires driver_id")
        return self


class SharedDriver(Strict):
    driver_id: str = Field(min_length=1, max_length=120)
    title: str

    _title = field_validator("title")(_text(120, "title"))


class RiskAllocation(Strict):
    package_id: str = Field(pattern=r"^WP-\d{3,}$")
    share: Decimal = Field(gt=0, le=1)


class RiskEvent(Strict):
    risk_id: str = Field(min_length=1, max_length=120)
    title: str
    driver: str
    owner: str
    probability: Decimal = Field(ge=0, le=1)
    low_hours: Decimal = Field(ge=0)
    mode_hours: Decimal = Field(ge=0)
    high_hours: Decimal = Field(ge=0)
    treatment: str
    allocations: list[RiskAllocation] = Field(min_length=1)
    impact_basis: Basis
    overlap: Literal["included_baseline", "separate", "unknown"]

    _title = field_validator("title")(_text(120, "title"))
    _driver = field_validator("driver")(_text(500, "driver"))
    _owner = field_validator("owner")(_text(120, "owner"))
    _treatment = field_validator("treatment")(_text(500, "treatment"))
    _allocations = field_validator("allocations")(_allocations)

    @model_validator(mode="after")
    def ordered_impact(self) -> "RiskEvent":
        if not self.low_hours <= self.mode_hours <= self.high_hours:
            raise ValueError("risk impact must satisfy low_hours <= mode_hours <= high_hours")
        return self


class ScenarioAllowance(Strict):
    hours: Decimal = Field(ge=0)
    allocations: list[RiskAllocation] = Field(min_length=1)
    basis: Basis
    risk_ids: list[str] = []

    _allocations = field_validator("allocations")(_allocations)


class RiskModelInput(Strict):
    trials: int | None = Field(default=None, gt=0)
    seed: int | None = Field(default=None, ge=0, le=2**64 - 1)
    packages: list[PackageUncertainty] = Field(min_length=1)
    drivers: list[SharedDriver] = []
    events: list[RiskEvent] = []
    allowances: list[ScenarioAllowance] = []

    @model_validator(mode="after")
    def references_and_uniqueness(self) -> "RiskModelInput":
        package_ids = [entry.package_id for entry in self.packages]
        if len(set(package_ids)) != len(package_ids):
            raise ValueError("duplicate package uncertainty")
        known_packages = set(package_ids)
        driver_ids = [entry.driver_id for entry in self.drivers]
        if len(set(driver_ids)) != len(driver_ids):
            raise ValueError("duplicate shared driver")
        known_drivers = set(driver_ids)
        for package in self.packages:
            if package.driver_id is not None and package.driver_id not in known_drivers:
                raise ValueError(f"unknown shared driver: {package.driver_id}")
        risk_ids = [entry.risk_id for entry in self.events]
        if len(set(risk_ids)) != len(risk_ids):
            raise ValueError("duplicate risk event")
        known_risks = set(risk_ids)
        for item in [*self.events, *self.allowances]:
            unknown = sorted({entry.package_id for entry in item.allocations} - known_packages)
            if unknown:
                raise ValueError(f"unknown risk allocation package: {', '.join(unknown)}")
        covered: set[str] = set()
        for allowance in self.allowances:
            if len(set(allowance.risk_ids)) != len(allowance.risk_ids):
                raise ValueError("duplicate covered risk in allowance")
            unknown = sorted(set(allowance.risk_ids) - known_risks)
            if unknown:
                raise ValueError(f"unknown covered risk: {', '.join(unknown)}")
            duplicate = sorted(covered & set(allowance.risk_ids))
            if duplicate:
                raise ValueError(f"risk covered by multiple allowances: {', '.join(duplicate)}")
            covered.update(allowance.risk_ids)
        duplicate_contingency = sorted(known_risks & covered)
        if duplicate_contingency:
            raise ValueError(f"duplicate contingency: {', '.join(duplicate_contingency)}")
        return self
