"""Pilot-shaped synthetic acceptance fixtures (spec 14, Phase 0 pilots).

Every builder here is a synthetic acceptance fixture: invented requirements and invented quotes, kept apart from real
client data. Each pilot is a valid EngineRunInput (three identification runs plus classifications) whose item quotes
are all present in the matching ``snapshot_text()``, so a run bound to a baseline over that snapshot can resolve every
quote locator. No hours are asserted here; the pilots only exercise the pipeline.

The mixed pilots (Phase 2) add work packages to those scopes: each package names its method, rationale, rejected
alternatives and evidence basis, and every package hour is invented for the fixture.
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
from app.estimation.methods.packages import WorkPackageInput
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
TINY_INTEGRATION = [
    ("R-001", "Webhook relay", 1, 2, 0, 0),
]
FEATURE_IMPLEMENTATION = [
    ("R-001", "Accounts", 2, 4, 2, 2),
    ("R-002", "Subscriptions", 2, 4, 1, 2),
    ("R-003", "Notifications", 1, 3, 1, 1),
]
WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"]


def _pilot(layout, *, development_type: str = "new_development", lane: str = "software_implementation"):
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
        estimate=EstimateSettings(development_type=development_type, lane=lane),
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


def tiny_integration() -> EngineRunInput:
    """Synthetic acceptance fixture: one requirement R-001 "Webhook relay", 1 ILF + 2 EI = 7 + 2 x 4.6 = 16.2 SFP
    (below 25, outside every PDR table)."""
    return _pilot(TINY_INTEGRATION)


# --- mixed pilots (Phase 2): synthetic work packages over the scopes above ---------------------------------------

FUNCTIONAL_KEYS = [f"functional.{a}" for a in ("plan", "specify", "design", "build", "test", "implement")]
JUDGED = {"status": "judgment", "note": "estimator experience on similar synthetic work"}
NO_COMPARABLE = [{"method": "analogy", "reason": "no comparable project on record"}]


def _line(key: str, role: str, quantity: str, unit: str, hours_per_unit: str) -> dict:
    return {"coverage_key": key, "role": role, "quantity": Decimal(quantity), "unit": unit,
            "hours_per_unit": Decimal(hours_per_unit), "basis": JUDGED}


def _bottom_up(package_id: str, title: str, package_class: str, lines: list[dict], rationale: str, **extra) -> WorkPackageInput:
    covers = list(dict.fromkeys(line["coverage_key"] for line in lines))
    return WorkPackageInput(**{"package_id": package_id, "title": title, "package_class": package_class,
                               "method": "bottom_up", "rationale": rationale, "alternatives_rejected": NO_COMPARABLE,
                               "covers": covers, "lines": lines, **extra})


def _sfp(data: EngineRunInput, title: str, boundary: str) -> WorkPackageInput:
    return WorkPackageInput(package_id="WP-001", title=title, package_class="functional", method="sfp_parametric",
                            rationale="The scope is countable user functions with a published benchmark.",
                            alternatives_rejected=[{"method": "bottom_up", "reason": "the functions are not yet broken into tasks"}],
                            r_ids=[i.requirement.r_id for i in data.requirements], boundary=boundary)


def _with_packages(data: EngineRunInput, packages: list[WorkPackageInput]) -> EngineRunInput:
    return data.model_copy(update={"packages": packages})


def mixed_small_integration() -> EngineRunInput:
    """Synthetic acceptance fixture (mixed): the tiny integration (16.2 SFP, below every PDR table) estimated through
    a functional bottom-up package, with delivery and security packages covering the lane's required keys."""
    data = tiny_integration()
    functional = WorkPackageInput(
        package_id="WP-001", title="Webhook relay build", package_class="functional", method="bottom_up",
        rationale="Too small for a published benchmark, so the work is estimated task by task.",
        alternatives_rejected=[{"method": "sfp_parametric", "reason": "below the smallest benchmark size"}],
        r_ids=["R-001"], covers=FUNCTIONAL_KEYS,
        lines=[_line("functional.specify", "senior", "1", "workshop", "4"),
               _line("functional.build", "engineer_qa", "2", "endpoint", "10"),
               _line("functional.test", "engineer_qa", "2", "endpoint", "4"),
               _line("functional.implement", "devops", "1", "release", "4")])
    delivery = _bottom_up("WP-002", "Delivery setup", "delivery", [
        _line("delivery.project_management", "project_management", "2", "week", "3"),
        _line("delivery.environments", "devops", "1", "environment", "6"),
        _line("delivery.ci_cd", "devops", "1", "pipeline", "8"),
        _line("delivery.handoff", "senior", "1", "session", "3"),
    ], "Known delivery tasks with known effort.")
    security = _bottom_up("WP-003", "Security review", "nfr", [
        _line("nfr.security", "senior", "1", "review", "6"),
    ], "One review of the relay's authentication and secrets.")
    return _with_packages(data, [functional, delivery, security])


