from datetime import date

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.models import Client, Proposal
from app.services.engine_pricing import engine_offer_view, offer_status
from app.services.engine_runs import service
from tests.engine_run_fixtures import synthetic_input


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client); session.commit()
        proposal = Proposal(client_id=client.id, title="Acme build")
        session.add(proposal); session.commit(); session.refresh(proposal)
        yield session, proposal


def offered(session, proposal, row_id="R2@30", **capacity):
    run = service.create_run(session, proposal.id, synthetic_input(resources_max=4, **capacity))
    service.adopt(session, proposal.id, run.id)
    service.set_offer(session, proposal.id, run.id, row_id)
    session.refresh(proposal)
    return run


def test_no_offer_means_no_view(db) -> None:
    session, proposal = db
    assert offer_status(session, proposal) == (None, None)


def test_view_carries_the_offer_and_alternatives(db) -> None:
    session, proposal = db
    run = offered(session, proposal)
    view = engine_offer_view(session, proposal)
    assert view.run_id == str(run.id) and view.row["row_id"] == "R2@30"
    assert [a["row_id"] for a in view.alternatives] == ["R1@30", "R3@30", "R4@30"]
    assert view.uses_premium is False and set(view.hours) == {"P50", "P70", "P80"}


def test_milestone_dates_are_ordered_and_end_on_the_offer_date(db) -> None:
    session, proposal = db
    offered(session, proposal)
    view = engine_offer_view(session, proposal)
    days = [date.fromisoformat(d["end_date"]) for d in view.milestone_dates]
    assert days == sorted(days) and days[-1] == date.fromisoformat(view.row["end_date"])
    assert [d["id"] for d in view.milestone_dates] == [m["id"] for m in view.milestones]


def test_stale_commercial_settings_disable_the_view(db) -> None:
    session, proposal = db
    offered(session, proposal)
    proposal.upwork_safe = True
    session.add(proposal); session.commit()
    view, reason = offer_status(session, proposal)
    assert view is None and "upwork_safe" in reason


def test_unadopted_or_unpriced_offers_are_stale(db) -> None:
    session, proposal = db
    run = offered(session, proposal)
    other = service.create_run(session, proposal.id, synthetic_input(paces=[30, 60]))
    proposal.engine_offer_json = f'{{"run_id": "{other.id}", "row_id": "R1@30"}}'
    session.add(proposal); session.commit()
    assert "no longer the adopted run" in offer_status(session, proposal)[1]
    proposal.engine_offer_json = f'{{"run_id": "{run.id}", "row_id": "R9@30"}}'
    session.add(proposal); session.commit()
    assert "not a priced row" in offer_status(session, proposal)[1]


def test_premium_package_line_discloses_the_specialized_rate(db) -> None:
    from tests.test_mixed_estimate import delivery_package, security_package, sfp_package
    from tests.test_mixed_pipeline import mixed_input

    session, proposal = db
    run = service.create_run(session, proposal.id,
                             mixed_input([sfp_package(), delivery_package(), security_package(premium=True)]))
    assert not any(r["requirement"].get("premium") for r in run.inputs["requirements"])
    service.adopt(session, proposal.id, run.id)
    service.set_offer(session, proposal.id, run.id, "R1@30")
    session.refresh(proposal)
    assert engine_offer_view(session, proposal).uses_premium is True


# --- an approved rate is a stamped commercial input ---------------------------------------------------------------
def _rate(session, proposal, value) -> None:
    proposal.billing_rate_override = value
    session.add(proposal); session.commit()


def test_offer_at_the_approved_rate_is_live_and_the_view_carries_it(db) -> None:
    session, proposal = db
    _rate(session, proposal, 150)
    offered(session, proposal)
    view, reason = offer_status(session, proposal)
    assert reason is None and view.row["unit"] == "150" and view.approved_rate == "150"


@pytest.mark.parametrize("later", [175, None])
def test_changing_or_removing_the_rate_after_the_offer_makes_it_stale(db, later) -> None:
    session, proposal = db
    _rate(session, proposal, 150)
    offered(session, proposal)
    _rate(session, proposal, later)
    view, reason = offer_status(session, proposal)
    assert view is None and "approved_rate" in reason and "re-run the engines" in reason


def test_adding_a_rate_after_an_unrated_offer_makes_it_stale(db) -> None:
    session, proposal = db
    offered(session, proposal)
    assert offer_status(session, proposal)[1] is None
    _rate(session, proposal, 150)
    view, reason = offer_status(session, proposal)
    assert view is None and "approved_rate" in reason
