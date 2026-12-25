from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session, select

from app.estimation.canonical import canonical_json
from app.estimation.engine.schemas import Requirement
from app.estimation.methods.packages import Basis, BottomUpLine, RejectedMethod, WorkPackageInput
from app.models import (
    AgentRun,
    PlanningDocument,
    PlanningDocumentVersion,
    Proposal,
    ProposalDefinitionSnapshot,
    ProposalSource,
)
from app.schemas.estimation_method import EstimationMethod
from app.services.engine_runs.schemas import (
    EngineRunInput,
    Maturity,
    OwnMethod,
    RequirementInput,
    StoryPointDeliveryBlockInput,
    StoryPointTaskInput,
    own_capacity,
)
from app.services.estimates import start
from app.services.planning_documents import templates
from app.services.planning_documents.catalog import (
    DOCUMENT_CATALOG,
    BiddingMethodology,
    DocumentKind,
    DocumentProfile,
)
from app.services.planning_documents.erd import render_erd_svg
from app.services.planning_documents.jira import build_delivery_blocks, validate_jira_plan
from app.services.planning_documents.render import (
    render_jira_csv,
    render_json,
    render_markdown,
    render_openapi_yaml,
)
from app.services.planning_documents.schemas import (
    JiraPlanReference,
    JiraRegister,
    OpenApiSpecification,
    validate_content,
    with_engine_roles,
)

UNSET = object()


@dataclass(frozen=True)
class Download:
    content: str
    media_type: str
    filename: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _proposal(session: Session, proposal_id: UUID) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise LookupError("Proposal not found")
    return proposal


def _owned_document(session: Session, proposal_id: UUID, document_id: UUID) -> PlanningDocument:
    _proposal(session, proposal_id)
    document = session.get(PlanningDocument, document_id)
    if document is None or document.proposal_id != proposal_id:
        raise LookupError("Planning document not found")
    if document.kind not in DOCUMENT_CATALOG:
        raise ValueError(f"Unknown planning document kind: {document.kind}")
    return document


def _current_version(document: PlanningDocument) -> PlanningDocumentVersion | None:
    if document.current_version == 0:
        return None
    return next((row for row in document.versions if row.version == document.current_version), None)


def _required_current_version(document: PlanningDocument) -> PlanningDocumentVersion:
    version = _current_version(document)
    if version is None:
        raise PermissionError("Planning document has no current version")
    return version


def _version_source_id(source: ProposalSource) -> UUID | None:
    if source.kind != "planning_document" or not source.bundle_json:
        return None
    try:
        value = json.loads(source.bundle_json).get("planning_document_version_id")
        return UUID(str(value)) if value else None
    except (ValueError, TypeError, AttributeError):
        return None


def _document_sources(session: Session, document: PlanningDocument) -> list[ProposalSource]:
    version_ids = {row.id for row in document.versions}
    rows = session.exec(select(ProposalSource).where(
        ProposalSource.proposal_id == document.proposal_id,
        ProposalSource.kind == "planning_document",
    )).all()
    return [row for row in rows if _version_source_id(row) in version_ids]


def _source_for_version(session: Session, version: PlanningDocumentVersion) -> ProposalSource | None:
    rows = session.exec(select(ProposalSource).where(
        ProposalSource.proposal_id == version.document.proposal_id,
        ProposalSource.kind == "planning_document",
    )).all()
    return next((row for row in rows if _version_source_id(row) == version.id), None)


def _archive_sources(sources: list[ProposalSource], session: Session) -> None:
    for source in sources:
        source.selected = False
        source.archived = True
        session.add(source)


def canonical_content(kind: DocumentKind, content: BaseModel | dict[str, Any]) -> tuple[str, str]:
    model = validate_content(kind, content)
    if kind == "jira_plan":
        validate_jira_plan(model)
    elif kind == "jira_register":
        if not isinstance(model, JiraRegister):
            raise TypeError("Jira register validation returned the wrong content type")
        validate_jira_plan(model.plan)
    value = model.model_dump(mode="json", by_alias=True, exclude_none=isinstance(model, OpenApiSpecification))
    text = canonical_json(value)
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def list_documents(session: Session, proposal_id: UUID) -> list[PlanningDocument]:
    _proposal(session, proposal_id)
    rows = list(session.exec(select(PlanningDocument).where(
        PlanningDocument.proposal_id == proposal_id,
    )).all())
    return sorted(rows, key=lambda row: (DOCUMENT_CATALOG.get(row.kind, {}).get("order", 1_000_000), str(row.id)))


