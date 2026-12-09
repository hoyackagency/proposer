"""Contracts of the commercial-template runtime (design record 5.3, 9.3, 9.4 and 9.11)."""

import hashlib
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, NamedTuple, Protocol, runtime_checkable
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, BeforeValidator, Field, StringConstraints, computed_field

from app.estimation.canonical import canonical_json
from app.offer_templates.shared.defaults import OmitsDefaults
from app.schemas.gov import StrictModel
from app.services.pricing.money import _plain, positive_zero, to_decimal

INPUT_LIMIT = Decimal(10) ** 12


def _exact_input(raw: object) -> Decimal:
    value = to_decimal(raw)  # ValueError: not a number, not finite, not plainly written, or a float with binary noise
    if not -INPUT_LIMIT < value < INPUT_LIMIT or value.as_tuple().exponent < -6:  # comparisons are exact; abs() rounds in the context and overflows
        raise ValueError("must be below 1,000,000,000,000 and have at most 6 decimal places")
    return positive_zero(_plain(value))  # "1e3" is kept as 1000; "-0" as 0


ExactDecimal = Annotated[Decimal, BeforeValidator(_exact_input)]  # pydantic reports the ValueError at the field

CATEGORY_PATTERN = r"^[a-z][a-z0-9_]{0,39}$"
CategorySlug = Annotated[str, Field(pattern=CATEGORY_PATTERN)]
CHOICE_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
Choice = Annotated[str, StringConstraints(pattern=CHOICE_PATTERN)]
MAX_CHOICES = 10

Severity = Literal["error", "warning", "approval_required", "info"]


class Issue(StrictModel):
    path: str  # JSON-pointer-like, e.g. "components/2/price/margin"
    code: str  # snake_case, stable
    severity: Severity
    message: str
    remediation: str = ""


class ValidationResult(StrictModel):
    issues: list[Issue] = []

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ok(self) -> bool:
        return not any(issue.severity == "error" for issue in self.issues)


class QuantityInput(StrictModel):
    value: ExactDecimal | None = None  # None means unknown, which is not zero
    source: Literal["confirmed", "inventory", "derived", "estimated", "extracted", "unknown"] = "unknown"
    low: ExactDecimal | None = None
    high: ExactDecimal | None = None


MAX_COMPLEXITY_FACTORS = 100  # factors a configuration lists, and factors one request chooses


class QuoteRequest(StrictModel):
    quantities: dict[str, QuantityInput] = {}
    selected_optional: list[str] = []  # component keys
    mode: Literal["firm", "indicative"] = "indicative"
    as_of: date | None = None  # cost resolution date; None means today, resolved by the service
    discount_percent: ExactDecimal = Decimal(0)
    term_months: int | None = None
    complexity: list[str] = Field(default=[], max_length=MAX_COMPLEXITY_FACTORS)  # chosen complexity factor keys
    choices: dict[Choice, Choice] = Field(default={}, max_length=MAX_CHOICES)  # a template's own named choices (Plan 3); Managed Services takes none


class CostEntry(StrictModel):
    allocation_key: str
    unit_cost: Decimal | None  # None means missing
    currency: str
    source: Literal["cost_version", "catalog_item", "labor_role", "config"]
    ref_id: str | None = None
    effective_from: date | None = None
    stale: bool = False
    replayable: bool = True  # False when read from the mutable catalog_item.unit_cost


MarginSource = Literal["offering", "catalog_item", "category", "organization"]


