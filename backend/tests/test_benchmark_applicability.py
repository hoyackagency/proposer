import shutil
from decimal import Decimal

import pytest
import yaml

from app.estimation.engine.errors import EstimationError
from app.estimation.engine.pdr import select_pdr
from app.estimation.methods.benchmarks import assess_benchmarks, normalize
from app.estimation.methods.catalog_loader import catalog_paths, load_catalog
from app.estimation.registry import registry

SIZES = ["5", "9.9", "10", "24.9", "25", "99.9", "100", "4200", "4200.1"]


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


@pytest.fixture(scope="module")
def reg():
    return registry()


@pytest.mark.parametrize("development_type", ["new_development", "enhancement"])
@pytest.mark.parametrize("size", SIZES)
def test_matches_select_pdr(catalog, reg, size, development_type):
    size = Decimal(size)
    expected = select_pdr(size, development_type, 3, reg)
    decision = assess_benchmarks(size, development_type, 3, catalog, reg)
    assert decision.status == expected.status
    if expected.status == "table":
        got = decision.selection
        assert got.source == expected.source
        assert (got.p25, got.p50, got.p75) == (expected.p25, expected.p50, expected.p75)
        assert got.constant_ids == expected.constant_ids
        assert got.vintage_end == expected.vintage_end
        assert got.ai_applicable == expected.ai_applicable
        assert got.flags == expected.flags
    else:
        assert decision.selected is None and decision.selection is None
        assert len(decision.assessments) == len(catalog.cohorts)
    if expected.status == "needs_review":
        assert decision.reason == expected.reason


def test_team_flag_matches(catalog, reg):
    decision = assess_benchmarks(Decimal(50), "new_development", 6, catalog, reg)
    assert decision.selection.flags == ("team_over_4",)


def test_assessments_list_excluded_alternatives(catalog, reg):
    decision = assess_benchmarks(Decimal(50), "new_development", 3, catalog, reg)
    assert decision.selected == "isbsg_sar2010_t7_team_1_4"
    by_id = {a.cohort_id: a for a in decision.assessments}
    assert [a.cohort_id for a in decision.assessments] == [c.cohort_id for c in catalog.cohorts]
    assert by_id["isbsg_sar2010_t7_team_1_4"].eligible and by_id["isbsg_sar2010_t7_team_1_4"].reasons == ()
    enh = by_id["isbsg_enh2022"]
    assert not enh.eligible and any("development type" in r for r in enh.reasons)


def test_unselectable_cohort_reason(catalog, reg):
    decision = assess_benchmarks(Decimal(50), "new_development", 3, catalog, reg)
    java = {a.cohort_id: a for a in decision.assessments}["isbsg_java2021"]
    assert not java.eligible
    assert any("chart-read band values" in r for r in java.reasons)


def test_requested_ineligible_cohort_is_refused(catalog, reg):
    decision = assess_benchmarks(Decimal(50), "new_development", 3, catalog, reg, requested="isbsg_enh2022")
    assert decision.status == "needs_review"
    assert decision.reason.startswith("benchmark isbsg_enh2022 is not applicable: ")
    assert decision.selected is None and decision.selection is None


def test_requested_eligible_cohort_is_used(catalog, reg):
    decision = assess_benchmarks(Decimal(50), "enhancement", 3, catalog, reg, requested="isbsg_enh2022")
    assert decision.status == "table" and decision.selected == "isbsg_enh2022"


def test_incompatible_unit_rejected(catalog, reg, tmp_path):
    for path in catalog_paths():
        shutil.copy(str(path), tmp_path / path.name)
    target = tmp_path / "cohorts.yaml"
    data = yaml.safe_load(target.read_text())
    for cohort in data["cohorts"]:
        if cohort["cohort_id"] == "isbsg_sar2010_t7_team_1_4":
            cohort["size_unit"] = "cfp"
    target.write_text(yaml.safe_dump(data, sort_keys=False))
    modified = load_catalog(sorted(tmp_path.glob("*.yaml")))
    decision = assess_benchmarks(Decimal(50), "new_development", 3, modified, reg)
    t7 = {a.cohort_id: a for a in decision.assessments}["isbsg_sar2010_t7_team_1_4"]
    assert not t7.eligible and t7.normalized_size is None
    assert any("no approved conversion from sfp to cfp" in r for r in t7.reasons)
    assert decision.selected != "isbsg_sar2010_t7_team_1_4"
    assert decision.status == "owner_judgment"
    with pytest.raises(EstimationError, match="no approved conversion from sfp to cfp") as exc:
        normalize(Decimal(50), "sfp", "cfp", modified, reg)
    assert exc.value.status == "needs_review"


def test_no_eligible_cohort_names_fallback(catalog, reg):
    decision = assess_benchmarks(Decimal(16), "new_development", 3, catalog, reg)
    assert decision.status == "owner_judgment"
    assert "bottom_up, analogy or expert_judgment" in decision.reason


def test_normalization_recorded(catalog, reg):
    decision = assess_benchmarks(Decimal(50), "new_development", 3, catalog, reg)
    n = decision.normalization
    assert n.factor == 1
    assert n.factor_constant == "sfp.ufp_factor"
    assert n.evidence_status == "judgment"
    assert (n.from_unit, n.to_unit) == ("sfp", "ufp")
