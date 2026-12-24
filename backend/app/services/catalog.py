"""The item catalog, an offering's default items, and the lines an offering puts on a proposal.

Money is stored as Numeric(14, 2) and quantities as Numeric(14, 4); API floats are converted through str so 2750.1 does
not become 2750.0999999. apply_offering_items never commits: the caller owns the transaction.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, func, select

from app.models import Campaign
from app.models.quote import CatalogItem, OfferingItem, QuoteLine
from app.schemas.quote import CatalogItemCreate, CatalogItemUpdate, OfferingItemWrite, check_kind_billing
from app.services import offerings as offerings_service
from app.services.estimates import listed
from app.services.quote_quantity import basis_of, is_from

_CENTS = Decimal("0.01")
_QUARTER_MILLI = Decimal("0.0001")
_MARGIN_PLACES = Decimal("0.000001")


class DuplicateSku(ValueError):
    """A catalog item with this SKU already exists."""


def _money(value: float | Decimal | None) -> Decimal | None:
    return None if value is None else Decimal(str(value)).quantize(_CENTS, rounding=ROUND_HALF_UP)


def _margin(value: float | Decimal | None) -> Decimal | None:
    """A target margin at the column's six places, never rounded up to one (the schema bound is below one)."""
    return None if value is None else Decimal(str(value)).quantize(_MARGIN_PLACES, rounding=ROUND_DOWN)


def _quantity(value: float | Decimal) -> Decimal:
    return Decimal(str(value)).quantize(_QUARTER_MILLI, rounding=ROUND_HALF_UP)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def list_items(session: Session, *, kind: str | None = None, active: bool = True, q: str | None = None) -> list[CatalogItem]:
    query = select(CatalogItem).where(CatalogItem.active == active).order_by(func.lower(CatalogItem.name), CatalogItem.name)
    if kind:
        query = query.where(CatalogItem.kind == kind)
    if q and q.strip():
        needle = f"%{q.strip().lower()}%"
        query = query.where(
            func.lower(CatalogItem.name).like(needle)
            | func.lower(func.coalesce(CatalogItem.sku, "")).like(needle)
            | func.lower(CatalogItem.description).like(needle)
        )
    return list(session.exec(query).all())


def get_item(session: Session, item_id: UUID) -> CatalogItem:
    item = session.get(CatalogItem, item_id)
    if item is None:
        raise LookupError(f"Catalog item {item_id} not found")
    return item


def _sku_taken(session: Session, sku: str | None, *, except_id: UUID | None = None) -> bool:
    if sku is None:
        return False
    query = select(CatalogItem.id).where(CatalogItem.sku == sku)
    if except_id is not None:
        query = query.where(CatalogItem.id != except_id)
    return session.exec(query).first() is not None


def _commit_unique_sku(session: Session, sku: str | None) -> None:
    """Commit; a duplicate that slips past the pre-check (a concurrent writer) rolls back and reads as DuplicateSku."""
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise DuplicateSku(f"A catalog item with SKU {sku!r} already exists") from exc


def create_item(session: Session, data: CatalogItemCreate) -> CatalogItem:
    if _sku_taken(session, data.sku):
        raise DuplicateSku(f"A catalog item with SKU {data.sku!r} already exists")
    fields = data.model_dump()
    fields["unit_price"] = _money(data.unit_price)
    fields["unit_cost"] = _money(data.unit_cost)
    fields["target_margin"] = _margin(data.target_margin)
    item = CatalogItem(**fields)
    session.add(item)
    _commit_unique_sku(session, data.sku)
    session.refresh(item)
    return item


def update_item(session: Session, item_id: UUID, data: CatalogItemUpdate) -> CatalogItem:
    item = get_item(session, item_id)
    changes = data.model_dump(exclude_unset=True)
    for name in ("unit_price", "unit_cost"):
        if name in changes:
            changes[name] = _money(changes[name])
    if "target_margin" in changes:
        changes["target_margin"] = _margin(changes["target_margin"])
    # Merge first, validate the merged kind/billing pair, and only then touch the row.
    check_kind_billing(changes.get("kind", item.kind), changes.get("billing", item.billing))
    if "sku" in changes and _sku_taken(session, changes["sku"], except_id=item.id):
        raise DuplicateSku(f"A catalog item with SKU {changes['sku']!r} already exists")
    for name, value in changes.items():
        setattr(item, name, value)
    item.updated_at = _now()
    session.add(item)
    _commit_unique_sku(session, changes.get("sku"))
    session.refresh(item)
    return item


def delete_item(session: Session, item_id: UUID) -> None:
    """Lines that reference the item keep their own snapshot (their item_id is set null by the database)."""
    item = get_item(session, item_id)
    session.delete(item)
    session.commit()


