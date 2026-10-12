"""Appendix B phase-1 golden vector, options, strikes and change orders (planning-suite spec 6, 9.2-9.3)."""

from dataclasses import replace
from decimal import Decimal

import pytest

from app.estimation.engine.changes import change_order_hours, scope_variant
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import EstimateOptions, build_estimate
from app.estimation.engine.rounding import round_half_up
from app.estimation.engine.schemas import ElementaryProcess, FunctionList, Requirement
from app.estimation.registry import registry
from estimation_fixtures import QUOTE, appendix_b

REG = registry()
D = Decimal
C = D("0.01")
OPTS = EstimateOptions(priced_state="rc")


def _estimate(state: str = "rc", **kw):
    requirements, fl, classes = appendix_b()
    return build_estimate(requirements, fl, classes, REG, replace(OPTS, priced_state=state, **kw))


def test_size_level1_ai_and_base() -> None:
    est = _estimate()
    assert est.size == D("166.4")
    assert est.pdr.p50 == D("7.4")
    assert est.level1 == D("1231.36")
    assert est.ai_hours.quantize(D("0.0001")) == D("134.8344")
    assert est.base.quantize(D("0.0001")) == D("1096.5256")
    eligible_sfp = sum(i.sfp for i in est.items if i.ai_r > 0)
    assert eligible_sfp == D("131.8")


def test_per_requirement_table() -> None:
    est = _estimate()
    level1 = {r: sum(i.level1 for i in est.items if i.primary_r_id == r) for r in est.base_by_requirement}
    ai = {r: sum(i.ai_hours for i in est.items if i.primary_r_id == r) for r in est.base_by_requirement}
    expected = {
        "R-001": ("187.96", "25.98", "161.98", "177.92"),
        "R-002": ("307.84", "33.15", "274.69", "320.24"),
        "R-003": ("273.80", "37.85", "235.95", "275.07"),
        "R-004": ("273.80", "37.85", "235.95", "275.07"),
        "R-005": ("187.96", "0.00", "187.96", "246.13"),
    }
    for r, (l1, a, t, p70) in expected.items():
        assert level1[r].quantize(C) == D(l1)
        assert ai[r].quantize(C) == D(a)
        assert est.base_by_requirement[r].quantize(C) == D(t)
        assert est.requirement_hours[70][r].quantize(C) == D(p70)
    assert est.totals[70].quantize(C) == D("1294.42")
    assert (est.totals[70] - est.base).quantize(C) == D("197.89")


def test_ranges_by_state() -> None:
    rc, apd, uid, ic = _estimate("rc"), _estimate("apd"), _estimate("uid"), _estimate("ic")
    assert (rc.totals[80].quantize(C), rc.mean_hours.quantize(C)) == (D("1431.07"), D("1153.97"))
    assert (apd.totals[70].quantize(C), apd.totals[80].quantize(C), apd.mean_hours.quantize(C)) == (D("1456.12"), D("1728.67"), D("1269.24"))
    assert (uid.totals[70].quantize(C), uid.totals[80].quantize(C)) == (D("1201.36"), D("1269.58"))
    assert ic.totals[80].quantize(C) == D("2725.23")
    assert (rc.totals[70] - rc.mean_hours).quantize(C) == D("140.44")


def test_milestones_and_displayed_hours() -> None:
    est = _estimate()
    assert est.milestone_groups == [["R-001", "R-002"], ["R-003", "R-004"], ["R-005"]]
    assert est.milestone_ids == ["M1", "M2", "M3"]
    expected = {
        50: ("1096.5", ["436.7", "471.9", "187.9"], ["162.0", "274.7", "236.0", "235.9", "187.9"]),
        70: ("1294.4", ["498.2", "550.1", "246.1"], ["177.9", "320.3", "275.1", "275.0", "246.1"]),
        80: ("1431.1", ["540.6", "604.2", "286.3"], ["188.9", "351.7", "302.1", "302.1", "286.3"]),
    }
    for p, (total, ms, reqs) in expected.items():
        shown = est.displayed[p]
        assert shown.total == D(total)
        assert [shown.milestones[m] for m in ("M1", "M2", "M3")] == [D(x) for x in ms]
        assert [shown.requirements[r] for r in ("R-001", "R-002", "R-003", "R-004", "R-005")] == [D(x) for x in reqs]


