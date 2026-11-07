"""Package calculators (MET-04, MET-06): bottom-up, analogy, expert judgment. Hand-computed expectations."""
from decimal import Decimal as D

import pytest

from app.estimation.engine.errors import EstimationError
from app.estimation.methods.calculators import package_estimate
from app.estimation.methods.packages import WorkPackageInput

REJ = [{"method": "sfp_parametric", "reason": "not sized from requirements"}]


def _pkg(method, **extra):
    base = dict(package_id="WP-003", title="Package", package_class="delivery", method=method,
                rationale="why", alternatives_rejected=REJ, covers=["delivery.setup"])
    base.update(extra)
    return WorkPackageInput(**base)


def _line(role, qty, hpu, status):
    return dict(coverage_key="delivery.setup", role=role, quantity=D(qty), unit="item", hours_per_unit=D(hpu),
                basis={"status": status, "note": "n"})


def _comp(ref, version, hours, status="reviewed", adjustments=()):
    return dict(project_ref=ref, version=version, actual_hours=None if hours is None else D(hours),
                actuals_status=status, scope_note="s", adjustments=list(adjustments))


def _adj(delta, status="judgment"):
    return dict(description="adj", delta_hours=D(delta), basis={"status": status, "note": "n"})


def test_bottom_up_sums_lines():
    # engineer_qa 3 x 12 = 36; devops 1 x 16 = 16; base 52
    est = package_estimate(_pkg("bottom_up", lines=[_line("engineer_qa", 3, 12, "published"),
                                                    _line("devops", 1, 16, "judgment")]))
    assert est.base_hours == D(52)
    assert est.role_hours == {"project_management": D(0), "senior": D(0), "engineer_qa": D(36), "devops": D(16)}
    assert est.evidence_status == "judgment"
    assert [l.hours for l in est.lines] == [D(36), D(16)]
    assert [l.index for l in est.lines] == [0, 1]


def test_bottom_up_line_basis_required():
    # A line without a basis fails schema validation (Task 2); covered there.
    with pytest.raises(Exception):
        _pkg("bottom_up", lines=[dict(coverage_key="k", role="devops", quantity=D(1), unit="u", hours_per_unit=D(1))])


def test_analogy_mean_of_adjusted():
    # A: 120 - 20 = 100; B: 90; mean 95; senior 0.4 -> 38; engineer_qa 0.6 -> 57
    est = package_estimate(_pkg("analogy", role_split={"senior": D("0.4"), "engineer_qa": D("0.6")}, comparables=[
        _comp("ACME-1", "v2", 120, adjustments=[_adj(-20)]), _comp("ACME-2", "v1", 90)]))
    assert est.base_hours == D(95)
    assert est.role_hours["senior"] == D(38) and est.role_hours["engineer_qa"] == D(57)
    assert est.role_hours["devops"] == D(0) and est.role_hours["project_management"] == D(0)
    assert est.evidence_status == "judgment"
    assert [c.adjusted_hours for c in est.comparables] == [D(100), D(90)]
    assert [c.evidence_status for c in est.comparables] == ["judgment", "measured"]


def test_analogy_missing_actuals_stops():
    pkg = _pkg("analogy", role_split={"senior": D(1)}, comparables=[_comp("ACME-1", "v2", None, "missing")])
    with pytest.raises(EstimationError) as e:
        package_estimate(pkg)
    assert e.value.status == "needs_review"
    assert str(e.value) == "analogy WP-003: comparable ACME-1 v2 has no actual effort"


def test_analogy_unreviewed_actuals_warns():
    est = package_estimate(_pkg("analogy", role_split={"senior": D(1)},
                                comparables=[_comp("ACME-1", "v2", 80, "unreviewed")]))
    assert est.evidence_status == "inferred"
    assert "WP-003: actuals for ACME-1 v2 are not reviewed" in est.warnings
    assert est.base_hours == D(80)


def test_analogy_nonpositive_adjusted_stops():
    pkg = _pkg("analogy", role_split={"senior": D(1)}, comparables=[_comp("ACME-1", "v2", 50, adjustments=[_adj(-50)])])
    with pytest.raises(EstimationError) as e:
        package_estimate(pkg)
    assert e.value.status == "needs_review"
    assert "WP-003" in str(e.value) and "ACME-1 v2" in str(e.value)


def test_judgment_uses_likely():
    est = package_estimate(_pkg("expert_judgment", role_split={"devops": D(1)}, judgment=dict(
        estimator="E", assumptions=["a"], low_hours=D(30), likely_hours=D(40), high_hours=D(70),
        validation_action="check")))
    assert est.base_hours == D(40)
    assert est.evidence_status == "judgment"
    assert est.judgment_range == (D(30), D(40), D(70))
    assert est.role_hours["devops"] == D(40)


def test_coverage_is_covers():
    pkg = _pkg("bottom_up", covers=["a.b", "delivery.setup"], lines=[_line("devops", 1, 1, "published")])
    assert package_estimate(pkg).coverage == ("a.b", "delivery.setup")


def test_sfp_parametric_not_handled_here():
    pkg = WorkPackageInput(package_id="WP-001", title="T", package_class="functional", method="sfp_parametric",
                           rationale="r", alternatives_rejected=REJ, r_ids=["R1"], boundary="b")
    with pytest.raises(ValueError):
        package_estimate(pkg)