def get_document(session: Session, proposal_id: UUID, document_id: UUID) -> PlanningDocument:
    return _owned_document(session, proposal_id, document_id)


def update_settings(
    session: Session,
    proposal_id: UUID,
    *,
    profile: DocumentProfile | None = None,
    kinds: list[DocumentKind] | None = None,
    methodology: BiddingMethodology | None = None,
    max_block_hours: int | None | object = UNSET,
    apply_profile: bool = False,
) -> Proposal:
    proposal = _proposal(session, proposal_id)
    if max_block_hours is not UNSET and (
        isinstance(max_block_hours, bool) or
        (max_block_hours is not None and (not isinstance(max_block_hours, int) or max_block_hours <= 0))
    ):
        raise ValueError("max_block_hours must be a positive integer or null")
    if kinds is not None and len(set(kinds)) != len(kinds):
        raise ValueError("Planning document kinds must be unique")
    # A template key must resolve for the proposal's organization before anything changes (unknown: 422).
    template = None
    if profile is not None or apply_profile:
        template = templates.resolve(session, proposal.organization_id, profile or proposal.document_profile)

    if apply_profile:
        defaults = templates.template_defaults(template)
        proposal.document_profile = defaults["profile"]
        proposal.planning_document_kinds_json = json.dumps(defaults["kinds"])
        proposal.bidding_methodology = defaults["methodology"]
        proposal.max_block_hours = defaults["max_block_hours"]
    elif profile is not None:
        proposal.document_profile = profile

    if kinds is not None:
        proposal.planning_document_kinds_json = json.dumps(kinds)
    if methodology is not None:
        proposal.bidding_methodology = methodology
    if max_block_hours is not UNSET:
        proposal.max_block_hours = max_block_hours
    proposal.updated_at = _now()
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


def _insert_draft(
    session: Session,
    document: PlanningDocument,
    content: BaseModel | dict[str, Any],
    *,
    channel: str,
    expected_version: int | None,
    definition_snapshot_id: UUID | None,
    agent_run_id: UUID | None,
) -> PlanningDocumentVersion:
    if channel not in {"owner", "agent"}:
        raise ValueError("Planning document channel must be owner or agent")
    if expected_version is not None and expected_version != document.current_version:
        raise PermissionError("Planning document changed; reload before editing")
    content_json, content_sha256 = canonical_content(document.kind, content)
    previous = _required_current_version(document) if document.current_version else None

    snapshot_id = definition_snapshot_id or (previous.definition_snapshot_id if previous else None)
    if snapshot_id is not None:
        snapshot = session.get(ProposalDefinitionSnapshot, snapshot_id)
        if snapshot is None or snapshot.proposal_id != document.proposal_id:
            raise LookupError("Definition snapshot not found")
    if agent_run_id is not None:
        run = session.get(AgentRun, agent_run_id)
        if run is None or run.proposal_id != document.proposal_id:
            raise LookupError("Agent run not found")

    if previous is not None:
        _archive_sources(_document_sources(session, document), session)
    version = PlanningDocumentVersion(
        document_id=document.id,
        version=document.current_version + 1,
        status="draft",
        content_json=content_json,
        content_sha256=content_sha256,
        definition_snapshot_id=snapshot_id,
        agent_run_id=agent_run_id,
        channel=channel,
    )
    document.current_version = version.version
    document.updated_at = _now()
    session.add(version)
    session.add(document)
    session.commit()
    session.refresh(version)
    return version


