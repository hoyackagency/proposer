"""resolve_costs answers in a bounded number of queries, whatever the number of refs, and exactly as the per-ref
resolver did: the same CostEntry for every ref, the same key order and overwrite order, the same tenancy scoping."""
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event
from sqlmodel import Session, col, select

from app.core import db, tenancy
from app.models import CatalogCostVersion, LaborRole
from app.models.quote import CatalogItem
from app.offer_templates.contracts import CostEntry, CostRef, CostSnapshot
from app.services.offer_templates import costs
from app.services.offer_templates.costs import resolve_costs
from app.services.offer_templates.labor_roles import effective_hourly_cost

AS_OF = date(2026, 6, 15)


def _reference(session: Session, refs: list[CostRef], as_of: date, stale_days: int | None) -> CostSnapshot:
    """The resolver before batching (one or two point queries per ref), kept as the oracle for equivalence."""
    entries: dict[str, CostEntry] = {}
    for ref in refs:
        if ref.kind == "catalog_item":
            base = {"allocation_key": ref.allocation_key, "source": "catalog_item", "replayable": False}
            try:
                item = session.get(CatalogItem, UUID(ref.ref)) if ref.ref else None
            except ValueError:
                item = None
            if item is None:
                entries[ref.allocation_key] = CostEntry(**base, unit_cost=None, currency="USD", ref_id=ref.ref)
                continue
            version = session.exec(select(CatalogCostVersion).where(
                CatalogCostVersion.catalog_item_id == item.id, CatalogCostVersion.effective_from <= as_of,
                (CatalogCostVersion.effective_to.is_(None)) | (CatalogCostVersion.effective_to >= as_of),  # type: ignore[union-attr]
            ).order_by(col(CatalogCostVersion.effective_from).desc(), col(CatalogCostVersion.created_at).desc())).first()
            if version is None:
                entries[ref.allocation_key] = CostEntry(**base, unit_cost=item.unit_cost, currency="USD", ref_id=str(item.id))
                continue
            stale = stale_days is not None and (as_of - version.effective_from).days > stale_days
            entries[ref.allocation_key] = CostEntry(
                allocation_key=ref.allocation_key, unit_cost=version.unit_cost, currency=version.currency,
                source="cost_version", ref_id=str(version.id), effective_from=version.effective_from, stale=stale,
                replayable=True)
        elif ref.kind == "labor_role":
            role = session.exec(select(LaborRole).where(LaborRole.key == ref.ref)).first() if ref.ref else None
            if role is None or not role.active:
                entries[ref.allocation_key] = CostEntry(allocation_key=ref.allocation_key, unit_cost=None, currency="USD",
                                                        source="labor_role", ref_id=str(role.id) if role else ref.ref,
                                                        replayable=False)
                continue
            entries[ref.allocation_key] = CostEntry(allocation_key=ref.allocation_key, unit_cost=effective_hourly_cost(role),
                                                    currency="USD", source="labor_role", ref_id=str(role.id),
                                                    replayable=False)
    return CostSnapshot(as_of=as_of, entries=entries)


class _Statements:
    def __init__(self) -> None:
        self.sql: list[str] = []

    def __call__(self, conn, cursor, statement, parameters, context, executemany):
        self.sql.append(statement)


@pytest.fixture
def statements():
    watch = _Statements()
    event.listen(db.engine, "before_cursor_execute", watch)
    yield watch
    event.remove(db.engine, "before_cursor_execute", watch)


def _item(n: int, organization_id=None, cost: str | None = "5") -> CatalogItem:
    return CatalogItem(name=f"Item {n}", kind="recurring_service", billing="monthly", unit_price=Decimal("0"),
                       unit_cost=Decimal(cost) if cost is not None else None, organization_id=organization_id)


def _version(item: CatalogItem, amount: str, start: date, end: date | None = None, *, created_day: int = 1,
             currency: str = "USD", organization_id=None) -> CatalogCostVersion:
    return CatalogCostVersion(catalog_item_id=item.id, unit_cost=Decimal(amount), effective_from=start, effective_to=end,
                              currency=currency, created_at=datetime(2026, 1, created_day, tzinfo=timezone.utc),
                              organization_id=organization_id)