class MarginDefaults(StrictModel):
    """The margins a quote falls back to when a margin price leaves its own margin unset (Plan 2b, decision 2); internal.

    Resolution order: the offering's own margin, the catalog item's (`by_catalog_item`, keyed by the component's cost
    key), the category's (`by_category`), the organization's `default`."""

    default: Decimal | None = None
    by_category: dict[str, Decimal] = {}
    by_catalog_item: dict[str, Decimal] = {}

    def resolve(self, own: Decimal | None, *, category: str | None = None,
                catalog_key: str | None = None) -> tuple[Decimal | None, MarginSource | None]:
        """The margin and where it came from; (None, None) when nothing sets one. A package line names neither a
        category nor a catalog item, so only its own margin or the organization's default applies."""
        if own is not None:
            return own, "offering"
        if catalog_key is not None and catalog_key in self.by_catalog_item:
            return self.by_catalog_item[catalog_key], "catalog_item"
        if category is not None and category in self.by_category:
            return self.by_category[category], "category"
        if self.default is not None:
            return self.default, "organization"
        return None, None


class CostSnapshot(OmitsDefaults):
    omit_when = {"margin_defaults": {"default": None, "by_category": {}, "by_catalog_item": {}}}  # a Plan 2b field: no defaults hashes as before

    as_of: date
    entries: dict[str, CostEntry]  # keyed by allocation_key ("role:<key>" for labor roles)
    margin_defaults: MarginDefaults = MarginDefaults()  # internal

    def mixed_currency(self, currency: str) -> list[Issue]:
        return [
            Issue(
                path=f"cost_snapshot/entries/{key}",
                code="mixed_currency",
                severity="error",
                message=f"Cost '{key}' is in {entry.currency}; the offering is priced in {currency}.",
                remediation="Enter the cost in the offering's currency; currencies are not converted.",
            )
            for key, entry in sorted(self.entries.items())
            if entry.currency != currency
        ]


class WorkloadLine(StrictModel):
    activity_key: str
    role_key: str
    category: str
    cadence: Literal["monthly", "one_time"]
    hours: Decimal
    hourly_cost: Decimal | None
    cost: Decimal | None
    covered_by: str
    complexity_multiplier: Decimal = Decimal(1)


class WorkloadResult(StrictModel):
    lines: list[WorkloadLine]
    monthly_hours: Decimal
    one_time_hours: Decimal
    hours_by_role: dict[str, Decimal]
    hours_by_category: dict[str, Decimal]


class PricedLine(OmitsDefaults):
    omit_when = {"margin_source": None}  # a Plan 2b field: a line with no margin price hashes as before

    key: str
    name: str
    category: str
    billing: Literal["recurring_monthly", "one_time", "usage"]
    quantity: Decimal
    unit: str
    unit_price: Decimal
    amount: Decimal
    optional: bool
    selected: bool
    included_in: str | None
    cost: Decimal | None  # internal
    margin: Decimal | None  # internal
    margin_source: MarginSource | None = None  # internal: where a margin price's margin came from; None on any other line


class QuoteTotals(StrictModel):
    recurring_monthly: Decimal
    one_time: Decimal
    usage_estimate_monthly: Decimal
    term_months: int | None
    contract_value: Decimal | None
    first_year_value: Decimal


class InternalEconomics(OmitsDefaults):
    omit_when = {"onboarding_exposure": Decimal(0)}  # a Plan 2b figure: a result without onboarding hashes as before

    recurring_monthly_cost: Decimal
    one_time_cost: Decimal
    margin_by_category: dict[str, Decimal | None]
    blended_margin: Decimal | None
    break_even_monthly_labor_hours: Decimal | None
    commitment_exposure: Decimal
    onboarding_exposure: Decimal = Decimal(0)  # amortized onboarding not yet recovered after the first installment


class QuoteResult(OmitsDefaults):
    omit_when = {"choices": {}}  # a Plan 3 field: a result with no choices hashes as before

    commercial_template: str
    template_version: str
    engine_version: str
    currency: str
    state: Literal["calculated", "needs_input", "invalid", "needs_approval"]
    quantities: dict[str, QuantityInput]
    workload: WorkloadResult
    cost_snapshot: CostSnapshot
    lines: list[PricedLine]
    totals: QuoteTotals
    internal: InternalEconomics
    assumptions: list[str]
    issues: list[Issue]
    content_hash: str
    choices: dict[str, str] = {}  # the request's choices as the template applied them


