from datetime import date
from decimal import Decimal

import pytest
from sqlmodel import select

from app.models import CatalogCostVersion
from app.offer_templates.contracts import QuoteRequest, result_hash
from app.services.offer_templates import Refusal, quoting
from tests.offer_template_api import ASK, BAD_JSON_NUMBERS, JSON, PRICED, clients, make_templated, offer_templates_on, table_counts  # noqa: F401
from tests.offer_template_fixtures import stub_template  # noqa: F401
from tests.settings_fixtures import ACME, http, signed_in  # noqa: F401

O = "/api/v1/offerings/one"
P = O + "/quote-preview"

@pytest.fixture
def world(signed_in, db_session, stub_template, offer_templates_on):
    acme = clients(signed_in)
    item = acme.owner.post("/api/v1/catalog/items", json={"name": "RMM", "kind": "recurring_service", "billing": "monthly", "unit_price": 0}).json()
    acme.item_id, acme.item = item["id"], f"/api/v1/catalog/items/{item['id']}"
    acme.costs = acme.item + "/cost-versions"
    acme.owner.post(acme.costs, json={"unit_cost": "10", "effective_from": "2026-01-01"})
    make_templated(db_session, "one", organization_id=ACME, config={**PRICED, "catalog_item_id": item["id"]})
    return acme

def _cost(body): return Decimal(body["cost_snapshot"]["entries"]["item"]["unit_cost"])
def _named(answer): return [error["loc"] for error in answer.json()["detail"]]

def test_preview_projects_by_caller_and_never_writes(world, db_session):                # FT-09
    before = table_counts(db_session)
    public, full, machine = (c.post(P, json=ASK) for c in (world.member, world.owner, world.key))
    assert public.status_code == full.status_code == machine.status_code == 200
    assert "cost_snapshot" not in public.json() and "internal" not in public.json()
    assert all("cost" not in line and "margin" not in line for line in public.json()["lines"])
    assert _cost(full.json()) == Decimal("10") and "internal" in machine.json()
    assert public.json()["content_hash"] != full.json()["content_hash"] and public.json()["content_hash"] == result_hash(public.json()) and Decimal(public.json()["lines"][0]["amount"]) == 300
    assert table_counts(db_session) == before and world.owner.get(O + "/commercial").json()["revision"] == 1

def test_a_version_replays_after_the_working_copy_changes(world):                       # AC-03
    world.owner.post(O + "/versions")
    pinned = world.owner.post(P, json={**ASK, "version": 1}).json()
    config = world.member.get(O + "/commercial").json()["config"]
    world.member.put(O + "/commercial", json={"config": {**config, "unit_price": "120"}, "expected_revision": 1})
    replay = world.owner.post(P, json={**ASK, "version": 1}).json()
    assert replay["content_hash"] == pinned["content_hash"] and Decimal(replay["lines"][0]["amount"]) == 300
    working = world.owner.post(P, json=ASK).json()
    assert working["content_hash"] != pinned["content_hash"] and Decimal(working["lines"][0]["amount"]) == 360
    assert world.owner.post(P, json={**ASK, "version": 9}).json()["code"] == "version_not_found"

def test_a_later_cost_version_leaves_an_earlier_as_of_alone(world, db_session):         # AC-20
    march = world.owner.post(P, json=ASK).json()
    world.owner.post(world.costs, json={"unit_cost": "12", "effective_from": "2026-06-01"})
    again = world.owner.post(P, json=ASK).json()
    assert again["content_hash"] == march["content_hash"] and _cost(again) == Decimal("10")
    july = world.owner.post(P, json={**ASK, "as_of": "2026-07-01"}).json()
    assert _cost(july) == Decimal("12") and july["content_hash"] != march["content_hash"]
    today = quoting.preview(db_session, "one", QuoteRequest(quantities=ASK["quantities"]), version=None, internal=True, today=date(2026, 7, 1))
    assert _cost(today) == Decimal("12") and today["cost_snapshot"]["as_of"] == "2026-07-01"

