from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.offer_templates.contracts import ExactDecimal, QuoteRequest, Scenario
from app.offer_templates.shared.commitments import SupplierTerms
from app.schemas.gov import StrictModel
from app.schemas.offering import OFFERING_KEY_PATTERN

INTEGER_MAX = 2_147_483_647  # the largest value an INTEGER column holds; a larger bound value is a 500 on SQLite and Postgres


class ActivationWrite(StrictModel):
    enabled: bool


class OfferingTemplateRead(StrictModel):
    key: str
    name: str
    description: str
    estimation_model: str
    version: str
    sample_keys: list[str]
    enabled: bool


class OfferingTemplateDetail(OfferingTemplateRead):
    configuration_schema: dict


Money2 = Annotated[ExactDecimal, Field(ge=0, max_digits=14, decimal_places=2)]
Hours2 = Annotated[ExactDecimal, Field(ge=0, max_digits=8, decimal_places=2)]
Fraction4 = Annotated[ExactDecimal, Field(gt=0, le=1, max_digits=5, decimal_places=4)]


class _LaborRoleFields(StrictModel):
    name: str
    hourly_cost: Money2 | None = None
    annual_loaded_cost: Money2 | None = None
    bill_rate: Money2 | None = None
    annual_paid_hours: Hours2 | None = None
    productive_utilization: Fraction4 | None = None
    active: bool = True


class LaborRoleCreate(_LaborRoleFields):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")


class LaborRoleUpdate(StrictModel):
    name: str | None = None
    hourly_cost: Money2 | None = None
    annual_loaded_cost: Money2 | None = None
    bill_rate: Money2 | None = None
    annual_paid_hours: Hours2 | None = None
    productive_utilization: Fraction4 | None = None
    active: bool | None = None

    @model_validator(mode="after")
    def _not_null(self):
        for name in ("name", "active"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class LaborRoleRead(StrictModel):
    id: UUID
    key: str
    name: str
    hourly_cost: Decimal | None
    annual_loaded_cost: Decimal | None
    bill_rate: Decimal | None
    annual_paid_hours: Decimal | None
    productive_utilization: Decimal | None
    effective_hourly_cost: Decimal | None
    active: bool
    created_at: datetime
    updated_at: datetime


Cost4 = Annotated[ExactDecimal, Field(ge=0, max_digits=14, decimal_places=4)]


class CostVersionCreate(StrictModel):
    unit_cost: Cost4
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    effective_from: date
    effective_to: date | None = None
    supplier: SupplierTerms | None = None
    note: str = ""


class CostVersionRead(StrictModel):
    id: UUID
    catalog_item_id: UUID
    unit_cost: Decimal | None
    currency: str
    effective_from: date
    effective_to: date | None
    supplier: dict | None
    note: str
    created_at: datetime
    created_by: str | None


class CommercialAttach(StrictModel):
    commercial_template: str = Field(min_length=1, max_length=64)


class CommercialWrite(StrictModel):
    config: dict
    expected_revision: int = Field(ge=1, le=INTEGER_MAX - 1)  # the write stores expected_revision + 1


class OfferingCommercialRead(StrictModel):
    offering_key: str
    offering_id: UUID
    name: str
    commercial_template: str
    template_version: str
    status: str
    revision: int
    config: dict
    sample_key: str | None
    has_unpublished_changes: bool
    latest_version: int | None
    is_active: bool
    updated_at: datetime


class OfferingVersionSummary(StrictModel):
    number: int
    commercial_template: str
    template_version: str
    content_hash: str
    published_at: datetime
    published_by: str | None


class OfferingVersionRead(OfferingVersionSummary):
    content: dict


class BlueprintSummary(StrictModel):
    drivers: int
    components: int
    activities: int
    catalog: int
    counts: dict[str, int] = {}  # what the template's config_summary counted; the three fields above read from it


class BlueprintCatalogEntry(StrictModel):
    """A catalog entry of a blueprint as any reader sees it. The item it was captured from is stored and never read."""
    sample_item_key: str
    name: str
    kind: str
    unit: str
    billing: str
    sku: str | None


class BlueprintOffering(StrictModel):
    name: str
    description: str
    deliverables: list
    exclusions: list


class BlueprintContent(StrictModel):
    offering: BlueprintOffering
    catalog: list[BlueprintCatalogEntry]
    config: dict


class OfferingBlueprintRead(StrictModel):
    id: UUID
    name: str
    description: str
    industry: str
    commercial_template: str
    template_version: str
    shared: bool
    mine: bool
    status: str
    summary: BlueprintSummary
    created_at: datetime
    updated_at: datetime


class OfferingBlueprintDetail(OfferingBlueprintRead):
    content: BlueprintContent


BlueprintName = Annotated[str, Field(min_length=1, max_length=200)]
BlueprintDescription = Annotated[str, Field(max_length=2000)]
BlueprintIndustry = Annotated[str, Field(max_length=80)]


class OfferingBlueprintCreate(StrictModel):
    offering_key: str = Field(min_length=1, max_length=255)
    name: BlueprintName
    description: BlueprintDescription = ""
    industry: BlueprintIndustry = ""
    version: int | None = Field(default=None, ge=1, le=INTEGER_MAX)


class OfferingBlueprintUpdate(StrictModel):
    name: BlueprintName | None = None
    description: BlueprintDescription | None = None
    industry: BlueprintIndustry | None = None
    shared: bool | None = None
    status: Literal["active", "archived"] | None = None

    @model_validator(mode="after")
    def _not_null(self):
        for name in self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class SampleImportRequest(StrictModel):
    """What to import as an inactive draft: a shipped sample (``sample_key``) or a saved blueprint (``blueprint_id``)."""
    sample_key: str | None = None
    blueprint_id: UUID | None = None
    offering_key: str = Field(pattern=OFFERING_KEY_PATTERN)
    name: str | None = None
    import_key: str = Field(pattern=r"^[!-~]{1,255}$")
    catalog_mapping: dict[str, UUID] = {}
    dry_run: bool = False

    @model_validator(mode="after")
    def _one_source(self):
        if (self.sample_key is None) == (self.blueprint_id is None):
            raise ValueError("Give exactly one of sample_key or blueprint_id.")
        return self


class ImportCatalogEntry(StrictModel):
    sample_item_key: str
    name: str
    kind: str
    unit: str
    billing: str
    sku: str | None
    action: Literal["create", "mapped", "conflict"]
    catalog_item_id: UUID | None
    detail: str = ""


class SampleImportResult(StrictModel):
    dry_run: bool
    created: bool
    offering_key: str
    commercial: OfferingCommercialRead | None
    catalog: list[ImportCatalogEntry]


class CloneRequest(StrictModel):
    offering_key: str = Field(pattern=OFFERING_KEY_PATTERN)
    name: str


class QuotePreviewRequest(QuoteRequest):
    version: int | None = Field(default=None, ge=1, le=INTEGER_MAX)


MAX_SCENARIOS = 20  # each scenario can rerun the whole quote


class SimulateRequest(QuotePreviewRequest):
    scenarios: list[Scenario] = Field(default=[], max_length=MAX_SCENARIOS)