def _derive_register(session: Session, plan_version: PlanningDocumentVersion) -> PlanningDocumentVersion:
    plan_document = plan_version.document
    register = session.exec(select(PlanningDocument).where(
        PlanningDocument.proposal_id == plan_document.proposal_id,
        PlanningDocument.kind == "jira_register",
    )).first()
    if register is None:
        register = PlanningDocument(
            proposal_id=plan_document.proposal_id,
            kind="jira_register",
            title=DOCUMENT_CATALOG["jira_register"]["title"],
            selected=True,
        )
        session.add(register)
        session.commit()
        session.refresh(register)
    content = JiraRegister(
        plan=validate_jira_plan(plan_version.content),
        plan_reference=JiraPlanReference(
            version_id=plan_version.id,
            content_sha256=plan_version.content_sha256,
        ),
    )
    return _insert_draft(
        session,
        register,
        content,
        channel=plan_version.channel,
        expected_version=None,
        definition_snapshot_id=plan_version.definition_snapshot_id,
        agent_run_id=plan_version.agent_run_id,
    )


def edit_document(
    session: Session,
    proposal_id: UUID,
    document_id: UUID,
    content: BaseModel | dict[str, Any],
    *,
    channel: str = "owner",
    expected_version: int | None = None,
    definition_snapshot_id: UUID | None = None,
    agent_run_id: UUID | None = None,
) -> PlanningDocumentVersion:
    document = _owned_document(session, proposal_id, document_id)
    if document.kind == "jira_register":
        raise PermissionError("Jira register is derived from the Jira plan; edit the plan instead")
    version = _insert_draft(
        session,
        document,
        content,
        channel=channel,
        expected_version=expected_version,
        definition_snapshot_id=definition_snapshot_id,
        agent_run_id=agent_run_id,
    )
    if document.kind == "jira_plan":
        _derive_register(session, version)
    return version


def _verify_register_link(
    session: Session,
    document: PlanningDocument,
    version: PlanningDocumentVersion,
) -> None:
    register = validate_content("jira_register", version.content)
    if not isinstance(register, JiraRegister) or register.plan_reference is None:
        raise PermissionError("Jira register review/download requires an exact Jira plan version reference")
    reference = register.plan_reference
    plan_document = session.exec(select(PlanningDocument).where(
        PlanningDocument.proposal_id == document.proposal_id,
        PlanningDocument.kind == "jira_plan",
    )).first()
    plan_version = session.get(PlanningDocumentVersion, reference.version_id)
    if (
        plan_document is None
        or plan_version is None
        or plan_version.document_id != plan_document.id
        or plan_document.current_version != plan_version.version
    ):
        raise PermissionError("Jira register does not reference the current Jira plan version")
    plan_json, plan_hash = canonical_content("jira_plan", plan_version.content)
    if (
        plan_version.content_sha256 != reference.content_sha256
        or plan_hash != reference.content_sha256
        or plan_version.content_json != plan_json
    ):
        raise PermissionError("Jira register plan reference hash does not match the current Jira plan")
    _, register_plan_hash = canonical_content("jira_plan", register.plan)
    if register_plan_hash != reference.content_sha256:
        raise PermissionError("Jira register content diverges from its referenced Jira plan")


def review_document(
    session: Session,
    proposal_id: UUID,
    document_id: UUID,
    *,
    channel: str = "owner",
) -> PlanningDocumentVersion:
    document = _owned_document(session, proposal_id, document_id)
    if channel not in {"owner", "agent"}:
        raise ValueError("Planning document channel must be owner or agent")
    version = _required_current_version(document)
    if document.kind == "jira_register":
        _verify_register_link(session, document, version)
    if version.status == "reviewed":
        return version
    if version.status != "draft":
        raise PermissionError("Only a draft planning document version can be reviewed")

    content_json, content_sha256 = canonical_content(document.kind, version.content)
    if content_json != version.content_json or content_sha256 != version.content_sha256:
        raise PermissionError("Planning document content is not canonical; edit it into a new draft")
    version.status = "reviewed"
    version.reviewed_at = _now()
    version.channel = channel

    previous_sources = _document_sources(session, document)
    previous = next((row for row in previous_sources if not row.archived), None)
    if previous is None and previous_sources:
        previous = max(previous_sources, key=lambda row: row.created_at)
    _archive_sources(previous_sources, session)
    position = previous.position if previous is not None else session.exec(
        select(func.max(ProposalSource.position)).where(ProposalSource.proposal_id == proposal_id)
    ).one() or 0
    if previous is None:
        position += 1
    source = ProposalSource(
        proposal_id=proposal_id,
        kind="planning_document",
        title=document.title,
        text=render_markdown(document.kind, version.content, document.title),
        revision=version.content_sha256,
        bundle_json=json.dumps({"planning_document_version_id": str(version.id)}, sort_keys=True),
        selected=document.selected,
        position=position,
        reviewed_at=version.reviewed_at,
        archived=False,
        supersedes_id=previous.id if previous is not None else None,
    )
    proposal = _proposal(session, proposal_id)
    proposal.source_backed = True
    document.updated_at = _now()
    session.add(version)
    session.add(source)
    session.add(proposal)
    session.add(document)
    session.commit()
    session.refresh(version)
    return version