def test_items_take_their_share_of_the_requirement_allowance() -> None:
    est = _estimate()
    for r, hours in est.requirement_hours[70].items():
        items = [i for i in est.items if i.primary_r_id == r]
        assert sum(est.item_hours[70][i.item_id] for i in items).quantize(D("1E-20")) == hours.quantize(D("1E-20"))
    # R-005 is all CPLX High (r = 0), so its items split the allowance in proportion to SFP.
    ep, lf = est.item_hours[70]["EP-R-005-1"], est.item_hours[70]["LF-R-005-1"]
    assert (ep / lf).quantize(D("1E-20")) == (D("4.6") / D("7.0")).quantize(D("1E-20"))
    assert est.item_hours[50]["EP-R-005-1"] == est.items[[i.item_id for i in est.items].index("EP-R-005-1")].base


def test_rounding_ties_go_to_the_lower_rid_whatever_the_dependency_order() -> None:
    est = _estimate(dependencies={"R-003": {"R-004"}})
    assert est.milestone_groups == [["R-001", "R-002"], ["R-004", "R-003"], ["R-005"]]
    assert (est.displayed[70].requirements["R-003"], est.displayed[70].requirements["R-004"]) == (D("275.1"), D("275.0"))


def test_role_hours_give_the_appendix_b_mix() -> None:
    est = _estimate()
    total = sum(est.role_hours.values())
    assert total.quantize(D("0.0001")) == est.base.quantize(D("0.0001"))
    shares = {k: (v / total * 100).quantize(C) for k, v in est.role_hours.items()}
    assert shares == {"project_management": D("9.09"), "senior": D("33.72"), "engineer_qa": D("47.10"), "devops": D("10.10")}


def test_same_frozen_inputs_give_identical_estimates() -> None:
    assert repr(_estimate()) == repr(_estimate())


def test_activities_excluded_and_ledger_rows() -> None:
    est = _estimate(activities_excluded=("implement",))
    assert est.activities == ("plan", "specify", "design", "build", "test")
    assert est.in_scope == D("1231.36") * (D("100.1") - D("9.0")) / D("100.1")
    full = _estimate()
    specify = sum(i.base_activity_hours["specify"] for i in full.items)
    assert (specify * full.multipliers[70]).quantize(C) == D("139.63")
    psd = sum(i.base_activity_hours[a] for i in full.items for a in ("plan", "specify", "design"))
    assert (psd * full.multipliers[70]).quantize(C) == D("429.68")


def test_small_scope_is_owner_judgment_not_a_price() -> None:
    requirements, fl, classes = appendix_b()
    small = FunctionList(logical_files=fl.logical_files[:1], elementary_processes=fl.elementary_processes[:2])
    with pytest.raises(EstimationError) as exc:
        build_estimate(requirements, small, classes, REG, OPTS)
    assert exc.value.status == "owner_judgment"


def test_missing_classification_needs_review() -> None:
    requirements, fl, classes = appendix_b()
    with pytest.raises(EstimationError) as exc:
        build_estimate(requirements, fl, classes[1:], REG, OPTS)
    assert exc.value.status == "needs_review"


def test_owner_grouping_must_cover_every_rid_once() -> None:
    est = _estimate(milestone_groups=(("R-001",), ("R-002", "R-003", "R-004", "R-005")))
    assert est.displayed[70].milestones["M2"] == D("1294.4") - est.displayed[70].milestones["M1"]
    with pytest.raises(EstimationError):
        _estimate(milestone_groups=(("R-001",), ("R-002",)))


def _with_extra(provenance: str):
    requirements, fl, classes = appendix_b()
    extra = Requirement(r_id="R-006", provenance=provenance)
    ep = ElementaryProcess(ep_id="EP-R-006-1", name="export ledger report", subtype="EO", reads=["LF-R-001-1"],
                           r_ids=["R-006"], quote=QUOTE, provenance="client_stated" if provenance != "derived" else "derived")
    cls = classes[0].model_copy(update={"item_id": "EP-R-006-1"})
    return [*requirements, extra], FunctionList(logical_files=fl.logical_files, elementary_processes=[*fl.elementary_processes, ep]), [*classes, cls]


