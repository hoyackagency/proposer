"""Managed Services configuration models (design record 5.4, 9.4 and 9.11).

Structure only: numeric ranges are reported as issues by the validator, not refused here.
"""

from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.offer_templates.contracts import ExactDecimal
from app.offer_templates.shared.commitments import SupplierTerms
from app.offer_templates.shared.defaults import OmitsDefaults
from app.offer_templates.shared.tiers import Tier
from app.schemas.gov import StrictModel


CATEGORY_PATTERN = r"^[a-z][a-z0-9_]{0,39}$"
# A tenant's own vocabulary (Plan 2, B1): any slug. The lists below are only suggestions, shown as schema examples.
CategorySlug = Annotated[str, Field(pattern=CATEGORY_PATTERN)]
DRIVER_CLASSIFICATIONS = ["user", "endpoint", "server", "network", "site", "license", "resource", "usage", "custom"]
COMPONENT_CATEGORIES = ["end_user_support", "endpoints", "infrastructure", "networking", "office_equipment", "productivity",
                        "management_protection", "data_protection", "telecom", "it_operations", "transition", "devops", "custom"]
ACTIVITY_CATEGORIES = ["reactive", "proactive", "strategic", "onsite", "on_call", "onboarding"]
ON_CALL = "on_call"  # the one category with a meaning: the 24/7 check in validation.py


class Driver(OmitsDefaults):
    omit_when = {"covered": True}  # a covered driver dumps as before 2b

    key: str
    label: str
    unit: str
    classification: Annotated[CategorySlug, Field(examples=DRIVER_CLASSIFICATIONS)]
    required: bool = True
    covered: bool = True  # False: counted for the proposal's scope statement but never priced (Plan 2b)


# quantity rules
class DriverQuantity(StrictModel):
    kind: Literal["driver"] = "driver"
    driver: str
    multiplier: ExactDecimal = Decimal(1)  # a Decimal, as an explicit "1" parses to: both serialize as "1"


class ExcessQuantity(StrictModel):
    kind: Literal["excess"] = "excess"
    driver: str
    allowance_driver: str
    allowance_per_unit: ExactDecimal


class FixedQuantity(StrictModel):
    kind: Literal["fixed"] = "fixed"
    quantity: ExactDecimal


# price policies
class FixedRate(StrictModel):
    kind: Literal["fixed_rate"] = "fixed_rate"
    unit_price: ExactDecimal | None = None
    tiers: list[Tier] = []
    tier_mode: Literal["volume", "graduated"] = "volume"
    minimum_units: ExactDecimal | None = None


class FixedAmount(StrictModel):
    kind: Literal["fixed_amount"] = "fixed_amount"
    amount: ExactDecimal | None = None


class TargetMargin(StrictModel):
    kind: Literal["target_margin"] = "target_margin"
    margin: ExactDecimal | None = None


class Markup(StrictModel):
    kind: Literal["markup"] = "markup"
    markup: ExactDecimal | None = None


class PassThrough(StrictModel):
    kind: Literal["pass_through"] = "pass_through"


class HoursBlock(StrictModel):
    """A block price that includes a number of labor hours a month; hours beyond them are charged at `overage_rate`."""
    kind: Literal["hours_block"] = "hours_block"
    included_hours: ExactDecimal | None = None
    block_price: ExactDecimal | None = None
    overage_rate: ExactDecimal | None = None
    overage: Literal["estimate", "rate_only"] = "estimate"


class PercentOfSubtotal(StrictModel):
    """A fee of `percent` percent of the final amounts of the `base` lines (component keys, or "package"). An empty
    base is every other charging line with the fee's billing, other fees excluded."""
    kind: Literal["percent_of_subtotal"] = "percent_of_subtotal"
    percent: ExactDecimal | None = None
    base: list[str] = []


class Included(StrictModel):
    kind: Literal["included"] = "included"
    in_component: str  # "package" or a component key


class CustomerProvided(StrictModel):
    kind: Literal["customer_provided"] = "customer_provided"


# cost sources
class CatalogCost(StrictModel):
    kind: Literal["catalog"] = "catalog"
    catalog_item_id: UUID


class FixedCost(StrictModel):
    kind: Literal["fixed"] = "fixed"
    unit_cost: ExactDecimal | None = None


