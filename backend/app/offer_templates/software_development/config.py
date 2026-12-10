"""Software development configuration models (Plan 3, spec section 5).

Structure only: references, keys and the tier-rule limits are refused here, naming the key; missing or out-of-range
tenant numbers are reported as issues by validation.py. Catalog hours and tier rules are method, so they are required.
"""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from app.offer_templates.contracts import CategorySlug, ExactDecimal
from app.offer_templates.shared.defaults import OmitsDefaults
from app.schemas.gov import StrictModel

EngagementKind = Literal["greenfield", "brownfield", "audit"]
PlanningTier = Literal["poc", "sprint", "program"]
BillingMode = Literal["catalog_tier", "actual_hours"]


class ScopeDriver(OmitsDefaults):
    omit_when = {"kind": "count", "required": True}

    key: str
    label: str
    unit: str
    kind: Literal["count", "flag"] = "count"
    required: bool = True


# quantity rules
class Once(StrictModel):
    kind: Literal["once"] = "once"


class PerDriver(OmitsDefaults):
    omit_when = {"divisor": Decimal(1), "omit_when_zero": True}

    kind: Literal["per_driver"] = "per_driver"
    driver: str
    divisor: ExactDecimal = Decimal(1)  # the driver's count is divided by it
    omit_when_zero: bool = True


class BlocksOver(StrictModel):
    """Whole blocks of `block_size` beyond `threshold`: ceil(max(0, count - threshold) / block_size)."""
    kind: Literal["blocks_over"] = "blocks_over"
    driver: str
    threshold: ExactDecimal
    block_size: ExactDecimal


QuantityRule = Annotated[Once | PerDriver | BlocksOver, Field(discriminator="kind")]


class PlanningItem(OmitsDefaults):
    omit_when = {"when": [], "omit_tiers": []}

    key: str
    label: str
    group: CategorySlug
    fixed_hours: ExactDecimal
    unit_hours: ExactDecimal
    unit: str
    kinds: list[EngagementKind]
    quantity: QuantityRule
    when: list[str] = []  # flag drivers that must be 1 for the item to apply
    omit_tiers: list[PlanningTier] = []


class TierRules(OmitsDefaults):
    omit_when = {"historical_fee_band_low": None, "historical_fee_band_high": None}

    calibration_efficiency_factor: ExactDecimal
    efficiency_factor: ExactDecimal
    review_iteration_pct: ExactDecimal
    day_hours: int
    sprint_hours: int
    poc_floor_hours: int
    max_hours: int
    program_threshold_hours: int
    audit_sprint_threshold_hours: int
    catalog_version: str
    historical_fee_band_low: ExactDecimal | None = None
    historical_fee_band_high: ExactDecimal | None = None

    @model_validator(mode="after")
    def _check_limits(self):
        if self.efficiency_factor <= 0:
            raise ValueError("efficiency_factor must be above zero")
        if self.calibration_efficiency_factor <= 0:
            raise ValueError("calibration_efficiency_factor must be above zero")
        if self.sprint_hours < 2:
            raise ValueError("sprint_hours must be at least 2")
        if self.poc_floor_hours <= 0:
            raise ValueError("poc_floor_hours must be above zero")
        if self.max_hours <= 0:
            raise ValueError("max_hours must be above zero")
        if self.day_hours <= 0:
            raise ValueError("day_hours must be above zero")
        return self


class PlanningCatalog(StrictModel):
    rate_role: str  # the role whose bill_rate prices every planning hour
    rules: TierRules
    items: list[PlanningItem]


class DeliveryRole(OmitsDefaults):
    omit_when = {"bill_rate": None}

    key: str
    name: str
    labor_role: str  # the labor role whose cost the cost snapshot holds, keyed "role:<labor_role>"
    bill_rate: ExactDecimal | None = None


class CapacityBlock(OmitsDefaults):
    omit_when = {"included_hours": None, "block_price": None, "overage_rate": None, "expected_hours_driver": None}

    key: str
    name: str
    role: str
    included_hours: ExactDecimal | None = None
    block_price: ExactDecimal | None = None
    overage_rate: ExactDecimal | None = None
    expected_hours_driver: str | None = None


class TimeAndMaterials(StrictModel):
    key: str
    name: str
    role: str
    hours_driver: str


class AssessmentPolicy(OmitsDefaults):
    omit_when = {"items": ["intake"], "tier": "poc", "repos_driver": "repos_or_locations", "access_flag": "repository_access"}

    items: list[str] = ["intake"]
    tier: PlanningTier = "poc"
    repos_driver: str = "repos_or_locations"
    access_flag: str = "repository_access"


