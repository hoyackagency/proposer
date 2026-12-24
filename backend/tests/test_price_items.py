# ruff: noqa: F811 -- pytest fixtures
"""Prices confirmed in setup or on a service become quote items of its new proposals (17-16, G11 and G9): with a yes,
once, by month or year as stated, and never a price that is open or by the hour."""
import json
from uuid import UUID

import pytest
from app.models import Campaign
from app.models.quote import CatalogItem, OfferingItem, QuoteLine
from app.services import catalog, price_items
from app.services import proposal_writer_service as pws
from app.services.estimates import listed
from sqlmodel import select
from tests.settings_fixtures import http, make_proposal, signed_in  # noqa: F401
from tests.test_catalog_api import api, make  # noqa: F401
from tests.test_offerings_api import body as offering_body
from tests.test_setup_fill_autofill import ROOT
from tests.test_setup_fill_decide import RATE, S, batch, owner, rated  # noqa: F401

TABLE = [{"milestone": "Backup watch", "scope": "Daily checks", "estimate": 180, "notes": "$180 per month"},
         {"milestone": "Help desk", "estimate": 25, "notes": "$25 per user per month"},
         {"milestone": "Domain", "estimate": 40, "notes": "$40 a year"}, {"milestone": "Laptop setup", "estimate": 95},
         {"milestone": "Audit", "estimate": 300, "notes": "from $300"}, {"milestone": "Clean up", "estimate": 100, "notes": "$100 to $200"},
         {"milestone": "On-site", "estimate": 95, "notes": "$95 per hour"}, {"milestone": "Hourly rate", "estimate": 95},
         {"milestone": "Move", "hours": 10, "estimate": 950}]
FIRM = [("Backup watch", 180, "each", "monthly"), ("Help desk", 25, "user", "monthly"), ("Domain", 40, "each", "annual"),
        ("Laptop setup", 95, "each", "one_time")]
OPEN = ["Audit", "Clean up", "On-site", "Hourly rate", "Move"]


def _rows(prices):
    return [(one["name"], one["unit_price"], one["unit"], one["billing"]) for one in prices]


def _lines(session, proposal_id):
    session.expire_all()
    return [(line.name, float(line.unit_price), line.unit, line.billing) for line in session.exec(
        select(QuoteLine).where(QuoteLine.proposal_id == proposal_id).order_by(QuoteLine.position))]


@pytest.fixture
def service(api, db_session):
    assert api.post("/api/v1/offerings", json={**offering_body(), "default_pricing_table_json": json.dumps(TABLE)}).status_code == 201
    row = db_session.exec(select(Campaign).where(Campaign.kind == "offering")).one()
    return row, f"/api/v1/offerings/{row.offering_key}/table-prices"


# ---- the question on a service ----

def test_a_yes_on_the_service_puts_its_firm_prices_on_new_proposals_once(api, db_session, service):
    row, url = service
    old = make_proposal(db_session, row.organization_id)
    asked = api.get(url).json()
    assert _rows(asked["prices"]) == FIRM and asked["left_out"] == OPEN and asked["answer"] is None
    new = make_proposal(db_session, row.organization_id)
    assert catalog.apply_offering_items(db_session, new, row) == []  # by the hour, and nobody said yes
    answer = api.post(url, json={"prices": asked["prices"]})
    assert answer.status_code == 200 and answer.json() == {"answer": "yes", "prices": [], "left_out": []}
    for _ in range(2):
        db_session.refresh(row)
        catalog.apply_offering_items(db_session, new, row)
        db_session.commit()
    assert _lines(db_session, new.id) == FIRM and _lines(db_session, old.id) == []
    assert api.post(url, json={"prices": asked["prices"]}).status_code == 409
    db_session.refresh(row)
    table = json.loads(row.default_pricing_table_json)
    row.default_pricing_table_json = json.dumps([*table, {"milestone": "Phone line", "estimate": 20, "notes": "monthly"}])
    db_session.add(row)
    db_session.commit()
    assert _rows(api.get(url).json()["prices"]) == [("Phone line", 20, "each", "monthly")]  # only what is new


