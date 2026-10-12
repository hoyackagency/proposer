"""Appendix B phase-1 golden vector, options, strikes and change orders (planning-suite spec 6, 9.2-9.3)."""

import os
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from app.estimation.engine.changes import change_order_hours, scope_variant
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import EstimateOptions, build_estimate
from app.estimation.engine.rounding import round_half_up
from app.estimation.engine.schemas import ElementaryProcess, FunctionList, ItemClassification, LogicalFile, Requirement
from app.estimation.registry import registry
from app.services.pricing.sliding_rate import load_plan, m_role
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


def test_cloud_infra_cicd_items_put_their_build_hours_on_devops() -> None:
    # K-ROLE-MAP (pricing-engine 5.3): Build -> DevOps for items classified cloud, infrastructure or CI/CD.
    requirements, fl, classes = appendix_b()
    r001 = {i.item_id for i in fl.items() if i.primary_r_id == "R-001"}
    cloud = [c.model_copy(update={"build_role": "cloud_infra_cicd"}) if c.item_id in r001 else c for c in classes]
    plain = build_estimate(requirements, fl, classes, REG, OPTS)
    est = build_estimate(requirements, fl, cloud, REG, OPTS)
    q = D("0.0001")
    moved = sum(i.base_activity_hours["build"] for i in est.items if i.item_id in r001)
    assert (len(r001), moved.quantize(q)) == (5, D("61.3596"))
    assert {k: v.quantize(q) for k, v in plain.role_hours.items()} == {
        "project_management": D("99.6405"), "senior": D("369.7291"), "engineer_qa": D("516.4443"), "devops": D("110.7117")}
    assert {k: v.quantize(q) for k, v in est.role_hours.items()} == {
        "project_management": D("99.6405"), "senior": D("369.7291"), "engineer_qa": D("455.0847"), "devops": D("172.0713")}
    assert est.displayed == plain.displayed  # the role map moves hours between roles, never changes them
    plan = load_plan(REG)
    assert m_role(plain.role_hours, plan).quantize(D("0.00001")) == D("0.97983")
    assert m_role(est.role_hours, plan).quantize(D("0.00001")) == D("0.99667")


def test_same_frozen_inputs_give_identical_estimates() -> None:
    assert repr(_estimate()) == repr(_estimate())


DEPENDENCIES = {"R-003": {"R-004"}, "R-005": {"R-001", "R-002"}}
_PRINT_ESTIMATES = """
import sys
sys.path[:0] = sys.argv[1:3]
from estimation_fixtures import appendix_b
from app.estimation.engine.estimate import EstimateOptions, build_estimate
from app.estimation.registry import registry
requirements, fl, classes = appendix_b()
for options in (EstimateOptions(), EstimateOptions(dependencies=%r)):
    print(repr(build_estimate(requirements, fl, classes, registry(), options)))
""" % (DEPENDENCIES,)


