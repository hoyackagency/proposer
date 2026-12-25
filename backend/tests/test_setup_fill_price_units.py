# ruff: noqa: F811 -- pytest fixtures
"""What a price is for: an hour only where the source says so (17-39-ROLLUP-PASS.md, 00:42Z and 00:47Z)."""
import json

import pytest
from sqlmodel import select

from app.models import Campaign
from app.services import settings_store
from app.services.setup_fill import price_lines
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import ROOT, accept, fields, reader  # noqa: F401
from tests.test_setup_fill_extractor import quote
from tests.test_setup_fill_onecard import read, review
from tests.test_setup_fill_worker import enabled  # noqa: F401

# The file of the staging pass: a Markdown table. The unit stands with the amount, or in a cell of its own.
LIST = ("# Acme price list 2027\n\n| Service | Price |\n|---|---|\n| Managed IT support | $85.00 per user per month |\n"
        "| Microsoft 365 backup | $4.00 per user per month |\n| New laptop setup | $180.00 per laptop one time |\n")
THREE = {"Managed IT support": (85, "$85.00 per user per month"), "Microsoft 365 backup": (4, "$4.00 per user per month"),
         "New laptop setup": (180, "$180.00 per laptop one time")}
APART = LIST.replace("| Service | Price |\n|---|---|", "| Service | Price | Unit |\n|---|---|---|").replace(".00 per", ".00 | per")


def workspace_rate(session, rate=140):
    settings_store.merge_group(session, CLIENT_ORG, "commercial", lambda _: {"default_billing_rate": rate}, actor=OLIVE)
    session.commit()


def saved(session):
    session.expire_all()
    return {row.name: (row.default_billing_rate, json.loads(row.default_pricing_table_json or "[]"))
            for row in session.exec(select(Campaign).where(Campaign.kind == "offering"))}


def rows(found):
    """{service: (its hourly rate as the card shows it, the rows of its prices)}"""
    values, out = fields(found), {}
    for path, field in values.items():
        if path.endswith("]") and path.startswith("services.offerings["):
            rate, table = values.get(path + ".default_billing_rate"), values.get(path + ".pricing_table")
            out[field["proposed"]["name"]] = (rate and rate["proposed"], table["proposed"] if table else [])
    return out


@pytest.mark.parametrize("rated", [True, False], ids=["the assistant says hourly rates", "the assistant gives no prices"])
@pytest.mark.parametrize("text", [LIST, APART], ids=["unit with the amount", "unit in its own cell"])
def test_a_price_for_a_user_and_a_month_is_never_an_hourly_rate(reader, db_session, text, rated):
    """The assistant called all three prices of the list hourly rates. The list says what each is for."""
    workspace_rate(db_session)
    reader.answers = {"services": {"commercial": {"default_billing_rate": quote(85, "| Managed IT support | $85.00")} if rated else None,
                                   "offerings": [quote({"name": name, **({"default_billing_rate": price} if rated else {})}, f"| {name} | ${price}.00")
                                                 for name, (price, _) in THREE.items()]}}
    body, found = read(reader, db_session, ("price-list-2027.md", text))
    accept(reader.client, body, "source:1")  # the file is ours
    found = review(reader, body)
    # The card: no hourly rate, of a service or of the business, and each price with its unit and period as the file states them.
    assert not [path for path in fields(found) if path.endswith("default_billing_rate")]
    shown = rows(found)
    assert {name: [(row["estimate"], row["notes"]) for row in table] for name, (_, table) in shown.items()} == {
        name: [(price, said)] for name, (price, said) in THREE.items()}
    question, = found["price_questions"]
    one, = question["lists"]
    assert {each["service"]: [(price["unit_price"], price["unit"], price["billing"]) for price in each["prices"]] for each in one["quotes"]} == {
        "Managed IT support": [(85, "user", "monthly")], "Microsoft 365 backup": [(4, "user", "monthly")], "New laptop setup": [(180, "laptop", "one_time")]}
    # "Only use as a guide": the prices stay in each service's price table, and no rate changes.
    answer = reader.client.post(f"{ROOT}/{body['id']}/apply", json={"accept": one["paths"], "edits": one["edits"], "quotes": {each["path"]: [] for each in one["quotes"]}})
    assert answer.status_code == 200, answer.text
    assert saved(db_session) == {name: (140, [{"milestone": name, "estimate": price, "notes": said}]) for name, (price, said) in THREE.items()}
    assert settings_store.get_org_settings(db_session, CLIENT_ORG).commercial.default_billing_rate == 140


