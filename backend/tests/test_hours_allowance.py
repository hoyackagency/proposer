"""The hours an automatic price adds to the expected ones are shown to the firm, and to nobody else (17-14 step 1, item 3).

30 points at 4 hours are 120 hours; the engine bills 141.7. The percentage is the run's own: 18% here, 31% for another."""

from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlmodel import Session

from app.api.routes.engine_runs import engine_offer_status
from app.models import Proposal
from app.services import quote, quote_view
from app.services.engine_pricing import hours_allowance, offer_status
from app.services.engine_runs import service
from tests.settings_fixtures import ACME, CLIENT_ORG
from tests.test_engine_firm_rate import chain, drafted, engine, export, firm, plan_replies, scripted, sign_in_on  # noqa: F401

SHOWN = {"expected_hours": 120.0, "percent": 18.1, "priced_hours": 141.7,
         "text": "120.0 hours + 18% allowance = 141.7 hours"}


def run_with(percentile, **hours):
    return SimpleNamespace(priced_percentile=percentile, hours=hours)


@pytest.mark.parametrize("percentile, hours, percent, text", [
    (70, {"P50": "120.0", "P70": "141.7", "P80": "156.6"}, 18.1, "120.0 hours + 18% allowance = 141.7 hours"),
    (80, {"P50": "120.0", "P70": "141.7", "P80": "156.6"}, 30.5, "120.0 hours + 31% allowance = 156.6 hours"),
    (70, {"P50": "120.0", "P70": "159.6", "P80": "189.6"}, 33.0, "120.0 hours + 33% allowance = 159.6 hours"),
    (70, {"P50": "1200.0", "P70": "1204.0", "P80": "1210.0"}, 0.3, "1,200.0 hours + less than 1% allowance = 1,204.0 hours"),
])
def test_the_percentage_is_the_runs_own(percentile, hours, percent, text):
    shown = hours_allowance(run_with(percentile, **hours))
    assert (shown.percent, shown.text) == (percent, text)


def test_a_price_with_nothing_added_has_no_allowance():
    assert hours_allowance(run_with(50, P50="120.0", P70="141.7", P80="156.6")) is None


@pytest.mark.parametrize("org", [CLIENT_ORG, ACME])
def test_the_price_page_and_the_estimate_show_it(engine, firm, drafted, org):  # noqa: F811
    proposal = firm(proposal=100, org=org)
    chain(engine, proposal)
    with Session(engine) as session:
        assert engine_offer_status(proposal.id, session)["hours_allowance"] == SHOWN
        assert quote_view.read_quote(session, session.get(Proposal, proposal.id)).hours_allowance is None, "no draft, no price"
    drafted(proposal)
    with Session(engine) as session:
        read = quote_view.read_quote(session, session.get(Proposal, proposal.id))
        assert read.hours_allowance.model_dump() == SHOWN
        assert read.totals.labor_total == 14170, "the price itself is the same"


def test_a_price_that_is_not_automatic_has_none(engine, firm):  # noqa: F811
    proposal = firm(client=100)
    with Session(engine) as session:
        assert "hours_allowance" not in engine_offer_status(proposal.id, session)
        assert quote_view.read_quote(session, session.get(Proposal, proposal.id)).hours_allowance is None


def test_nothing_a_client_can_read_names_it(engine, firm, drafted):  # noqa: F811
    proposal = firm(client=100)
    chain(engine, proposal)
    drafted(proposal)
    document = export(engine, proposal.id)
    with Session(engine) as session:
        row = session.get(Proposal, proposal.id)
        view, _ = offer_status(session, row)
        run = service.get_run(session, row.id, UUID(view.run_id))
        draft = quote_view.bound_latest_draft(session, row)
        texts = [document, str(service.client_view(run)), quote.frozen_content(row, draft, None)[0],
                 str(quote_view.review_document(row, draft))]
    for text in texts:
        assert "allowance" not in text.lower() and "18%" not in text
