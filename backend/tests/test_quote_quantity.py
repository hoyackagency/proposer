# ruff: noqa: F811 -- pytest fixtures
"""A price per phone starts at 1, and says so until a person saves how many: 12 phones at $14 are $2,016 a year, not $168."""
import json

import pytest
from sqlmodel import select

from app.models import Campaign
from app.models.quote import QuoteLine
from app.services import catalog
from app.services.export_check.checks import REGISTRY, check_quantity_unsaid
from app.services.export_check.model import ExportFacts, ExportText
from app.services.quote_quantity import check_quantity, is_from
from tests.settings_fixtures import http, make_proposal, signed_in  # noqa: F401
from tests.test_catalog_api import api  # noqa: F401
from tests.test_offerings_api import body as offering_body

TABLE = [{"milestone": "Phone line", "estimate": 14, "notes": "$14 per phone per month"},
         {"milestone": "Backup watch", "estimate": 180, "notes": "$180 per month"}]


@pytest.fixture
def quoted(api, db_session):
    assert api.post("/api/v1/offerings", json={**offering_body(), "default_pricing_table_json": json.dumps(TABLE)}).status_code == 201
    row = db_session.exec(select(Campaign).where(Campaign.kind == "offering")).one()
    url = f"/api/v1/offerings/{row.offering_key}/table-prices"
    assert api.post(url, json={"prices": api.get(url).json()["prices"]}).status_code == 200
    db_session.refresh(row)
    proposal = make_proposal(db_session, row.organization_id)
    catalog.apply_offering_items(db_session, proposal, row)
    db_session.commit()
    return row, proposal, f"/api/v1/proposals/{proposal.id}/quote"


def lines(api, url):
    return {line["name"]: line for line in api.get(url).json()["lines"]}


def test_an_item_per_phone_asks_how_many_until_a_person_saves_it(api, db_session, quoted):
    row, proposal, url = quoted
    phone = lines(api, url)["Phone line"]
    assert (phone["quantity"], phone["check_quantity"]) == (1, True)
    assert not lines(api, url)["Backup watch"]["check_quantity"]  # one price a month: nothing to count
    assert api.patch(f"{url}/lines/{phone['id']}", json={"name": "Phone line"}).json()["check_quantity"], "no quantity was saved"
    saved = api.patch(f"{url}/lines/{phone['id']}", json={"quantity": 12, "quantity_basis": phone["quantity_basis"]}).json()
    assert not saved["check_quantity"]
    phone = lines(api, url)["Phone line"]
    assert phone["amount"] * 12 == 2016
    # Back to 1 on purpose: a person said it, so nothing is asked, and the service adds no second line.
    assert not api.patch(f"{url}/lines/{phone['id']}", json={"quantity": 1}).json()["check_quantity"]
    db_session.expire_all()
    assert catalog.apply_offering_items(db_session, proposal, row) == []
    line = db_session.exec(select(QuoteLine).where(QuoteLine.name == "Phone line")).one()
    assert is_from(line.quantity_basis, row.offering_key)


def test_a_hand_made_item_and_a_set_quantity_ask_nothing():
    def line(**fields):
        return QuoteLine(**{"name": "x", "unit": "phone", "quantity": 1, "quantity_basis": "offering:it", **fields})

    assert check_quantity(line())
    assert not any(map(check_quantity, (line(quantity=3), line(quantity_basis="manual"), line(unit="each"), line(unit="project"))))


def test_the_export_check_warns_and_does_not_block():
    text = ExportText(sections=[])
    hits = check_quantity_unsaid(text, ExportFacts(format="docx", unsaid_quantities=(("Phone line", "phone"),)))
    assert [hit.message for hit in hits] == [
        "Phone line is priced per phone, and the quantity is still 1. Check how many, then save the item on the Price step."]
    assert REGISTRY["quantity_unsaid"].default == "warn" and check_quantity_unsaid(text, ExportFacts(format="docx")) == []