class PooledCost(StrictModel):
    kind: Literal["pooled"] = "pooled"
    monthly_cost: ExactDecimal | None = None
    denominator: ExactDecimal | None = None


class NoCost(StrictModel):
    kind: Literal["none"] = "none"


PACKAGE_KEY = "package"
ROLE_PREFIX = "role:"

QuantityRule = Annotated[DriverQuantity | ExcessQuantity | FixedQuantity, Field(discriminator="kind")]
PricePolicy = Annotated[
    FixedRate | FixedAmount | TargetMargin | Markup | PassThrough | HoursBlock | PercentOfSubtotal | Included | CustomerProvided, Field(discriminator="kind")
]
CostSource = Annotated[CatalogCost | FixedCost | PooledCost | NoCost, Field(discriminator="kind")]


class Component(OmitsDefaults):
    omit_when = {"onboarding": "charge"}  # a Plan 2b field: a stored configuration hashes as before

    key: str
    name: str
    category: Annotated[CategorySlug, Field(examples=COMPONENT_CATEGORIES)]
    quantity: QuantityRule
    unit: str = "each"
    billing: Literal["recurring_monthly", "one_time", "usage"] = "recurring_monthly"
    price: PricePolicy
    cost: CostSource = Field(default_factory=NoCost)
    allocation_key: str | None = None
    requirement: Literal["required", "optional"] = "required"
    depends_on: list[str] = []
    excludes: list[str] = []
    supplier: SupplierTerms | None = None
    onboarding: Literal["charge", "waive", "amortize"] = "charge"  # only a one_time component can be waived or amortized

    @field_validator("key")
    @classmethod
    def _unreserved_key(cls, v: str) -> str:
        if v == PACKAGE_KEY:  # the package line owns this key and category (record 9.4)
            raise ValueError(f"'{PACKAGE_KEY}' is reserved for the package line")
        if v.startswith(ROLE_PREFIX):  # a component key is its cost key unless allocation_key is set
            raise ValueError(f"a component key cannot start with '{ROLE_PREFIX}', which names labor-role costs")
        return v

    @field_validator("category")
    @classmethod
    def _unreserved_category(cls, v: str) -> str:
        if v == PACKAGE_KEY:  # margins are reported by category, and the package line reports under this one
            raise ValueError(f"'{PACKAGE_KEY}' is reserved for the package line")
        return v

    @field_validator("allocation_key")
    @classmethod
    def _not_a_role_key(cls, v: str | None) -> str | None:
        if v is not None and v.startswith(ROLE_PREFIX):  # the cost snapshot keys labor roles as "role:<key>"
            raise ValueError(f"an allocation key cannot start with '{ROLE_PREFIX}', which names labor-role costs")
        return v

    @property
    def effective_billing(self) -> str:
        """The billing after onboarding treatment: an amortized one-time component is billed monthly."""
        return "recurring_monthly" if self.billing == "one_time" and self.onboarding == "amortize" else self.billing

    @property
    def is_fee(self) -> bool:
        return isinstance(self.price, PercentOfSubtotal)

    @property
    def cost_key(self) -> str:
        return self.allocation_key or self.key


# labor methods
class FixedHours(StrictModel):
    kind: Literal["fixed_hours"] = "fixed_hours"
    hours: ExactDecimal | None = None


class PerUnit(StrictModel):
    kind: Literal["per_unit"] = "per_unit"
    driver: str
    hours_per_unit: ExactDecimal | None = None


class TicketRate(StrictModel):
    kind: Literal["ticket_rate"] = "ticket_rate"
    driver: str
    tickets_per_unit: ExactDecimal | None = None
    minutes_per_ticket: ExactDecimal | None = None


class Scheduled(StrictModel):
    kind: Literal["scheduled"] = "scheduled"
    occurrences: ExactDecimal | None = None
    hours_each: ExactDecimal | None = None


class AllocatedFte(StrictModel):
    kind: Literal["allocated_fte"] = "allocated_fte"
    fte: ExactDecimal | None = None
    hours_per_fte: ExactDecimal | None = None


LaborMethod = Annotated[FixedHours | PerUnit | TicketRate | Scheduled | AllocatedFte, Field(discriminator="kind")]


