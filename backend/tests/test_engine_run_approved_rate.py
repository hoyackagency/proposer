# backend/tests/test_engine_run_approved_rate.py
"""A bid that carries an approved rate is priced at exactly that rate (owner, 2026-11-12): hours x rate, to the cent."""

import json
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import make_engine
from app.estimation.canonical import sha256_of
from app.models import Client, Proposal
from app.services.engine_runs import service
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import Commercial
from app.services.estimation_evidence.replay import replay_run, verify_run
from tests.engine_run_fixtures import SYNTHETIC_PLAN, synthetic_input

CENT = Decimal("0.01")


def cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def priced(result):
    return [r for r in result.outputs["client"]["menu"] if r["priced"]]


def run_at(rate, **commercial):
    inputs = synthetic_input(paces=[Decimal("30"), Decimal("34")], resources_max=3)
    return run_engines(inputs.model_copy(update={"commercial": Commercial(approved_rate=rate, **commercial)}))


# --- pipeline -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("rate", [Decimal("125"), Decimal("150"), Decimal("175.50"), Decimal("250")])
def test_every_priced_row_is_hours_times_the_approved_rate(rate) -> None:
    result = run_at(rate)
    assert result.status == "complete", result.reason
    hours = {m["id"]: Decimal(m["hours"]) for m in result.outputs["client"]["milestones"]}
    rows = priced(result)
    assert rows
    for row in rows:
        assert Decimal(row["unit"]) == Decimal(row["premium_unit"]) == rate
        assert {k: Decimal(v) for k, v in row["milestone_amounts"].items()} == {mid: cents(h * rate) for mid, h in hours.items()}
        assert Decimal(row["fee"]) == sum((cents(h * rate) for h in hours.values()), Decimal(0))
        assert Decimal(row["billed_hours"]) == sum(hours.values())
        assert sum(Decimal(i["advance"]) + Decimal(i["balance"]) for i in row["invoices"]) == Decimal(row["fee"])


def test_fractional_milestone_hours_are_priced_exactly() -> None:
    result = run_at(Decimal("125"))
    hours = [Decimal(m["hours"]) for m in result.outputs["client"]["milestones"]]
    assert any(h != h.to_integral_value() for h in hours), "the fixture should have fractional milestone hours"


def test_upwork_safe_adds_nothing_at_an_approved_rate() -> None:
    plain, safe = run_at(Decimal("150")), run_at(Decimal("150"), upwork_safe=True, upwork_fee_percent=Decimal("10"))
    assert [r["fee"] for r in priced(safe)] == [r["fee"] for r in priced(plain)]
    assert {r["unit"] for r in priced(safe)} == {"150"}


def test_the_approved_rate_ignores_the_floor_and_the_payment_terms_surcharge() -> None:
    result = run_at(Decimal("125"), rate_floor=Decimal("400"))
    assert {r["unit"] for r in priced(result)} == {"125"}
    assert {i["floor_bound"] for i in result.outputs["internal"]["rows"] if "floor_bound" in i} == {False}


def test_internal_figures_use_the_fee_actually_charged() -> None:
    result = run_at(Decimal("150"), upwork_safe=True)
    fees = {r["row_id"]: r["fee"] for r in priced(result)}
    for row in result.outputs["internal"]["rows"]:
        if row["row_id"] in fees:
            assert row["engine_fee"] == fees[row["row_id"]] and Decimal(row["gross_up"]) == 0


def test_rows_differ_by_schedule_and_the_recommended_row_is_deterministic() -> None:
    inputs = synthetic_input(paces=[Decimal("30")], resources_max=3, target_date=date(2027, 12, 31))
    stamped = inputs.model_copy(update={"commercial": Commercial(approved_rate=Decimal("150"))})
    first, second = run_engines(stamped), run_engines(stamped)
    assert first.outputs["client"]["recommended"] == second.outputs["client"]["recommended"]
    assert first.outputs["client"]["recommended"] is not None
    assert len({r["fee"] for r in priced(first)}) == 1 and len({r["end_date"] for r in priced(first)}) > 1