def test_a_no_changes_nothing_and_is_not_asked_again(api, db_session, service):
    row, url = service
    before = row.default_pricing_table_json
    assert api.post(url, json={"prices": []}).json() == {"answer": "no", "prices": [], "left_out": []}
    assert api.get(url).json()["prices"] == []
    db_session.refresh(row)
    assert row.default_pricing_table_json == before and db_session.exec(select(CatalogItem)).all() == []
    assert api.patch(f"/api/v1/offerings/{row.offering_key}", json={"description": "Other words"}).status_code == 200
    assert api.get(url).json() == {"answer": "no", "prices": [], "left_out": []}


def test_what_the_person_changes_or_leaves_out_on_the_question_is_what_counts(api, db_session, service):
    row, url = service
    first, second = api.get(url).json()["prices"][:2]
    assert api.post(url, json={"prices": [{**first, "unit_price": 199.5, "billing": "annual"}, second]}).json()["prices"] == []
    db_session.refresh(row)
    assert json.loads(row.default_pricing_table_json)[0] == {**TABLE[0], "estimate": 199.5, "notes": "$199.50 per year"}
    proposal = make_proposal(db_session, row.organization_id)
    catalog.apply_offering_items(db_session, proposal, row)
    db_session.commit()
    assert _lines(db_session, proposal.id) == [("Backup watch", 199.5, "each", "annual"), FIRM[1]]


def _set_table(api, row, table):
    assert api.patch(f"/api/v1/offerings/{row.offering_key}", json={"default_pricing_table_json": json.dumps(table)}).status_code == 200


def _new_lines(session, row):
    proposal = make_proposal(session, row.organization_id)
    catalog.apply_offering_items(session, proposal, row)
    session.commit()
    return _lines(session, proposal.id)


def test_a_price_that_is_corrected_after_a_yes_is_asked_about_again(api, db_session, service):
    row, url = service
    api.post(url, json={"prices": api.get(url).json()["prices"]})
    item = db_session.exec(select(CatalogItem).where(CatalogItem.name == "Help desk")).one()
    assert api.patch(f"/api/v1/catalog/items/{item.id}", json={"unit_price": 30}).status_code == 200
    assert api.get(url).json()["prices"] == []  # changed by hand on the item, not in the table
    corrected = ("Backup watch", 220, "each", "monthly")
    _set_table(api, row, [{**TABLE[0], "estimate": 220, "notes": "$220 per month"}, *TABLE[1:]])
    asked = api.get(url).json()
    assert asked["answer"] == "yes" and _rows(asked["prices"]) == [corrected]
    assert api.post(url, json={"prices": asked["prices"]}).json()["prices"] == []
    assert _new_lines(db_session, row) == [corrected, ("Help desk", 30, "user", "monthly"), *FIRM[2:]]
    _set_table(api, row, TABLE)
    assert api.post(url, json={"prices": []}).json()["prices"] == []  # a no to the changed price leaves the others
    assert _new_lines(db_session, row) == [("Help desk", 30, "user", "monthly"), *FIRM[2:]]


@pytest.mark.parametrize(("rows", "billing", "result"), [
    ([{"milestone": "Backup watch", "estimate": 180, "notes": "Includes a restore test. Not for firms above 50 people."}], "monthly",
     [(180, "$180 per month. Includes a restore test. Not for firms above 50 people.")]),
    ([{"milestone": "Support", "scope": "Small", "estimate": 100}, {"milestone": "Support", "scope": "Large", "estimate": 300, "notes": "Up to 40 seats"}],
     "monthly", [(100, "$100 per month"), (300, "Up to 40 seats")]),
    ([{"milestone": "Phones", "estimate": 25, "notes": "$25 per user per month, with voicemail"}], "annual", [(25, "$25 per user per year, with voicemail")])])
def test_how_often_a_price_is_due_changes_only_its_own_row_and_keeps_the_note(api, db_session, service, rows, billing, result):
    row, url = service
    _set_table(api, row, rows)
    price, = api.get(url).json()["prices"]
    assert api.post(url, json={"prices": [{**price, "billing": billing}]}).json()["prices"] == []
    db_session.refresh(row)
    table = json.loads(row.default_pricing_table_json)
    assert [(one["estimate"], one["notes"]) for one in table] == result
    assert _rows([one.model_dump() for one in price_items.offered(table, row.name)[0]])[0] == (price["name"], price["unit_price"], price["unit"], billing)
    item = db_session.exec(select(CatalogItem)).one()
    assert (item.billing, item.description) == (billing, rows[0].get("scope", ""))


