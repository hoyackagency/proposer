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


# Plan 2b task 8: margin defaults by organization, category and catalog item
from tests.settings_fixtures import ACME, with_internal_pricing  # noqa: E402
from tests.offer_template_api import ASK as _ASK, make_templated  # noqa: E402

MS_ASK = {"quantities": {}, "as_of": "2026-03-01"}


def _seat_config(item_id: str, **price) -> dict:
    return {"commercial_template": "managed_services", "currency": "USD", "drivers": [], "activities": [], "package": None,
            "components": [{"key": "seats", "name": "Seats", "category": "seat_care", "unit": "seat",
                            "quantity": {"kind": "fixed", "quantity": "10"}, "cost": {"kind": "catalog", "catalog_item_id": item_id},
                            "price": {"kind": "target_margin", "margin": price.get("margin")}}]}


def _item(client, **over) -> dict:
    body = {"name": "Seat", "kind": "recurring_service", "billing": "monthly", "unit_price": 0, "unit_cost": 10, **over}
    made = client.post("/api/v1/catalog/items", json=body)
    assert made.status_code == 201, made.text
    return made.json()


def test_resolution_builds_the_item_margins_from_the_items_it_loads(db_session):
    from app.schemas.org_settings import OrgMarginDefaults
    plain = CatalogItem(name="Plain", kind="recurring_service", billing="monthly", unit_price=Decimal("0"), unit_cost=Decimal("9"))
    marked = CatalogItem(name="Marked", kind="recurring_service", billing="monthly", unit_price=Decimal("0"), unit_cost=Decimal("9"),
                         target_margin=Decimal("0.350000"))
    unlisted = CatalogItem(name="Unlisted", kind="recurring_service", billing="monthly", unit_price=Decimal("0"), target_margin=Decimal("0.9"))
    db_session.add_all([plain, marked, unlisted]); db_session.commit()
    refs = [CostRef("plain", "catalog_item", str(plain.id)), CostRef("marked", "catalog_item", str(marked.id)),
            CostRef("gone", "catalog_item", str(uuid4())), CostRef("role:l1", "labor_role", "l1")]
    defaults = OrgMarginDefaults(default=Decimal("0.3"), by_category={"seat_care": Decimal("0.4")})
    snapshot = resolve_costs(db_session, refs, date(2026, 3, 1), None, defaults)
    assert snapshot.margin_defaults.default == Decimal("0.3") and snapshot.margin_defaults.by_category == {"seat_care": Decimal("0.4")}
    assert snapshot.margin_defaults.by_catalog_item == {"marked": Decimal("0.35")}      # keyed by the allocation key; no ref, no entry
    bare = resolve_costs(db_session, refs, date(2026, 3, 1), None)
    assert bare.margin_defaults.default is None and bare.margin_defaults.by_category == {}
    assert bare.margin_defaults.by_catalog_item == {"marked": Decimal("0.35")}


def test_two_organizations_never_share_margin_defaults(signed_in, db_session, offer_templates_on):    # Review Focus 5
    from app.schemas.org_settings import OrgMarginDefaults
    acme, globex = clients(signed_in), clients(signed_in, GLOBEX)
    mine = _item(acme.owner, target_margin=0.75)
    theirs = _item(globex.owner, target_margin=0.9)
    plain = _item(globex.owner)
    with_internal_pricing(db_session, ACME, margin_defaults=OrgMarginDefaults(default=Decimal("0.5"), by_category={"seat_care": Decimal("0.6")}))
    with_internal_pricing(db_session, GLOBEX, margin_defaults=OrgMarginDefaults(default=Decimal("0.3")))
    make_templated(db_session, "mine", organization_id=ACME, commercial_template="managed_services", template_version="1.0.0",
                   config=_seat_config(mine["id"]))
    make_templated(db_session, "borrowed", organization_id=ACME, commercial_template="managed_services", template_version="1.0.0",
                   config=_seat_config(theirs["id"]))
    make_templated(db_session, "plain", organization_id=GLOBEX, commercial_template="managed_services", template_version="1.0.0",
                   config=_seat_config(plain["id"]))
    own = acme.owner.post("/api/v1/offerings/mine/quote-preview", json=MS_ASK).json()
    assert own["state"] == "calculated" and (own["lines"][0]["amount"], own["lines"][0]["margin_source"]) == ("400.00", "catalog_item")
    assert own["cost_snapshot"]["margin_defaults"] == {"default": "0.5", "by_category": {"seat_care": "0.6"}, "by_catalog_item": {"seats": "0.75"}}
    foreign = acme.owner.post("/api/v1/offerings/borrowed/quote-preview", json=MS_ASK).json()   # B's item is not visible to A
    assert foreign["state"] == "invalid" and [i["code"] for i in foreign["issues"]] == ["cost_missing"] and foreign["lines"] == []
    assert foreign["cost_snapshot"]["margin_defaults"]["by_catalog_item"] == {}
    assert foreign["cost_snapshot"]["margin_defaults"]["default"] == "0.5"
    other = globex.owner.post("/api/v1/offerings/plain/quote-preview", json=MS_ASK).json()      # B: its own default, not A's category margin
    assert (other["lines"][0]["amount"], other["lines"][0]["margin_source"]) == ("142.86", "organization")
    assert other["cost_snapshot"]["margin_defaults"] == {"default": "0.3", "by_category": {}, "by_catalog_item": {}}
    public = acme.member.post("/api/v1/offerings/mine/quote-preview", json=MS_ASK).text
    assert "margin_source" not in public and "margin_defaults" not in public