def test_milestone_plan_hours_are_the_client_view_hours() -> None:
    inputs = synthetic_input(milestone_plan=SYNTHETIC_PLAN)
    result = run_engines(inputs.model_copy(update={"commercial": Commercial(approved_rate=Decimal("150"))}))
    hours = {m["id"]: Decimal(m["hours"]) for m in result.outputs["client"]["milestones"]}
    assert {k: Decimal(v) for k, v in priced(result)[0]["milestone_amounts"].items()} == {m: cents(h * 150) for m, h in hours.items()}


GOLDEN = {  # sha256 of run_engines(...).outputs on main d6c553f, before the approved rate existed
    "plain": "50d99324e27e7cfe6c5e98090b8a70cb0aa91bd4f957449ef213e23d009c2cd8",
    "safe": "efb98ba87721d1942ad257c7d1ccc6df42e2252951fa92fe46ffb3bfd1e1669c",
    "plan": "e8f5e94158403079dc606dd2ac72b02ddab8e2ccaf4fcf3c4b4feb02e1df0616",
}


def test_without_an_approved_rate_the_outputs_are_byte_identical_to_before() -> None:
    cases = {
        "plain": synthetic_input(),
        "safe": synthetic_input().model_copy(update={"commercial": Commercial(upwork_safe=True)}),
        "plan": synthetic_input(milestone_plan=SYNTHETIC_PLAN, paces=[Decimal("30"), Decimal("34")], resources_max=2, target_date=date(2027, 6, 1)),
    }
    assert {name: sha256_of(run_engines(value).outputs) for name, value in cases.items()} == GOLDEN


def test_an_unset_approved_rate_is_not_serialised() -> None:
    assert "approved_rate" not in json.loads(Commercial().model_dump_json())
    assert json.loads(Commercial(approved_rate=Decimal("150")).model_dump_json())["approved_rate"] == "150"


@pytest.mark.parametrize("bad", [Decimal("0"), Decimal("-5")])
def test_the_approved_rate_must_be_positive(bad) -> None:
    with pytest.raises(ValueError):
        Commercial(approved_rate=bad)


# --- service --------------------------------------------------------------------------------------------------------
@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Acme build")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        yield session, proposal


@pytest.mark.parametrize("override, expected", [(150, "150"), (175.5, "175.5"), (0, None), (-10, None), (None, None)])
def test_current_commercial_stamps_the_rate_from_the_proposal(db, override, expected) -> None:
    session, proposal = db
    proposal.billing_rate_override = override
    session.add(proposal)
    session.commit()
    stamped = service.current_commercial(session, proposal).approved_rate
    assert (None if stamped is None else str(stamped)) == expected


def test_create_run_stamps_and_prices_at_the_proposals_rate(db) -> None:
    session, proposal = db
    proposal.billing_rate_override = 150
    session.add(proposal)
    session.commit()
    run = service.create_run(session, proposal.id, synthetic_input())
    assert run.inputs["commercial"]["approved_rate"] == "150"
    assert {r["unit"] for r in run.outputs["client"]["menu"] if r["priced"]} == {"150"}
    assert verify_run(run).status == "intact"
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


def test_a_run_without_a_rate_stores_the_same_commercial_keys_as_before(db) -> None:
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    assert set(run.inputs["commercial"]) == {"upwork_safe", "upwork_fee_percent", "rate_floor", "advance_percent"}


# --- replay of a run stored before this change ----------------------------------------------------------------------
def test_a_legacy_run_without_the_key_still_verifies_and_replays(db) -> None:
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    assert "approved_rate" not in json.loads(run.inputs_json)["commercial"]  # exactly the legacy payload shape
    assert verify_run(run).status == "intact"
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


@pytest.mark.parametrize("plan", [None, SYNTHETIC_PLAN])
def test_the_milestone_hours_sum_to_the_priced_total_hours(plan) -> None:
    """The stored fee table's total_hours is the priced percentile's total; it must equal the sum of its milestone hours."""
    inputs = synthetic_input(milestone_plan=plan)
    client = run_engines(inputs.model_copy(update={"commercial": Commercial(approved_rate=Decimal("150"))})).outputs["client"]
    assert sum((Decimal(m["hours"]) for m in client["milestones"]), Decimal(0)) == Decimal(client["hours"][f"P{client['priced_percentile']}"])
