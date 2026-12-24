"""Changing the story points of a planned proposal: hours, price and the plan's own document move together (17-14, 11.2)."""
from decimal import Decimal as D

import pytest
from sqlmodel import Session

from app.models import Proposal
from app.schemas.estimates import MethodEstimateWrite
from app.services.estimates import choice, methods
from tests.settings_fixtures import signed_in, http  # noqa: F401
from tests.test_engine_firm_rate import chain, firm, plan_replies, sign_in_on  # noqa: F401
from tests.test_offering_planning_chain import engine, scripted  # noqa: F401


def write_of(read, points=None, **method):
    items = [i.model_copy(update={"quantity": D(str((points or {}).get(i.key, i.quantity)))}) for i in read.items]
    return MethodEstimateWrite(method=read.method.model_copy(update=method), items=items)


@pytest.fixture
def planned(engine, firm):  # noqa: F811
    row = firm(workspace=100)
    assert chain(engine, row).status == "priced"
    with Session(engine) as session:
        yield session, session.get(Proposal, row.id)


def test_a_planned_proposal_starts_from_its_plan_at_four_hours_and_its_own_price(planned):
    session, proposal = planned
    read = methods.read(session, proposal)
    assert (read.from_plan, read.used, read.method.source) == (True, False, "starting")
    assert read.method.lines[0].value == 4 and sum(i.quantity for i in read.items) == 30 and read.method.ai is None
    assert (read.without_ai.hours, read.without_ai.price, read.with_ai) == (141.7, 14170, None)  # the allowance of its run


def test_a_changed_point_moves_the_price_and_the_plan(planned):
    session, proposal = planned
    read = methods.read(session, proposal)
    first = read.items[0]
    methods.use(session, proposal, write_of(read, {first.key: first.quantity + 3}, allowance_percent=D(0)))
    after = methods.read(session, proposal)
    assert after.used and (after.without_ai.hours, after.without_ai.price) == (132, 13200)
    assert proposal.engine_offer_json is None
    document, content = methods._plan(session, proposal)
    task = next(t for t in content["tasks"] if t["id"] == first.key)
    assert D(task["story_points"]) == first.quantity + 3
    assert sum(D(b["hours"]) for b in content.get("delivery_blocks") or []) in (0, 132)


def test_other_hours_a_point_and_a_zero_point_task(planned):
    session, proposal = planned
    read = methods.read(session, proposal)
    with pytest.raises(choice.Refused, match="more than 0 points"):
        methods.use(session, proposal, write_of(read, {read.items[0].key: 0}))
    session.refresh(proposal)
    assert proposal.engine_offer_json is not None, "a refused change leaves the old price"
    line = read.method.lines[0].model_copy(update={"value": D(5)})
    methods.use(session, proposal, write_of(read, lines=[line], allowance_percent=D(0)))
    assert methods.read(session, proposal).without_ai.hours == 150
