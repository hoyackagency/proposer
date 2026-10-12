"""Hierarchical rounding and milestone grouping (planning-suite spec 6.9, 9.1)."""

from decimal import Decimal

import pytest

from app.estimation.engine.errors import EstimationError
from app.estimation.engine.milestones import epic_order, group_milestones
from app.estimation.engine.rounding import hierarchical_round, largest_remainder

D = Decimal
Q = D("0.1")


def test_largest_remainder_awards_ties_to_the_earlier_part() -> None:
    shown = largest_remainder([("R-003", D("275.0659")), ("R-004", D("275.0659"))], D("550.1"), Q)
    assert shown == {"R-003": D("275.1"), "R-004": D("275.0")}


def test_largest_remainder_can_take_quanta_away_without_going_negative() -> None:
    # Floors 0.0 + 1.0 + 2.0 = 3.0 exceed the 2.9 parent: one quantum comes off the smallest
    # remainder (a and b tie at 0.04; the later part, b, gives it up; a is already at zero).
    shown = largest_remainder([("a", D("0.04")), ("b", D("1.04")), ("c", D("2.09"))], D("2.9"), Q)
    assert shown == {"a": D("0.0"), "b": D("0.9"), "c": D("2.0")}
    assert sum(shown.values()) == D("2.9")
    with pytest.raises(ValueError, match="negative"):
        largest_remainder([("a", D("0.04")), ("b", D("0.05"))], D("-0.1"), Q)


def test_largest_remainder_rejects_a_total_off_the_quantum_grid() -> None:
    # int() would truncate the step count: 0.15 would come back as 0.1 and 1.85 as 1.9.
    with pytest.raises(ValueError, match="quantum"):
        largest_remainder([("a", D("0.04")), ("b", D("0.04"))], D("0.15"), Q)
    with pytest.raises(ValueError, match="quantum"):
        largest_remainder([("a", D("1.04")), ("b", D("1.04"))], D("1.85"), Q)


def test_largest_remainder_rejects_more_upward_quanta_than_parts() -> None:
    # Each part can gain at most one quantum: 0.3 over two parts floored at 0.0 would come back as 0.2.
    with pytest.raises(ValueError, match="up to the total"):
        largest_remainder([("a", D("0.04")), ("b", D("0.04"))], D("0.3"), Q)
    shown = largest_remainder([("a", D("0.04")), ("b", D("0.04"))], D("0.2"), Q)
    assert shown == {"a": D("0.1"), "b": D("0.1")}

def test_appendix_b_p70_display() -> None:
    shown = hierarchical_round(
        [
            ("M1", [("R-001", D("177.9226")), ("R-002", D("320.2355"))]),
            ("M2", [("R-003", D("275.0659")), ("R-004", D("275.0659"))]),
            ("M3", [("R-005", D("246.1262"))]),
        ],
        Q,
    )
    assert shown.total == D("1294.4")
    assert shown.milestones == {"M1": D("498.2"), "M2": D("550.1"), "M3": D("246.1")}
    assert shown.requirements == {"R-001": D("177.9"), "R-002": D("320.3"), "R-003": D("275.1"), "R-004": D("275.0"), "R-005": D("246.1")}


def test_parts_always_sum_to_parents() -> None:
    shown = hierarchical_round([("M1", [("a", D("0.04")), ("b", D("0.04"))]), ("M2", [("c", D("0.04"))])], Q)
    assert shown.total == D("0.1")
    assert sum(shown.milestones.values()) == shown.total
    assert shown.milestones["M1"] == sum(shown.requirements[k] for k in ("a", "b"))


P50 = {"R-001": D("161.98"), "R-002": D("274.69"), "R-003": D("235.95"), "R-004": D("235.95"), "R-005": D("187.96")}


def test_appendix_b_milestones() -> None:
    assert group_milestones(list(P50), P50, D("600")) == [["R-001", "R-002"], ["R-003", "R-004"], ["R-005"]]


def test_cut_only_when_the_running_total_would_pass_600() -> None:
    hours = {"R-001": D("300"), "R-002": D("300"), "R-003": D("0.1")}
    assert group_milestones(list(hours), hours, D("600")) == [["R-001", "R-002"], ["R-003"]]


def test_an_epic_above_the_cut_is_its_own_milestone() -> None:
    hours = {"R-001": D("100"), "R-002": D("900"), "R-003": D("50")}
    assert group_milestones(list(hours), hours, D("600")) == [["R-001"], ["R-002"], ["R-003"]]


def test_epic_order_is_topological_with_rid_ties() -> None:
    assert epic_order(["R-003", "R-001", "R-002"]) == ["R-001", "R-002", "R-003"]
    assert epic_order(["R-001", "R-002", "R-003"], {"R-001": {"R-003"}}) == ["R-002", "R-003", "R-001"]
    with pytest.raises(EstimationError):
        epic_order(["R-001", "R-002"], {"R-001": {"R-002"}, "R-002": {"R-001"}})
