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
from app.estimation.ai.schemas import (
    AiApplicability,
    AiApplication,
    AiScenarioInput,
    AiTarget,
    OversightDisposition,
)
from app.estimation.compute.schemas import ComputeBudget, ComputeUsage
from app.estimation.methods.packages import Basis, CostInputs, Exclusion, WorkPackageInput
from app.estimation.risk.schemas import (
    PackageUncertainty,
    RiskAllocation,
    RiskEvent,
    RiskModelInput,
    ScenarioAllowance,
    SharedDriver,
)
from app.services.engine_runs.schemas import (
    CapacitySettings,
    EngineRunInput,
    EstimateSettings,
    Maturity,
    QuotePolicy,
    RequirementInput,
)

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


def _with_packages(data: EngineRunInput, packages: list[WorkPackageInput], **update) -> EngineRunInput:
    return data.model_copy(update={"packages": packages, **update})


def _in_lane(data: EngineRunInput, lane: str) -> dict:
    """A lane other than the default needs work packages, so it is set together with them."""
    return {"estimate": data.estimate.model_copy(update={"lane": lane})}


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
    data = _pilot(LEGACY_MODERNIZATION, development_type="enhancement")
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
    return _with_packages(data, [sfp, migration, discovery], **_in_lane(data, "modernization_integration"))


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


# --- full-scope engagements (Phase 2, Task 14): synthetic bids sized like real Hoyack work ----------------------

FULL_SOFTWARE_IMPLEMENTATION = [
    ("R-001", "Accounts and roles", 2, 4, 1, 1),
    ("R-002", "Customer profiles", 2, 3, 1, 1),
    ("R-003", "Product catalogue", 2, 4, 1, 1),
    ("R-004", "Orders", 2, 4, 2, 2),
    ("R-005", "Payments", 2, 3, 2, 1),
    ("R-006", "Invoicing", 2, 2, 2, 1),
    ("R-007", "Notifications", 1, 2, 1, 1),
    ("R-008", "Reporting dashboard", 1, 1, 2, 2),
    ("R-009", "Audit log", 1, 1, 1, 2),
    ("R-010", "Support tickets", 2, 3, 1, 1),
    ("R-011", "Partner interface", 1, 3, 1, 1),
    ("R-012", "Admin settings", 1, 3, 0, 1),
]
FULL_MODERNIZATION = [
    ("R-001", "Customer records", 2, 3, 1, 1),
    ("R-002", "Billing rules", 2, 3, 1, 0),
    ("R-003", "Reporting", 1, 1, 1, 2),
    ("R-004", "Batch jobs", 1, 2, 1, 0),
    ("R-005", "Document archive", 1, 2, 0, 1),
    ("R-006", "User access", 1, 2, 0, 1),
    ("R-007", "Legacy interfaces", 1, 1, 1, 1),
    ("R-008", "Data export", 1, 1, 1, 0),
]
REVIEWED = {"status": "inferred", "note": "measured from the comparable project's closed change list"}


def _with_dependencies(data: EngineRunInput, depends_on: dict[str, list[str]]) -> EngineRunInput:
    requirements = [item.model_copy(update={"depends_on": depends_on.get(item.requirement.r_id, [])})
                    for item in data.requirements]
    return data.model_copy(update={"requirements": requirements})


def _judgment(package_id: str, title: str, key: str, split: dict[str, str], low: str, likely: str, high: str,
              assumption: str) -> WorkPackageInput:
    return WorkPackageInput(
        package_id=package_id, title=title, package_class="nfr", method="expert_judgment",
        rationale="No benchmark or comparable covers this work for this product.", alternatives_rejected=NO_COMPARABLE,
        covers=[key], role_split={role: Decimal(share) for role, share in split.items()},
        judgment={"estimator": "Lead engineer", "assumptions": [assumption], "low_hours": Decimal(low),
                  "likely_hours": Decimal(likely), "high_hours": Decimal(high),
                  "validation_action": "Compare with the actual effort at the first release review."})