def set_selection(
    session: Session,
    proposal_id: UUID,
    document_id: UUID,
    selected: bool,
) -> PlanningDocument:
    document = _owned_document(session, proposal_id, document_id)
    version = _current_version(document)
    if selected and (version is None or version.status != "reviewed"):
        raise PermissionError("Review the current planning document version before including it")

    document.selected = selected
    document.updated_at = _now()
    if version is not None and version.status == "reviewed":
        source = _source_for_version(session, version)
        if source is None:
            raise PermissionError("Reviewed planning document source is missing")
        if selected:
            _archive_sources([row for row in _document_sources(session, document) if row.id != source.id], session)
        source.selected = selected
        source.archived = False
        session.add(source)
    session.add(document)
    session.commit()
    session.refresh(document)
    return document


def download(
    session: Session,
    proposal_id: UUID,
    document_id: UUID,
    export_format: str,
) -> Download:
    document = _owned_document(session, proposal_id, document_id)
    version = _required_current_version(document)
    kind = document.kind
    if kind == "jira_register":
        _verify_register_link(session, document, version)
    if export_format not in DOCUMENT_CATALOG[kind]["formats"]:
        raise ValueError(f"{export_format} is not available for {kind}")

    renderers = {
        "markdown": lambda: render_markdown(kind, version.content, document.title),
        "json": lambda: render_json(kind, version.content),
        "yaml": lambda: render_openapi_yaml(version.content),
        "svg": lambda: render_erd_svg(version.content),
        "csv": lambda: render_jira_csv(version.content),
    }
    media_types = {
        "markdown": "text/markdown; charset=utf-8",
        "json": "application/json",
        "yaml": "application/yaml",
        "svg": "image/svg+xml",
        "csv": "text/csv; charset=utf-8",
    }
    extensions = {"markdown": "md", "json": "json", "yaml": "yaml", "svg": "svg", "csv": "csv"}
    content = renderers[export_format]()
    if export_format == "markdown" and version.status == "draft":
        content = "# Draft synthesis\n\n" + content
    return Download(
        content=content,
        media_type=media_types[export_format],
        filename=f"{kind}-v{version.version}.{extensions[export_format]}",
    )


def engine_input_from_jira(proposal: Proposal, jira_version: PlanningDocumentVersion) -> EngineRunInput:
    if jira_version.document.proposal_id != proposal.id or jira_version.document.kind != "jira_plan":
        raise ValueError("Engine input requires a Jira plan version from this proposal")
    if jira_version.status != "reviewed":
        raise PermissionError("Only a reviewed Jira plan version can create an engine run")
    if proposal.bidding_methodology != "story_points":
        raise ValueError("Jira engine conversion requires proposal bidding_methodology=story_points")

    return engine_input_from_plan(
        jira_version.content, proposal.max_block_hours, source_id=str(jira_version.id),
        maturity_evidence=f"Reviewed Jira plan version {jira_version.version} ({jira_version.content_sha256}).",
        method=start.of_plan(jira_version.document),
    )


