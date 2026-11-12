# backend/tests/test_engine_run_approved_rate.py
"""A bid that carries an approved rate is priced at exactly that rate (owner, 2026-11-12): hours x rate, to the cent."""

import json
from pathlib import Path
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
    rate = Decimal("125")
    result = run_at(rate)
    milestones = result.outputs["client"]["milestones"]
    fractional = [m for m in milestones if Decimal(m["hours"]) != Decimal(m["hours"]).to_integral_value()]
    assert fractional, "the fixture should have fractional milestone hours"
    for row in priced(result):
        for m in fractional:  # priced from the exact fractional hours, never from a rounded figure
            assert Decimal(row["milestone_amounts"][m["id"]]) == cents(Decimal(m["hours"]) * rate)
            assert Decimal(row["milestone_amounts"][m["id"]]) != cents(Decimal(m["hours"]).to_integral_value() * rate)


def test_upwork_safe_adds_nothing_at_an_approved_rate() -> None:
    plain, safe = run_at(Decimal("150")), run_at(Decimal("150"), upwork_safe=True, upwork_fee_percent=Decimal("10"))
    assert [r["fee"] for r in priced(safe)] == [r["fee"] for r in priced(plain)]
    assert {r["unit"] for r in priced(safe)} == {"150"}


def test_the_approved_rate_ignores_the_floor_and_the_payment_terms_surcharge() -> None:
    result = run_at(Decimal("125"), rate_floor=Decimal("400"))
    assert {r["unit"] for r in priced(result)} == {"125"}
    assert {i["floor_bound"] for i in result.outputs["internal"]["rows"] if "floor_bound" in i} == {False}


def test_internal_revenue_is_the_charged_fee_when_not_upwork_safe() -> None:
    result = run_at(Decimal("150"))
    fees = {r["row_id"]: r["fee"] for r in priced(result)}
    for row in result.outputs["internal"]["rows"]:
        if row["row_id"] in fees:
            assert row["engine_fee"] == fees[row["row_id"]] and Decimal(row["gross_up"]) == 0 and row["sell_unit"] == "150.00"


def test_internal_revenue_is_net_of_the_upwork_fee_when_upwork_safe() -> None:
    result = run_at(Decimal("150"), upwork_safe=True, upwork_fee_percent=Decimal("10"))
    fees = {r["row_id"]: Decimal(r["fee"]) for r in priced(result)}
    assert {r["unit"] for r in priced(result)} == {"150"}  # client-facing figures do not change
    for row in result.outputs["internal"]["rows"]:
        if row["row_id"] in fees:
            fee = fees[row["row_id"]]
            assert Decimal(row["engine_fee"]) == cents(fee * Decimal("0.9"))
            assert Decimal(row["gross_up"]) == fee - Decimal(row["engine_fee"]) > 0  # Upwork's share
            assert Decimal(row["sell_unit"]) == Decimal("135.00")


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


# --- the recommended row among equal fees (F2) ------------------------------------------------------------------------
def menu_at(rate, **capacity):
    inputs = synthetic_input(paces=[Decimal("30"), Decimal("34")], resources_max=3, **capacity)
    result = run_engines(inputs.model_copy(update={"commercial": Commercial(approved_rate=rate)}))
    return result.outputs["client"]


def test_equal_fees_recommend_the_fewest_resources_then_the_earliest_end() -> None:
    client = menu_at(Decimal("150"), target_date=date(2027, 12, 31))
    assert len({r["fee"] for r in client["menu"] if r["priced"]}) == 1
    assert client["recommended"] == "R1@34"  # one person, the fastest pace; on main-order it would have been R1@30
    assert [r["row_id"] for r in client["menu"] if r["recommended"]] == ["R1@34"]


def test_the_chain_picks_the_same_row_among_equal_fees() -> None:
    from app.services.offering_planning_chain import cheapest_row

    menu = menu_at(Decimal("150"))["menu"]
    assert cheapest_row(menu, True) == "R1@34"


def test_the_tie_break_is_the_one_rule_for_both_callers() -> None:
    from app.services.engine_runs.pipeline import lowest_fee_row

    rows = [{"row_id": "A", "fee": "10", "resources": 2, "end_date": "2027-01-02"},
            {"row_id": "B", "fee": "10", "resources": 1, "end_date": "2027-03-01"},
            {"row_id": "C", "fee": "10", "resources": 1, "end_date": "2027-02-01"},
            {"row_id": "D", "fee": "10", "resources": 1, "end_date": "2027-02-01"}]
    assert lowest_fee_row(rows, True)["row_id"] == "C"  # fewest resources, earliest end, then menu order
    assert lowest_fee_row(rows, False)["row_id"] == "A"  # no rate: first lowest fee in menu order, as before
    assert lowest_fee_row([], True) is None


