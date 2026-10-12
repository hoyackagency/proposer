"""Invoice schedules, the reductions true-up and unit_schedule.csv (pricing-engine spec 5.5, 5.7, 7.3)."""

from decimal import Decimal

import pytest

from app.services.pricing.sliding_rate import (
    CapacityPlan,
    SlidingRateError,
    core_unit,
    invoice_schedule,
    load_plan,
    milestone_balances,
    milestone_inputs,
    quote,
    rate,
    reduction_true_up,
    single_milestone,
    unit_schedule,
)

PLAN = load_plan()
D = Decimal
M_ROLE = D("0.9798317559419022294125555472")
P70 = [("M1", [("R-001", D("177.9")), ("R-002", D("320.3"))]), ("M2", [("R-003", D("275.1")), ("R-004", D("275.0"))]), ("M3", [("R-005", D("246.1"))])]


def _q(resources: int = 1, **kw):
    return quote(milestone_inputs(P70), CapacityPlan(resources=resources, **kw), PLAN, m_role=M_ROLE)


def test_cadence_at_one_engineer() -> None:
    invoices = invoice_schedule(_q(), PLAN)
    assert invoices[0].amount == D("38314.24") and invoices[0].due == "signature"
    blocks = invoices[1:]
    assert len(blocks) == 22
    assert {i.amount for i in blocks[:-1]} == {D("6966.23")}
    assert blocks[-1].amount == D("6966.13")
    assert sum(i.amount for i in invoices) == D("191571.20")


@pytest.mark.parametrize(("resources", "deposit", "n", "each", "last"), [
    (2, "39686.30", 12, "13228.77", "13228.75"),
    (3, "41291.36", 8, "20645.68", "20645.68"),
])
def test_cadence_with_more_engineers(resources, deposit, n, each, last) -> None:
    invoices = invoice_schedule(_q(resources), PLAN)
    assert invoices[0].amount == D(deposit)
    assert len(invoices) - 1 == n
    assert invoices[1].amount == D(each) and invoices[-1].amount == D(last)


def test_milestone_schedule_balances() -> None:
    q = _q(invoice_schedule="milestone")
    invoices = invoice_schedule(q, PLAN)
    assert milestone_balances(invoices, ["M1", "M2", "M3"]) == {"M1": D("58986.88"), "M2": D("65131.84"), "M3": D("29138.24")}
    assert sum(i.amount for i in invoices) == q.fee.fee
    m1 = [i for i in invoices if i.label.startswith("M1 ")]
    assert m1[-1].label == "M1 acceptance" and m1[-1].amount == D("14746.72")


def test_short_milestones_invoice_on_acceptance() -> None:
    q = quote(single_milestone(D("100")), CapacityPlan(invoice_schedule="milestone"), PLAN)
    invoices = invoice_schedule(q, PLAN)
    assert [i.label for i in invoices] == ["Deposit", "M1 balance"]


@pytest.mark.parametrize("schedule", ["cadence", "milestone"])
def test_prepaid_is_one_invoice_whatever_the_schedule(schedule: str) -> None:
    q = _q(payment_terms="prepaid", invoice_schedule=schedule)
    assert [(i.label, i.amount) for i in invoice_schedule(q, PLAN)] == [("Prepaid fee", q.fee.fee)]


@pytest.mark.parametrize("hours", ["0.1", "7.3", "99.9", "333.3", "1001.7", "2999.9", "41.37"])
@pytest.mark.parametrize("pace", ["30", "22.5", "34"])
def test_every_schedule_ties_out_to_the_cent(hours: str, pace: str) -> None:
    for schedule in ("cadence", "milestone"):
        capacity = CapacityPlan(hours_per_resource_week=D(pace), invoice_schedule=schedule)
        q = quote(milestone_inputs([("M1", [("R-001", D(hours))]), ("M2", [("R-002", D("12.7"))])]), capacity, PLAN)
        assert sum(i.amount for i in invoice_schedule(q, PLAN)) == q.fee.fee


def test_a_binding_minimum_fee_ties_out_to_the_cent() -> None:
    for pace in ("30", "22.5", "34"):
        for schedule in ("cadence", "milestone"):
            capacity = CapacityPlan(hours_per_resource_week=D(pace), invoice_schedule=schedule)
            q = quote(milestone_inputs([("M1", [("R-001", D("0.1"))]), ("M2", [("R-002", D("0.4"))])]), capacity, PLAN)
            assert q.fee.minimum_fee_line > 0
            assert sum(i.amount for i in invoice_schedule(q, PLAN)) == q.fee.fee


def test_reductions_true_up_is_behind_a_flag() -> None:
    frozen = rate(D("2000"), CapacityPlan(), PLAN).core_unit
    cut = rate(D("600"), CapacityPlan(), PLAN).core_unit
    abandoned = rate(D("2000"), CapacityPlan(commitment="none"), PLAN).core_unit
    assert (frozen, cut, abandoned) == (D("151"), D("151"), D("154"))
    with pytest.raises(SlidingRateError, match="O-P1"):
        reduction_true_up(frozen, cut, D("600"))
    assert reduction_true_up(frozen, cut, D("600"), enabled=True) == D("0.00")
    assert reduction_true_up(frozen, abandoned, D("600"), enabled=True) == D("1800.00")


def test_unit_schedule_standard_core() -> None:
    steps = unit_schedule(PLAN)
    assert len(steps) == 45
    assert (steps[0].unit, steps[0].u_from) == (D("192"), D("0.60"))
    assert steps[-1].unit == D("148") and steps[-1].u_to == D("0.85")
    assert D("0.8396") < steps[-1].u_from < D("0.8397")
    for prev, step in zip(steps, steps[1:]):
        assert step.u_from == prev.u_to
        assert core_unit(PLAN, step.u_from, "standard") == step.unit
        assert core_unit(PLAN, step.u_from - D("0.000001"), "standard") == prev.unit


def test_unit_schedule_for_other_tiers_terms_and_role_mix() -> None:
    premium = unit_schedule(PLAN, tier="premium")
    assert premium[0].unit == D("231")  # ROUNDUP(192 x 1.2)
    net60 = unit_schedule(PLAN, payment_terms="net60", m_role=M_ROLE)
    assert net60[-1].u_to == D("0.85") and net60[0].u_from == D("0.60")