class Scenario(StrictModel):
    name: str
    monthly_labor_hours: ExactDecimal | None = None  # replaces the estimate
    labor_hours_multiplier: ExactDecimal | None = None
    quantities: dict[str, QuantityInput] = {}
    discount_percent: ExactDecimal | None = None


class ScenarioResult(StrictModel):
    name: str
    recurring_monthly_revenue: Decimal
    recurring_monthly_cost: Decimal
    blended_margin: Decimal | None
    issues: list[Issue]


class RiskResult(StrictModel):
    scenarios: list[ScenarioResult]
    break_even_monthly_labor_hours: Decimal | None
    issues: list[Issue]


class SampleOffering(StrictModel):
    sample_key: str
    commercial_template: str
    template_version: str
    name: str
    description: str
    offering: dict  # name, description, deliverables, exclusions for the campaign row
    catalog: list[dict]  # catalog entries to create or map: sample_item_key, name, kind, unit, billing, sku
    config: dict  # template configuration with every tenant number left null


class CostRef(NamedTuple):
    allocation_key: str
    kind: Literal["catalog_item", "labor_role", "config"]
    ref: str | None = None


@runtime_checkable
class OfferTemplate(Protocol):
    key: str
    version: str
    name: str
    description: str
    estimation_model: str

    def configuration_schema(self) -> dict: ...
    def parse_config(self, raw: dict) -> BaseModel: ...  # raises pydantic.ValidationError
    def discovery_schema(self, config, selected_optional: list[str]) -> dict: ...
    def validate_offer(self, config, costs: CostSnapshot) -> ValidationResult: ...
    def estimate_workload(self, request: QuoteRequest, config, costs: CostSnapshot) -> WorkloadResult: ...
    def calculate_quote(self, request: QuoteRequest, config, costs: CostSnapshot) -> QuoteResult: ...
    def evaluate_risk(
        self, quote: QuoteResult, request: QuoteRequest, config, costs: CostSnapshot, scenarios: list[Scenario]
    ) -> RiskResult: ...
    def samples(self) -> list[SampleOffering]: ...
    def cost_keys(self, config) -> list[CostRef]: ...  # what the service must resolve
    def blank_config(self, config) -> dict: ...  # the configuration with every tenant number unset; it must parse
    def config_summary(self, config) -> dict[str, int]: ...  # counts of what the configuration holds, for a blueprint summary


def sample_item_placeholder(sample_key: str, sample_item_key: str) -> UUID:
    """The catalog_item_id a shipped sample configuration carries until import replaces it with a real item id."""
    return uuid5(NAMESPACE_URL, f"proposer:sample:{sample_key}:{sample_item_key}")


INTERNAL_KEYS = frozenset({"cost", "margin", "hourly_cost", "cost_snapshot", "internal", "margin_source"})
_DATA_KEYED = frozenset({"quantities", "hours_by_role", "hours_by_category"})  # their keys are tenant data


def _strip(value, data_keyed=False):
    if isinstance(value, dict):
        return {k: _strip(v, k in _DATA_KEYED) for k, v in value.items() if data_keyed or k not in INTERNAL_KEYS}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def public_projection(result: QuoteResult) -> dict:
    """The customer-facing view: no cost, margin, workload cost, cost snapshot or internal economics. Issues stay.

    Its content_hash covers the projected payload (result_hash of what the caller sees, without content_hash), never
    the full internal result: a hash of the full result would let a caller who knows the prices and picks the
    quantities guess an internal unit cost offline. The full QuoteResult.content_hash is unchanged.
    """
    public = _strip(result.model_dump(mode="json"))
    public["content_hash"] = result_hash(public)
    return public


def result_hash(result_without_hash: dict) -> str:
    """sha256 of the canonical JSON of ``model_dump(mode="json")``; a top-level content_hash is ignored."""
    payload = {k: v for k, v in result_without_hash.items() if k != "content_hash"}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