def full_software_implementation() -> EngineRunInput:
    """Synthetic full-scope engagement (labelled synthetic; invented requirements, quotes and hours): a twelve
    requirement web platform, new development, about 400 SFP, lane software_implementation.

    WP-001 sizes every requirement through SFP (the benchmark also carries project management). WP-002 is bottom-up
    delivery (environments, CI/CD, hand-off, training), WP-003 an analogy security review over two reviewed comparables
    (one adjusted) that waits two weeks for the client's security team, WP-004 and WP-005 expert-judgment performance
    and accessibility, WP-006 bottom-up oversight of AI work (orchestration, review, rework, each once). Warranty is out
    of scope and compliance is the client's. Requirement and package dependencies, a target date, per-role availability
    (the four-person row is short of senior hours), external costs and an allowance complete the bid."""
    data = _pilot(FULL_SOFTWARE_IMPLEMENTATION)
    data = _with_dependencies(data, {"R-004": ["R-001", "R-003"], "R-005": ["R-004"], "R-011": ["R-004"]})
    sfp = _sfp(data, "Platform features", "The web platform, its database and its partner interface.")
    delivery = _bottom_up("WP-002", "Delivery setup and hand-off", "delivery", [
        _line("delivery.environments", "devops", "3", "environment", "12"),
        _line("delivery.ci_cd", "devops", "2", "pipeline", "20"),
        _line("delivery.handoff", "senior", "4", "session", "6"),
        _line("delivery.training", "senior", "3", "session", "8"),
    ], "Known delivery tasks with known effort.", depends_on=["WP-001"])
    security = WorkPackageInput(
        package_id="WP-003", title="Security review", package_class="nfr", method="analogy",
        rationale="Two reviewed security reviews of similar platforms are on record.",
        alternatives_rejected=[{"method": "bottom_up", "reason": "the findings are not known before the review"}],
        covers=["nfr.security"], depends_on=["WP-001"], wait_weeks=Decimal(2),
        role_split={"senior": Decimal("0.75"), "devops": Decimal("0.25")},
        comparables=[
            {"project_ref": "SYN-SEC-1", "version": "v2", "actual_hours": Decimal(180), "actuals_status": "reviewed",
             "scope_note": "a synthetic review of a similar order platform"},
            {"project_ref": "SYN-SEC-2", "version": "v1", "actual_hours": Decimal(220), "actuals_status": "reviewed",
             "scope_note": "a synthetic review of a larger platform with two partner interfaces",
             "adjustments": [{"description": "one partner interface fewer than the comparable",
                              "delta_hours": Decimal(-20), "basis": REVIEWED}]},
        ])
    performance = _judgment("WP-004", "Performance testing", "nfr.performance",
                            {"senior": "0.5", "engineer_qa": "0.5"}, "40", "60", "100",
                            "one load test round before launch")
    accessibility = _judgment("WP-005", "Accessibility review", "nfr.accessibility",
                              {"engineer_qa": "0.75", "senior": "0.25"}, "32", "48", "80",
                              "one audit of the customer screens")
    oversight = _bottom_up("WP-006", "Oversight of AI work", "ai_oversight", [
        _line("ai_oversight.orchestration", "senior", "12", "requirement", "2"),
        _line("ai_oversight.review", "senior", "12", "requirement", "4"),
        _line("ai_oversight.rework", "engineer_qa", "12", "requirement", "3"),
    ], "Each requirement's generated work is planned, reviewed and reworked once.")
    exclusions = [
        Exclusion(coverage_key="delivery.warranty", responsibility="out_of_scope",
                  reason="A warranty is offered separately after launch."),
        Exclusion(coverage_key="nfr.compliance", responsibility="client",
                  reason="The client's compliance team certifies the platform."),
    ]
    costs = CostInputs.model_validate({
        "external": [{"label": "Staging hosting", "amount": "2400",
                      "basis": {"status": "published", "note": "the provider's published plan"}}],
        "allowances": [{"label": "Third-party licences", "amount": "3000",
                        "basis": {"status": "judgment", "note": "an allowance until the client picks a vendor"}}]})
    capacity = data.capacity.model_copy(update={
        "resources_min": 1, "resources_max": 4, "target_date": date(2027, 11, 30),
        "role_availability": {"senior": Decimal("30"), "engineer_qa": Decimal("90"), "devops": Decimal("30"),
                              "project_management": Decimal("20")}})
    return data.model_copy(update={"packages": [sfp, delivery, security, performance, accessibility, oversight],
                                   "exclusions": exclusions, "costs": costs, "capacity": capacity})