def _many(session: Session) -> list[CostRef]:
    """200 catalog refs with assorted version histories, 50 role refs, invalid and unknown ids, duplicates."""
    items = [_item(n, cost=None if n % 7 == 0 else str(n)) for n in range(200)]
    session.add_all(items)
    session.flush()
    versions = []
    for n, item in enumerate(items):
        if n % 5 == 0:
            continue                                                                  # no version: the item's own cost
        versions.append(_version(item, f"{n}.10", date(2026, 1, 1), date(2026, 3, 31)))            # expired
        versions.append(_version(item, f"{n}.20", date(2026, 4, 1)))                                # effective
        if n % 3 == 0:
            versions.append(_version(item, f"{n}.30", date(2026, 4, 1), created_day=2, currency="EUR"))  # tie, newer
        if n % 4 == 0:
            versions.append(_version(item, f"{n}.40", date(2026, 7, 1)))                            # future
    roles = [LaborRole(key=f"r{n}", name=f"R{n}", hourly_cost=Decimal(n + 10) if n % 6 else None,
                       annual_loaded_cost=Decimal("104000") if n % 6 == 0 else None,
                       annual_paid_hours=Decimal("2080") if n % 12 == 0 else None, active=n % 9 != 0)
             for n in range(50)]
    session.add_all(versions + roles)
    session.commit()
    refs = [CostRef(f"item{n}", "catalog_item", str(item.id)) for n, item in enumerate(items)]
    refs += [CostRef(f"role:r{n}", "labor_role", f"r{n}") for n in range(50)]
    refs += [CostRef("bad1", "catalog_item", "not-a-uuid"), CostRef("bad2", "catalog_item", ""),
             CostRef("bad3", "catalog_item", None), CostRef("gone", "catalog_item", str(uuid4())),
             CostRef("braced", "catalog_item", "{" + str(items[1].id).upper() + "}"),
             CostRef("role:none", "labor_role", "none"), CostRef("role:empty", "labor_role", None),
             CostRef("fixed", "config", None)]
    refs += [CostRef("item3", "labor_role", "r1"), CostRef("role:r2", "catalog_item", str(items[2].id)),
             CostRef("dup", "catalog_item", str(items[3].id)), CostRef("dup", "catalog_item", "nope"),
             CostRef("item7", "catalog_item", str(items[8].id))]                     # duplicate allocation keys
    return refs


def _assert_same(actual: CostSnapshot, expected: CostSnapshot) -> None:
    assert actual.as_of == expected.as_of
    assert list(actual.entries) == list(expected.entries)                            # the same keys in the same order
    for key, entry in expected.entries.items():
        assert actual.entries[key].model_dump() == entry.model_dump(), key


def test_resolving_many_refs_is_a_bounded_number_of_queries(db_session, statements):
    refs = _many(db_session)
    db_session.expire_all()
    statements.sql.clear()
    snapshot = resolve_costs(db_session, refs, AS_OF, 60)
    assert len(statements.sql) <= 3, statements.sql
    db_session.expire_all()
    _assert_same(snapshot, _reference(db_session, refs, AS_OF, 60))


def test_no_queries_for_refs_that_need_none(db_session, statements):
    refs = [CostRef("fixed", "config", None), CostRef("bad", "catalog_item", "not-a-uuid"), CostRef("empty", "labor_role", "")]
    snapshot = resolve_costs(db_session, refs, AS_OF, None)
    assert statements.sql == []
    _assert_same(snapshot, _reference(db_session, refs, AS_OF, None))


def test_large_in_lists_are_chunked_and_still_bounded(db_session, statements, monkeypatch):
    refs = _many(db_session)
    monkeypatch.setattr(costs, "IN_CHUNK", 40)
    db_session.expire_all()
    statements.sql.clear()
    snapshot = resolve_costs(db_session, refs, AS_OF, None)
    # 202 distinct item ids -> 6 item chunks; the items found -> at most 6 version chunks; 51 role keys -> 2 role chunks.
    assert len(statements.sql) <= 6 + 6 + 2, statements.sql
    db_session.expire_all()
    _assert_same(snapshot, _reference(db_session, refs, AS_OF, None))


@pytest.mark.parametrize("day", [date(2025, 12, 31), date(2026, 1, 1), date(2026, 3, 31), date(2026, 4, 1), AS_OF,
                                 date(2026, 7, 1), date(2027, 1, 1)])
@pytest.mark.parametrize("stale_days", [None, 0, 30, 365])
def test_the_same_entries_as_the_per_ref_resolver_on_every_day(db_session, day, stale_days):
    refs = _many(db_session)
    _assert_same(resolve_costs(db_session, refs, day, stale_days), _reference(db_session, refs, day, stale_days))