def test_without_a_rate_equal_fees_still_pick_the_first_row_in_menu_order() -> None:
    """R1@30 and R1@34 tie on fee without a rate (one person, no coordination): the old first-in-menu-order winner stays."""
    from app.services.offering_planning_chain import cheapest_row

    client = menu_at(None, target_date=date(2027, 12, 31))
    fees = {r["row_id"]: r["fee"] for r in client["menu"] if r["priced"]}
    assert fees["R1@30"] == fees["R1@34"]
    assert client["recommended"] == "R1@30"
    assert cheapest_row(menu_at(None)["menu"]) == "R1@30"


# --- the stored fee table (F3, F5) ------------------------------------------------------------------------------------
def test_total_hours_is_the_decimal_sum_of_the_milestone_hours_for_any_tenth_hour_values() -> None:
    from app.services.engine_pricing import engine_cost_model
    from tests.test_engine_pricing_render import approved_view

    view = approved_view()
    tenths = ["0.1", "0.2", "0.3", "10.7"]  # a float sum of these is not exact; the Decimal sum is
    milestones = [{**m, "hours": tenths[i % 4]} for i, m in enumerate(view.milestones)]
    model = engine_cost_model(view.model_copy(update={"milestones": milestones}), {})
    expected = sum((Decimal(tenths[i % 4]) for i in range(len(milestones))), Decimal(0))
    assert Decimal(str(model.total_hours)) == expected
    assert model.total_hours != float(view.hours[f"P{view.priced_percentile}"])  # taken from the milestones, not the P-total


def test_the_stored_model_carries_schedule_figures_from_the_offer_row() -> None:
    from app.services.engine_pricing import engine_cost_model
    from tests.test_engine_pricing_render import approved_view

    view = approved_view(row_id="R2@30")
    model = engine_cost_model(view, {}, "fixed_price")
    weeks = Decimal(view.row["weeks"])
    assert model.timeline_weeks == int(weeks.quantize(Decimal(1), rounding=ROUND_HALF_UP)) and model.timeline_weeks > 1
    assert Decimal(str(model.recommended_weekly_hours)) == (Decimal(str(model.total_hours)) / weeks).quantize(CENT, rounding=ROUND_HALF_UP)
    assert Decimal(str(model.weekly_burn)) == cents(Decimal(str(model.recommended_weekly_hours)) * Decimal("150"))
    assert model.pricing_method == "fixed_price"


# --- a frozen run stored by main d6c553f ------------------------------------------------------------------------------
LEGACY_FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "legacy_engine_run_d6c553f.json"


@pytest.fixture
def legacy(db):
    """The stored run (inputs, outputs and every hash exactly as main d6c553f wrote them) loaded into a run row: an
    upwork_safe proposal, a mixed run with a premium package, no approved rate, offered at R1@30."""
    from uuid import UUID

    import base64

    from app.models import EngineRun
    from app.models.estimation_evidence import EstimationArtifact

    session, proposal = db
    frozen = json.loads(LEGACY_FIXTURE.read_text(encoding="utf-8"))
    offer = json.loads(frozen["proposal"]["engine_offer_json"])
    run = EngineRun(id=UUID(offer["run_id"]), proposal_id=proposal.id, **frozen["run"])
    proposal.upwork_safe = frozen["proposal"]["upwork_safe"]
    proposal.engine_offer_json = frozen["proposal"]["engine_offer_json"]
    for artifact in frozen["artifacts"]:
        session.add(EstimationArtifact(sha256=artifact["sha256"], name=artifact["name"],
                                       content=base64.b64decode(artifact["content_base64"])))
    session.add(run)
    session.add(proposal)
    session.commit()
    session.refresh(run)
    session.refresh(proposal)
    return session, proposal, run


def test_a_frozen_legacy_run_verifies_and_replays(legacy) -> None:
    session, proposal, run = legacy
    assert "approved_rate" not in run.inputs["commercial"] and any(p.get("premium") for p in run.inputs["packages"])
    assert verify_run(run).status == "intact"
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


def test_a_frozen_legacy_offer_is_still_usable_at_the_same_fee_and_unit(legacy) -> None:
    from app.services.engine_pricing import offer_status

    session, proposal, run = legacy
    view, reason = offer_status(session, proposal)
    assert reason is None and view is not None
    assert view.approved_rate is None and view.row["row_id"] == "R1@30"
    assert (view.row["fee"], view.row["unit"], view.row["premium_unit"]) == ("226893.33", "194.44", "233.33")


def test_the_stored_model_survives_a_row_whose_weeks_round_to_zero() -> None:
    """A very small job can quantize to 0.00 weeks: the schedule figures must not divide by zero, and the timeline
    follows the same weeks the milestone dates use (elapsed weeks when the row has them)."""
    from app.services.engine_pricing import engine_cost_model
    from tests.test_engine_pricing_render import approved_view

    view = approved_view()
    tiny = view.model_copy(update={"row": {**view.row, "weeks": "0.00"}})
    model = engine_cost_model(tiny, {})
    assert model.timeline_weeks == 1 and model.recommended_weekly_hours > 0 and model.weekly_burn > 0

    elapsed = view.model_copy(update={"row": {**view.row, "weeks": "4.00", "elapsed_weeks": "9.00"}})
    assert engine_cost_model(elapsed, {}).timeline_weeks == 9
