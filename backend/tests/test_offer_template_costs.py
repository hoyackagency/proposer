from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlmodel import select

from app.models import CatalogCostVersion, LaborRole
from app.models.quote import CatalogItem
from app.offer_templates.contracts import CostRef
from app.schemas.offer_template import CostVersionCreate
from app.services.offer_templates.costs import create_cost_version, resolve_costs
from tests.offer_template_api import BAD_JSON_NUMBERS, JSON, clients, offer_templates_on  # noqa: F401
from tests.settings_fixtures import GLOBEX, http, signed_in  # noqa: F401


def test_resolution(db_session):
    item = CatalogItem(name="RMM", kind="recurring_service", billing="monthly", unit_price=Decimal("0"), unit_cost=Decimal("9"))
    db_session.add_all([item, LaborRole(key="l1", name="L1", hourly_cost=Decimal("50")),
                        LaborRole(key="l0", name="Retired", hourly_cost=Decimal("40"), active=False)]); db_session.commit()
    gone = str(uuid4())
    refs = [CostRef("rmm", "catalog_item", str(item.id)), CostRef("role:l1", "labor_role", "l1"), CostRef("gone", "catalog_item", gone),
            CostRef("role:none", "labor_role", "none"), CostRef("role:l0", "labor_role", "l0"), CostRef("fixed", "config", None)]
    snapshot = resolve_costs(db_session, refs, date(2026, 3, 1), None)
    assert snapshot.as_of == date(2026, 3, 1) and set(snapshot.entries) == {"rmm", "role:l1", "gone", "role:none", "role:l0"}
    own = snapshot.entries["rmm"]
    assert (own.unit_cost, own.source, own.replayable, own.currency, own.stale) == (Decimal("9.00"), "catalog_item", False, "USD", False)
    role = snapshot.entries["role:l1"]
    assert (role.unit_cost, role.source, role.replayable, role.currency) == (Decimal("50.00"), "labor_role", False, "USD")
    missing = snapshot.entries["gone"]                                   # a deleted or foreign catalog item: a missing cost
    assert (missing.unit_cost, missing.source, missing.ref_id, missing.replayable) == (None, "catalog_item", gone, False)
    assert snapshot.entries["role:none"].unit_cost is None and snapshot.entries["role:l0"].unit_cost is None   # an inactive role has no cost
    first = create_cost_version(db_session, item.id, CostVersionCreate(unit_cost=Decimal("10"), effective_from=date(2026, 1, 1),
                                                                        effective_to=date(2026, 5, 31)), actor="t")
    create_cost_version(db_session, item.id, CostVersionCreate(unit_cost=Decimal("12"), effective_from=date(2026, 6, 1)), actor="t")
    cost = lambda day, stale=None: resolve_costs(db_session, refs[:1], day, stale).entries["rmm"]
    assert cost(date(2025, 12, 31)).source == "catalog_item"
    march = cost(date(2026, 3, 1))
    assert (march.unit_cost, march.source, march.ref_id, march.replayable, march.effective_from) == (
        Decimal("10"), "cost_version", str(first.id), True, date(2026, 1, 1))
    assert cost(date(2026, 5, 31)).unit_cost == Decimal("10") and cost(date(2026, 6, 1)).unit_cost == Decimal("12")
    assert cost(date(2026, 3, 1), 30).stale is True and cost(date(2026, 3, 1), 90).stale is False
    tie = lambda amount, day: CatalogCostVersion(catalog_item_id=item.id, unit_cost=Decimal(amount), effective_from=date(2026, 9, 1),
                                                 created_at=datetime(2026, 8, day, tzinfo=timezone.utc))
    db_session.add_all([tie("21", 2), tie("20", 1)]); db_session.commit()
    assert cost(date(2026, 9, 1)).unit_cost == Decimal("21")              # same effective_from: the newest created_at wins

def test_cost_versions_over_http(signed_in, offer_templates_on):                         # FT-05
    acme, globex = clients(signed_in), clients(signed_in, GLOBEX)
    item = acme.owner.post("/api/v1/catalog/items", json={"name": "RMM", "kind": "recurring_service", "billing": "monthly", "unit_price": 0}).json()
    url = f"/api/v1/catalog/items/{item['id']}/cost-versions"
    body = {"unit_cost": "10.1234", "effective_from": "2026-01-01", "supplier": {"term_months": 12}}
    assert acme.member.post(url, json=body).status_code == 403 and acme.key.post(url, json=body).status_code == 403
    assert acme.owner.post(url, json=body).status_code == 201
    assert Decimal(acme.owner.get(url).json()[0]["unit_cost"]) == Decimal("10.1234")
    hidden = acme.viewer.get(url).json()[0]
    assert hidden["unit_cost"] is None and hidden["supplier"] is None and hidden["effective_from"] == "2026-01-01"
    assert acme.owner.post(url, json={**body, "effective_to": "2025-12-31"}).json()["code"] == "invalid_effective_range"   # 422
    assert globex.owner.get(url).json()["code"] == "catalog_item_not_found" and globex.owner.post(url, json=body).status_code == 404

@pytest.mark.parametrize("raw", BAD_JSON_NUMBERS + ("-1", '"10.12345"', '"12345678901"'))
def test_a_cost_that_is_not_finite_or_exact_is_a_422_naming_the_field(signed_in, db_session, offer_templates_on, raw):
    owner = clients(signed_in).owner
    item = owner.post("/api/v1/catalog/items", json={"name": "RMM", "kind": "recurring_service", "billing": "monthly", "unit_price": 0}).json()
    url = f"/api/v1/catalog/items/{item['id']}/cost-versions"
    for body in ('{"unit_cost": %s, "effective_from": "2026-01-01"}' % raw, '{"unit_cost": %s}' % raw):
        refused = owner.post(url, content=body, headers=JSON)
        assert refused.status_code == 422 and ["body", "unit_cost"] in [error["loc"] for error in refused.json()["detail"]]
    assert db_session.exec(select(CatalogCostVersion)).all() == []

@pytest.mark.parametrize("raw", BAD_JSON_NUMBERS)
def test_a_supplier_number_that_is_not_finite_or_exact_is_a_422(signed_in, db_session, offer_templates_on, raw):
    owner = clients(signed_in).owner
    item = owner.post("/api/v1/catalog/items", json={"name": "RMM", "kind": "recurring_service", "billing": "monthly", "unit_price": 0}).json()
    body = '{"unit_cost": "1", "effective_from": "2026-01-01", "supplier": {"minimum_quantity": %s}}' % raw
    refused = owner.post(f"/api/v1/catalog/items/{item['id']}/cost-versions", content=body, headers=JSON)
    assert refused.status_code == 422 and ["body", "supplier", "minimum_quantity"] in [e["loc"] for e in refused.json()["detail"]]
    assert db_session.exec(select(CatalogCostVersion)).all() == []