def full_modernization() -> EngineRunInput:
    """Synthetic full-scope engagement (labelled synthetic; invented requirements, quotes and hours): an eight
    requirement legacy modernisation, sized as an enhancement (about 180 SFP), lane modernization_integration.

    WP-001 sizes R-001 to R-007 through SFP; R-008, a small export, is carried by the functional bottom-up WP-002
    instead (mixed functional ownership). WP-003 is the bottom-up data migration, WP-004 an analogy discovery over
    one reviewed comparable, WP-005 bottom-up environments, CI/CD and hand-off, WP-006 a bottom-up security review.
    Training is not applicable and warranty out of scope. Every key the lane requires is owned or excluded. A target
    date and per-role availability (the three-person row is short of senior hours) complete the bid."""
    data = _pilot(FULL_MODERNIZATION, development_type="enhancement")
    data = _with_dependencies(data, {"R-002": ["R-001"], "R-004": ["R-002"], "R-008": ["R-003"]})
    sfp_ids = [r for r, *_ in FULL_MODERNIZATION if r != "R-008"]
    sfp = WorkPackageInput(package_id="WP-001", title="Modernised application", package_class="functional",
                           method="sfp_parametric",
                           rationale="The scope is countable user functions with a published enhancement benchmark.",
                           alternatives_rejected=[{"method": "analogy", "reason": "no comparable modernisation on record"}],
                           r_ids=sfp_ids, boundary="The replacement application and its database.",
                           depends_on=["WP-004"])
    export = WorkPackageInput(
        package_id="WP-002", title="Data export rebuild", package_class="functional", method="bottom_up",
        rationale="The export is a known rewrite of one legacy report, so it is estimated task by task.",
        alternatives_rejected=[{"method": "sfp_parametric", "reason": "the rewrite reuses the legacy queries"}],
        r_ids=["R-008"], covers=FUNCTIONAL_KEYS,
        lines=[_line("functional.specify", "senior", "1", "workshop", "6"),
               _line("functional.build", "engineer_qa", "3", "export format", "10"),
               _line("functional.test", "engineer_qa", "3", "export format", "4"),
               _line("functional.implement", "devops", "1", "release", "4")])
    migration = _bottom_up("WP-003", "Data migration", "delivery", [
        _line("delivery.data_migration", "engineer_qa", "6", "table group", "14"),
        _line("delivery.data_migration", "devops", "3", "rehearsal", "10"),
    ], "The legacy tables are listed, so each migration step can be estimated.", depends_on=["WP-004"])
    discovery = WorkPackageInput(
        package_id="WP-004", title="Legacy discovery", package_class="delivery", method="analogy",
        rationale="A reviewed discovery on a similar legacy system is on record.",
        alternatives_rejected=[{"method": "bottom_up", "reason": "the discovery tasks are not known before it starts"}],
        covers=["delivery.discovery"], role_split={"senior": Decimal("0.6"), "engineer_qa": Decimal("0.4")},
        comparables=[{"project_ref": "SYN-LEGACY-2", "version": "v1", "actual_hours": Decimal(90),
                      "actuals_status": "reviewed", "scope_note": "a synthetic discovery of a similar billing system"}])
    delivery = _bottom_up("WP-005", "Delivery setup and hand-off", "delivery", [
        _line("delivery.environments", "devops", "2", "environment", "10"),
        _line("delivery.ci_cd", "devops", "1", "pipeline", "16"),
        _line("delivery.handoff", "senior", "2", "session", "6"),
    ], "Known delivery tasks with known effort.")
    security = _bottom_up("WP-006", "Security review", "nfr", [
        _line("nfr.security", "senior", "2", "review", "12"),
    ], "Two reviews: the new access model and the migrated data.")
    exclusions = [
        Exclusion(coverage_key="delivery.training", responsibility="not_applicable",
                  reason="The users keep their current screens and workflows."),
        Exclusion(coverage_key="delivery.warranty", responsibility="out_of_scope",
                  reason="A warranty is offered separately after cut-over."),
    ]
    capacity = data.capacity.model_copy(update={
        "target_date": date(2027, 8, 31),
        "role_availability": {"senior": Decimal("18"), "engineer_qa": Decimal("60"), "devops": Decimal("20"),
                              "project_management": Decimal("10")}})
    return data.model_copy(update={"packages": [sfp, export, migration, discovery, delivery, security],
                                   "exclusions": exclusions, "capacity": capacity,
                                   **_in_lane(data, "modernization_integration")})


