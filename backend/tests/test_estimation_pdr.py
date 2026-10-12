"""PDR selection, valid ranges, small work and banded interpolation (planning-suite spec 6.4.1-6.4.2, 6.4.6)."""

from decimal import Decimal

import pytest

from app.estimation.engine.errors import EstimationError
from app.estimation.engine.pdr import MeasuredPdr, banded_pdr, select_pdr
from app.estimation.registry import registry

REG = registry()
D = Decimal


def test_new_development_uses_table_7_team_1_4() -> None:
    sel = select_pdr(D("166.4"), "new_development", 1, REG)
    assert (sel.status, sel.source) == ("table", "isbsg_sar2010_t7")
    assert (sel.p25, sel.p50, sel.p75) == (D("4.9"), D("7.4"), D("12.4"))
    assert sel.vintage_end == 2009 and sel.ai_applicable is True
    assert sel.constant_ids == ("pdr.t7.team_1_4.p25", "pdr.t7.team_1_4.p50", "pdr.t7.team_1_4.p75")


@pytest.mark.parametrize("resources", [1, 2, 3, 4, 5, 9])
def test_row_is_held_at_1_4_for_every_capacity_plan(resources: int) -> None:
    sel = select_pdr(D("300"), "new_development", resources, REG)
    assert sel.p50 == D("7.4")
    assert sel.flags == (("team_over_4",) if resources > 4 else ())


def test_valid_range_edges() -> None:
    assert select_pdr(D("25"), "new_development", 1, REG).status == "table"
    assert select_pdr(D("4200"), "new_development", 1, REG).status == "table"
    over = select_pdr(D("4200.1"), "new_development", 1, REG)
    assert over.status == "needs_review" and "4,200" in over.reason


def test_small_work_is_owner_judgment_with_a_reference_only() -> None:
    sel = select_pdr(D("23"), "new_development", 1, REG)
    assert sel.status == "owner_judgment"
    assert sel.p50 is None
    assert sel.reference_hours == D("170.2")


def test_enhancement_tables_by_size() -> None:
    small = select_pdr(D("50"), "enhancement", 1, REG)
    assert (small.source, small.p50, small.vintage_end, small.ai_applicable) == ("isbsg_enh2022", D("8.1"), 2020, True)
    assert select_pdr(D("99.9"), "enhancement", 1, REG).source == "isbsg_enh2022"
    large = select_pdr(D("100"), "enhancement", 1, REG)
    assert (large.source, large.p25, large.p50, large.p75) == ("isbsg_enh2021", D("6.8"), D("7.8"), D("9.4"))
    assert select_pdr(D("9.2"), "enhancement", 1, REG).status == "owner_judgment"


@pytest.mark.parametrize("size", [D("23"), D("166.4"), D("4200.1")])
@pytest.mark.parametrize("development_type", ["enhancment", "Enhancement", "new-development", ""])
def test_unknown_development_type_is_an_estimation_error_at_any_size(size: Decimal, development_type: str) -> None:
    # Not a bare ValueError, and not a needs_review/owner_judgment selection that hides the typo.
    measured = MeasuredPdr(D("3"), D("4"), D("6"), 12, D("1"), D("5000"), development_type, True)
    for kw in ({}, {"measured": measured}):
        with pytest.raises(EstimationError, match="unknown development type"):
            select_pdr(size, development_type, 1, REG, **kw)


def test_measured_rate_wins_only_when_comparable() -> None:
    measured = MeasuredPdr(D("3"), D("4"), D("6"), 12, D("50"), D("400"), "new_development", True)
    sel = select_pdr(D("166.4"), "new_development", 1, REG, measured=measured)
    assert (sel.source, sel.p50, sel.ai_applicable) == ("hoyack_measured", D("4"), False)
    too_few = MeasuredPdr(D("3"), D("4"), D("6"), 9, D("50"), D("400"), "new_development", True)
    assert select_pdr(D("166.4"), "new_development", 1, REG, measured=too_few).source == "isbsg_sar2010_t7"
    out_of_range = MeasuredPdr(D("3"), D("4"), D("6"), 12, D("200"), D("400"), "new_development", True)
    assert select_pdr(D("166.4"), "new_development", 1, REG, measured=out_of_range).source == "isbsg_sar2010_t7"


def test_banded_interpolation_matches_appendix_b() -> None:
    assert banded_pdr("java2021", D("166.4"), REG).quantize(D("0.001")) == D("11.124")
    assert banded_pdr("dotnet2021", D("166.4"), REG).quantize(D("0.001")) == D("9.128")
    assert (D("166.4") * banded_pdr("dotnet2021", D("166.4"), REG)).quantize(D("0.01")) == D("1518.89")
    assert (D("166.4") * banded_pdr("java2021", D("166.4"), REG)).quantize(D("0.01")) == D("1850.98")


def test_banded_interpolation_is_flat_outside_outer_midpoints_and_exact_at_midpoints() -> None:
    assert banded_pdr("java2021", D("40"), REG) == D("11.8").ln().exp()
    assert banded_pdr("java2021", D("5000"), REG).quantize(D("0.0001")) == D("5.0000")
    m1_mid = (D(100) * D(300)).sqrt()
    assert banded_pdr("java2021", m1_mid, REG).quantize(D("0.0001")) == D("11.1000")
    with pytest.raises(ValueError):
        banded_pdr("cobol", D("100"), REG)
