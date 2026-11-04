"""Pilot-shaped synthetic acceptance fixtures (spec 14, Phase 0 pilots).

Every builder here is a synthetic acceptance fixture: invented requirements and invented quotes, kept apart from real
client data. Each pilot is a valid EngineRunInput (three identification runs plus classifications) whose item quotes
are all present in the matching ``snapshot_text()``, so a run bound to a baseline over that snapshot can resolve every
quote locator. No hours are asserted here; the pilots only exercise the pipeline.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.estimation.engine.schemas import (
    ElementaryProcess,
    FunctionList,
    ItemClassification,
    LogicalFile,
    Requirement,
)
from app.services.engine_runs.schemas import CapacitySettings, EngineRunInput, EstimateSettings, Maturity, RequirementInput

# (r_id, title, ILF count, EI, EO, EQ)
SMALL_INTEGRATION = [
    ("R-001", "Order feed", 1, 2, 1, 1),
    ("R-002", "Status sync", 1, 2, 1, 2),
]
LEGACY_MODERNIZATION = [
    ("R-001", "Customer records", 3, 5, 2, 3),
    ("R-002", "Billing rules", 3, 5, 2, 2),
    ("R-003", "Reporting", 2, 3, 4, 4),
    ("R-004", "Batch jobs", 2, 4, 1, 1),
]
FEATURE_IMPLEMENTATION = [
    ("R-001", "Accounts", 2, 4, 2, 2),
    ("R-002", "Subscriptions", 2, 4, 1, 2),
    ("R-003", "Notifications", 1, 3, 1, 1),
]
WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"]


def _pilot(layout, *, development_type: str = "new_development"):
    requirements: list[RequirementInput] = []
    lfs: list[LogicalFile] = []
    eps: list[ElementaryProcess] = []
    classes: list[ItemClassification] = []
    for r_id, title, n_ilf, n_ei, n_eo, n_eq in layout:
        requirements.append(RequirementInput(requirement=Requirement(r_id=r_id, provenance="client_stated"), title=title))
        own: list[str] = []
        for i in range(1, n_ilf + 1):
            lf_id = f"LF-{r_id}-{i}"
            lfs.append(LogicalFile(lf_id=lf_id, name=f"{title} records {WORDS[i - 1]}", kind="ILF", r_ids=[r_id],
                                   quote=f"The {title.lower()} system keeps {WORDS[i - 1]} records for {r_id}.", provenance="client_stated"))
            classes.append(ItemClassification(item_id=lf_id, ai_activity_class="feature_code", complexity="nominal"))
            own.append(lf_id)
        subtypes = ["EI"] * n_ei + ["EO"] * n_eo + ["EQ"] * n_eq
        for j, subtype in enumerate(subtypes, start=1):
            ep_id = f"EP-{r_id}-{j}"
            derives = subtype == "EO"
            quote = f"Users of {title.lower()} can perform the {WORDS[(j - 1) % len(WORDS)]} {subtype} function {j} for {r_id}."
            eps.append(ElementaryProcess(
                ep_id=ep_id, name=f"{title} {WORDS[(j - 1) % len(WORDS)]} {j}", subtype=subtype,
                reads=[own[(j - 1) % len(own)]] if subtype != "EI" else [],
                maintains=[own[(j - 1) % len(own)]] if subtype == "EI" else [],
                derives_data=derives,
                flag_quotes={"derives_data": f"The {title.lower()} output {j} is calculated from stored values."} if derives else {},
                r_ids=[r_id], quote=quote, provenance="client_stated"))
            classes.append(ItemClassification(item_id=ep_id, ai_activity_class="feature_code", complexity="nominal"))
    function_list = FunctionList(logical_files=lfs, elementary_processes=eps)
    return EngineRunInput(
        requirements=requirements,
        runs=[function_list] * 3,
        classifications=[classes] * 3,
        maturity=Maturity(state="apd", evidence="Synthetic acceptance fixture scope.", sources=["pilot"]),
        estimate=EstimateSettings(development_type=development_type),
        capacity=CapacitySettings(start_date=date(2026, 11, 2), paces=[Decimal("30")], resources_min=1, resources_max=3),
    )


def small_integration() -> EngineRunInput:
    """Synthetic acceptance fixture: a small two-requirement integration (new development)."""
    return _pilot(SMALL_INTEGRATION)


def legacy_modernization() -> EngineRunInput:
    """Synthetic acceptance fixture: a legacy modernisation, sized as an enhancement."""
    return _pilot(LEGACY_MODERNIZATION, development_type="enhancement")


def feature_implementation() -> EngineRunInput:
    """Synthetic acceptance fixture: a mid-sized feature implementation (new development)."""
    return _pilot(FEATURE_IMPLEMENTATION)


def snapshot_text(data: EngineRunInput) -> str:
    """The source text of a pilot: every item quote and flag quote, one paragraph each."""
    quotes: list[str] = []
    for item in data.runs[0].items():
        quotes.append(item.quote)
        if isinstance(item, ElementaryProcess):
            quotes.extend(item.flag_quotes.values())
    return "\n\n".join(quotes)


PILOTS = {"small_integration": small_integration, "legacy_modernization": legacy_modernization,
          "feature_implementation": feature_implementation}