FULL_SCOPE = {"full_software_implementation": full_software_implementation, "full_modernization": full_modernization}


# --- Phase 3: one explicitly synthetic full-scope AI/risk/compute pilot ------------------------------------------

PHASE3_BASIS = Basis(status="judgment", note="Synthetic Phase 3 acceptance fixture; not measured pilot data")
PHASE3_AI_VARIANTS = {"no_uplift": ("hypothesis.2x", Decimal(1)),
                      "base": ("hypothesis.2x", Decimal(2)),
                      "upside": ("hypothesis.5x", Decimal(5))}


def phase3_ai(variant: str = "base") -> AiScenarioInput:
    """The three AI cases are hypotheses over the same activity boundaries, never efficacy measurements."""
    assumption_id, effect = PHASE3_AI_VARIANTS[variant]
    return AiScenarioInput(applications=[AiApplication(
        assumption_id=assumption_id,
        parameter_type="throughput_multiplier",
        effect=effect,
        targets=[
            AiTarget(package_id="WP-001", coverage_key="functional.build", r_id="R-001"),
            AiTarget(package_id="WP-002", coverage_key="delivery.environments"),
        ],
        transfer_rationale="Synthetic fixed-output hypothesis over explicitly selected SFP and bottom-up activities.",
        applicability=AiApplicability(
            status="reviewed_scenario",
            rationale="Synthetic applicability review for acceptance arithmetic only; not an offer approval.",
        ),
        oversight=[OversightDisposition(
            key=key,
            disposition="package",
            package_id="WP-004",
            reason="WP-004 owns this oversight activity once in the synthetic coverage ledger.",
        ) for key in ("ai_oversight.orchestration", "ai_oversight.review", "ai_oversight.rework")],
    )])


def phase3_risk_model(*, trials: int = 10000, seed: int = 20261108) -> RiskModelInput:
    """Correlated package uncertainty, one shared event and one separate deterministic allowance."""
    packages = []
    for index in range(1, 5):
        shared = index in (1, 2)
        packages.append(PackageUncertainty(
            package_id=f"WP-{index:03d}",
            distribution="split_lognormal",
            p10=Decimal("0.8"),
            p90=Decimal("1.25"),
            basis=PHASE3_BASIS,
            driver_id="delivery-market" if shared else None,
            loading=Decimal("0.8") if shared else Decimal(0),
        ))
    return RiskModelInput(
        trials=trials,
        seed=seed,
        packages=packages,
        drivers=[SharedDriver(driver_id="delivery-market", title="Synthetic shared delivery conditions")],
        events=[RiskEvent(
            risk_id="RSK-SHARED-001",
            title="Synthetic interface disruption",
            driver="One external interface event affects build and delivery setup.",
            owner="Synthetic delivery owner",
            probability=Decimal("0.35"),
            low_hours=Decimal(8),
            mode_hours=Decimal(12),
            high_hours=Decimal(20),
            treatment="Confirm the synthetic interface before implementation.",
            allocations=[RiskAllocation(package_id="WP-001", share=Decimal("0.25")),
                         RiskAllocation(package_id="WP-002", share=Decimal("0.75"))],
            impact_basis=PHASE3_BASIS,
            overlap="separate",
        )],
        allowances=[ScenarioAllowance(
            hours=Decimal(6),
            allocations=[RiskAllocation(package_id="WP-003", share=Decimal("0.5")),
                         RiskAllocation(package_id="WP-004", share=Decimal("0.5"))],
            basis=PHASE3_BASIS,
            risk_ids=[],
        )],
    )


