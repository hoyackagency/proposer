from copy import deepcopy
from decimal import Decimal

from app.services.planning_documents.complexity import (
    COMPLEXITY_RUBRIC_VERSION,
    COMPLEXITY_WEIGHTS,
    analyze_complexity,
)
from test_planning_document_schemas import valid_contents


def test_full_document_set_has_hand_calculated_factor_scores_weights_and_evidence() -> None:
    analysis = analyze_complexity(valid_contents())

    assert analysis.calibration_status == "not_calibrated"
    assert analysis.missing_documents == []
    assert sum(COMPLEXITY_WEIGHTS.values(), Decimal(0)) == Decimal("1.00")
    assert [(factor.name, factor.document_kind, factor.weight, factor.score) for factor in analysis.factors] == [
        ("FRD requirements and rules", "frd", Decimal("0.20"), Decimal("3")),
        ("NFR count and severity", "nfr", Decimal("0.15"), Decimal("2")),
        ("UX views and states", "ux", Decimal("0.10"), Decimal("2")),
        ("Backend integrations", "backend", Decimal("0.15"), Decimal("1")),
        ("OpenAPI operations", "openapi", Decimal("0.10"), Decimal("2")),
        ("Database entities and relations", "database", Decimal("0.15"), Decimal("3")),
        ("Jira tasks and dependencies", "jira_plan", Decimal("0.15"), Decimal("3")),
    ]
    assert all(factor.status == "provided" for factor in analysis.factors)
    assert all(factor.calibration_status == "not_calibrated" for factor in analysis.factors)
    assert all(factor.evidence.status == "inferred" for factor in analysis.factors)
    assert all(COMPLEXITY_RUBRIC_VERSION in factor.evidence.note for factor in analysis.factors)
    assert analysis.factors[0].evidence.note.endswith("2 requirements + 1 business rules = 3")
    assert analysis.factors[1].evidence.note.endswith("1 NFRs + 1 high-severity increments + 2 × 0 critical-severity increments = 2")
    assert analysis.factors[-1].evidence.note.endswith("2 Jira tasks + 1 task dependencies = 3")
    assert analysis.factors[0].evidence.sources[0].source_id == "discovery-1"
    assert analysis.factors[4].evidence.sources == []
    assert "not calibrated effort, cost, or elapsed-time estimates" in analysis.notes[0]


def test_missing_documents_are_not_provided_without_invented_zero_scores() -> None:
    analysis = analyze_complexity({})

    assert analysis.missing_documents == ["frd", "nfr", "ux", "backend", "openapi", "database", "jira_plan"]
    assert len(analysis.factors) == 7
    for factor in analysis.factors:
        assert factor.status == "not_provided"
        assert factor.score is None
        assert factor.weight == COMPLEXITY_WEIGHTS[factor.name]
        assert factor.calibration_status == "not_calibrated"
        assert factor.evidence.status == "not_provided"
        assert factor.evidence.sources == []


def test_partial_documents_keep_missing_state_separate_from_real_zero_counts() -> None:
    documents = deepcopy(valid_contents())
    del documents["nfr"]
    del documents["openapi"]
    documents["backend"]["integrations"] = []

    analysis = analyze_complexity(documents)
    factors = {factor.document_kind: factor for factor in analysis.factors}

    assert analysis.missing_documents == ["nfr", "openapi"]
    assert factors["nfr"].score is None
    assert factors["openapi"].score is None
    assert factors["backend"].status == "provided"
    assert factors["backend"].score == Decimal("0")
    assert factors["backend"].evidence.note.endswith("0 backend integrations = 0")