def test_an_item_that_another_service_shares_keeps_its_price_there(api, db_session, service):
    row, url = service
    shared = make(api, name="Backup watch", unit_price=150)
    other = api.post("/api/v1/offerings", json={**offering_body(), "name": "Other", "profile": {**offering_body()["profile"], "key": "other_care"}})
    assert other.status_code == 201, other.text
    for key in (row.offering_key, "other_care"):
        assert api.put(f"/api/v1/offerings/{key}/items/{shared['id']}", json={"item_id": shared["id"]}).status_code == 200
    prices = api.get(url).json()["prices"]
    assert "Backup watch" not in [one["name"] for one in prices]  # it is an item already
    made = price_items.put(db_session, row, price_items.offered(row.default_pricing_table_json, row.name)[0][:1])
    db_session.commit()
    assert db_session.get(CatalogItem, UUID(shared["id"])).unit_price == 150
    proposal = make_proposal(db_session, row.organization_id)
    catalog.apply_offering_items(db_session, proposal, row)
    assert _lines(db_session, proposal.id) == FIRM[:1]
    price_items.take_back(db_session, row, made)
    db_session.commit()
    mapping = db_session.exec(select(OfferingItem).where(OfferingItem.offering_id == row.id)).one()
    assert str(mapping.item_id) == shared["id"] and price_items.answer(row).says is None


# ---- a service that is added to a proposal later ----

def test_a_service_added_later_offers_its_items_and_adds_them_only_when_told(api, db_session, service):
    row, url = service
    api.post(url, json={"prices": api.get(url).json()["prices"]})
    proposal = make_proposal(db_session, row.organization_id)
    quote = f"/api/v1/proposals/{proposal.id}/quote"
    assert api.get(f"{quote}/offering-items").json() == {"service": None, "items": []}
    assert api.patch(f"/api/v1/proposals/{proposal.id}", json={"offering_key": row.offering_key}).status_code == 200
    offered = api.get(f"{quote}/offering-items").json()
    assert offered["service"] == row.name and _rows(offered["items"]) == FIRM and _lines(db_session, proposal.id) == []
    assert api.post(f"{quote}/apply-offering").status_code == 200
    assert _lines(db_session, proposal.id) == FIRM and api.get(f"{quote}/offering-items").json()["items"] == []


def test_the_writer_is_not_told_a_price_a_second_time(db_session, service):
    row, _ = service
    lines = [QuoteLine(name="Backup watch", quantity_basis=f"offering:{row.offering_key}", position=0, billing="monthly", kind="recurring_service")]
    before, after = pws._campaign_context_block([row]), pws._campaign_context_block([row], quote_lines=lines)
    assert "Backup watch" in before and "Backup watch" not in after and "Help desk" in after


# ---- setup ----

ONE = {S % 0: {"name": "Network care", "pricing_table": TABLE}}
PRICES = (S % 0) + ".pricing_table"


def _question(batch):
    return batch.client.get(f"{ROOT}/{batch.id}").json()["price_questions"][0]["lists"][0]


def _new_proposal(batch):
    row = batch.services()["Network care"]
    proposal = make_proposal(batch.session, row.organization_id)
    catalog.apply_offering_items(batch.session, proposal, row)
    batch.session.commit()
    return _lines(batch.session, proposal.id)


def test_a_yes_in_setup_makes_the_prices_quote_items_and_undo_takes_them_back(batch):
    rated(batch).add(ONE).save()
    one, = _question(batch)["quotes"]
    assert (one["path"], one["service"], one["left_out"]) == (PRICES, "Network care", OPEN) and _rows(one["prices"]) == FIRM
    assert batch.session.exec(select(CatalogItem)).all() == []  # nothing without a yes
    batch.post("apply", accept=[PRICES], quotes={PRICES: one["prices"]})
    assert _new_proposal(batch) == FIRM
    batch.save()
    assert len(batch.session.exec(select(OfferingItem)).all()) == 4  # nothing a second time
    batch.post("undo", paths=[PRICES])
    assert _new_proposal(batch) == [] and price_items.answer(batch.services()["Network care"]).says is None
    assert batch.session.exec(select(CatalogItem).where(CatalogItem.active)).all() == []