def list_offering_items(session: Session, key: str) -> list[tuple[OfferingItem, CatalogItem]]:
    offering = offerings_service.get_offering(session, key)
    rows = session.exec(
        select(OfferingItem, CatalogItem)
        .join(CatalogItem, CatalogItem.id == OfferingItem.item_id)
        .where(OfferingItem.offering_id == offering.id)
        .order_by(OfferingItem.position, OfferingItem.created_at)
    ).all()
    return [(mapping, item) for mapping, item in rows]


def upsert_offering_item(session: Session, key: str, item_id: UUID, data: OfferingItemWrite) -> tuple[OfferingItem, CatalogItem]:
    offering = offerings_service.get_offering(session, key)
    item = get_item(session, item_id)
    mapping = session.exec(
        select(OfferingItem).where(OfferingItem.offering_id == offering.id, OfferingItem.item_id == item.id)
    ).first()
    fields = {
        "quantity": _quantity(data.quantity),
        "requirement": data.requirement,
        "position": data.position,
        "scope_note": data.scope_note,
        "unit_price": _money(data.unit_price),
        "term_months": data.term_months,
    }
    if mapping is None:
        mapping = OfferingItem(offering_id=offering.id, item_id=item.id, **fields)
    else:
        for name, value in fields.items():
            setattr(mapping, name, value)
        mapping.updated_at = _now()
    session.add(mapping)
    session.commit()
    session.refresh(mapping)
    return mapping, item


def delete_offering_item(session: Session, key: str, item_id: UUID) -> None:
    offering = offerings_service.get_offering(session, key)
    mapping = session.exec(
        select(OfferingItem).where(OfferingItem.offering_id == offering.id, OfferingItem.item_id == item_id)
    ).first()
    if mapping is None:
        raise LookupError(f"Item {item_id} is not mapped to offering {key!r}")
    session.delete(mapping)
    session.commit()


def apply_offering_items(session: Session, proposal, offering: Campaign) -> list[QuoteLine]:
    """Add the lines of `offering_lines` to the session. They are not committed: the caller owns the transaction."""
    lines = offering_lines(session, proposal, offering)
    session.add_all(lines)
    return lines


def offering_lines(session: Session, proposal, offering: Campaign) -> list[QuoteLine]:
    """A line for each active, required item the offering maps and the proposal has no line for yet.

    Each line snapshots its item; the mapping may override the price and the term. Nothing is added to the session.
    Where the person types the prices, the prices in the service's own price table that nobody answered about come along
    too (app.services.estimates.listed).
    """
    if offering.organization_id != proposal.organization_id:
        raise LookupError("Offering unavailable")
    basis = basis_of(offering.offering_key)
    there = session.exec(select(QuoteLine.item_id, QuoteLine.name, QuoteLine.quantity_basis)
                         .where(QuoteLine.proposal_id == proposal.id)).all()
    held = {item_id for item_id, _, _ in there}
    # A price that came along from its table before it was an item, or from an item that another one has replaced.
    own = {name.casefold() for _, name, of in there if is_from(of, offering.offering_key)}
    last = session.exec(select(func.max(QuoteLine.position)).where(QuoteLine.proposal_id == proposal.id)).one()
    position = 0 if last is None else last + 1
    rows = session.exec(
        select(OfferingItem, CatalogItem)
        .join(CatalogItem, CatalogItem.id == OfferingItem.item_id)
        .where(OfferingItem.offering_id == offering.id, OfferingItem.requirement == "required",
               CatalogItem.organization_id == proposal.organization_id)
        .order_by(OfferingItem.position, OfferingItem.created_at)
    ).all()
    lines: list[QuoteLine] = []
    for mapping, item in rows:
        if not item.active or item.id in held or item.name.casefold() in own:
            continue
        lines.append(QuoteLine(
            proposal_id=proposal.id,
            item_id=item.id,
            position=position + len(lines),
            name=item.name,
            description=item.description,
            kind=item.kind,
            unit=item.unit,
            billing=item.billing,
            quantity=mapping.quantity,
            unit_price=mapping.unit_price if mapping.unit_price is not None else item.unit_price,
            unit_cost=item.unit_cost,
            taxable=item.taxable,
            term_months=mapping.term_months if mapping.term_months is not None else item.default_term_months,
            deposit_included=item.deposit_included,
            quantity_basis=basis,
            scope_ref=mapping.scope_note.strip() or f"{offering.name}: {item.name}",
        ))
        held.add(item.id)
    names = {name.casefold() for _, name, _ in there} | {line.name.casefold() for line in lines}
    return lines + listed.add_lines(session, proposal, offering, names, position + len(lines))