def _phase3_usage(purpose: str, usage_id: str, kind: str, quantity: str, unit: str, price_id: str) -> ComputeUsage:
    return ComputeUsage(
        usage_id=f"{purpose}.{usage_id}",
        kind=kind,
        quantity=Decimal(quantity),
        unit=unit,
        price_id=price_id,
        basis="Synthetic usage forecast; quantities and prices are invented acceptance inputs.",
    )


def phase3_compute() -> list[ComputeBudget]:
    """All purposes, with hand-checkable cached/output/retry/tool and infrastructure charges."""
    implementation = [
        ("input", "input_tokens", "2000000", "input_token", "synthetic.input"),
        ("output", "output_tokens", "125000", "output_token", "synthetic.output"),
        ("cached", "cached_input_tokens", "4000000", "cached_input_token", "synthetic.cached"),
        ("calls", "calls", "250", "call", "synthetic.call"),
        ("retries", "retries", "25", "retry", "synthetic.retry"),
        ("tools", "tool_calls", "40", "tool_call", "synthetic.tool"),
        ("gpu", "gpu_runtime", "3.5", "gpu_hour", "synthetic.gpu"),
        ("storage", "storage", "12", "gb_month", "synthetic.storage"),
        ("egress", "egress", "8", "gib", "synthetic.egress"),
    ]
    return [
        ComputeBudget(purpose="proposal", usage=[
            _phase3_usage("proposal", "input", "input_tokens", "2000000", "input_token", "synthetic.input"),
        ]),
        ComputeBudget(
            purpose="implementation",
            usage=[_phase3_usage("implementation", *entry) for entry in implementation],
            allowance=Decimal("1.005"),
        ),
        ComputeBudget(purpose="operation", usage=[
            _phase3_usage("operation", "egress", "egress", "8", "gib", "synthetic.egress"),
        ]),
    ]


def phase3_full_scope(ai_variant: str = "base", *, quote_percentile: int = 70) -> EngineRunInput:
    """Synthetic full-scope Phase 3 pilot: SFP, bottom-up delivery/security and all oversight activities.

    Every requirement, quote, hour, risk, price and applicability statement is invented for acceptance testing.
    This is not real pilot data and supplies no measured coverage or calibrated AI/risk evidence.
    """
    data = mixed_feature_implementation()
    oversight = _bottom_up("WP-004", "Oversight of AI work", "ai_oversight", [
        _line("ai_oversight.orchestration", "senior", "3", "requirement", "2"),
        _line("ai_oversight.review", "senior", "3", "requirement", "4"),
        _line("ai_oversight.rework", "engineer_qa", "3", "requirement", "3"),
    ], "Each synthetic requirement receives orchestration, review and rework exactly once.")
    packages = [package if package.package_id != "WP-004" else oversight for package in data.packages]
    capacity = data.capacity.model_copy(update={"target_date": date(2027, 12, 31)})
    return data.model_copy(update={
        "packages": packages,
        "capacity": capacity,
        "ai": phase3_ai(ai_variant),
        "risk_model": phase3_risk_model(),
        "compute": phase3_compute(),
        "quote_policy": QuotePolicy(percentile=quote_percentile),
    })


def independent_check(p50: Decimal, factor: str = "1.05", **over) -> dict:
    """A check payload (JSON-ready, for CheckInput or the checks route): a separately authored bottom-up total of
    ``p50 x factor``, by default independent and within the divergence threshold. ``over`` replaces top-level fields,
    e.g. ``authored_independently=False, shared_inputs=[...]`` for a dependent check."""
    total = (p50 * Decimal(factor)).quantize(Decimal("0.01"))
    payload = {"method": "bottom_up", "author": "Second estimator", "authored_independently": True,
               "shared_inputs": ["requirements_baseline"],
               "package": {"package_id": "WP-010", "title": "Independent bottom-up", "package_class": "delivery",
                           "method": "bottom_up", "rationale": "A second estimator listed the whole job task by task.",
                           "alternatives_rejected": NO_COMPARABLE, "covers": ["delivery.ci_cd"],
                           "lines": [{"coverage_key": "delivery.ci_cd", "role": "engineer_qa", "quantity": str(total),
                                      "unit": "hour", "hours_per_unit": "1", "basis": JUDGED}]}}
    payload.update(over)
    return payload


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