def test_a_no_in_setup_keeps_the_table_and_without_an_answer_the_service_asks(batch):
    rated(batch).add(ONE).save()
    batch.post("apply", accept=[PRICES], quotes={PRICES: []})
    row = batch.services()["Network care"]
    assert json.loads(row.default_pricing_table_json) and price_items.question(batch.session, row).answer == "no" and _new_proposal(batch) == []
    batch.add({S % 0: {"name": "Phones", "pricing_table": TABLE[:1]}}).save()
    batch.accept(PRICES)
    assert [one.name for one in price_items.question(batch.session, batch.services()["Phones"]).prices] == ["Backup watch"]


def test_a_no_to_a_newer_price_list_takes_the_earlier_prices_off_quotes_and_undo_puts_them_back(batch):
    rated(batch).add(ONE).save()
    batch.post("apply", accept=[PRICES], quotes={PRICES: _question(batch)["quotes"][0]["prices"]})
    assert _new_proposal(batch) == FIRM
    row = batch.services()["Network care"]
    by_hand = batch.session.exec(select(CatalogItem).where(CatalogItem.name == "Domain")).one()
    by_hand.unit_price = 45
    row.default_pricing_table_json = json.dumps([{**TABLE[0], "estimate": 220, "notes": "$220 per month"}, *TABLE[1:]])
    batch.session.commit()
    made = json.loads(json.dumps(price_items.refuse(batch.session, row)))  # as setup keeps it
    batch.session.commit()
    kept = ("Domain", 45, "each", "annual")
    assert _new_proposal(batch) == [kept] and price_items.question(batch.session, row).prices == []
    price_items.take_back(batch.session, row, made)
    batch.session.commit()
    assert _new_proposal(batch) == [*FIRM[:2], kept, FIRM[3]] and price_items.answer(row).says == "yes"
    price_items.put(batch.session, row, price_items.offered(row.default_pricing_table_json, row.name)[0][:1])  # the others without a tick
    batch.session.commit()
    assert _new_proposal(batch) == [("Backup watch", 220, "each", "monthly"), kept]


def test_prices_of_a_service_that_waits_for_the_hourly_rate_come_with_it(batch):
    batch.add({**ONE, RATE: 90}).save()
    changed = [{**_question(batch)["quotes"][0]["prices"][0], "unit_price": 200}]
    batch.post("apply", accept=[PRICES], quotes={PRICES: changed})
    assert batch.services() == {} and batch.session.exec(select(CatalogItem)).all() == []
    batch.accept(RATE)
    assert _new_proposal(batch) == [("Backup watch", 200, "each", "monthly")]
    assert json.loads(batch.services()["Network care"].default_pricing_table_json)[0]["estimate"] == 200


def test_setup_refuses_an_open_price_as_a_quote_item(batch):
    rated(batch).add(ONE).save()
    audit = {"name": "Audit", "unit_price": 300, "unit": "each", "billing": "one_time"}
    batch.post("apply", 422, accept=[PRICES], quotes={PRICES: [audit]})
    batch.post("apply", 422, accept=[S % 0], quotes={PRICES: []})
    assert batch.session.exec(select(CatalogItem)).all() == []


@pytest.mark.parametrize(("price", "name", "text", "notes", "result"), [
    (300, "Site audit", "Site audit from $300\nSetup $300", "", "from $300"), (300, "Setup", "Site audit from $300\nSetup $300", "", ""),
    (99, "Backup", "Backup: $99/month", "Includes restores", "$99/month. Includes restores"), (100, "Clean up", "Clean up $100 - $200", "", "$100 - $200"),
    (25, "Help desk", "Help desk $25 per user per month", "per user per month", "per user per month"), (500, "Rack", "Rack $500+", "", "$500+")])
def test_the_words_a_reader_lost_come_back_from_the_source(price, name, text, notes, result):
    assert listed.with_words(notes, listed.said_of(price, name, text)) == result