def engine_input_from_plan(content: dict, max_block_hours, *, source_id: str, maturity_evidence: str,
                           method: EstimationMethod | None = None) -> EngineRunInput:
    """The engine input for a Jira plan's content: pure, with no guard on review state (the callers hold those). The
    reviewed-version path and the generation's dry run both build the input here, so what generation checks is what the
    engine will be given. `method`: the copy of the firm's own method the plan was made with. Its hours a point stand on the
    tasks already; the run takes its hours a week and its allowance."""
    # Stored roles are free text; the engine takes its four, so map them here (the stored content is left as it is).
    plan = validate_content("jira_plan", with_engine_roles(content))
    blocks = build_delivery_blocks(plan, max_block_hours)
    package_ids = {block.id: f"WP-{index:03d}" for index, block in enumerate(blocks, start=1)}
    task_map = {task.id: task for task in plan.tasks}
    packages: list[WorkPackageInput] = []
    delivery_blocks: list[StoryPointDeliveryBlockInput] = []
    for block in blocks:
        tasks = [task_map[task_id] for task_id in block.task_ids]
        package_id = package_ids[block.id]
        story_tasks = [
            StoryPointTaskInput(
                id=task.id,
                requirement_ids=list(task.requirement_ids),
                title=task.title,
                primary_role=task.primary_role,
                coverage_key=task.coverage_key,
                story_points=task.story_points,
                hours_per_story_point=task.hours_per_story_point,
                hours=task.hours,
                acceptance_criteria=list(task.acceptance_criteria),
                dependencies=list(task.dependencies),
                evidence_basis=task.evidence_basis,
            )
            for task in tasks
        ]
        delivery_blocks.append(StoryPointDeliveryBlockInput(
            id=block.id,
            package_id=package_id,
            title=block.title,
            epic_id=block.epic_id,
            primary_role=block.primary_role,
            acceptance_criteria=list(block.acceptance_criteria),
            dependencies=list(block.dependencies),
            story_points=block.story_points,
            hours=block.hours,
            tasks=story_tasks,
        ))
        requirement_ids = list(dict.fromkeys(r_id for task in tasks for r_id in task.requirement_ids))
        coverage_keys = list(dict.fromkeys(task.coverage_key for task in tasks))
        if requirement_ids:
            package_class = "functional"
        elif all(key.startswith("nfr.") for key in coverage_keys):
            package_class = "nfr"
        elif all(key.startswith("ai_oversight.") for key in coverage_keys):
            package_class = "ai_oversight"
        else:
            package_class = "delivery"
        lines = []
        for task in tasks:
            evidence = task.evidence_basis
            source = evidence.sources[0] if evidence.sources else None
            lines.append(BottomUpLine(
                coverage_key=task.coverage_key,
                role=task.primary_role,
                quantity=task.story_points,
                unit="story_point",
                hours_per_unit=task.hours_per_story_point,
                basis=Basis(
                    status=evidence.status,
                    note=evidence.note,
                    source_id=source.source_id if source is not None else source_id,
                    locator=source.locator if source is not None else f"reviewed Jira task {task.id}",
                ),
            ))
        packages.append(WorkPackageInput(
            package_id=package_id,
            title=block.title,
            package_class=package_class,
            method="bottom_up",
            rationale=f"Reviewed Jira delivery block {block.id} with task-level story-point rates.",
            alternatives_rejected=[RejectedMethod(
                method="sfp_parametric",
                reason="Story-point tasks carry their own rates; no SFP conversion is used.",
            )],
            r_ids=requirement_ids,
            covers=coverage_keys,
            depends_on=[package_ids[dependency] for dependency in block.dependencies],
            lines=lines,
        ))

    return EngineRunInput(
        requirements=[RequirementInput(
            requirement=Requirement(r_id=requirement.id, provenance="client_stated"),
            title=requirement.title,
        ) for requirement in plan.functional_requirements],
        runs=[],
        classifications=[],
        maturity=Maturity(
            state="rc",
            evidence=maturity_evidence,
            sources=[source_id],
        ),
        capacity=own_capacity(method),
        own_method=OwnMethod.of(method) if method is not None else None,
        packages=packages,
        bidding_methodology="story_points",
        delivery_block_cap_hours=max_block_hours,
        delivery_blocks=delivery_blocks,
    )


def create_run_from_jira(
    session: Session,
    proposal_id: UUID,
    document_id: UUID,
    version_id: UUID,
    *,
    created_by: str = "ui",
    sent_rate: float | None = None,
):
    proposal = _proposal(session, proposal_id)
    _owned_document(session, proposal_id, document_id)
    version = session.get(PlanningDocumentVersion, version_id)
    if version is None or version.document_id != document_id:
        raise LookupError("Jira plan version not found")
    inputs = engine_input_from_jira(proposal, version)
    from app.services.engine_runs.service import create_run

    return create_run(session, proposal_id, inputs, created_by, sent_rate=sent_rate)