def test_simulation_is_for_callers_who_see_internal_pricing(world):                     # FT-09
    body = {**ASK, "scenarios": [{"name": "stress", "monthly_labor_hours": "60"}]}
    refused = world.member.post(O + "/simulate", json=body)
    assert refused.status_code == 403 and refused.json()["code"] == "internal_pricing_required"
    for client in (world.owner, world.key):
        answer = client.post(O + "/simulate", json=body)
        assert answer.status_code == 200 and set(answer.json()) == {"quote", "risk"}
        assert [s["name"] for s in answer.json()["risk"]["scenarios"]] == ["stress"]
    many = lambda n: {**ASK, "scenarios": [{"name": f"s{i}", "discount_percent": "1"} for i in range(n)]}  # noqa: E731
    assert world.owner.post(O + "/simulate", json=many(20)).status_code == 200
    refused = world.owner.post(O + "/simulate", json=many(21))           # each scenario can rerun the quote: the count is capped
    assert refused.status_code == 422 and ["body", "scenarios"] in _named(refused)

def test_discovery_schema(world):
    assert world.viewer.get(O + "/discovery-schema?selected=a&selected=b").json() == {"fields": ["units"], "selected": ["a", "b"]}
    assert world.viewer.get(O + "/discovery-schema?version=9").json()["code"] == "version_not_found"

def test_archived_disabled_and_unknown_fail_closed(world, db_session):                 # AC-19, AC-21, FT-12
    world.owner.post(O + "/versions")
    world.owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": False})
    off = world.owner.post(P, json={**ASK, "version": 1})
    assert off.status_code == 409 and off.json()["code"] == "commercial_template_disabled" and "lines" not in off.json()
    assert world.viewer.get(O + "/versions/1").status_code == 200
    world.owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": True})
    world.owner.post(O + "/archive")
    assert world.owner.post(P, json=ASK).json()["code"] == "offering_archived"
    assert world.member.post(O + "/clone", json={"offering_key": "c1", "name": "C"}).json()["code"] == "offering_archived"
    make_templated(db_session, "ghost", organization_id=ACME, commercial_template="consulting")
    ghost = world.owner.post("/api/v1/offerings/ghost/quote-preview", json=ASK)
    assert ghost.status_code == 409 and ghost.json()["code"] == "commercial_template_unavailable" and "lines" not in ghost.json()

def test_a_deleted_catalog_item_is_a_missing_cost_and_the_version_stays_readable(world, db_session):
    assert world.owner.put(f"{O}/items/{world.item_id}", json={"item_id": world.item_id}).status_code == 200
    world.owner.post(O + "/versions")
    v1 = world.owner.get(O + "/versions/1").json()
    assert [i["item_id"] for i in v1["content"]["items"]] == [world.item_id]
    assert world.owner.delete(world.item).status_code == 204          # cascades the cost versions and the offering item
    assert db_session.exec(select(CatalogCostVersion)).all() == []
    assert world.owner.get(O + "/versions/1").json() == v1            # the snapshot is untouched
    assert world.member.get(O + "/commercial").json()["has_unpublished_changes"] is True
    assert world.member.post(O + "/commercial/validate").status_code == 200
    for body in (ASK, {**ASK, "version": 1}):
        answer = world.owner.post(P, json=body)
        entry = answer.json()["cost_snapshot"]["entries"]["item"]
        assert answer.status_code == 200 and (entry["unit_cost"], entry["ref_id"], entry["replayable"]) == (None, world.item_id, False)
    assert world.owner.get(world.costs).json()["code"] == "catalog_item_not_found"       # 404, not 500

