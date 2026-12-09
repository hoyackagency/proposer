"""Effective-dated catalog costs and cost resolution for the quote calculators."""
import json
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlmodel import Session, col, select

from app.models.offer_template import CatalogCostVersion, LaborRole
from app.models.quote import CatalogItem
from app.offer_templates.contracts import CostEntry, CostRef, CostSnapshot, MarginDefaults
from app.schemas.offer_template import CostVersionCreate
from app.schemas.org_settings import OrgMarginDefaults
from app.services.offer_templates import Refusal
from app.services.offer_templates.labor_roles import effective_hourly_cost
from app.services.pricing.money import _plain
from app.services.settings_store import get_org_settings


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


IN_CHUNK = 1000  # ids per IN list: resolution is O(distinct refs / IN_CHUNK) queries, at most 3 below the chunk size


def _chunks(values: list) -> Iterator[list]:
    for start in range(0, len(values), IN_CHUNK):
        yield values[start:start + IN_CHUNK]


def _item_id(ref: CostRef) -> UUID | None:
    try:
        return UUID(ref.ref) if ref.ref else None
    except ValueError:
        return None


def _items(session: Session, ids: list[UUID]) -> dict[UUID, CatalogItem]:
    found: dict[UUID, CatalogItem] = {}
    for chunk in _chunks(ids):
        found.update((item.id, item) for item in session.exec(select(CatalogItem).where(col(CatalogItem.id).in_(chunk))))
    return found


def _effective_versions(session: Session, item_ids: list[UUID], as_of: date) -> dict[UUID, CatalogCostVersion]:
    """Each item's version in effect on `as_of`: the newest effective_from, then the newest created_at."""
    effective: dict[UUID, CatalogCostVersion] = {}
    for chunk in _chunks(item_ids):  # an item's versions all fall in its own chunk, so the ordering holds per item
        for version in session.exec(select(CatalogCostVersion).where(
            col(CatalogCostVersion.catalog_item_id).in_(chunk), CatalogCostVersion.effective_from <= as_of,
            (CatalogCostVersion.effective_to.is_(None)) | (CatalogCostVersion.effective_to >= as_of),  # type: ignore[union-attr]
        ).order_by(col(CatalogCostVersion.effective_from).desc(), col(CatalogCostVersion.created_at).desc())):
            effective.setdefault(version.catalog_item_id, version)
    return effective


def _roles(session: Session, keys: list[str]) -> dict[str, LaborRole]:
    found: dict[str, LaborRole] = {}
    for chunk in _chunks(keys):
        for role in session.exec(select(LaborRole).where(col(LaborRole.key).in_(chunk))):
            found.setdefault(role.key, role)  # the first row per key, as the per-key .first() took
    return found


def _catalog_entry(ref: CostRef, item: CatalogItem | None, version: CatalogCostVersion | None, as_of: date,
                   stale_days: int | None) -> CostEntry:
    base = {"allocation_key": ref.allocation_key, "source": "catalog_item", "replayable": False}
    if item is None:
        return CostEntry(**base, unit_cost=None, currency="USD", ref_id=ref.ref)
    if version is None:
        return CostEntry(**base, unit_cost=item.unit_cost, currency="USD", ref_id=str(item.id))
    stale = stale_days is not None and (as_of - version.effective_from).days > stale_days
    return CostEntry(allocation_key=ref.allocation_key, unit_cost=version.unit_cost, currency=version.currency,
                     source="cost_version", ref_id=str(version.id), effective_from=version.effective_from, stale=stale, replayable=True)


def _role_entry(ref: CostRef, role: LaborRole | None) -> CostEntry:
    if role is None or not role.active:
        return CostEntry(allocation_key=ref.allocation_key, unit_cost=None, currency="USD", source="labor_role",
                         ref_id=str(role.id) if role else ref.ref, replayable=False)
    return CostEntry(allocation_key=ref.allocation_key, unit_cost=effective_hourly_cost(role), currency="USD",
                     source="labor_role", ref_id=str(role.id), replayable=False)


def margin_defaults_of(session: Session, organization_id: UUID | None) -> OrgMarginDefaults | None:
    """The margin defaults in the settings of this organization (the offering's own), None when it sets none."""
    return get_org_settings(session, organization_id).internal_pricing.margin_defaults


def resolve_costs(session: Session, refs: list[CostRef], as_of: date, stale_days: int | None,
                  margin_defaults: OrgMarginDefaults | None = None) -> CostSnapshot:
    """One CostEntry per allocation key (a later ref overwrites an earlier one), read in a bounded number of queries:
    the items by id, their versions in effect, the roles by key. Every query is a select, so a scoped session's
    organization criteria (app/core/tenancy.py) hold for all three.

    The snapshot also carries the margins a quote falls back to: the organization's `margin_defaults`, and the
    target margin of each catalog item the refs reached, keyed by its allocation key. Those come from the items already
    loaded for the costs, so only an item this session can see (its own organization's) contributes."""
    item_ids = list(dict.fromkeys(item_id for ref in refs if ref.kind == "catalog_item"
                                  if (item_id := _item_id(ref)) is not None))
    role_keys = list(dict.fromkeys(ref.ref for ref in refs if ref.kind == "labor_role" and ref.ref))
    items = _items(session, item_ids)
    versions = _effective_versions(session, list(items), as_of)
    roles = _roles(session, role_keys)
    entries: dict[str, CostEntry] = {}
    by_catalog_item: dict[str, Decimal] = {}
    for ref in refs:
        if ref.kind == "catalog_item":
            item = items.get(item_id) if (item_id := _item_id(ref)) is not None else None
            entries[ref.allocation_key] = _catalog_entry(ref, item, versions.get(item.id) if item else None, as_of, stale_days)
            if item is not None and item.target_margin is not None:
                by_catalog_item[ref.allocation_key] = _plain(Decimal(item.target_margin).normalize())  # 0.350000 in the column reads 0.35
            else:
                by_catalog_item.pop(ref.allocation_key, None)  # a later ref overwrites an earlier one, margin included
        elif ref.kind == "labor_role":
            entries[ref.allocation_key] = _role_entry(ref, roles.get(ref.ref) if ref.ref else None)
    defaults = MarginDefaults(default=margin_defaults.default if margin_defaults else None,
                              by_category=dict(margin_defaults.by_category) if margin_defaults else {}, by_catalog_item=by_catalog_item)
    return CostSnapshot(as_of=as_of, entries=entries, margin_defaults=defaults)
