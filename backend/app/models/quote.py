"""Priced quote lines: the catalog, an offering's default lines, a proposal's lines and their frozen versions.

Money columns are Numeric(14, 2) and quantities Numeric(14, 4); the math lives in app/services/quote.py. A quote line
snapshots its catalog item (name, price, kind, billing), so a later catalog edit or delete never changes a quote.
"""
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlalchemy import Index, Numeric, Text, UniqueConstraint, text
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal
    from app.schemas.offers import LineOffer


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _money() -> Numeric:
    return Numeric(14, 2)


def _quantity() -> Numeric:
    return Numeric(14, 4)


class CatalogItem(SQLModel, table=True):
    __tablename__ = "catalog_item"
    __table_args__ = (
        Index("uq_catalog_org_sku", "organization_id", "sku", unique=True),
        Index("uq_catalog_local_sku", "sku", unique=True,
              postgresql_where=text("organization_id IS NULL"),
              sqlite_where=text("organization_id IS NULL")),
    )

    organization_id: UUID | None = None

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    sku: str | None = None
    name: str
    description: str = ""
    kind: str
    unit: str = "each"
    billing: str
    unit_price: Decimal = Field(sa_type=_money())
    unit_cost: Decimal | None = Field(default=None, sa_type=_money())
    target_margin: Decimal | None = Field(default=None, sa_type=Numeric(7, 6))  # the margin its price is built to; None: the organization's
    taxable: bool = False
    default_term_months: int | None = None
    deposit_included: bool = True
    active: bool = True
    source: str = "manual"
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class OfferingItem(SQLModel, table=True):
    __tablename__ = "offering_item"
    __table_args__ = (UniqueConstraint("offering_id", "item_id", name="uq_offering_item_offering_item"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    offering_id: UUID = Field(foreign_key="campaign.id", ondelete="CASCADE", index=True)
    item_id: UUID = Field(foreign_key="catalog_item.id", ondelete="CASCADE", index=True)
    quantity: Decimal = Field(default=Decimal(1), sa_type=_quantity())
    requirement: str = "required"
    position: int = 0
    scope_note: str = ""
    unit_price: Decimal | None = Field(default=None, sa_type=_money())
    term_months: int | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class QuoteLine(SQLModel, table=True):
    __tablename__ = "quote_line"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    # SET NULL: deleting a catalog item leaves the line, which carries its own name and price.
    item_id: UUID | None = Field(default=None, foreign_key="catalog_item.id", ondelete="SET NULL")
    position: int
    name: str
    description: str = ""
    kind: str
    unit: str = "each"
    billing: str
    quantity: Decimal = Field(default=Decimal(1), sa_type=_quantity())
    unit_price: Decimal = Field(sa_type=_money())
    unit_cost: Decimal | None = Field(default=None, sa_type=_money())
    taxable: bool = False
    term_months: int | None = None
    deposit_included: bool = True
    optional: bool = False
    quantity_basis: str = "manual"
    scope_ref: str
    clin: str | None = None
    offer_json: str | None = Field(default=None, sa_type=Text)  # a person gave it for free (LineOffer, 17-11)
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)

    proposal: Optional["Proposal"] = Relationship(back_populates="quote_lines")

    @property
    def check_quantity(self) -> bool:
        from app.services.quote_quantity import check_quantity
        return check_quantity(self)

    @property
    def offer(self) -> "LineOffer | None":
        from app.schemas.offers import LineOffer
        return LineOffer.model_validate_json(self.offer_json) if self.offer_json else None


class QuoteVersion(SQLModel, table=True):
    __tablename__ = "quote_version"
    __table_args__ = (UniqueConstraint("proposal_id", "number", name="uq_quote_version_proposal_number"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    number: int
    reason: str
    draft_run_id: UUID | None = None
    content_json: str = Field(sa_type=Text)
    content_hash: str
    created_at: datetime = Field(default_factory=_now)