class LaborActivity(StrictModel):
    key: str
    name: str
    category: Annotated[CategorySlug, Field(examples=ACTIVITY_CATEGORIES)]
    cadence: Literal["monthly", "one_time"] = "monthly"
    role_key: str
    method: LaborMethod
    covered_by: str = "package"  # "package" or a component key
    requires_component: str | None = None  # counted only when that component is in the quote


class UnitRate(StrictModel):
    driver: str
    unit_price: ExactDecimal | None = None


class UnitRates(StrictModel):
    kind: Literal["unit_rates"] = "unit_rates"
    rates: list[UnitRate] = []


class PackagePricing(StrictModel):
    name: str = "Managed services"
    price: Annotated[TargetMargin | Markup | FixedAmount | UnitRates, Field(discriminator="kind")]
    minimum_monthly_revenue: ExactDecimal | None = None


class DefaultScenario(StrictModel):
    name: str
    labor_hours_multiplier: ExactDecimal | None = None  # unset until the tenant chooses it


class Policies(OmitsDefaults):
    omit_when = {"max_complexity_multiplier": None, "default_scenarios": []}

    margin_floor: ExactDecimal | None = None
    missing_cost: Literal["warn", "block"] = "block"
    stale_cost_days: int | None = None
    commitment_exposure: Literal["warn", "block"] = "warn"
    max_discount_percent: ExactDecimal | None = None
    rounding: Literal["cents", "whole"] = "cents"
    max_complexity_multiplier: ExactDecimal | None = None  # the most that chosen complexity factors can scale one activity
    default_scenarios: list[DefaultScenario] = []  # run when a simulation sends no scenarios


class PriorityTarget(StrictModel):
    key: str
    label: str
    response_minutes: int | None = None
    restoration_minutes: int | None = None


class ServiceTerms(OmitsDefaults):
    # Plan 2b fields are dropped from a dump at their defaults, so a configuration stored before 2b hashes as before.
    omit_when = {"coverage": None, "priorities": [], "onsite": None, "remote": None, "after_hours": None,
                 "hardware_replacement": None, "third_party_support": None, "true_up": "none", "price_adjustment": "fixed",
                 "price_adjustment_percent": None, "early_termination": "not_specified", "early_termination_fee": None}

    customer_term_months: int | None = None
    customer_billing: Literal["monthly", "annual_prepaid"] = "monthly"
    customer_can_reduce_quantities: bool = True
    service_window: str = ""
    response_objective: str = ""
    restoration_objective: str = ""
    exclusions: list[str] = []
    coverage: Literal["business_hours_8x5", "extended_12x5", "always_24x7"] | None = None
    priorities: list[PriorityTarget] = []
    onsite: Literal["included", "limited", "billed"] | None = None
    remote: Literal["unlimited", "capped", "block"] | None = None
    after_hours: Literal["included", "premium", "not_offered"] | None = None
    hardware_replacement: Literal["not_included", "labor_only", "included"] | None = None
    third_party_support: Literal["coordination", "full_management"] | None = None
    true_up: Literal["none", "monthly", "quarterly", "annual"] = "none"
    price_adjustment: Literal["fixed", "annual_percent", "index_linked"] = "fixed"
    price_adjustment_percent: ExactDecimal | None = None
    early_termination: Literal["not_specified", "unamortized_onboarding", "remaining_term_fees", "fixed_fee"] = "not_specified"
    early_termination_fee: ExactDecimal | None = None

    @model_validator(mode="after")
    def _unique_priorities(self):
        seen: set[str] = set()
        for p in self.priorities:
            if p.key in seen:
                raise ValueError(f"duplicate priority key: {p.key}")
            seen.add(p.key)
        return self


REGION_PATTERN = r"^[A-Z]{2}(-[A-Z0-9]{1,3})?$"


class Eligibility(StrictModel):
    """Who the offering is for. Stored and validated only; it has no effect on a quote."""

    size_driver: str | None = None
    min_size: int | None = None
    max_size: int | None = None
    technologies: list[str] = []
    regions: list[Annotated[str, Field(pattern=REGION_PATTERN)]] = []


def _quantity_drivers(rule: QuantityRule) -> list[str]:
    if isinstance(rule, ExcessQuantity):
        return [rule.driver, rule.allowance_driver]
    return [rule.driver] if isinstance(rule, DriverQuantity) else []