@pytest.mark.parametrize("raw", BAD_JSON_NUMBERS)
def test_a_request_number_that_is_not_finite_or_exact_is_a_422_naming_the_field(world, raw):
    quantity = world.owner.post(P, content='{"quantities": {"units": {"value": %s, "source": "confirmed"}}}' % raw, headers=JSON)
    assert quantity.status_code == 422 and ["body", "quantities", "units", "value"] in _named(quantity)
    discount = world.owner.post(P, content='{"quantities": {}, "discount_percent": %s}' % raw, headers=JSON)
    assert discount.status_code == 422 and ["body", "discount_percent"] in _named(discount)
    scenario = world.owner.post(O + "/simulate", content='{"scenarios": [{"name": "s", "labor_hours_multiplier": %s}]}' % raw, headers=JSON)
    assert scenario.status_code == 422 and ["body", "scenarios", 0, "labor_hours_multiplier"] in _named(scenario)

def test_boundary_values_reach_the_template_and_never_raise(world, db_session):
    zero = world.owner.post(P, json={**ASK, "quantities": {"units": {"value": "0", "source": "confirmed"}}})
    assert zero.status_code == 200 and Decimal(zero.json()["lines"][0]["amount"]) == 0       # zero is a quantity, not unknown
    assert Decimal(zero.json()["quantities"]["units"]["value"]) == 0
    unknown = world.owner.post(P, json={**ASK, "quantities": {"units": {"value": None}}})
    assert unknown.status_code == 200 and unknown.json()["lines"] == [] and unknown.json()["issues"] != []
    for extra in ({"discount_percent": "100"}, {"discount_percent": "-5"}, {"discount_percent": "250.5"},
                  {"term_months": 0}, {"term_months": -12}):                              # ranges are the template's to judge
        answer = world.owner.post(P, json={**ASK, **extra})
        assert answer.status_code == 200 and Decimal(answer.json()["lines"][0]["amount"]) == 300, extra
    for url in (P, O + "/simulate"):                                                      # a future as_of is the service's to refuse
        future = world.owner.post(url, json={**ASK, "as_of": "2099-01-01"})
        assert future.status_code == 422 and future.json() == {"detail": "as_of cannot be after today.", "code": "as_of_in_future"}
    ask = lambda day: QuoteRequest(quantities=ASK["quantities"], as_of=day)
    on_the_day = quoting.preview(db_session, "one", ask(date(2026, 7, 1)), version=None, internal=True, today=date(2026, 7, 1))
    assert on_the_day["cost_snapshot"]["as_of"] == "2026-07-01"                           # today itself is allowed
    with pytest.raises(Refusal) as refused:
        quoting.simulate(db_session, "one", ask(date(2026, 7, 2)), [], version=None, today=date(2026, 7, 1))
    assert (refused.value.status, refused.value.code) == (422, "as_of_in_future")
    for extra in ({"term_months": 1.5}, {"term_months": "soon"}, {"mode": "final"}, {"as_of": "tomorrow"}, {"version": 0}, {"surprise": 1}):
        assert world.owner.post(P, json={**ASK, **extra}).status_code == 422, extra

def test_an_integer_beyond_the_integer_column_is_a_422_not_a_500(world):   # never a 500 (SQLite OverflowError, Postgres DataError)
    big, edge = 99999999999999999999, 2_147_483_648
    for number in (big, edge):
        for caller in (world.viewer, world.owner):
            assert caller.get(f"{O}/versions/{number}").status_code == 422
        assert world.viewer.get(f"{O}/discovery-schema?version={number}").status_code == 422
        for url in (P, O + "/simulate"):
            answer = world.owner.post(url, json={**ASK, "version": number})
            assert answer.status_code == 422 and ["body", "version"] in _named(answer)
        stale = world.member.put(O + "/commercial", json={"config": PRICED, "expected_revision": number})
        assert stale.status_code == 422 and ["body", "expected_revision"] in _named(stale)
    # the largest stored revision still leaves room for the next one (SET revision = expected + 1)
    assert world.member.put(O + "/commercial", json={"config": PRICED, "expected_revision": 2_147_483_647}).status_code == 422
    assert world.owner.get(f"{O}/versions/2147483647").json()["code"] == "version_not_found"
    assert world.member.put(O + "/commercial", json={"config": PRICED, "expected_revision": 2_147_483_646}).json()["code"] == "stale_revision"
