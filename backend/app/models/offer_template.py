"""Offer-template persistence: activations, commercial config, immutable versions, cost versions, labor roles, blueprints."""
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import Index, Numeric, Text, UniqueConstraint, event, text
from sqlmodel import Field, SQLModel

from app.models.estimation_evidence import ImmutablePayloadError


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _org_unique(table: str, what: str, column: str) -> tuple[Index, Index]:
    return (Index(f"uq_{table}_org_{what}", "organization_id", column, unique=True),
            Index(f"uq_{table}_local_{what}", column, unique=True,
                  postgresql_where=text("organization_id IS NULL"), sqlite_where=text("organization_id IS NULL")))


class OfferingTemplateActivation(SQLModel, table=True):
    __tablename__ = "offering_template_activation"
    __table_args__ = _org_unique("offering_template_activation", "template", "commercial_template")
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = None
    commercial_template: str
    enabled: bool = True
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class OfferingCommercial(SQLModel, table=True):
    __tablename__ = "offering_commercial"
    __table_args__ = (*_org_unique("offering_commercial", "import_key", "import_key"),
                      UniqueConstraint("offering_id", name="uq_offering_commercial_offering_id"))
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = None
    offering_id: UUID = Field(foreign_key="campaign.id", ondelete="RESTRICT")
    commercial_template: str
    template_version: str
    status: str = "draft"                      # draft | published | archived
    config_json: str = Field(default="{}", sa_type=Text)
    revision: int = 1
    sample_key: str | None = None
    import_key: str | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class OfferingVersion(SQLModel, table=True):
    __tablename__ = "offering_version"
    __table_args__ = (UniqueConstraint("offering_id", "number", name="uq_offering_version_offering_number"),)
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = None
    offering_id: UUID = Field(foreign_key="campaign.id", ondelete="RESTRICT", index=True)
    number: int
    commercial_template: str
    template_version: str
    content_json: str = Field(sa_type=Text)
    content_hash: str
    published_at: datetime = Field(default_factory=_now)
    published_by: str | None = None


class CatalogCostVersion(SQLModel, table=True):
    __tablename__ = "catalog_cost_version"
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = None
    catalog_item_id: UUID = Field(foreign_key="catalog_item.id", ondelete="CASCADE", index=True)
    unit_cost: Decimal = Field(sa_type=Numeric(14, 4))
    currency: str = "USD"
    effective_from: date
    effective_to: date | None = None
    supplier_json: str = Field(default="{}", sa_type=Text)
    note: str = ""
    created_at: datetime = Field(default_factory=_now)
    created_by: str | None = None


class LaborRole(SQLModel, table=True):
    __tablename__ = "labor_role"
    __table_args__ = _org_unique("labor_role", "key", "key")
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = None
    key: str
    name: str
    hourly_cost: Decimal | None = Field(default=None, sa_type=Numeric(14, 2))
    annual_loaded_cost: Decimal | None = Field(default=None, sa_type=Numeric(14, 2))
    annual_paid_hours: Decimal | None = Field(default=None, sa_type=Numeric(8, 2))
    productive_utilization: Decimal | None = Field(default=None, sa_type=Numeric(5, 4))
    bill_rate: Decimal | None = Field(default=None, sa_type=Numeric(14, 2))
    active: bool = True
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class OfferingBlueprint(SQLModel, table=True):
    """A saved starting point captured from a templated offering, every tenant number blanked. Private to its
    organization unless ``shared``; it outlives its offering, so ``source_offering_key`` is no foreign key."""
    __tablename__ = "offering_blueprint"
    __table_args__ = (Index("ix_offering_blueprint_organization_status", "organization_id", "status"),
                      Index("ix_offering_blueprint_shared", "shared"))
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = None
    name: str
    description: str = Field(default="", sa_type=Text)
    industry: str = ""
    commercial_template: str
    template_version: str
    content_json: str = Field(sa_type=Text)
    content_hash: str
    shared: bool = False
    status: str = "active"                     # active | archived
    source_offering_key: str | None = None
    created_by: str | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


def _immutable(model, noun: str) -> None:
    @event.listens_for(model, "before_update")
    def _no_update(mapper, connection, target) -> None:
        raise ImmutablePayloadError(f"{noun} is immutable after insert; publish or add a new one")

    @event.listens_for(model, "before_delete")
    def _no_delete(mapper, connection, target) -> None:
        raise ImmutablePayloadError(f"{noun} is never deleted; it is append-only")


_immutable(OfferingVersion, "an offering version")
_immutable(CatalogCostVersion, "a catalog cost version")