def test_edge_cases(db_session):
    plain, versioned, expired, tied = _item(1, cost="9"), _item(2), _item(3, cost="4"), _item(4)
    db_session.add_all([plain, versioned, expired, tied]); db_session.flush()
    old = _version(versioned, "10", date(2026, 1, 1))
    new = _version(versioned, "12", date(2026, 3, 1))
    gone = _version(expired, "99", date(2026, 1, 1), date(2026, 2, 1))
    earlier, later = _version(tied, "20", date(2026, 5, 1), created_day=1), _version(tied, "21", date(2026, 5, 1), created_day=2)
    db_session.add_all([later, old, earlier, new, gone,                                  # insertion order != winner order
                        LaborRole(key="l1", name="L1", hourly_cost=Decimal("50")),
                        LaborRole(key="l0", name="Retired", hourly_cost=Decimal("40"), active=False)])
    db_session.commit()
    retired = db_session.exec(select(LaborRole).where(LaborRole.key == "l0")).one()
    unknown = str(uuid4())
    refs = [CostRef("plain", "catalog_item", str(plain.id)), CostRef("versioned", "catalog_item", str(versioned.id)),
            CostRef("expired", "catalog_item", str(expired.id)), CostRef("tied", "catalog_item", str(tied.id)),
            CostRef("unknown", "catalog_item", unknown), CostRef("invalid", "catalog_item", "xyz"),
            CostRef("role:l1", "labor_role", "l1"), CostRef("role:l0", "labor_role", "l0"),
            CostRef("role:none", "labor_role", "none"), CostRef("config", "config", "anything"),
            CostRef("dup", "labor_role", "l1"), CostRef("dup", "catalog_item", str(plain.id)),   # the last one wins
            CostRef("plain", "catalog_item", str(versioned.id))]                              # overwrite keeps position
    snapshot = resolve_costs(db_session, refs, date(2026, 6, 1), 60)
    _assert_same(snapshot, _reference(db_session, refs, date(2026, 6, 1), 60))
    entries = snapshot.entries
    assert list(entries) == ["plain", "versioned", "expired", "tied", "unknown", "invalid", "role:l1", "role:l0",
                             "role:none", "dup"]
    assert (entries["plain"].source, entries["plain"].ref_id, entries["plain"].unit_cost) == ("cost_version", str(new.id), Decimal("12"))
    assert (entries["versioned"].unit_cost, entries["versioned"].stale, entries["versioned"].effective_from) == (
        Decimal("12"), True, date(2026, 3, 1))
    assert entries["expired"].model_dump() == CostEntry(allocation_key="expired", unit_cost=Decimal("4.00"), currency="USD",
                                                        source="catalog_item", ref_id=str(expired.id), replayable=False).model_dump()
    assert (entries["tied"].unit_cost, entries["tied"].ref_id, entries["tied"].stale) == (Decimal("21"), str(later.id), False)
    assert (entries["unknown"].unit_cost, entries["unknown"].currency, entries["unknown"].ref_id) == (None, "USD", unknown)
    assert (entries["invalid"].unit_cost, entries["invalid"].ref_id) == (None, "xyz")
    assert entries["role:l1"].unit_cost == Decimal("50.00")
    assert (entries["role:l0"].unit_cost, entries["role:l0"].ref_id) == (None, str(retired.id))
    assert (entries["role:none"].unit_cost, entries["role:none"].ref_id) == (None, "none")
    assert (entries["dup"].source, entries["dup"].ref_id, entries["dup"].unit_cost) == ("catalog_item", str(plain.id), Decimal("9.00"))


def test_a_scoped_session_resolves_only_its_organizations_items_versions_and_roles(statements):
    acme, globex = uuid4(), uuid4()
    with Session(db.engine) as everything:
        ours, theirs = _item(1, acme, "3"), _item(2, globex, "4")
        everything.add_all([ours, theirs]); everything.flush()
        everything.add_all([
            _version(ours, "10", date(2026, 1, 1), organization_id=acme),
            _version(ours, "77", date(2026, 2, 1), organization_id=globex),          # a foreign row on our item: unseen
            _version(theirs, "11", date(2026, 1, 1), organization_id=globex),
            LaborRole(key="shared", name="Ours", hourly_cost=Decimal("50"), organization_id=acme),
            LaborRole(key="shared", name="Theirs", hourly_cost=Decimal("90"), organization_id=globex),
            LaborRole(key="theirs", name="Theirs only", hourly_cost=Decimal("70"), organization_id=globex)])
        everything.commit()
        ours_id, theirs_id = str(ours.id), str(theirs.id)
    refs = [CostRef("ours", "catalog_item", ours_id), CostRef("theirs", "catalog_item", theirs_id),
            CostRef("role:shared", "labor_role", "shared"), CostRef("role:theirs", "labor_role", "theirs")]
    with Session(db.engine) as session:
        tenancy.scope(session, acme)
        statements.sql.clear()
        snapshot = resolve_costs(session, refs, AS_OF, None)
        assert len(statements.sql) <= 3
        session.expire_all()
        _assert_same(snapshot, _reference(session, refs, AS_OF, None))
    entries = snapshot.entries
    assert (entries["ours"].source, entries["ours"].unit_cost) == ("cost_version", Decimal("10"))
    assert (entries["theirs"].unit_cost, entries["theirs"].ref_id) == (None, theirs_id)
    assert entries["role:shared"].unit_cost == Decimal("50.00")
    assert (entries["role:theirs"].unit_cost, entries["role:theirs"].ref_id) == (None, "theirs")