@pytest.mark.parametrize(("line", "rate", "notes"), [
    ("Site audits: $150 per hour", 150, None), ("Site audits: $150/hr", 150, None), ("Site audits, hourly rate $150", 150, None),
    ("Hourly rates\n\nSite audits: $150", 150, None), ("Site audits: 150 USD an hour", 150, None),
    ("## Hourly rates\n\n| Service | Price |\n|---|---|\n| Reviews | $120 |\n| Site audits | $150 |", 150, None),
    ("| Service | Price |\n|---|---|\n| Reviews | $120 |\n| Site audits | $150 |", None, "unit not stated"),
    ("| Service | Price | Unit |\n|---|---|---|\n| Site audits | $150.00 | per user per month |", None, "$150.00 per user per month"),
    ("| Service | Price per site per month |\n|---|---|\n| Site audits | $150 |", None, "$150 per site per month"),
    ("| Service | Price | What you get |\n|---|---|---|\n| Site audits | $150 | a report |", None, "unit not stated"),
    ("| Service | Rate per hour |\n|---|---|\n| Site audits | $150 |", 150, None),
    ("Site audits: $120 to $150 per hour", 150, None), ("Site audits: $1,200 per day\nSite audits: $150 per day", None, "$150 per day"),
    ("Site audits: $150 per user per month", None, "$150 per user per month"), ("Site audits: $150 a month", None, "$150 a month"),
    ("Site audits: $150 one time", None, "$150 one time"), ("Site audits: $150", None, "unit not stated"),
    ("We bill by the hour for ad hoc work at $95.\n\nSite audits: $150", None, "unit not stated")])
def test_an_hourly_rate_is_kept_only_where_the_source_says_hour(line, rate, notes):
    for quote in ("Site audits", line.splitlines()[-1], ""):  # the quote of the service, of its price, or none
        value = price_lines.by_the_hour({"name": "Site audits", "default_billing_rate": 150}, "Acme\n" + line, quote)
        assert value.get("default_billing_rate") == rate
        assert [row.get("notes") for row in value.get("pricing_table", [])] == ([notes] if notes else [])


PASTE = ("Acme is a managed IT firm in Salem.\n\nManaged IT support: help desk, patching, backups and monitoring. $85 per user per month.\n"
         "Custom software and integrations: small apps that connect your tools. $140 an hour.\n")


def test_a_pasted_price_of_a_named_service_goes_to_that_service_and_is_asked_for_quotes(reader, db_session):
    """As the staging read gave it: the services without prices, and the price as a fact."""
    workspace_rate(db_session)
    fact = "Managed IT support including help desk, patching, backups and monitoring costs $85 per user per month."
    reader.answers = {
        "services": {"offerings": [quote({"name": "Managed IT support", "description": "Help desk, patching, backups and monitoring"},
                                         "Managed IT support: help desk, patching, backups and monitoring"),
                                   quote({"name": "Custom software and integrations"}, "Custom software and integrations")]},
        "facts": {"facts": [quote(fact, "Managed IT support: help desk, patching, backups and monitoring. $85 per user per month.")]}}
    body, found = read(reader, db_session, texts=[PASTE])
    shown = rows(found)
    assert shown["Managed IT support"] == (None, [{"milestone": "Managed IT support", "estimate": 85, "notes": "$85 per user per month"}])
    assert shown["Custom software and integrations"] == (140, [])  # said by the hour, on its own line
    question, = found["price_questions"]
    one, = question["lists"]
    service, = one["quotes"]  # "Put these prices on quotes?" is asked, as for a file
    assert (service["service"], [(price["unit_price"], price["unit"], price["billing"]) for price in service["prices"]]) == (
        "Managed IT support", [(85, "user", "monthly")])