def test_same_frozen_inputs_give_identical_estimates_across_hash_seeds() -> None:
    # Spec 19: a byte-identical estimate.json. Set and str-hash order change with PYTHONHASHSEED,
    # which one process cannot vary, so compare interpreters started with different seeds.
    tests_dir = Path(__file__).resolve().parent
    backend = tests_dir.parent
    runs = [
        subprocess.Popen([sys.executable, "-c", _PRINT_ESTIMATES, str(backend), str(tests_dir)], cwd=backend,
                         env={**os.environ, "PYTHONHASHSEED": seed}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for seed in ("0", "4242")
    ]
    outputs = []
    for run in runs:
        out, err = run.communicate(timeout=120)
        assert run.returncode == 0, err
        outputs.append(out)
    here = "".join(repr(_estimate(**kw)) + "\n" for kw in ({}, {"dependencies": DEPENDENCIES}))
    assert outputs[0] == outputs[1] == here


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
    for groups in (
        (("R-001",), ("R-002",)),                                       # R-003..R-005 missing
        (("R-001", "R-002"), ("R-002", "R-003", "R-004", "R-005")),     # R-002 twice: billed twice
        (("R-001", "R-002"), (), ("R-003", "R-004", "R-005")),          # empty: a 0.0 h, $0 milestone
        (("R-001", "R-002", "R-003", "R-004", "R-005"), ()),
    ):
        with pytest.raises(EstimationError) as exc:
            _estimate(milestone_groups=groups)
        assert exc.value.status == "needs_review"


def _with_extras(*extras: tuple[str, str]):
    """Appendix B plus, per (r_id, provenance), one requirement with one AI-eligible EP (4.6 SFP)."""
    requirements, fl, classes = appendix_b()
    reqs, eps, clss = [], [], []
    for r_id, provenance in extras:
        ep_id = f"EP-{r_id}-1"
        reqs.append(Requirement(r_id=r_id, provenance=provenance))
        eps.append(ElementaryProcess(ep_id=ep_id, name=f"export ledger report {r_id}", subtype="EO", reads=["LF-R-001-1"],
                                     r_ids=[r_id], quote=QUOTE, provenance="client_stated" if provenance != "derived" else "derived"))
        clss.append(classes[0].model_copy(update={"item_id": ep_id}))
    fl = FunctionList(logical_files=fl.logical_files, elementary_processes=[*fl.elementary_processes, *eps])
    return [*requirements, *reqs], fl, [*classes, *clss]


def _with_extra(provenance: str):
    return _with_extras(("R-006", provenance))


def test_option_is_priced_as_a_delta_with_the_base_pdr() -> None:
    requirements, fl, classes = _with_extra("optional")
    base = build_estimate(requirements, fl, classes, REG, OPTS)
    assert base.size == D("166.4")
    result = scope_variant(requirements, fl, classes, REG, OPTS, 70, include_optional=("R-006",))
    assert result.variant.size == D("171.0")
    assert result.variant.pdr == result.base.pdr
    assert (result.base.displayed[70].total, result.variant.displayed[70].total) == (D("1294.4"), D("1329.0"))
    assert result.delta_hours == D("34.6")
    assert result.crosses_table_range is False


def test_strike_of_a_derived_requirement_is_a_negative_delta() -> None:
    requirements, fl, classes = _with_extra("derived")
    result = scope_variant(requirements, fl, classes, REG, OPTS, 70, strike=("R-006",))
    assert (result.base.size, result.variant.size) == (D("171.0"), D("166.4"))
    assert (result.base.displayed[70].total, result.variant.displayed[70].total) == (D("1329.0"), D("1294.4"))
    assert result.delta_hours == D("-34.6")
    assert result.crosses_table_range is False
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


# 9.2: S and the PDR selection use base scope only. A variant whose own S would select another
# table (or none) keeps the base PDR and reports crosses_table_range.


def test_an_option_that_crosses_a_table_range_keeps_the_base_pdr() -> None:
    requirements, fl, classes = _with_extras(("R-006", "optional"))
    keep = {"R-001", "R-003", "R-004", "R-006"}
    requirements = [r for r in requirements if r.r_id in keep]
    fl = FunctionList(logical_files=[lf for lf in fl.logical_files if lf.primary_r_id in keep],
                      elementary_processes=[ep for ep in fl.elementary_processes if ep.primary_r_id in keep])
    enhancement = replace(OPTS, development_type="enhancement")
    result = scope_variant(requirements, fl, classes, REG, enhancement, 70, include_optional=("R-006",))
    assert (result.base.size, result.variant.size) == (D("99.4"), D("104.0"))
    assert (result.base.pdr.source, result.base.pdr.p50) == ("isbsg_enh2022", D("8.1"))  # S in [10, 100)
    assert result.variant.pdr == result.base.pdr
    assert result.crosses_table_range is True
    assert (result.base.displayed[70].total, result.variant.displayed[70].total) == (D("846.4"), D("885.6"))
    assert result.delta_hours == D("39.2")
    # Re-selected from its own S (>= 100: enh2021, P50 7.8) the variant would show 852.8 h.
    natural = build_estimate(requirements, fl, classes, REG, replace(enhancement, include_optional=("R-006",)))
    assert (natural.pdr.source, natural.displayed[70].total) == ("isbsg_enh2021", D("852.8"))


def test_a_strike_below_table_7_keeps_the_base_pdr() -> None:
    # 1 ILF + 3 EIs under R-001 and a derived EI under R-002: S 25.4, 20.8 after the strike.
    lf = LogicalFile(lf_id="LF-R-001-1", name="accounts records", kind="ILF", r_ids=["R-001"], quote=QUOTE, provenance="client_stated")
    eis = [
        ElementaryProcess(ep_id=f"EP-{r_id}-{j}", name=f"accounts entry {r_id} {j}", subtype="EI", maintains=["LF-R-001-1"],
                          r_ids=[r_id], quote=QUOTE, provenance=provenance)
        for r_id, j, provenance in (("R-001", 1, "client_stated"), ("R-001", 2, "client_stated"), ("R-001", 3, "client_stated"), ("R-002", 1, "derived"))
    ]
    fl = FunctionList(logical_files=[lf], elementary_processes=eis)
    requirements = [Requirement(r_id="R-001", provenance="client_stated"), Requirement(r_id="R-002", provenance="derived")]
    classes = [ItemClassification(item_id=i.item_id, ai_activity_class="feature_code", complexity="nominal") for i in fl.items()]
    result = scope_variant(requirements, fl, classes, REG, OPTS, 70, strike=("R-002",))
    assert (result.base.size, result.variant.size) == (D("25.4"), D("20.8"))
    assert (result.base.pdr.source, result.base.pdr.p50) == ("isbsg_sar2010_t7", D("7.4"))
    assert result.variant.pdr == result.base.pdr
    assert result.crosses_table_range is True
    assert (result.base.displayed[70].total, result.variant.displayed[70].total) == (D("191.2"), D("156.6"))
    assert result.delta_hours == D("-34.6")
    # Selected from its own S the struck scope is small work: an owner-judgment line, no table (6.4.6).
    with pytest.raises(EstimationError) as exc:
        build_estimate(requirements, fl, classes, REG, replace(OPTS, strike=("R-002",)))
    assert exc.value.status == "owner_judgment"


# 9.2 against a base that already carries options or strikes: the variant extends them.
# Each extra EP adds 34.628... P70 h; displayed totals 1294.4 (166.4 SFP), 1329.0 (171.0), 1363.7 (175.6).


def test_option_on_a_base_that_already_accepted_one_adds_to_it() -> None:
    requirements, fl, classes = _with_extras(("R-006", "optional"), ("R-007", "optional"))
    accepted = replace(OPTS, include_optional=("R-006",))
    result = scope_variant(requirements, fl, classes, REG, accepted, 70, include_optional=("R-007",))
    assert (result.base.size, result.variant.size) == (D("171.0"), D("175.6"))
    assert list(result.variant.base_by_requirement)[-2:] == ["R-006", "R-007"]
    assert (result.base.displayed[70].total, result.variant.displayed[70].total) == (D("1329.0"), D("1363.7"))
    assert result.delta_hours == D("34.7")


def test_strike_on_a_base_that_already_struck_one_adds_to_it() -> None:
    requirements, fl, classes = _with_extras(("R-006", "derived"), ("R-007", "derived"))
    struck = replace(OPTS, strike=("R-006",))
    result = scope_variant(requirements, fl, classes, REG, struck, 70, strike=("R-007",))
    assert (result.base.size, result.variant.size) == (D("171.0"), D("166.4"))
    assert not {"R-006", "R-007"} & set(result.variant.base_by_requirement)
    assert (result.base.displayed[70].total, result.variant.displayed[70].total) == (D("1329.0"), D("1294.4"))
    assert result.delta_hours == D("-34.6")


def test_option_on_a_base_with_a_strike_keeps_the_strike() -> None:
    requirements, fl, classes = _with_extras(("R-007", "optional"), ("R-008", "derived"))
    struck = replace(OPTS, strike=("R-008",))
    result = scope_variant(requirements, fl, classes, REG, struck, 70, include_optional=("R-007",))
    assert (result.base.size, result.variant.size) == (D("166.4"), D("171.0"))
    assert "R-008" not in result.variant.base_by_requirement
    assert result.delta_hours == D("34.6")


@pytest.mark.parametrize(("field", "provenance"), [("include_optional", "optional"), ("strike", "derived")])
def test_options_and_strikes_must_name_a_live_requirement(field: str, provenance: str) -> None:
    # A withdrawn or unknown R-id would otherwise price as a 0.0 h ($0) delta.
    requirements, fl, classes = _with_extras(("R-006", provenance))
    withdrawn = [r.model_copy(update={"withdrawn": True}) if r.r_id == "R-006" else r for r in requirements]
    for reqs, r_id in ((withdrawn, "R-006"), (requirements, "R-999")):
        with pytest.raises(EstimationError, match=r_id):
            scope_variant(reqs, fl, classes, REG, OPTS, 70, **{field: (r_id,)})
        with pytest.raises(EstimationError, match=r_id):
            build_estimate(reqs, fl, classes, REG, replace(OPTS, **{field: (r_id,)}))


def test_unknown_development_type_is_an_estimation_error() -> None:
    with pytest.raises(EstimationError, match="unknown development type"):
        _estimate(development_type="new-development")


def test_a_percentile_that_was_not_computed_is_an_estimation_error() -> None:
    est = _estimate()
    assert [mid for mid, _ in est.displayed_milestone_requirements(70)] == ["M1", "M2", "M3"]
    with pytest.raises(EstimationError, match="P90"):
        est.displayed_milestone_requirements(90)
    requirements, fl, classes = _with_extra("optional")
    for p in (90, 20):
        with pytest.raises(EstimationError, match=f"P{p}"):
            scope_variant(requirements, fl, classes, REG, OPTS, p, include_optional=("R-006",))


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
