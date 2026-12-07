"""Effective-dated catalog costs and cost resolution for the quote calculators."""
import json
from datetime import date
from uuid import UUID

from sqlmodel import Session, col, select

from app.models.offer_template import CatalogCostVersion, LaborRole
from app.models.quote import CatalogItem
from app.offer_templates.contracts import CostEntry, CostRef, CostSnapshot
from app.schemas.offer_template import CostVersionCreate
from app.services.offer_templates import Refusal
from app.services.offer_templates.labor_roles import effective_hourly_cost


def _item_or_refuse(session: Session, item_id: UUID) -> CatalogItem:
    item = session.get(CatalogItem, item_id)
    if item is None:
        raise Refusal(404, "No such catalog item.", "catalog_item_not_found")
    return item


def list_cost_versions(session: Session, item_id: UUID) -> list[CatalogCostVersion]:
    _item_or_refuse(session, item_id)
    return list(session.exec(select(CatalogCostVersion).where(CatalogCostVersion.catalog_item_id == item_id).order_by(
        col(CatalogCostVersion.effective_from).desc(), col(CatalogCostVersion.created_at).desc())).all())


def create_cost_version(session: Session, item_id: UUID, data: CostVersionCreate, *, actor: str | None) -> CatalogCostVersion:
    item = _item_or_refuse(session, item_id)
    if data.effective_to is not None and data.effective_to < data.effective_from:
        raise Refusal(422, "effective_to cannot be before effective_from.", "invalid_effective_range")
    version = CatalogCostVersion(
        organization_id=item.organization_id, catalog_item_id=item.id, unit_cost=data.unit_cost, currency=data.currency,
        effective_from=data.effective_from, effective_to=data.effective_to, note=data.note, created_by=actor,
        supplier_json=json.dumps(data.supplier.model_dump(mode="json")) if data.supplier else "{}")
    session.add(version)
    session.commit()
    session.refresh(version)
    return version


def _catalog_entry(session: Session, ref: CostRef, as_of: date, stale_days: int | None) -> CostEntry:
    base = {"allocation_key": ref.allocation_key, "source": "catalog_item", "replayable": False}
    try:
        item = session.get(CatalogItem, UUID(ref.ref)) if ref.ref else None
    except ValueError:
        item = None
    if item is None:
        return CostEntry(**base, unit_cost=None, currency="USD", ref_id=ref.ref)
    version = session.exec(select(CatalogCostVersion).where(
        CatalogCostVersion.catalog_item_id == item.id, CatalogCostVersion.effective_from <= as_of,
        (CatalogCostVersion.effective_to.is_(None)) | (CatalogCostVersion.effective_to >= as_of),  # type: ignore[union-attr]
    ).order_by(col(CatalogCostVersion.effective_from).desc(), col(CatalogCostVersion.created_at).desc())).first()
    if version is None:
        return CostEntry(**base, unit_cost=item.unit_cost, currency="USD", ref_id=str(item.id))
    stale = stale_days is not None and (as_of - version.effective_from).days > stale_days
    return CostEntry(allocation_key=ref.allocation_key, unit_cost=version.unit_cost, currency=version.currency,
                     source="cost_version", ref_id=str(version.id), effective_from=version.effective_from, stale=stale, replayable=True)


def _role_entry(session: Session, ref: CostRef) -> CostEntry:
    role = session.exec(select(LaborRole).where(LaborRole.key == ref.ref)).first() if ref.ref else None
    if role is None or not role.active:
        return CostEntry(allocation_key=ref.allocation_key, unit_cost=None, currency="USD", source="labor_role",
                         ref_id=str(role.id) if role else ref.ref, replayable=False)
    return CostEntry(allocation_key=ref.allocation_key, unit_cost=effective_hourly_cost(role), currency="USD",
                     source="labor_role", ref_id=str(role.id), replayable=False)


def resolve_costs(session: Session, refs: list[CostRef], as_of: date, stale_days: int | None) -> CostSnapshot:
    entries: dict[str, CostEntry] = {}
    for ref in refs:
        if ref.kind == "catalog_item":
            entries[ref.allocation_key] = _catalog_entry(session, ref, as_of, stale_days)
        elif ref.kind == "labor_role":
            entries[ref.allocation_key] = _role_entry(session, ref)
    return CostSnapshot(as_of=as_of, entries=entries)
