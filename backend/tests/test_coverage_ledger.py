import pytest

from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.coverage import GAP_NOTE, build_ledger
from app.estimation.methods.packages import Exclusion, WorkPackageInput

catalog = load_catalog()
ALL = ("plan", "specify", "design", "build", "test", "implement")
REJ = [{"method": "bottom_up", "reason": "not enough detail"}]
JUDG = {"estimator": "lead", "assumptions": ["a"], "low_hours": "1", "likely_hours": "2", "high_hours": "3",
        "validation_action": "check"}
SPLIT = {"senior": "1"}


def sfp(pid="WP-001", r_ids=("R-001", "R-002")):
    return WorkPackageInput(package_id=pid, title="Core", package_class="functional", method="sfp_parametric",
                            rationale="r", alternatives_rejected=REJ, r_ids=list(r_ids), boundary="the app")


def other(pid, klass, covers, r_ids=(), incremental=(), method="expert_judgment"):
    return WorkPackageInput(package_id=pid, title="T", package_class=klass, method=method, rationale="r",
                            alternatives_rejected=REJ, r_ids=list(r_ids), covers=list(covers),
                            incremental_over=[{"coverage_key": k, "reason": "extra"} for k in incremental],
                            judgment=JUDG, role_split=SPLIT)


def ledger(packages, r_ids=("R-001", "R-002"), activities=ALL, includes=("delivery.project_management",),
           exclusions=(), lane="software_implementation", **kw):
    return build_ledger(packages, list(r_ids), tuple(activities), tuple(includes), list(exclusions), lane, catalog, **kw)


def codes(led, code):
    return [i for i in led.issues if i.code == code]


def test_sfp_package_owns_functional_activities_per_r_id():
    led = ledger([sfp()])
    cells = {(c.coverage_key, c.scope, c.owner, c.source) for c in led.cells}
    assert ("functional.build", "R-001", "WP-001", "package") in cells
    assert ("functional.test", "R-002", "WP-001", "package") in cells
    assert ("delivery.project_management", "*", "WP-001", "benchmark") in cells
    assert not led.blocking()


def test_benchmark_overlap_blocks_unless_incremental():
    pm = other("WP-002", "delivery", ["delivery.project_management"])
    led = ledger([sfp(), pm])
    (issue,) = codes(led, "benchmark_overlap")
    assert issue.severity == "block" and issue.package_ids == ("WP-001", "WP-002")
    assert "WP-001" in issue.message and "WP-002" in issue.message
    inc = other("WP-002", "delivery", ["delivery.project_management"], incremental=["delivery.project_management"])
    led = ledger([sfp(), inc])
    (issue,) = codes(led, "incremental_overlap")
    assert issue.severity == "warn" and not led.blocking()


def test_duplicate_owner_blocks():
    a = other("WP-002", "nfr", ["nfr.security"])
    b = other("WP-003", "nfr", ["nfr.security"])
    assert [i.code for i in ledger([sfp(), a, b]).blocking()] == ["duplicate_owner"]
    scoped = other("WP-003", "nfr", ["nfr.security"], r_ids=["R-001"])
    led = ledger([sfp(), a, scoped])
    assert [i.code for i in led.blocking()] == ["duplicate_owner"]
    # incremental_over never downgrades a duplicate
    inc = other("WP-003", "nfr", ["nfr.security"], incremental=["nfr.security"])
    assert [i.code for i in ledger([sfp(), a, inc]).blocking()] == ["duplicate_owner"]


def test_unowned_requirement_blocks():
    led = ledger([sfp(r_ids=("R-001", "R-002"))], r_ids=("R-001", "R-002", "R-003"))
    (issue,) = codes(led, "requirement_unowned")
    assert issue.severity == "block" and issue.scope == "R-003" and "R-003" in issue.message


def test_double_owned_requirement_blocks():
    second = other("WP-002", "functional", ["functional.build"], r_ids=["R-002"], method="expert_judgment")
    led = ledger([sfp(), second])
    (issue,) = codes(led, "requirement_double_owned")
    assert issue.package_ids == ("WP-001", "WP-002") and issue.scope == "R-002"


def test_requirement_outside_scope_is_not_unowned_but_blocks_its_package():
    led = ledger([sfp(r_ids=("R-001", "R-002", "R-009"))])
    assert not codes(led, "requirement_unowned") and not codes(led, "requirement_double_owned")
    (issue,) = codes(led, "requirement_out_of_scope")
    assert issue.severity == "block" and issue.scope == "R-009" and issue.package_ids == ("WP-001",)
    assert issue.coverage_key is None and issue.message == "requirement R-009 in WP-001 is not in scope"


def test_out_of_scope_requirement_names_why_once_per_package():
    feed = other("WP-004", "functional", ["functional.build"], r_ids=["R-002", "R-003"])
    report = other("WP-005", "functional", ["functional.test"], r_ids=["R-003", "R-004", "R-005"])
    reasons = {"R-003": "withdrawn", "R-004": "struck", "R-005": "optional and not included"}
    led = ledger([sfp(r_ids=("R-001",)), feed, report], out_of_scope_reasons=reasons)
    found = {(i.scope, i.package_ids): i.message for i in codes(led, "requirement_out_of_scope")}
    assert found == {
        ("R-003", ("WP-004",)): "requirement R-003 in WP-004 is withdrawn",
        ("R-003", ("WP-005",)): "requirement R-003 in WP-005 is withdrawn",
        ("R-004", ("WP-005",)): "requirement R-004 in WP-005 is struck",
        ("R-005", ("WP-005",)): "requirement R-005 in WP-005 is optional and not included",
    }
    assert all(i.severity == "block" for i in codes(led, "requirement_out_of_scope"))