def test_option_is_priced_as_a_delta_with_the_base_pdr() -> None:
    requirements, fl, classes = _with_extra("optional")
    base = build_estimate(requirements, fl, classes, REG, OPTS)
    assert base.size == D("166.4")
    result = scope_variant(requirements, fl, classes, REG, OPTS, 70, include_optional=("R-006",))
    assert result.variant.size == D("171.0")
    assert result.variant.pdr == result.base.pdr
    assert result.delta_hours > 0
    assert result.crosses_table_range is False


def test_strike_of_a_derived_requirement_is_a_negative_delta() -> None:
    requirements, fl, classes = _with_extra("derived")
    result = scope_variant(requirements, fl, classes, REG, OPTS, 70, strike=("R-006",))
    assert result.delta_hours < 0
    with pytest.raises(EstimationError):
        scope_variant(requirements, fl, classes, REG, OPTS, 70, strike=("R-001",))


def test_option_is_priced_under_an_owner_milestone_grouping() -> None:
    requirements, fl, classes = _with_extra("optional")
    owner = (("R-001", "R-002"), ("R-003", "R-004", "R-005"))
    plain = scope_variant(requirements, fl, classes, REG, OPTS, 70, include_optional=("R-006",))
    grouped = scope_variant(requirements, fl, classes, REG, replace(OPTS, milestone_groups=owner), 70, include_optional=("R-006",))
    assert grouped.base.milestone_groups == [list(g) for g in owner]
    assert grouped.base.displayed[70].total == plain.base.displayed[70].total == D("1294.4")
    assert grouped.variant.displayed[70].total == plain.variant.displayed[70].total
    assert grouped.delta_hours == plain.delta_hours > 0


def test_strike_is_priced_under_an_owner_milestone_grouping() -> None:
    requirements, fl, classes = _with_extra("derived")
    owner = (("R-001", "R-002", "R-006"), ("R-003", "R-004", "R-005"))
    plain = scope_variant(requirements, fl, classes, REG, OPTS, 70, strike=("R-006",))
    grouped = scope_variant(requirements, fl, classes, REG, replace(OPTS, milestone_groups=owner), 70, strike=("R-006",))
    assert grouped.base.milestone_groups == [list(g) for g in owner]
    assert grouped.variant.displayed[70].total == plain.variant.displayed[70].total == D("1294.4")
    assert grouped.delta_hours == plain.delta_hours < 0


def test_change_order_hours_match_appendix_b() -> None:
    r = REG["ai.r.anchor"]
    eligible = change_order_hours(D("4.6"), D("7.4"), "new_development", (), r, "rc", 70, REG)
    ineligible = change_order_hours(D("4.6"), D("7.4"), "new_development", (), D(0), "rc", 70, REG)
    assert eligible.quantize(C) == D("34.63") and round_half_up(eligible, D("0.1")) == D("34.6")
    assert ineligible.quantize(C) == D("40.18") and round_half_up(ineligible, D("0.1")) == D("40.2")


# Review Focus: inputs the spec implies but no golden vector covers.


def test_requirement_without_items_takes_no_hours_and_no_milestone() -> None:
    requirements, fl, classes = appendix_b()
    nfr = Requirement(r_id="R-007", provenance="client_stated")
    est = build_estimate([*requirements, nfr], fl, classes, REG, OPTS)
    assert "R-007" not in est.base_by_requirement
    assert all("R-007" not in g for g in est.milestone_groups)
    assert est.displayed[70].total == D("1294.4")


def test_empty_base_scope_is_an_estimation_error_not_a_crash() -> None:
    requirements, fl, classes = appendix_b()
    optional = [r.model_copy(update={"provenance": "optional"}) for r in requirements]
    with pytest.raises(EstimationError) as exc:
        build_estimate(optional, fl, classes, REG, OPTS)
    assert exc.value.status == "owner_judgment"


def test_enhancement_runs_use_enhancement_tables_and_ratios() -> None:
    est = _estimate(development_type="enhancement")
    assert est.pdr.source == "isbsg_enh2021"
    assert est.level1 == D("166.4") * D("7.8")
    assert est.pdr.ai_applicable is True
    build = sum(i.activity_hours["build"] for i in est.items)
    assert build.quantize(D("0.0001")) == (est.level1 * D("30.0") / D("100.0")).quantize(D("0.0001"))
