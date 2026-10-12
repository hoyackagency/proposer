"""Invoice schedules, the reductions true-up and unit_schedule.csv (pricing-engine spec 5.5, 5.7, 7.3)."""

from decimal import Decimal

import pytest

import app.services.pricing.sliding_rate as sliding_rate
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
    tier_unit,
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


def test_long_milestones_bill_two_week_progress_installments_at_one_engineer() -> None:
    # Pricing-engine 5.5: 75% of a long milestone's balance in two-week installments, 25% on acceptance.
    # At 30 h/week M1 is 498.2 h = 16.61 weeks (9 blocks), M2 550.1 h = 18.34 weeks (10), M3 246.1 h = 8.20 weeks (5).
    # M1: balance 58,986.88, acceptance 14,746.72, progress 44,240.16 / 9 = 4,915.57 x 8 + 4,915.60.
    invoices = invoice_schedule(_q(invoice_schedule="milestone"), PLAN)
    assert [i.label for i in invoices] == [
        "Deposit",
        *[f"M1 progress {k}" for k in range(1, 10)], "M1 acceptance",
        *[f"M2 progress {k}" for k in range(1, 11)], "M2 acceptance",
        *[f"M3 progress {k}" for k in range(1, 6)], "M3 acceptance",
    ]
    assert [i.due for i in invoices if i.label.startswith("M1 progress")] == [f"M1 block {k}" for k in range(1, 10)]

    def amounts(prefix: str) -> list[Decimal]:
        return [i.amount for i in invoices if i.label.startswith(prefix)]

    assert amounts("M1 progress") == [D("4915.57")] * 8 + [D("4915.60")]
    assert amounts("M2 progress") == [D("4884.89")] * 9 + [D("4884.87")]
    assert amounts("M3 progress") == [D("4370.74")] * 4 + [D("4370.72")]
    assert [i.amount for i in invoices if i.label.endswith(" acceptance")] == [D("14746.72"), D("16282.96"), D("7284.56")]


def test_coordination_lengthens_milestones_at_two_engineers() -> None:
    # 470 h and 235 h at 2 x 30 h/week (u = 0.828125, unit $149). With the 5% coordination allowance M1 runs
    # 493.5 / 60 = 8.225 weeks (5 blocks; 7.83 weeks and 4 blocks without it) and M2 runs 246.75 / 60 = 4.1125
    # weeks, a long milestone (3.92 weeks without it, which would bill on acceptance only).
    q = quote(milestone_inputs([("M1", [("R-001", D("470"))]), ("M2", [("R-002", D("235"))])]),
              CapacityPlan(resources=2, invoice_schedule="milestone"), PLAN)
    assert (q.rate.core_unit, q.rate.hours_per_week, q.fee.fee) == (D("149"), D("60"), D("110297.25"))
    assert [(i.label, i.amount) for i in invoice_schedule(q, PLAN)] == [
        ("Deposit", D("22059.45")),
        *[(f"M1 progress {k}", D("8823.78")) for k in range(1, 6)], ("M1 acceptance", D("14706.30")),
        *[(f"M2 progress {k}", D("7353.15")) for k in range(1, 4)], ("M2 acceptance", D("7353.15")),
    ]


def test_a_milestone_of_exactly_four_weeks_bills_on_acceptance() -> None:
    # "A milestone of 4 weeks or less invoices its balance on acceptance": 120 h at 30 h/week is exactly 4 weeks.
    # 120.3 h is 4.01 weeks, ceil(2.005) = 3 blocks. Unit $155 at u = 0.75497.
    q = quote(milestone_inputs([("M1", [("R-001", D("120"))]), ("M2", [("R-002", D("120.3"))])]),
              CapacityPlan(invoice_schedule="milestone"), PLAN)
    assert (q.rate.core_unit, q.rate.hours_per_week) == (D("155"), D("30"))
    assert [(i.label, i.amount) for i in invoice_schedule(q, PLAN)] == [
        ("Deposit", D("7449.30")), ("M1 balance", D("14880.00")),
        ("M2 progress 1", D("3729.30")), ("M2 progress 2", D("3729.30")), ("M2 progress 3", D("3729.30")),
        ("M2 acceptance", D("3729.30")),
    ]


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


def test_reductions_flag_is_read_at_call_time(monkeypatch) -> None:
    # O-P1: when phase 2 turns the module flag on, the default call must follow it.
    monkeypatch.setattr(sliding_rate, "REDUCTIONS_ENABLED", True)
    assert reduction_true_up(D("151"), D("154"), D("600")) == D("1800.00")
    with pytest.raises(SlidingRateError, match="O-P1"):
        reduction_true_up(D("151"), D("154"), D("600"), enabled=False)
    monkeypatch.setattr(sliding_rate, "REDUCTIONS_ENABLED", False)
    with pytest.raises(SlidingRateError, match="O-P1"):
        reduction_true_up(D("151"), D("154"), D("600"))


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


@pytest.mark.parametrize(("terms", "tier", "role", "steps", "first", "last", "last_from"), [
    ("standard", "core", D(1), 45, "192", "148", "0.839643"),
    ("standard", "premium", D(1), 45, "231", "178", "0.839643"),
    ("net60", "core", D(1), 46, "197", "152", "0.846364"),
    ("standard", "core", M_ROLE, 44, "188", "145", "0.839883"),
    ("net60", "core", M_ROLE, 45, "193", "149", "0.845335"),
])
def test_unit_schedule_steps_units_and_boundaries(terms, tier, role, steps, first, last, last_from) -> None:
    # Pricing-engine 7.3 (O-P4). Expected values solved independently in exact rationals: the unit falls below n
    # where P*(u) x (1 + surcharge) x M_role = n + 5e-10, and the stored boundary is the next 1e-6 point above it.
    schedule = unit_schedule(PLAN, payment_terms=terms, tier=tier, m_role=role)
    assert len(schedule) == steps
    assert (schedule[0].unit, schedule[0].u_from) == (D(first), D("0.60"))
    assert (schedule[-1].unit, schedule[-1].u_from, schedule[-1].u_to) == (D(last), D(last_from), D("0.85"))

    def unit_at(u: Decimal) -> Decimal:
        return tier_unit(PLAN, core_unit(PLAN, u, terms, role), tier)

    for prev, step in zip(schedule, schedule[1:]):
        assert step.u_from == prev.u_to == step.u_from.quantize(D("0.000001"))
        assert step.unit < prev.unit
        assert unit_at(step.u_from) == step.unit
        assert unit_at(step.u_from - D("0.000001")) == prev.unit
