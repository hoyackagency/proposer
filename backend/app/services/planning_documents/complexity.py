from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable

from app.services.planning_documents.catalog import DocumentKind
from app.services.planning_documents.schemas import (
    OPENAPI_METHODS,
    BackendSpecification,
    ComplexityAnalysis,
    ComplexityFactor,
    DatabaseSpecification,
    EvidenceBasis,
    FunctionalRequirementsDocument,
    JiraPlan,
    NonfunctionalRequirementsDocument,
    OpenApiSpecification,
    SourceRef,
    UserExperienceDocument,
    validate_content,
)


COMPLEXITY_RUBRIC_VERSION = "planning-complexity-v1"
COMPLEXITY_WEIGHTS: dict[str, Decimal] = {
    "FRD requirements and rules": Decimal("0.20"),
    "NFR count and severity": Decimal("0.15"),
    "UX views and states": Decimal("0.10"),
    "Backend integrations": Decimal("0.15"),
    "OpenAPI operations": Decimal("0.10"),
    "Database entities and relations": Decimal("0.15"),
    "Jira tasks and dependencies": Decimal("0.15"),
}


@dataclass(frozen=True)
class _FactorSpec:
    name: str
    document_kind: DocumentKind
    measure: Callable[[Any], tuple[Decimal, str, list[SourceRef]]]


def analyze_complexity(documents: dict[DocumentKind, Any]) -> ComplexityAnalysis:
    factors: list[ComplexityFactor] = []
    missing_documents: list[DocumentKind] = []
    for spec in _FACTOR_SPECS:
        content = documents.get(spec.document_kind)
        if content is None:
            missing_documents.append(spec.document_kind)
            factors.append(
                ComplexityFactor(
                    name=spec.name,
                    document_kind=spec.document_kind,
                    weight=COMPLEXITY_WEIGHTS[spec.name],
                    score=None,
                    status="not_provided",
                    evidence=EvidenceBasis(
                        status="not_provided",
                        note=f"{spec.document_kind} was not provided; no complexity score was inferred.",
                        sources=[],
                    ),
                )
            )
            continue
        document = validate_content(spec.document_kind, content)
        score, calculation, sources = spec.measure(document)
        factors.append(
            ComplexityFactor(
                name=spec.name,
                document_kind=spec.document_kind,
                weight=COMPLEXITY_WEIGHTS[spec.name],
                score=score,
                status="provided",
                evidence=EvidenceBasis(
                    status="inferred",
                    note=f"{COMPLEXITY_RUBRIC_VERSION}: {calculation}",
                    sources=sources,
                ),
            )
        )
    return ComplexityAnalysis(
        factors=factors,
        missing_documents=missing_documents,
        calibration_status="not_calibrated",
        notes=[
            f"Rubric {COMPLEXITY_RUBRIC_VERSION} uses structural counts only; scores are not calibrated effort, cost, or elapsed-time estimates.",
            "A missing document has status not_provided and no score; a supplied structure can have a legitimate zero count.",
        ],
    )


def _measure_frd(document: FunctionalRequirementsDocument) -> tuple[Decimal, str, list[SourceRef]]:
    requirements = len(document.requirements)
    rules = sum(len(requirement.business_rules) for requirement in document.requirements)
    score = Decimal(requirements + rules)
    return score, f"{requirements} requirements + {rules} business rules = {score}", document.sources


def _measure_nfr(document: NonfunctionalRequirementsDocument) -> tuple[Decimal, str, list[SourceRef]]:
    count = len(document.requirements)
    high = sum(requirement.severity.lower() == "high" for requirement in document.requirements)
    critical = sum(requirement.severity.lower() == "critical" for requirement in document.requirements)
    score = Decimal(count + high + 2 * critical)
    return (
        score,
        f"{count} NFRs + {high} high-severity increments + 2 × {critical} critical-severity increments = {score}",
        document.sources,
    )


def _measure_ux(document: UserExperienceDocument) -> tuple[Decimal, str, list[SourceRef]]:
    views = len(document.views)
    states = sum(len(view.states) for view in document.views)
    score = Decimal(views + states)
    return score, f"{views} views + {states} view states = {score}", document.sources


def _measure_backend(document: BackendSpecification) -> tuple[Decimal, str, list[SourceRef]]:
    integrations = len(document.integrations)
    score = Decimal(integrations)
    return score, f"{integrations} backend integrations = {score}", document.sources


def _measure_openapi(document: OpenApiSpecification) -> tuple[Decimal, str, list[SourceRef]]:
    operations = sum(
        getattr(path_item, method) is not None
        for path_item in document.paths.values()
        for method in OPENAPI_METHODS
    )
    score = Decimal(operations)
    return score, f"{operations} OpenAPI operations = {score}", []


def _measure_database(document: DatabaseSpecification) -> tuple[Decimal, str, list[SourceRef]]:
    entities = len(document.entities)
    relationships = len(document.relationships)
    score = Decimal(entities + relationships)
    return score, f"{entities} database entities + {relationships} relationships = {score}", document.sources


def _measure_jira(document: JiraPlan) -> tuple[Decimal, str, list[SourceRef]]:
    tasks = len(document.tasks)
    dependencies = sum(len(task.dependencies) for task in document.tasks)
    score = Decimal(tasks + dependencies)
    return score, f"{tasks} Jira tasks + {dependencies} task dependencies = {score}", document.sources


_FACTOR_SPECS = (
    _FactorSpec("FRD requirements and rules", "frd", _measure_frd),
    _FactorSpec("NFR count and severity", "nfr", _measure_nfr),
    _FactorSpec("UX views and states", "ux", _measure_ux),
    _FactorSpec("Backend integrations", "backend", _measure_backend),
    _FactorSpec("OpenAPI operations", "openapi", _measure_openapi),
    _FactorSpec("Database entities and relations", "database", _measure_database),
    _FactorSpec("Jira tasks and dependencies", "jira_plan", _measure_jira),
)


__all__ = ["COMPLEXITY_RUBRIC_VERSION", "COMPLEXITY_WEIGHTS", "analyze_complexity"]