def _method_drivers(method: LaborMethod) -> list[str]:
    return [method.driver] if isinstance(method, (PerUnit, TicketRate)) else []


class ComplexityFactor(StrictModel):
    key: str
    label: str
    multiplier: ExactDecimal | None = None
    activities: list[str] = []  # the activity keys whose hours it scales


class ManagedServicesConfig(OmitsDefaults):
    omit_when = {"complexity_factors": [], "eligibility": None}

    commercial_template: Literal["managed_services"] = "managed_services"
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] = "USD"
    drivers: list[Driver] = []
    components: list[Component] = []
    activities: list[LaborActivity] = []
    complexity_factors: list[ComplexityFactor] = []
    package: PackagePricing | None = None
    policies: Policies = Field(default_factory=Policies)
    terms: ServiceTerms = Field(default_factory=ServiceTerms)
    eligibility: Eligibility | None = None

    @field_validator("currency", mode="before")
    @classmethod
    def _upper_currency(cls, v):
        return v.upper() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _check_references(self):
        for label, items in (("driver", self.drivers), ("component", self.components), ("activity", self.activities),
                             ("complexity factor", self.complexity_factors)):
            seen: set[str] = set()
            for item in items:
                if item.key in seen:
                    raise ValueError(f"duplicate {label} key: {item.key}")
                seen.add(item.key)
        drivers = {d.key for d in self.drivers}
        components = {c.key for c in self.components}

        def driver(key: str) -> None:
            if key not in drivers:
                raise ValueError(f"unknown driver: {key}")

        def component(key: str, allow_package: bool = False) -> None:
            if key not in components and not (allow_package and key == "package"):
                raise ValueError(f"unknown component: {key}")

        for c in self.components:
            for key in _quantity_drivers(c.quantity):
                driver(key)
        for a in self.activities:
            for key in _method_drivers(a.method):
                driver(key)
        if self.package is not None and isinstance(self.package.price, UnitRates):
            for rate in self.package.price.rates:
                driver(rate.driver)
        uncovered = {d.key for d in self.drivers if not d.covered}
        priced = [k for c in self.components for k in _quantity_drivers(c.quantity)]
        priced += [k for a in self.activities for k in _method_drivers(a.method)]
        if self.package is not None and isinstance(self.package.price, UnitRates):
            priced += [r.driver for r in self.package.price.rates]
        for key in priced:
            if key in uncovered:
                raise ValueError(f"driver {key} is counted but not covered and cannot be priced")
        if self.eligibility is not None and self.eligibility.size_driver is not None:
            driver(self.eligibility.size_driver)
        for c in self.components:
            if isinstance(c.price, Included):
                component(c.price.in_component, allow_package=True)
            for key in (*c.depends_on, *c.excludes):
                component(key)
        for a in self.activities:
            component(a.covered_by, allow_package=True)
            if a.requires_component is not None:
                component(a.requires_component)
        activities = {a.key for a in self.activities}
        for f in self.complexity_factors:
            for key in f.activities:
                if key not in activities:
                    raise ValueError(f"unknown activity: {key}")
        for c in self.components:
            if c.key in (*c.depends_on, *c.excludes) or (isinstance(c.price, Included) and c.price.in_component == c.key):
                raise ValueError(f"component {c.key} refers to itself")
        return self

    def in_quote(self, selected_optional: list[str]) -> list[Component]:
        return [c for c in self.components if c.requirement == "required" or c.key in selected_optional]

    def drivers_used(self, selected_optional: list[str]) -> list[Driver]:
        quoted = self.in_quote(selected_optional)
        keys = {c.key for c in quoted}
        used: set[str] = set()
        for c in quoted:
            used.update(_quantity_drivers(c.quantity))
        for a in self.activities:
            if (a.requires_component is None or a.requires_component in keys) and (a.covered_by == "package" or a.covered_by in keys):
                used.update(_method_drivers(a.method))
        if self.package is not None and isinstance(self.package.price, UnitRates):
            used.update(r.driver for r in self.package.price.rates)
        return [d for d in self.drivers if d.key in used]

    def drivers_counted(self) -> list[Driver]:
        """Drivers counted but not covered: asked and stated, never priced."""
        return [d for d in self.drivers if not d.covered]