class SdPolicies(OmitsDefaults):
    omit_when = {"margin_floor": None, "max_discount_percent": None, "missing_cost": "block", "stale_cost_days": None, "rounding": "cents"}

    margin_floor: ExactDecimal | None = None
    max_discount_percent: ExactDecimal | None = None
    missing_cost: Literal["warn", "block"] = "block"
    stale_cost_days: int | None = None
    rounding: Literal["cents", "whole"] = "cents"


class DeliveryTerms(OmitsDefaults):
    omit_when = {"payment_terms": "", "acceptance": "", "warranty": "", "change_control": "", "exclusions": [], "due_at_signing_percent": None}

    implementation_note: str
    audit_note: str
    payment_terms: str = ""
    acceptance: str = ""
    warranty: str = ""
    change_control: str = ""
    exclusions: list[str] = []
    due_at_signing_percent: ExactDecimal | None = None


def _unique(label: str, keys: list[str]) -> None:
    seen: set[str] = set()
    for key in keys:
        if key in seen:
            raise ValueError(f"duplicate {label} key: {key}")
        seen.add(key)


class SoftwareDevelopmentConfig(OmitsDefaults):
    omit_when = {"currency": "USD", "capacity_blocks": [], "time_and_materials": [], "assessment": {}, "policies": {}}

    commercial_template: Literal["software_development"]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] = "USD"
    engagement_kinds: list[EngagementKind]
    default_engagement_kind: EngagementKind
    drivers: list[ScopeDriver]
    planning: PlanningCatalog
    roles: list[DeliveryRole]
    capacity_blocks: list[CapacityBlock] = []
    time_and_materials: list[TimeAndMaterials] = []
    assessment: AssessmentPolicy = Field(default_factory=AssessmentPolicy)
    policies: SdPolicies = Field(default_factory=SdPolicies)
    terms: DeliveryTerms

    @field_validator("currency", mode="before")
    @classmethod
    def _upper_currency(cls, v):
        return v.upper() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _check_references(self):
        _unique("driver", [d.key for d in self.drivers])
        _unique("planning item", [i.key for i in self.planning.items])
        _unique("role", [r.key for r in self.roles])
        _unique("capacity block", [b.key for b in self.capacity_blocks])
        _unique("time and materials", [t.key for t in self.time_and_materials])
        if not self.engagement_kinds:
            raise ValueError("engagement_kinds must list at least one kind")
        _unique("engagement kind", list(self.engagement_kinds))
        if self.default_engagement_kind not in self.engagement_kinds:
            raise ValueError(f"default_engagement_kind {self.default_engagement_kind} is not in engagement_kinds")
        drivers = {d.key: d for d in self.drivers}
        roles = {r.key for r in self.roles}

        def driver(key: str, kind: str | None = None) -> None:
            if key not in drivers:
                raise ValueError(f"unknown driver: {key}")
            if kind is not None and drivers[key].kind != kind:
                raise ValueError(f"driver {key} must be a {kind} driver")

        def role(key: str) -> None:
            if key not in roles:
                raise ValueError(f"unknown role: {key}")

        for r in self.roles:
            if not r.labor_role.strip():
                raise ValueError(f"role {r.key} has no labor_role")
        role(self.planning.rate_role)
        for item in self.planning.items:
            rule = item.quantity
            if isinstance(rule, (PerDriver, BlocksOver)):
                driver(rule.driver, "count")
            if isinstance(rule, PerDriver) and rule.divisor <= 0:
                raise ValueError(f"item {item.key} divisor must be above zero")
            if isinstance(rule, BlocksOver):
                if rule.block_size <= 0:
                    raise ValueError(f"item {item.key} block_size must be above zero")
                if rule.threshold < 0:
                    raise ValueError(f"item {item.key} threshold cannot be negative")
            for key in item.when:
                driver(key, "flag")
        for b in self.capacity_blocks:
            role(b.role)
            if b.expected_hours_driver is not None:
                driver(b.expected_hours_driver, "count")
        for t in self.time_and_materials:
            role(t.role)
            driver(t.hours_driver, "count")
        items = {i.key for i in self.planning.items}
        for key in self.assessment.items:
            if key not in items:
                raise ValueError(f"unknown planning item: {key}")
        if {"brownfield", "audit"} & set(self.engagement_kinds):
            driver(self.assessment.repos_driver, "count")
            driver(self.assessment.access_flag, "flag")
        return self

    def rate_role(self) -> DeliveryRole:
        return next(r for r in self.roles if r.key == self.planning.rate_role)