def mixed_legacy_modernization() -> EngineRunInput:
    """Synthetic acceptance fixture (mixed): the legacy modernisation sized as an enhancement through an SFP package,
    plus a bottom-up data migration package and an analogy discovery package with one reviewed comparable, in lane
    modernization_integration. The lane's other required keys (environments, CI/CD, hand-off, security) are left
    uncovered on purpose, so the run completes with warn gap findings (indicative analysis is permitted)."""
    data = _pilot(LEGACY_MODERNIZATION, development_type="enhancement", lane="modernization_integration")
    sfp = _sfp(data, "Modernised application", "The replacement application and its database.")
    migration = _bottom_up("WP-002", "Data migration", "delivery", [
        _line("delivery.data_migration", "engineer_qa", "4", "table group", "12"),
        _line("delivery.data_migration", "devops", "2", "rehearsal", "8"),
    ], "The legacy tables are listed, so each migration step can be estimated.")
    discovery = WorkPackageInput(
        package_id="WP-003", title="Legacy discovery", package_class="delivery", method="analogy",
        rationale="A reviewed discovery on a similar legacy system is on record.",
        alternatives_rejected=[{"method": "bottom_up", "reason": "the discovery tasks are not known before it starts"}],
        covers=["delivery.discovery"], role_split={"senior": Decimal("0.5"), "engineer_qa": Decimal("0.5")},
        comparables=[{"project_ref": "SYN-LEGACY-1", "version": "v1", "actual_hours": Decimal("60"),
                      "actuals_status": "reviewed", "scope_note": "a synthetic discovery of a similar billing system"}])
    return _with_packages(data, [sfp, migration, discovery])


def mixed_feature_implementation() -> EngineRunInput:
    """Synthetic acceptance fixture (mixed): the feature implementation sized through an SFP package, plus an nfr
    judgment package, bottom-up delivery, and ai_oversight.review covered once."""
    data = feature_implementation()
    sfp = _sfp(data, "Application features", "The web application and its database.")
    delivery = _bottom_up("WP-002", "Delivery setup", "delivery", [
        _line("delivery.environments", "devops", "2", "environment", "8"),
        _line("delivery.ci_cd", "devops", "1", "pipeline", "16"),
        _line("delivery.handoff", "senior", "1", "session", "8"),
    ], "Known delivery tasks with known effort.")
    security = WorkPackageInput(
        package_id="WP-003", title="Security review", package_class="nfr", method="expert_judgment",
        rationale="No benchmark covers this review.", alternatives_rejected=NO_COMPARABLE, covers=["nfr.security"],
        role_split={"senior": Decimal(1)},
        judgment={"estimator": "Lead engineer", "assumptions": ["one review round"], "low_hours": Decimal(16),
                  "likely_hours": Decimal(24), "high_hours": Decimal(40),
                  "validation_action": "Compare with the next security review."})
    review = _bottom_up("WP-004", "Review of AI output", "ai_oversight", [
        _line("ai_oversight.review", "senior", "3", "requirement", "4"),
    ], "Each requirement's generated code is reviewed once by a senior engineer.")
    return _with_packages(data, [sfp, delivery, security, review])


def snapshot_text(data: EngineRunInput) -> str:
    """The source text of a pilot: every item quote and flag quote, one paragraph each."""
    quotes: list[str] = []
    for item in data.runs[0].items():
        quotes.append(item.quote)
        if isinstance(item, ElementaryProcess):
            quotes.extend(item.flag_quotes.values())
    return "\n\n".join(quotes)


LEGACY_PILOTS = {"small_integration": small_integration, "legacy_modernization": legacy_modernization,
                 "feature_implementation": feature_implementation}
MIXED_PILOTS = {"mixed_small_integration": mixed_small_integration,
                "mixed_legacy_modernization": mixed_legacy_modernization,
                "mixed_feature_implementation": mixed_feature_implementation}
PILOTS = {**LEGACY_PILOTS, **MIXED_PILOTS}
