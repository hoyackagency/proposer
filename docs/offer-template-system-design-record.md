# Offer Template System: design record for Plan 1

**Date:** 2026-12-05
**Amends:** `2026-12-05-proposer-offer-template-system-spec.md` (the owner's specification, saved byte-exact from Drive)
**Basis:** read-only source audit of Proposer `origin/main` at `c874817` (Alembic head `0029`), Northstar front end `origin/main` at `1930279`, and Updraft's use of the Proposer API. The eight audit maps, with file and line evidence, are in `docs/superpowers/research/2026-12-05-offer-templates-audit/`.

The specification says of itself that it was written from older documentation and that the source must be inspected first. This record is that inspection's outcome. **Where the specification and the source disagree, the source wins and this record states the replacement.** The plan argues from both documents.

## 1. What the specification assumed and what the source has

| Specification premise | What the source has | Consequence |
|---|---|---|
| "Offer" is a new entity; `/offers` routes | An **offering** already exists: a `campaign` row with `kind='offering'`, addressed by immutable `offering_key`, with `/offerings` routes, `offering_item` rows mapping it to `catalog_item`, `proposal.offering_id`, four MCP tools, a front-end editor (shipped 2026-12-04) and an Updraft reader | The specification's Offer **is** the existing offering. No `/offers`, no `offer` table. |
| `catalog_item`, `quote_line` to be created | Both tables exist (revision 0019), with `quote_version` (hashed, numbered, frozen per proposal) | Extend, do not recreate. |
| Estimation and capacity-rate engines "not wired" | Wired end to end: engine runs, adoption, the **engine offer** (`proposal.engine_offer_json`), both writers, exports, review packet, front-end workbench | "offer" already means the engine offer. The software-development template (later plan) adapts these; it does not wire them. |
| REST is unauthenticated | Every `/api/v1` router requires a caller; organization scoping is applied to the request session by `app/core/tenancy.py` | Tenancy is a registration task per new table, not a prerequisite project. |
| Roles viewer / estimator / approver / admin | Only `viewer`, `member`, `owner` exist (defined in the shared spine, not in Proposer). Machine keys are `member` or `viewer`, never `owner`. | Map onto three roles (section 4). |
| "template" is free to use | `template_key` is the draft document template (`gov`); `proposal.proposal_template` is `default|gov`; `document_profile` has a value `software_development` | The new concept is named **commercial template** in code. |
| Feature flags exist | None exist in either repository | One deployment setting, `offer_templates_enabled` (section 6). |
| Money is Decimal with ISO currency | Decimal `Numeric(14,2)` only in the four quote tables; everything else float; no currency column | New code is Decimal throughout and carries a currency string; legacy float code is not touched. |
| Structured errors, idempotency keys, optimistic concurrency are conventions | None is a convention on tenant routes | Defined here for the new routes only (section 5). |
| Thunderstaff subscription must keep working (AC-18) | Owner decision 2026-12-05: **Thunderstaff is deprecated** ("it's just AI Consulting now"); retire it | AC-18 is amended: Thunderstaff is removed; campaigns, gov, planning, sources, exports and the standard `subscription` pricing method keep their behaviour. |

## 2. Naming (binding for all plan parts)

| Specification term | Name in code, routes and MCP | Notes |
|---|---|---|
| Offer | **offering** (existing) | UI copy may say "offer"; code never introduces `offer` as an identifier, because "engine offer" owns it. |
| Template | **commercial template**; Python package `app/offer_templates/`; route segment `offering-templates`; field name `commercial_template` | Never `template_key`, never `template`. |
| Template ID | `managed_services`, `software_development`, `consulting` | Only `managed_services` is registered in Plan 1. |
| Offer version | `offering_version` | |
| Sample offer | **sample offering**; `sample_key` | |
| Quote snapshot | Not in Plan 1. Later plan extends `quote_version`. | Plan 1's quote preview is not persisted. |
| Template activation | `offering_template_activation` | |
| Catalog cost revision | `catalog_cost_version` | Child of the existing `catalog_item`. |
| Labor role | `labor_role` | |

## 3. Plan series and what Plan 1 covers

The specification's five phases are too large for one plan. They become a series; each plan ends with software that works and is tested on its own.

| Plan | Contents | State |
|---|---|---|
| **1 (this plan)** | Part 0: retire Thunderstaff. Part A: commercial-template foundation (registry, shared pricing rules, offering lifecycle and immutable versions, activation, cost versions, labor roles, sample import, REST). Part B: Managed Services template (configuration, validation, workload, quote, risk, discovery schema, two samples). Part M: MCP tools, documentation, compatibility gate and rollout. Backend and MCP only, behind `offer_templates_enabled`. | Written now |
| 2 | Northstar front end: template library, sample import with preview, offering editor for templated offerings, test quote, cost and labor-role screens. Starts after `feat/onboarding-funnel` and `feat/billing-stripe` have merged (both re-pin the API document and edit the same files). | Roadmap |
| 3 | Software Development template: adapter over the existing engine runs and planning calculator; Greenfield and Brownfield samples. | Roadmap |
| 4 | Consulting template: roles, blocks, retainers, fixed deliverables; AI Governance and General Consulting samples. | Roadmap |
| 5 | Proposal integration: pin a proposal to an offering version, structured discovery, persisted immutable quote (extends `quote_version`), approval record, writer path with no model-written prices, review packet, export check, MSA and schedule projections. | Roadmap |
| Later | Drop the inert `campaign.thunderstaff_defaults_json` column; role-filter `unit_cost` on existing catalog and quote reads; CSV catalog import; organization-wide unit and classification tables. | Roadmap |

Deferred from Plan 1 and why: anything that adds a column to `proposal` or `campaign` (a new column changes the byte-pinned writer prompt and the review packet hash unless excluded in two places), anything in the writer, and the front end.

## 4. Decisions taken (owner may overrule; defaults are what the plan implements)

1. **One offering concept.** Templated offerings are existing offerings plus a companion row. Legacy offerings (no companion row) keep working unchanged and have no commercial template.
2. **Roles.**
   - `viewer`: reads the template library and published offering versions' customer-facing content.
   - `member` (and organization-wide machine keys, so the MCP server): imports a sample, clones, edits a draft's commercial configuration, validates, previews a quote. Sees the customer-facing projection of a quote.
   - `owner`: publishes, archives, activates or disables a template, writes cost versions and labor roles.
   - Internal economics (resolved costs, labor cost, margins, break-even, simulation) are returned only when the existing `sees_internal_pricing(principal, request)` is true: sign-in off, an owner, or an organization-wide machine key. Simulation is refused (403) otherwise.
   - Publishing through MCP is not offered: machine keys cannot be owners, and the specification forbids implicit publishing by AI.
3. **Thunderstaff.** Code, seeder, tests and prompts are removed. The column `campaign.thunderstaff_defaults_json` stays in the model and schema, inert, because a dropped column would break rollback to the previous image (deploys migrate on start and roll back by image retag without a downgrade). Campaign rows still referenced by a proposal are kept and refused at write time; unreferenced seeded rows are deleted.
4. **Samples import as inactive drafts with no prices.** Imported offerings have `is_active = false` until published, so they do not appear in Updraft's offering list, the create-proposal picker or the campaigns list.
5. **Additive schema only** in Parts A and B: new tables, no change to existing columns.

## 5. Architecture (binding interfaces)

### 5.1 Package layout

```
backend/app/offer_templates/
  __init__.py            ENGINE_VERSION = "ot-1"
  contracts.py           Issue, ValidationResult, QuantityInput, QuoteRequest, CostEntry, CostSnapshot,
                         WorkloadLine, WorkloadResult, PricedLine, QuoteTotals, InternalEconomics,
                         QuoteResult, Scenario, ScenarioResult, RiskResult, SampleOffering,
                         OfferTemplate (Protocol), public_projection(), result_hash()
  registry.py            register(), get_template(), list_templates(), UnknownTemplate
  shared/
    rounding.py          round_money(), RoundingPolicy
    margins.py           price_from_margin(), price_from_markup(), margin_of(), blended_margin()
    tiers.py             Tier, volume_price(), graduated_price(), apply_minimum_units()
    quantities.py        resolve_quantity(), UnknownQuantity
    dependencies.py      validate_graph()
    commitments.py       SupplierTerms, commitment_exposure()
    adjustments.py       apply_discount(), apply_surcharge(), amortize(), prorate()
  managed_services/
    template.py          ManagedServicesTemplate (registered at import)
    config.py            ManagedServicesConfig and its parts
    validation.py        validate_config()
    workload.py          estimate_workload()
    quote.py             calculate_quote()
    risk.py              evaluate_risk()
    discovery.py         discovery_schema()
    samples/managed_it.json, managed_devops.json
backend/app/models/offer_template.py   the five new tables
backend/app/schemas/offer_template.py  REST request and response models
backend/app/services/offer_templates/  lifecycle.py, costs.py, labor_roles.py, samples.py, quoting.py
backend/app/api/routes/offering_templates.py, labor_roles.py; additions to offerings.py and catalog.py
mcp-server/proposer_mcp/tools/offer_templates.py
```

Everything under `app/offer_templates/` is pure: no database, no settings, no clock. Database work lives in `app/services/offer_templates/`. The package is added to the float-literal guard (`FLOAT_GUARD_ROOTS` in `backend/tests/test_estimation_registry.py`).

### 5.2 Money

`app/services/pricing/money.py` gains two Decimal functions beside the existing float ones (which are not changed): `to_decimal(value: float | int | str | Decimal) -> Decimal` (through `str`) and `round_cents(value: Decimal) -> Decimal` (half-up, two places). All new code uses Decimal; margins and markups are Decimal fractions (`Decimal("0.5")` is 50%); percentages shown to people are the fraction times 100 rounded half-up to two places. A configuration has one `currency` (default `"USD"`); a cost in another currency is a validation error (`mixed_currency`); there is no conversion.

### 5.3 Contracts (`app/offer_templates/contracts.py`)

All models extend the repository's `StrictModel` (`extra="forbid"`).

```python
Severity = Literal["error", "warning", "approval_required", "info"]

class Issue(StrictModel):
    path: str            # JSON-pointer-like, e.g. "components/2/price/margin"
    code: str            # snake_case, stable
    severity: Severity
    message: str
    remediation: str = ""

class ValidationResult(StrictModel):
    issues: list[Issue] = []
    # ok: no issue of severity "error"

class QuantityInput(StrictModel):
    value: Decimal | None = None      # None means unknown, which is not zero
    source: Literal["confirmed", "inventory", "derived", "estimated", "unknown"] = "unknown"
    low: Decimal | None = None
    high: Decimal | None = None

class QuoteRequest(StrictModel):
    quantities: dict[str, QuantityInput] = {}
    selected_optional: list[str] = []          # component keys
    mode: Literal["firm", "indicative"] = "indicative"
    as_of: date | None = None                  # cost resolution date; None means today, resolved by the service
    discount_percent: Decimal = Decimal(0)
    term_months: int | None = None

class CostEntry(StrictModel):
    allocation_key: str
    unit_cost: Decimal | None                  # None means missing
    currency: str
    source: Literal["cost_version", "catalog_item", "labor_role", "config"]
    ref_id: str | None = None
    effective_from: date | None = None
    stale: bool = False
    replayable: bool = True                    # False when read from the mutable catalog_item.unit_cost

class CostSnapshot(StrictModel):
    as_of: date
    entries: dict[str, CostEntry]              # keyed by allocation_key ("role:<key>" for labor roles)

class WorkloadLine(StrictModel):
    activity_key: str; role_key: str; category: str; cadence: Literal["monthly", "one_time"]
    hours: Decimal; hourly_cost: Decimal | None; cost: Decimal | None; covered_by: str

class WorkloadResult(StrictModel):
    lines: list[WorkloadLine]
    monthly_hours: Decimal; one_time_hours: Decimal
    hours_by_role: dict[str, Decimal]; hours_by_category: dict[str, Decimal]

class PricedLine(StrictModel):
    key: str; name: str; category: str
    billing: Literal["recurring_monthly", "one_time", "usage"]
    quantity: Decimal; unit: str; unit_price: Decimal; amount: Decimal
    optional: bool; selected: bool; included_in: str | None
    cost: Decimal | None; margin: Decimal | None        # internal

class QuoteTotals(StrictModel):
    recurring_monthly: Decimal; one_time: Decimal; usage_estimate_monthly: Decimal
    term_months: int | None; contract_value: Decimal | None; first_year_value: Decimal

class InternalEconomics(StrictModel):
    recurring_monthly_cost: Decimal; one_time_cost: Decimal
    margin_by_category: dict[str, Decimal | None]
    blended_margin: Decimal | None
    break_even_monthly_labor_hours: Decimal | None
    commitment_exposure: Decimal

class QuoteResult(StrictModel):
    commercial_template: str; template_version: str; engine_version: str; currency: str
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

class Scenario(StrictModel):
    name: str
    monthly_labor_hours: Decimal | None = None          # replaces the estimate
    labor_hours_multiplier: Decimal | None = None
    quantities: dict[str, QuantityInput] = {}
    discount_percent: Decimal | None = None

class ScenarioResult(StrictModel):
    name: str; recurring_monthly_revenue: Decimal; recurring_monthly_cost: Decimal
    blended_margin: Decimal | None; issues: list[Issue]

class RiskResult(StrictModel):
    scenarios: list[ScenarioResult]
    break_even_monthly_labor_hours: Decimal | None
    issues: list[Issue]

class SampleOffering(StrictModel):
    sample_key: str; commercial_template: str; template_version: str
    name: str; description: str
    offering: dict            # name, description, deliverables, exclusions for the campaign row
    catalog: list[dict]       # catalog entries to create or map: sample_item_key, name, kind, unit, billing, sku
    config: dict              # template configuration with every tenant number left null

class OfferTemplate(Protocol):
    key: str; version: str; name: str; description: str; estimation_model: str
    def configuration_schema(self) -> dict: ...
    def parse_config(self, raw: dict) -> BaseModel: ...                     # raises pydantic.ValidationError
    def discovery_schema(self, config, selected_optional: list[str]) -> dict: ...
    def validate_offer(self, config, costs: CostSnapshot) -> ValidationResult: ...
    def estimate_workload(self, request: QuoteRequest, config, costs: CostSnapshot) -> WorkloadResult: ...
    def calculate_quote(self, request: QuoteRequest, config, costs: CostSnapshot) -> QuoteResult: ...
    def evaluate_risk(self, quote: QuoteResult, request: QuoteRequest, config, costs: CostSnapshot,
                      scenarios: list[Scenario]) -> RiskResult: ...
    def samples(self) -> list[SampleOffering]: ...
    def cost_keys(self, config) -> list[CostRef]: ...                       # what the service must resolve

def public_projection(result: QuoteResult) -> dict: ...   # no cost, margin, workload cost, cost_snapshot, internal
def result_hash(result_without_hash: dict) -> str: ...    # sha256 of canonical JSON, same canonical form as quote_version
```

`CostRef` is `(allocation_key: str, kind: Literal["catalog_item", "labor_role", "config"], ref: str | None)`. Calculators never read the database; the service resolves `cost_keys()` into a `CostSnapshot` and passes it in. `calculate_quote` is a pure function of `(request, config, costs)`; the same three inputs give the same `content_hash`.

Rule order inside `calculate_quote` (specification section 5): normalize quantities, resolve dependencies and allowances, resolve cost and workload, base prices, discounts and surcharges, floors, rounding, recompute actual margin, validate.

### 5.4 Managed Services configuration (`managed_services/config.py`)

```python
class Driver(StrictModel):
    key: str; label: str; unit: str
    classification: Literal["user", "endpoint", "server", "network", "site", "license", "resource", "usage", "custom"]
    required: bool = True

# quantity rules, discriminated on "kind"
DriverQuantity   {"kind": "driver", "driver": str, "multiplier": Decimal = 1}
ExcessQuantity   {"kind": "excess", "driver": str, "allowance_driver": str, "allowance_per_unit": Decimal}
                 # max(0, q[driver] - q[allowance_driver] * allowance_per_unit)
FixedQuantity    {"kind": "fixed", "quantity": Decimal}

# price policies, discriminated on "kind"; every number may be None in a draft
FixedRate        {"kind": "fixed_rate", "unit_price": Decimal | None, "tiers": list[Tier] = [],
                  "tier_mode": Literal["volume", "graduated"] = "volume", "minimum_units": Decimal | None = None}
FixedAmount      {"kind": "fixed_amount", "amount": Decimal | None}
TargetMargin     {"kind": "target_margin", "margin": Decimal | None}
Markup           {"kind": "markup", "markup": Decimal | None}
PassThrough      {"kind": "pass_through"}
Included         {"kind": "included", "in_component": str}      # "package" or a component key
CustomerProvided {"kind": "customer_provided"}

# cost sources, discriminated on "kind"
CatalogCost      {"kind": "catalog", "catalog_item_id": UUID}
FixedCost        {"kind": "fixed", "unit_cost": Decimal | None}
PooledCost       {"kind": "pooled", "monthly_cost": Decimal | None, "denominator": Decimal | None}
NoCost           {"kind": "none"}

class Component(StrictModel):
    key: str; name: str
    category: Literal["end_user_support", "endpoints", "infrastructure", "networking", "office_equipment",
                      "productivity", "management_protection", "data_protection", "telecom",
                      "it_operations", "transition", "devops", "custom"]
    quantity: DriverQuantity | ExcessQuantity | FixedQuantity
    unit: str = "each"
    billing: Literal["recurring_monthly", "one_time", "usage"] = "recurring_monthly"
    price: FixedRate | FixedAmount | TargetMargin | Markup | PassThrough | Included | CustomerProvided
    cost: CatalogCost | FixedCost | PooledCost | NoCost = NoCost
    allocation_key: str | None = None          # defaults to the component key; two components may not share one
    requirement: Literal["required", "optional"] = "required"
    depends_on: list[str] = []; excludes: list[str] = []
    supplier: SupplierTerms | None = None

# labor methods, discriminated on "kind"
FixedHours   {"kind": "fixed_hours", "hours": Decimal | None}
PerUnit      {"kind": "per_unit", "driver": str, "hours_per_unit": Decimal | None}
TicketRate   {"kind": "ticket_rate", "driver": str, "tickets_per_unit": Decimal | None, "minutes_per_ticket": Decimal | None}
Scheduled    {"kind": "scheduled", "occurrences": Decimal | None, "hours_each": Decimal | None}
AllocatedFte {"kind": "allocated_fte", "fte": Decimal | None, "hours_per_fte": Decimal | None}

class LaborActivity(StrictModel):
    key: str; name: str
    category: Literal["reactive", "proactive", "strategic", "onsite", "on_call", "onboarding"]
    cadence: Literal["monthly", "one_time"] = "monthly"
    role_key: str
    method: FixedHours | PerUnit | TicketRate | Scheduled | AllocatedFte
    covered_by: str = "package"                # "package" or a component key
    requires_component: str | None = None      # counted only when that component is in the quote

class UnitRate(StrictModel): driver: str; unit_price: Decimal | None
class PackagePricing(StrictModel):
    name: str = "Managed services"
    price: TargetMargin | Markup | FixedAmount | UnitRates     # UnitRates {"kind": "unit_rates", "rates": list[UnitRate]}
    minimum_monthly_revenue: Decimal | None = None

class Policies(StrictModel):
    margin_floor: Decimal | None = None
    missing_cost: Literal["warn", "block"] = "block"
    stale_cost_days: int | None = None
    commitment_exposure: Literal["warn", "block"] = "warn"
    max_discount_percent: Decimal | None = None
    rounding: Literal["cents", "whole"] = "cents"

class ServiceTerms(StrictModel):
    customer_term_months: int | None = None
    customer_billing: Literal["monthly", "annual_prepaid"] = "monthly"
    customer_can_reduce_quantities: bool = True
    service_window: str = ""; response_objective: str = ""; restoration_objective: str = ""
    exclusions: list[str] = []

class ManagedServicesConfig(StrictModel):
    commercial_template: Literal["managed_services"] = "managed_services"
    currency: str = "USD"
    drivers: list[Driver] = []
    components: list[Component] = []
    activities: list[LaborActivity] = []
    package: PackagePricing | None = None
    policies: Policies = Policies()
    terms: ServiceTerms = ServiceTerms()
```

`SupplierTerms` (in `shared/commitments.py`): `term_months: int | None`, `billing: Literal["monthly", "annual_prepaid", "annual_billed_monthly"] = "monthly"`, `minimum_quantity: Decimal | None`, `reducible: bool = True`.

The package: every component whose price is `Included(in_component="package")` and every activity `covered_by="package"` rolls its cost into the package cost; the package line's price comes from `package.price`. Components with their own price policy are separate lines. A component `Included` in another component adds its cost to that component and is shown with amount 0. Internal cost is always recorded, even where the customer charge is 0.

### 5.5 Persistence (`app/models/offer_template.py`)

All ids are UUID. Every table has its own nullable `organization_id` (no foreign key, as elsewhere) and is registered in **both** tuples in `app/core/tenancy.py` (the `with_loader_criteria` list in `scope()` and `roots` in `_stamp_and_check`). Timestamps are timezone-aware. JSON is text in `*_json` columns. Money is `Numeric(14, 4)` for unit costs and `Numeric(14, 2)` for hourly cost.

| Table | Columns | Rules |
|---|---|---|
| `offering_template_activation` | `id`, `organization_id`, `commercial_template`, `enabled` bool, `created_at`, `updated_at` | Unique `(organization_id, commercial_template)` plus the partial local-unique twin. |
| `offering_commercial` | `id`, `organization_id`, `offering_id` (FK `campaign.id`, `RESTRICT`, unique), `commercial_template`, `template_version`, `status` (`draft`, `published`, `archived`), `config_json`, `revision` int (starts 1), `sample_key` nullable, `import_key` nullable, `created_at`, `updated_at` | One per offering. Unique `(organization_id, import_key)` plus local twin. |
| `offering_version` | `id`, `organization_id`, `offering_id` (FK `campaign.id`, `RESTRICT`), `number` int, `commercial_template`, `template_version`, `content_json`, `content_hash`, `published_at`, `published_by` nullable str | Unique `(offering_id, number)`. Immutable: `before_update` and `before_delete` listeners raise, following `app/models/engine_run.py`. |
| `catalog_cost_version` | `id`, `organization_id`, `catalog_item_id` (FK `catalog_item.id`, `CASCADE`), `unit_cost` Numeric(14,4), `currency`, `effective_from` date, `effective_to` date nullable, `supplier_json`, `note`, `created_at`, `created_by` nullable | Append-only: same immutability listeners. |
| `labor_role` | `id`, `organization_id`, `key`, `name`, `hourly_cost` Numeric(14,2) nullable, `annual_loaded_cost` nullable, `annual_paid_hours` nullable, `productive_utilization` Numeric(5,4) nullable, `bill_rate` nullable, `active` bool, `created_at`, `updated_at` | Unique `(organization_id, key)` plus local twin. Effective hourly cost is `hourly_cost`, else `annual_loaded_cost / (annual_paid_hours * productive_utilization)`. |

`RESTRICT` on the two offering children means a campaign that has a commercial row or a published version cannot be deleted through `DELETE /campaigns/{id}`; that route answers 409 for such a row.

One revision file, `NNNN_offer_templates_foundation.py`, creates all five tables. Its number is the head of `origin/main` plus one at branch time (0030 today; 0032 if pull request 13 and the billing branch merge first). A second revision in Part 0 is data only.

**Version content** (`content_json`): canonical JSON, same form as `quote_version` (`json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`), of `{offering: {key, name, description, deliverables, exclusions, default_pricing_method}, profile, items: [catalog snapshots without unit_cost], commercial_template, template_version, config}`. Publishing unchanged content returns the latest existing version.

### 5.6 Lifecycle

`draft` → `published` → `archived`. The campaign row and `offering_commercial.config_json` are always the working copy; publishing snapshots it. Editing after publishing changes only the working copy (`has_unpublished_changes` is true when the working copy's hash differs from the latest version's). The shipped offering editor and its full-profile `PATCH /offerings/{key}` keep working unchanged. Publishing sets `campaign.is_active = true`; archiving sets it false and never deletes. Publishing requires a configuration with no `error` issues.

### 5.7 Cost resolution (`app/services/offer_templates/costs.py`)

`resolve_costs(session, refs: list[CostRef], as_of: date, stale_days: int | None) -> CostSnapshot`. For a catalog item: the `catalog_cost_version` with the greatest `effective_from <= as_of` and (`effective_to` is null or `>= as_of`); if none, the item's `unit_cost` with `source="catalog_item"`, `replayable=False`; if that is null, `unit_cost=None`. For a labor role: the role's effective hourly cost under key `role:<key>`.

## 6. REST surface

All under `/api/v1`. Every new route depends on `require_offer_templates`, which answers 404 `{"detail": "Offer templates are not enabled.", "code": "offer_templates_disabled"}` when `settings.offer_templates_enabled` is false. The setting is `offer_templates_enabled: bool = False` in `app/core/config.py`, environment variable `OFFER_TEMPLATES_ENABLED`, and must also be listed in `docker-compose.override.yml`, because the live override replaces the backend's environment list.

| Method and path | Role | Purpose |
|---|---|---|
| GET `/offering-templates` | viewer | Library: key, name, description, estimation model, version, sample keys, `enabled` for this organization |
| GET `/offering-templates/{commercial_template}` | viewer | Details plus `configuration_schema` |
| PUT `/offering-templates/{commercial_template}/activation` | owner | `{enabled}` |
| GET `/offering-templates/{commercial_template}/samples` | viewer | Sample offerings |
| POST `/offerings/import-sample` | member | `{sample_key, offering_key, name?, import_key, catalog_mapping?, dry_run?}`; 201 with the draft, 200 when `import_key` already imported, 200 preview when `dry_run` |
| POST `/offerings/{key}/clone` | member | `{offering_key, name}` |
| GET `/offerings/{key}/commercial` | member | Working configuration, status, revision, `has_unpublished_changes` |
| PUT `/offerings/{key}/commercial` | member | `{config, expected_revision}`; 409 `stale_revision` with `current` |
| POST `/offerings/{key}/commercial/validate` | member | `ValidationResult` (200) |
| GET `/offerings/{key}/versions`, GET `/offerings/{key}/versions/{number}` | viewer | Published versions |
| POST `/offerings/{key}/versions` | owner | Publish |
| POST `/offerings/{key}/archive` | owner | Archive |
| GET `/offerings/{key}/discovery-schema` | viewer | `?version=`, `?selected=` |
| POST `/offerings/{key}/quote-preview` | member | `QuoteRequest` plus `version: int | None`; never writes |
| POST `/offerings/{key}/simulate` | member, and `sees_internal_pricing` | `QuoteRequest`, `version`, `scenarios` |
| GET, POST `/catalog/items/{item_id}/cost-versions` | viewer (costs only when `sees_internal_pricing`), owner | Cost versions |
| GET, POST, PATCH `/labor-roles`, `/labor-roles/{role_id}` | viewer (costs only when `sees_internal_pricing`), owner | Labor roles |

Role mechanics in `app/core/auth.py`: the owner-prefix tuple gains `offering-templates` and `labor-roles`. A new constant `MEMBER_OFFERING_WRITES` lists the `(method, route template)` pairs under `/offerings` that a member may call (import-sample, clone, PUT commercial, validate, quote-preview, simulate); `require_caller` skips the owner upgrade for them, using `request.scope["route"].path` as it already does for `UPDRAFT_WRITES`. A `Member` dependency refuses viewers on `GET /offerings/{key}/commercial`.

Conventions for these routes: another organization's row is 404; refusals are `{"detail": str, "code": str}`; validation outcomes are 200 bodies carrying `issues`; idempotency is the body field `import_key`; optimistic concurrency is the body field `expected_revision`. Headers are not used for either, because the MCP client cannot send custom headers. FastAPI's default operation ids (from function names) are kept.

A quote preview or simulation response is `public_projection(result)` for callers without `sees_internal_pricing`, and the full `QuoteResult` for callers with it.

## 7. MCP surface

Fifteen tools in `mcp-server/proposer_mcp/tools/offer_templates.py`, thin proxies: `list_offering_templates`, `get_offering_template`, `list_sample_offerings`, `import_sample_offering`, `clone_offering`, `get_offering_commercial`, `update_offering_commercial`, `validate_offering`, `list_offering_versions`, `get_offering_version`, `get_offering_discovery_requirements`, `calculate_offering_price`, `simulate_offering_margin`, `list_labor_roles`, `list_catalog_cost_versions`. No publish, archive, activation or cost-writing tool. The pinned tool count rises from 123 to 138.

## 8. Acceptance criteria in Plan 1

Covered: AC-01 (backend), AC-02, AC-03 (versions and replay of a preview by `as_of`), AC-04, AC-05, AC-06, AC-07, AC-08, AC-09 (quantities and discovery schema), AC-10 (detection as `approval_required`; the approval record is Plan 5), AC-11, AC-16 (new routes and tools), AC-17, AC-18 as amended, AC-19 (offering side: archived and disabled cannot be imported, cloned from or previewed as new; proposal side is Plan 5), AC-20 (cost side), AC-21, AC-22.
Not in Plan 1: AC-12, AC-13 (Plan 3), AC-14 (Plan 4), AC-15 (Plan 5), the browser flow for six samples (Plan 2).

## 9. Corrections after drafting (binding; these override sections 1 to 8 where they differ)

Drafting the plan against the source turned up places where sections 1 to 8 were wrong or silent. Each correction below was checked against the source.

### 9.1 Rollback and revision numbers

- **Rollback is not an image retag alone.** The backend runs `alembic upgrade head` at start (`backend/app/core/db.py`) and an image that does not contain the database's recorded revision fails to start ("Can't locate revision identified by ..."). To go back: with the new backend still running, turn `OFFER_TEMPLATES_ENABLED` off first (this alone removes the feature). If the image must go back, run `alembic downgrade <revision the old image ends at>` from the new image (or `alembic stamp <old revision>` when the new tables hold rows worth keeping), then retag. Decision 3's reason for keeping `campaign.thunderstaff_defaults_json` is restated: Plan 1 changes no existing column, so every downgrade is loss-free for existing data.
- **Revision numbers follow merge order.** Part 0's data revision is the head of `origin/main` plus one (0030 today). The foundation revision is the one after it (0031 today; 0033 and Part 0 at 0032 if pull request 13 and the billing branch merge first). The foundation branch is cut from `origin/main` only after Part 0 has merged; if Part 0 has not merged, it is cut from `origin/chore/retire-thunderstaff` and its pull request targets that branch. Two Alembic heads must never reach `main`.

### 9.2 Thunderstaff (replaces the last sentence of decision 3)

- Campaign rows whose variant is `thunderstaff_subscription` and that no proposal (`campaign_ids_json` or `offering_id`) and no `offering_item` references are deleted, seeded or not. The `thunderstaff_writer` agent config is deleted unless a retired campaign was kept in the same organization.
- Kept rows are refused at **three** write entries: the standard writer dispatch, the Gov writer's Thunderstaff branch, and pricing-section regeneration. Planning requests and Gov narrative-section regeneration on such a proposal stay allowed.
- Creating or updating a campaign with a retired variant is refused (422) by a before-validator that acts on dict input only; for offerings the refusal is at the route. A field validator would break reads of kept rows, because the read schemas inherit the create schemas.

### 9.3 Additions to the layout (section 5.1)

- `shared/__init__.py`: `RuleError(code, message)`. Calculators turn a `RuleError` into an `Issue` with `code = error.code`; a `RuleError` never escapes `calculate_quote`.
- `shared/rounding.py`: `divide()` and `CALC_CONTEXT`. `shared/margins.py`: `as_percent()`. `shared/quantities.py`: `excess_quantity()`. `shared/adjustments.py`: `apply_minimum_revenue()`.
- `contracts.py`: `CostRef` (a `NamedTuple`), `INTERNAL_KEYS`, `sample_item_placeholder(sample_key, sample_item_key) -> UUID`, `CostSnapshot.mixed_currency(currency) -> list[Issue]`.
- `registry.BUILTIN_MODULES`: the tuple of module paths imported on first lookup. Part B sets it to `("app.offer_templates.managed_services.template",)`; `app/offer_templates/__init__.py` is not edited for registration.
- `app/services/offer_templates/__init__.py`: `Refusal(status, detail, code, **extra)`; its exception handler and `require_offer_templates` live in `app/api/deps.py`.
- `backend/scripts/ceo_allow_offer_template_tools.py`: the Hermes allowlist script for the fifteen tools.
- `backend/tests/offer_template_fixtures.py`: the one stub template for tests (`STUB_KEY`, `StubConfig`, `StubTemplate`, fixture `stub_template`). Part A1 creates it with the behaviour Part A2's tests need. There is no `offer_template_stub.py`.
- **Part A1's signatures for `shared/` are authoritative.** Part B calls them as Part A1 defines them.

### 9.4 Contracts (section 5.3)

- `ValidationResult.ok` is a serialized computed field; the validate route returns `{"issues": [...], "ok": bool}`.
- `result_hash` ignores a top-level `content_hash`. Decimal scale is significant to the hash, so quotients go through `divide()` and displayed amounts through `round_money()`. `content_hash` is a hash of the result: the same inputs give the same hash; an input change that does not alter the result does not change it.
- `public_projection` keeps `issues`, so `Issue.message` and `Issue.remediation` never contain a cost or margin figure. It keeps the keys of the data-keyed maps `quantities`, `hours_by_role` and `hours_by_category`.
- Conventions: the package line has key and category `"package"`; the cost of usage lines is inside `recurring_monthly_cost`; blended margin, the margin floor and break-even are computed on recurring plus estimated usage revenue, one-time lines excluded.
- A sample configuration names a catalog entry with `catalog_item_id = sample_item_placeholder(sample_key, sample_item_key)`, which is `uuid5(NAMESPACE_URL, "proposer:sample:<sample_key>:<sample_item_key>")`, so a sample configuration parses as shipped. Import replaces each placeholder with the created or mapped item id.
- Sample catalog entries carry a neutral `sku` of the form `SAMPLE-<SAMPLE_ITEM_KEY in upper case>`, so a second import finds the first import's items and reports a conflict to map.
- A configuration's `currency` is normalised to upper case when parsed.

### 9.5 Persistence, lifecycle and costs (sections 5.5 to 5.7)

- The immutability precedent is two files: `before_update` in `app/models/engine_run.py`, `before_delete` in `app/models/org_settings.py`.
- **Activation guard.** `PATCH /offerings/{key}` and `PATCH /campaigns/{campaign_id}` answer 409 `offering_not_published` when they would set `is_active` true on an offering whose commercial row is not `published`. Nothing else about those routes changes, and the guard applies whatever the setting. Without it decision 4 can be bypassed, because the shipped editor always sends `is_active`.
- **Template activation default.** No `offering_template_activation` row means disabled. Only an owner can enable. Import, clone, publish and preview require the template to be enabled for the organization.
- Imported catalog items are written with `unit_price` 0, `unit_cost` null and `source` `"sample"` (the column is not nullable). The campaign row's legacy `default_billing_rate` is not a template price.
- `resolve_costs` yields no entry for kind `config`; the calculator itself adds `CostEntry(source="config")` for fixed and pooled costs. Costs read from `catalog_item.unit_cost` and from `labor_role` carry currency `"USD"`, because neither table has a currency column. Ties on `effective_from` are broken by the newest `created_at`.
- Replay limits, accepted for Plan 1 because previews are not persisted: labor role costs have no versions and are flagged `replayable = false`; a cost version entered later with an earlier `effective_from` changes an earlier replay. Plan 5 persists the cost snapshot with the quote.
- Archive is terminal in Plan 1. An archived offering cannot be cloned.
- A replayed `import_key` returns the existing draft even when the rest of the body differs.

### 9.6 Roles (replaces the wording of decision 2 where they differ)

- A signed-in member sees the customer projection of a quote. An organization-wide machine key is a member for writes and, by the existing `sees_internal_pricing`, sees internal economics.
- A viewer reading a published version gets `content.config = null`; members and above get the configuration.
- Publishing, archiving, activation and cost entry are done by an owner **through the API** until the Plan 2 screens ship.
- A member (and the MCP key) may create zero-priced catalog items through sample import, although `POST /catalog/items` stays owner-only.

### 9.7 REST and MCP (sections 6 and 7)

- `require_offer_templates` takes `Caller`, so a request without credentials gets 401 before the 404.
- `selected` on the discovery-schema route is a repeated query key and `version` an integer. The simulate body is flat: the `QuoteRequest` fields plus `version` and `scenarios`.
- Money on the new routes is Decimal serialized as JSON strings (existing catalog and quote routes use floats and are not changed).
- The MCP client relays only `detail` from a refusal, so the `detail` text of `invalid_config`, `offering_invalid`, `catalog_conflict` and `stale_revision` carries what the caller must fix (up to ten `<path>: <message>` lines; the conflicting sample item keys and existing item ids; the current revision number). `code` and `current` do not reach an MCP caller in Plan 1.
- MCP argument types match the backend: `import_key` matches `^[!-~]{1,255}$`; `discount_percent` accepts a number or an exact string.

### 9.8 What the setting does and does not protect (decision 4 and section 6)

- `OFFER_TEMPLATES_ENABLED` is deployment-wide. The per-organization switches are template activation and publishing.
- A **published** templated offering is an ordinary active offering: it appears in `GET /offerings`, in Updraft's offering drift report (`updraft-admin capability offerings-check` would report it and exit 1; bidding is not affected) and in the MCP options library, and a proposal bound to it is written by the legacy path until Plan 5.
- Therefore, in the organization Updraft runs in: the six offering keys Updraft binds to stay legacy offerings (no commercial row; `managed_devops` is also a sample key, so a sample is imported there under a different offering key), and no templated offering is published there until an Updraft change makes its drift check ignore keys outside its six. That Updraft change is a roadmap item, not part of Plan 1.
- Draft offerings are inactive, so they are absent from `GET /offerings` (active only by default) and from the create-proposal picker. `GET /campaigns` returns every campaign row including inactive drafts; that is existing behaviour and is not changed.

### 9.9 Acceptance criteria (section 8)

- AC-01: the third custom offering is a clone. Creating a blank templated offering (FT-04) has no route in Plan 1; Plan 2 adds it with the editor.
- AC-03: replay of a preview is exact for entries with `replayable = true`.
- AC-09: discovery covers quantity drivers only. The non-quantity discovery topics of specification 6.5 to 6.7 are Plan 5.

### 9.10 Smaller decisions (defaults; the owner may overrule)

- Supplier commitment exposure is the worst case: a month-to-month customer, or one who may reduce quantities, covers no months. Annual-prepaid supplier terms are never reducible.
- Amortization puts the rounding residue on the last installment.
- A negative markup is refused; reductions go through the discount. A discount applies to recurring and one-time lines, not to usage, pass-through, included or customer-provided lines.
- With `missing_cost = "warn"`, a missing cost is still an error where the price depends on it (target margin or markup).
- Unselected optional components are not listed in a quote.
- 24/7 coverage is detected from the free-text service window and requires an on-call activity.
- The Hermes ceo profile is allowed all fifteen tools.
- Commit steps name "the Co-Authored-By line of the executing session", not a fixed model.

### 9.11 Additions found in verification (binding)

Independent verification of each plan part, with reference implementations written from the plan text, added these.

- **`ExactDecimal`** (`contracts.py`): the type of every number a caller or tenant sends. It is a Decimal that is finite, plainly written, below 1,000,000,000,000 in magnitude and has at most 6 decimal places; a refusal is a validation error at the field. It types `QuantityInput.value/low/high`, `QuoteRequest.discount_percent`, the three numeric `Scenario` fields, `Tier.up_to/unit_price`, `SupplierTerms.minimum_quantity`, every number in the Managed Services configuration, and the cost-version and labor-role request bodies. `to_decimal` refuses values that are not finite or not exactly written with `ValueError`. Code never builds one of these models from a computed Decimal; computed quantities stay plain Decimals.
- **`number_out_of_range`**: the `RuleError` code for a value too large to round or divide. `apply_discount` refuses 100 percent and above (`discount_out_of_range`).
- **`backend/app/main.py`**: `_validation_error` makes non-finite floats JSON-safe at any depth of the echoed input, so a body carrying NaN beside a missing field answers 422, not 500.
- **Costs that cannot be resolved**: an inactive or missing labor role, and a catalog item the session cannot read or that was deleted, resolve to an entry with `unit_cost = null`; `resolve_costs` never raises for them. Deleting a catalog item removes its cost versions by database cascade; that is by design and bypasses the append-only listeners.
- **More refusal codes on the new routes**: 409 `publish_conflict` (a second publish of different content that loses the race), 409 `stored_config_invalid` (a stored configuration the template no longer accepts), 409 `offering_key_taken`, 422 `as_of_in_future`.
- **`as_of` cannot be after today.** The service, which has the clock, refuses it (422 `as_of_in_future`) on preview and simulate; the calculators never see a future date.
- **Commitment exposure probe.** `uncovered_commitment` is reported when `commitment_exposure(...)` is above zero for a probe quantity of `max(1, supplier.minimum_quantity or 1)`, so a supplier minimum is flagged only when the customer's terms do not cover it.
- **Unknown inputs to a line.** The inputs of a line are its quantity rule's drivers, the drivers of the activities it covers and, for the package, the driver of every unit rate and the quantity of every component rolled into it. A line with an unknown input is not priced; the state is `needs_input` whenever the package or a required component has no line for that reason, even if the unknown driver is not marked required.
- **A missing cost behind a pass-through price** is an error even under `missing_cost = "warn"`, as for target margin and markup.
- **The stub sample's catalog entry** uses sku `SAMPLE-WIDGET`, the shipped form.
- **Test environment.** On 2026-12-05 the host conda environment `proposer` lacks `northstar-auth` and `boto3`, so no backend test can be collected until they are installed (or a worktree-local environment is used). The MCP server's virtual environment must be built with Python 3.12 or newer; the host `python3` is 3.11.
- **Live state read on 2026-12-05.** The live backend's image and database end at revision 0028; revision 0029 on `main` is not deployed. The live compose project runs from `/home/hoyack/work/northstar/proposer` with the override file from `wt/release-proposer`, which is detached and does not move when `main` does. The first deploy of `main` therefore applies 0029, Part 0's revision and the foundation revision together, and a rollback target is always the revision read from the running system at deploy time, never a number assumed in the plan.

## 10. Plan 2 backend (2026-12-08)

Offering blueprints, the attach route and tenant categories, as implemented on `feat/offering-blueprints`. Where this section differs from the Plan 2 text (`docs/superpowers/plans/2026-12-08-offer-templates-plan-2-blueprints-and-front-end.md` in the workspace), this section is what the code does.

### 10.1 Decision and names (binding)

- **Calculators stay trusted shipped code; an industry template is data.** A *blueprint* is a saved starting point captured from a templated offering with every tenant number blanked. No free-form formulas.
- Table and model `offering_blueprint` / `OfferingBlueprint`; route segment `offering-blueprints`; field `blueprint_id`. UI copy says "template" for blueprints and samples and "pricing model" for a commercial template. Code never says bare `template` or `offer`.
- Revision `0035_offering_blueprint` (down revision 0034): the one table, indexes on `(organization_id, status)` and on `shared`. `organization_id` and `source_offering_key` have no foreign key (a blueprint outlives its offering).

### 10.2 Categories (B1)

`Driver.classification`, `Component.category` and `LaborActivity.category` are slugs `^[a-z][a-z0-9_]{0,39}$`; the former literals are schema `examples`. `Component.category` refuses `package`. Only `on_call` has meaning. `TEMPLATE_VERSION` stays `1.0.0`; the template name is "Managed and recurring services".

### 10.3 Attach (B2)

`POST /offerings/{key}/commercial` `{commercial_template}`: owner only (not in `MEMBER_OFFERING_WRITES`), 201 `OfferingCommercialRead`, a `draft` at revision 1 with `parse_config({})`. Refusals: 404 `offering_not_found`, 404 `unknown_commercial_template`, 409 `commercial_template_disabled`, 409 `offering_already_templated`, 409 `offering_active`. The attach and an activation (`PATCH /offerings/{key}` or `PATCH /campaigns/{id}` with `is_active` true) each take the campaign's row lock (`SELECT ... FOR UPDATE`) before their checks and hold it to their commit, and the attach reads `is_active` again under it, so two at the same moment cannot leave an active offering with a draft commercial row. SQLite has no row locks; the unit suite proves the second read and the order, not the waiting.

### 10.4 `blank_config` (B3)

`OfferTemplate.blank_config(config) -> dict` unsets every tenant number (prices, margins, markups, amounts, costs, labor hours and rates, package numbers, minimum revenue, policy floors and limits, `stale_cost_days`, `minimum_units`, `customer_term_months`), empties `tiers` and removes `supplier`; structure stays, and the result parses. Every optional number is found by its annotation, a whole number (the customer's term in months, the stale-cost limit in days) as well as an exact decimal; a required one (a quantity rule's multiplier, allowance or fixed quantity) is structure.

### 10.5 Routes and roles (B5)

| Method and path | Role | Behaviour |
|---|---|---|
| `GET /offering-blueprints` | viewer | Own and shared active rows; `include_archived` (own only), `commercial_template`. Row: id, name, description, industry, commercial_template, template_version, shared, `mine`, status, `summary` (drivers, components, activities, catalog), created_at, updated_at. No content. |
| `GET /offering-blueprints/{blueprint_id}` | viewer | The row plus `content` (`offering`, `catalog`, `config`). |
| `POST /offering-blueprints` | owner | `{offering_key, name, description?, industry?, version?}`; captures the working copy or published `version`; 201. |
| `PATCH /offering-blueprints/{blueprint_id}` | owner of the owning organization | `name`, `description`, `industry`, `shared`, `status` (`active` or `archived`). |

- `POST` and `PATCH` carry the `Owner` dependency, and `offering-blueprints` is in the owner-prefix tuple of `require_caller`: a member or viewer gets 403 `insufficient_role`, a machine key 403 `machine_key_read_only`.
- `shared = true` needs an owner whose organization's kind is `internal`, else 403 `internal_workspace_required`; with sign-in off it is allowed.
- **Deviations:** an archived blueprint can be restored (`status = "active"`); an unknown, private, unshared-elsewhere or archived-elsewhere blueprint is 404 `blueprint_not_found`. There is no delete.
- Limits: name 1 to 200, description up to 2000, industry up to 80 characters. An offering whose stored configuration no longer parses is 409 `stored_config_invalid`; a blank configuration that does not parse is 409 `blueprint_invalid`.

### 10.6 Tenancy rule (B4)

The blueprint is a root for stamping and for the write check, and is not in `OFFER_TEMPLATE_MODELS`. Read criterion: `organization_id == org OR (shared AND status == 'active')`. Write criterion (ORM bulk update and delete, and the flush check): `organization_id == org` only. `scripts/assign_organization.py --campaigns` gives a blueprint saved without an organization the organization, as it does the other commercial-template rows.

### 10.7 What a blueprint stores

The `SampleOffering` shape: `offering` (name, description, deliverables, exclusions), `config` (the blanked configuration, each catalog reference replaced by `sample_item_placeholder("blueprint:<id>", sample_item_key)`), `catalog` (`sample_item_key`, name, kind, unit, billing, sku, and `source_item_id`). `source_item_id` is stored and returned by no read (`BlueprintCatalogEntry` has no such field). No price, cost, `unit_cost` or supplier term is stored. A referenced item that is gone becomes a `none` cost.

### 10.8 Import (B6)

`SampleImportRequest` takes exactly one of `sample_key` or `blueprint_id` (422). A blueprint resolves to the same `(template, SampleOffering)` pair and runs the sample import: template enabled for the importer, `import_key` replay, `dry_run`. `OfferingCommercial.sample_key` stores `blueprint:<id>`. Refusals: 409 `blueprint_archived`, 409 `commercial_template_unavailable` (stored `template_version` not the registered one), 404 `blueprint_not_found`. **Deviation:** a caller's `catalog_mapping` wins; without one, an entry whose `source_item_id` the importing session can read is `mapped` to it; otherwise the sku rule (`create` or `conflict`).

### 10.9 MCP (B7)

Seventeen tools (140 registered in all): the fifteen of section 7 plus `list_offering_blueprints` and `get_offering_blueprint`; `import_sample_offering` takes exactly one of `sample_key` or `blueprint_id`. No tool saves, renames, shares or archives a blueprint. `backend/scripts/ceo_allow_offer_template_tools.py` allows all seventeen and adds only the missing two to a profile that has the fifteen.
