"""The method a firm starts with counts for its NEW plans: hours a point, hours a week and allowance (owner, 12-24). A firm
that marked none, and every plan that exists, keeps its price: 120 hours, 141.7 with the allowance, $14,170 at $100."""
import json
from decimal import Decimal as D

import pytest
from sqlmodel import Session, select

from app.models import EngineRun, Proposal
from app.schemas.estimation_method import MethodAI
from app.schemas.org_settings import EstimationSettings
from app.services import hermes_client
from app.services.engine_pricing import hours_allowance
from app.services.estimation_evidence.replay import replay_run, verify_run
from app.services.estimates import methods, start
from app.services.settings_store import write_group
from tests.settings_fixtures import CLIENT_ORG, _TEST_ACTOR, signed_in, http  # noqa: F401
from tests.test_engine_firm_rate import chain, firm, offered, plan_120, sign_in_on  # noqa: F401
from tests.test_offering_planning_chain import engine, scripted  # noqa: F401

POINTS = methods.READY[0]


def ours(each=6, week=20, allowance=10, **fields):
    line = POINTS.lines[0].model_copy(update={"value": None if each is None else D(str(each))})
    return POINTS.model_copy(update={"key": "ours", "name": "Our points", "source": "judgment", "lines": [line],
                                     "hours_per_week": D(str(week)), "allowance_percent": D(str(allowance)), **fields})


def settings(engine, method, default="ours"):  # noqa: F811
    with Session(engine) as session:
        write_group(session, CLIENT_ORG, "estimation", EstimationSettings(methods=[method], default=default),
                    expected_version=None, actor=_TEST_ACTOR)


@pytest.fixture
def plan_replies(scripted, monkeypatch):  # noqa: F811
    """The model answers with 4 hours a point; the repair and the dry run of the real call follow, as in hermes_client."""
    real = hermes_client.chat_json

    def chat_json(profile, system, user, model_cls, **options):
        reply = real(profile, system, user, model_cls, **options)
        if json.loads(user)["document_kind"] != "jira_plan":
            return reply
        scripted["system"] = system
        plan = model_cls.model_validate(options["repair"](plan_120()))
        options["check"](plan)
        return plan

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    return scripted


def read_offer(session, row):
    view, reason = offered(session, row.id)
    assert reason is None
    return view, session.get(Proposal, row.id)


def test_a_new_plan_is_made_and_priced_with_the_firms_own_numbers(engine, firm, scripted):  # noqa: F811
    row = firm(workspace=100)
    settings(engine, ours())
    assert chain(engine, row).status == "priced"
    with Session(engine) as session:
        view, proposal = read_offer(session, row)
        assert (view.hours["P50"], view.row["billed_hours"], view.row["fee"]) == ("180.0", "198.0", "19800.00")
        assert (view.row["resources"], D(view.row["pace"]), D(view.row["weeks"])) == (1, 20, D("9.9"))
        assert hours_allowance(view).text == "180.0 hours + 10% allowance = 198.0 hours"
        _, content = methods._plan(session, proposal)  # the plan document says the same
        assert {D(task["hours_per_story_point"]) for task in content["tasks"]} == {D(6)}
        assert sum(D(block["hours"]) for block in content.get("delivery_blocks") or []) in (0, 180)
        run = session.exec(select(EngineRun).where(EngineRun.proposal_id == row.id)).one()
        assert (verify_run(run).status, replay_run(session, row.id, run.id).status) == ("intact", "reproduced")
        read = methods.read(session, proposal)
        assert (read.from_plan, read.plan_hours_per_point, read.method.name) == (True, 6, "Our points")
        assert (read.without_ai.hours, read.without_ai.price, read.without_ai.weeks) == (198, 19800, 9.9)


def test_a_later_change_in_settings_leaves_the_proposal_alone(engine, firm):  # noqa: F811
    row = firm(workspace=100)
    settings(engine, ours())
    chain(engine, row)
    settings(engine, ours(each=9, week=40, allowance=50, version=2))
    with Session(engine) as session:
        view, proposal = read_offer(session, row)
        assert (view.row["billed_hours"], view.row["fee"]) == ("198.0", "19800.00")
        read = methods.read(session, proposal)
        assert (read.method.lines[0].value, read.without_ai.price, read.without_ai.weeks) == (6, 19800, 9.9)
        assert start.hours_a_point(start.for_new_plan(session, proposal)) == 6, "writing the plan again keeps its numbers"


@pytest.mark.parametrize("method, default", [
    (None, None), (ours(), None), (ours(each=None), "ours"), (ours(archived=True), "ours"),
    (methods.READY[3].model_copy(update={"key": "ours"}), "ours"),  # counted work: no plan can be sized with it
])
def test_without_a_marked_point_method_the_golden_price_stays(engine, firm, method, default):  # noqa: F811
    row = firm(workspace=100)
    if method is not None:
        settings(engine, method, default)
    assert chain(engine, row).status == "priced"
    with Session(engine) as session:
        view, _ = read_offer(session, row)
        assert (view.hours["P50"], view.row["billed_hours"], view.row["fee"], view.own_method) == ("120.0", "141.7", "14170.00", None)


def test_an_existing_plan_keeps_its_price_when_a_method_is_marked_later(engine, firm):  # noqa: F811
    row = firm(workspace=100)
    chain(engine, row)
    settings(engine, ours())
    with Session(engine) as session:
        view, proposal = read_offer(session, row)
        assert (view.row["billed_hours"], view.row["fee"]) == ("141.7", "14170.00")
        assert start.for_new_plan(session, proposal) is None
        read = methods.read(session, proposal)  # an offer to change over, which says what the price counts now
        assert (read.used, read.plan_hours_per_point, read.method.lines[0].value) == (False, 4, 6)


def test_no_allowance_a_whole_teams_week_and_no_ai_by_itself(engine, firm):  # noqa: F811
    ai = MethodAI(times=D(2), kinds=["software_engineer"])
    row = firm(workspace=100)
    settings(engine, ours(each=5, week=80, allowance=0, ai=ai))
    assert chain(engine, row).status == "priced"
    with Session(engine) as session:
        view, proposal = read_offer(session, row)
        assert (view.row["billed_hours"], view.row["fee"], view.alternatives) == ("150.0", "15000.00", [])
        assert hours_allowance(view) is None
        assert methods.read(session, proposal).without_ai.hours == 150