def test_target_margin_round_trips_on_a_catalog_item(signed_in, offer_templates_on):
    owner = clients(signed_in).owner
    made = _item(owner, target_margin=0.355)
    assert made["target_margin"] == 0.355 and owner.get(f"/api/v1/catalog/items/{made['id']}").json()["target_margin"] == 0.355
    assert _item(owner, name="No margin")["target_margin"] is None
    url = f"/api/v1/catalog/items/{made['id']}"
    assert owner.patch(url, json={"name": "Renamed"}).json()["target_margin"] == 0.355            # not sent: unchanged
    assert owner.patch(url, json={"target_margin": 0}).json()["target_margin"] == 0               # zero is a margin
    assert owner.patch(url, json={"target_margin": 0.4}).json()["target_margin"] == 0.4
    assert owner.patch(url, json={"target_margin": None}).json()["target_margin"] is None         # null clears it
    assert [i["target_margin"] for i in owner.get("/api/v1/catalog/items").json() if i["id"] == made["id"]] == [None]


@pytest.mark.parametrize("raw", ["1", "-0.1", "1.5", "NaN", "Infinity"])
def test_a_target_margin_of_one_or_below_zero_is_a_422(signed_in, offer_templates_on, raw):
    owner = clients(signed_in).owner
    body = '{"name": "X", "kind": "recurring_service", "billing": "monthly", "unit_price": 0, "target_margin": %s}' % raw
    refused = owner.post("/api/v1/catalog/items", content=body, headers=JSON)
    assert refused.status_code == 422 and ["body", "target_margin"] in [e["loc"] for e in refused.json()["detail"]]
    made = _item(owner)
    patched = owner.patch(f"/api/v1/catalog/items/{made['id']}", content='{"target_margin": %s}' % raw, headers=JSON)
    assert patched.status_code == 422 and owner.get(f"/api/v1/catalog/items/{made['id']}").json()["target_margin"] is None


def test_target_margin_is_hidden_from_readers_without_internal_pricing(signed_in, offer_templates_on):
    acme, globex = clients(signed_in), clients(signed_in, GLOBEX)
    made = _item(acme.owner, target_margin=0.4)
    assert made["target_margin"] == 0.4                                   # the owner's create response carries it
    for caller in (acme.viewer, acme.member):
        listed = [row for row in caller.get("/api/v1/catalog/items").json() if row["id"] == made["id"]]
        assert len(listed) == 1 and listed[0]["target_margin"] is None
        assert caller.get(f"/api/v1/catalog/items/{made['id']}").json()["target_margin"] is None
    for caller in (acme.owner, acme.key):
        listed = [row for row in caller.get("/api/v1/catalog/items").json() if row["id"] == made["id"]]
        assert listed[0]["target_margin"] == 0.4
        assert caller.get(f"/api/v1/catalog/items/{made['id']}").json()["target_margin"] == 0.4
    patched = acme.owner.patch(f"/api/v1/catalog/items/{made['id']}", json={"target_margin": 0.5})
    assert patched.status_code == 200 and patched.json()["target_margin"] == 0.5
    assert globex.owner.get(f"/api/v1/catalog/items/{made['id']}").status_code == 404