def test_unsized_sfp_requirement_blocks():
    led = ledger([sfp()], unsized={"R-002": "WP-001"})
    (issue,) = codes(led, "requirement_unsized")
    assert issue.severity == "block" and issue.scope == "R-002" and issue.package_ids == ("WP-001",)
    assert issue.message == ("R-002 is in the SFP package WP-001 but has no identified functions; "
                             "size it or move it to another package")


def test_lane_key_owned_or_excluded_only_for_some_r_ids_is_a_gap():
    scoped = other("WP-002", "nfr", ["nfr.security"], r_ids=["R-001"])
    partial = Exclusion(coverage_key="delivery.ci_cd", r_ids=["R-002"], responsibility="client", reason="r")
    whole = Exclusion(coverage_key="delivery.handoff", responsibility="client", reason="r")
    led = ledger([sfp(), scoped], exclusions=[partial, whole])
    gaps = {i.coverage_key: i for i in codes(led, "gap") if i.scope == "*"}
    assert gaps["nfr.security"].severity == "warn"
    assert gaps["nfr.security"].message == (f"lane software_implementation requires nfr.security for the whole scope, "
                                           f"but it is covered only for R-001: {GAP_NOTE}")
    assert "covered only for R-002" in gaps["delivery.ci_cd"].message
    assert "delivery.handoff" not in gaps and "delivery.project_management" not in gaps  # "*" exclusion, benchmark
    assert gaps["delivery.environments"].message == f"lane software_implementation requires delivery.environments: {GAP_NOTE}"


def test_unknown_key_blocks():
    bad = other("WP-002", "nfr", ["nfr.bogus"], incremental=["delivery.nope"])
    led = ledger([sfp(), bad], exclusions=[Exclusion(coverage_key="x.y", responsibility="client", reason="r")])
    assert {i.coverage_key for i in codes(led, "unknown_key")} == {"nfr.bogus", "delivery.nope", "x.y"}
    assert all(i.severity == "block" for i in codes(led, "unknown_key"))


def test_gap_warns_with_commitment_note():
    led = ledger([sfp()], lane="modernization_integration")
    gaps = {i.coverage_key: i for i in codes(led, "gap")}
    assert gaps["delivery.data_migration"].severity == "warn"
    assert GAP_NOTE in gaps["delivery.data_migration"].message
    assert "a committed quote needs a package, an exclusion with a responsible party, or a documented judgment" \
        in gaps["delivery.data_migration"].message


def test_exclusion_closes_gap():
    ex = Exclusion(coverage_key="delivery.data_migration", responsibility="client", reason="client migrates")
    led = ledger([sfp()], lane="modernization_integration", exclusions=[ex])
    assert not [i for i in codes(led, "gap") if i.coverage_key == "delivery.data_migration"]
    (info,) = codes(led, "excluded")
    assert info.severity == "info" and "client" in info.message


def test_excluded_and_owned_blocks():
    ex = Exclusion(coverage_key="nfr.security", responsibility="client", reason="r")
    led = ledger([sfp(), other("WP-002", "nfr", ["nfr.security"])], exclusions=[ex])
    (issue,) = codes(led, "excluded_and_owned")
    assert issue.severity == "block" and issue.package_ids == ("WP-002",)


def test_excluded_sfp_activity_is_a_functional_gap():
    led = ledger([sfp()], activities=("plan", "specify", "design", "build", "implement"))
    gaps = [(i.coverage_key, i.scope) for i in codes(led, "gap") if i.coverage_key == "functional.test"]
    assert sorted(gaps) == [("functional.test", "R-001"), ("functional.test", "R-002")]
    assert all(GAP_NOTE in i.message for i in codes(led, "gap"))


def test_ai_oversight_counted_once():
    a = other("WP-002", "ai_oversight", ["ai_oversight.review"])
    b = other("WP-003", "ai_oversight", ["ai_oversight.review"])
    assert [i.code for i in ledger([sfp(), a, b]).blocking()] == ["duplicate_owner"]


def test_order_and_json_and_unknown_lane():
    led = ledger([sfp(), other("WP-002", "nfr", ["nfr.security"]), other("WP-003", "nfr", ["nfr.security"])],
                 exclusions=[Exclusion(coverage_key="delivery.warranty", responsibility="client", reason="r")])
    sev = [i.severity for i in led.issues]
    assert sev == sorted(sev, key=["block", "warn", "info"].index)
    data = led.as_json()
    assert data["lane"] == "software_implementation"
    assert isinstance(data["issues"][0]["package_ids"], list)
    import json
    json.dumps(data)
    with pytest.raises(ValueError):
        ledger([sfp()], lane="nope")
