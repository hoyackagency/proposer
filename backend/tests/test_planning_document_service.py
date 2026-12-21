import json
from copy import deepcopy

import pytest
from sqlmodel import Session, select

from app.models import (
    Client,
    PlanningDocument,
    PlanningDocumentVersion,
    Proposal,
    ProposalDefinitionSnapshot,
    ProposalSource,
    QARecord,
)
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from app.services.planning_documents.service import (
    canonical_content,
    download,
    edit_document,
    get_document,
    list_documents,
    review_document,
    set_selection,
    update_settings,
)
from app.services.proposal_definition import compose_definition, create_snapshot
from test_planning_document_schemas import valid_contents


@pytest.fixture
def proposal(db_session: Session) -> Proposal:
    owner = Client(company_name="Co")
    db_session.add(owner)
    db_session.commit()
    row = Proposal(client_id=owner.id, title="Planning")
    db_session.add(row)
    db_session.commit()
    db_session.add(QARecord(proposal_id=row.id, section="discovery", question_key="goal", question="Goal?", answer="Win"))
    db_session.commit()
    return row


def add_document(
    session: Session,
    proposal: Proposal,
    kind: str = "lean_canvas",
    *,
    content: dict | None = None,
    selected: bool = True,
) -> PlanningDocument:
    document = PlanningDocument(
        proposal_id=proposal.id,
        kind=kind,
        title=DOCUMENT_CATALOG[kind]["title"],
        selected=selected,
    )
    session.add(document)
    session.commit()
    value = deepcopy(valid_contents()[kind] if content is None else content)
    content_json, content_sha256 = canonical_content(kind, value)
    session.add(PlanningDocumentVersion(
        document_id=document.id,
        version=1,
        content_json=content_json,
        content_sha256=content_sha256,
        channel="agent",
    ))
    document.current_version = 1
    session.add(document)
    session.commit()
    session.refresh(document)
    return document


def current_source(session: Session, version: PlanningDocumentVersion) -> ProposalSource:
    rows = session.exec(select(ProposalSource).where(ProposalSource.kind == "planning_document")).all()
    return next(row for row in rows if json.loads(row.bundle_json)["planning_document_version_id"] == str(version.id))


def test_drafts_are_excluded_and_review_creates_exact_selected_source(
    db_session: Session,
    proposal: Proposal,
) -> None:
    document = add_document(db_session, proposal)
    draft = document.versions[0]

    assert "Business problem" not in compose_definition(db_session, proposal.id).text
    with pytest.raises(PermissionError, match="Review the current"):
        set_selection(db_session, proposal.id, document.id, True)

    reviewed = review_document(db_session, proposal.id, document.id, channel="owner")
    source = current_source(db_session, reviewed)
    assert reviewed.status == "reviewed" and reviewed.reviewed_at is not None
    assert reviewed.channel == "owner"
    assert source.selected is True and source.archived is False
    assert source.revision == reviewed.content_sha256
    assert source.reviewed_at == reviewed.reviewed_at
    assert json.loads(source.bundle_json) == {"planning_document_version_id": str(reviewed.id)}
    definition = compose_definition(db_session, proposal.id)
    assert source.text.strip() in definition.text
    assert definition.manifest[-2]["source_id"] == str(source.id)
    assert definition.manifest[-2]["kind"] == "planning_document"


def test_disabled_review_and_selection_do_not_include_content(
    db_session: Session,
    proposal: Proposal,
) -> None:
    document = add_document(db_session, proposal, selected=False)
    reviewed = review_document(db_session, proposal.id, document.id)
    source = current_source(db_session, reviewed)
    assert source.selected is False
    assert source.text not in compose_definition(db_session, proposal.id).text

    set_selection(db_session, proposal.id, document.id, True)
    db_session.refresh(source)
    assert source.selected is True and source.archived is False
    assert source.text.strip() in compose_definition(db_session, proposal.id).text

    set_selection(db_session, proposal.id, document.id, False)
    db_session.refresh(source)
    assert source.selected is False and source.archived is False
    assert source.text not in compose_definition(db_session, proposal.id).text


def test_edit_archives_old_source_and_preserves_reviewed_version_and_old_snapshot(
    db_session: Session,
    proposal: Proposal,
) -> None:
    document = add_document(db_session, proposal)
    first = review_document(db_session, proposal.id, document.id)
    first_source = current_source(db_session, first)
    preview = compose_definition(db_session, proposal.id)
    snapshot = create_snapshot(db_session, proposal.id, preview.definition_hash)
    original = (first.content_json, first.content_sha256, first.reviewed_at, snapshot.text, snapshot.manifest_json)

    changed = deepcopy(valid_contents()["lean_canvas"])
    changed["problem"] = ["Replacement problem"]
    second = edit_document(db_session, proposal.id, document.id, changed)

    assert second.version == 2 and second.status == "draft" and second.reviewed_at is None
    assert (first.content_json, first.content_sha256, first.reviewed_at) == original[:3]
    db_session.refresh(first_source)
    assert first_source.archived is True and first_source.selected is False
    assert compose_definition(db_session, proposal.id).text != snapshot.text
    assert "Replacement problem" not in compose_definition(db_session, proposal.id).text
    assert (snapshot.text, snapshot.manifest_json) == original[3:]

    with pytest.raises(PermissionError, match="Review the current"):
        set_selection(db_session, proposal.id, document.id, True)
    reviewed_second = review_document(db_session, proposal.id, document.id)
    second_source = current_source(db_session, reviewed_second)
    assert second_source.supersedes_id == first_source.id
    assert second_source.position == first_source.position
    new_definition = compose_definition(db_session, proposal.id)
    assert "Replacement problem" in new_definition.text
    assert first.content_json not in new_definition.text
    assert (snapshot.text, snapshot.manifest_json) == original[3:]


def test_expected_version_and_wrong_proposal_are_refused(
    db_session: Session,
    proposal: Proposal,
) -> None:
    document = add_document(db_session, proposal)
    other_owner = Client(company_name="Other")
    db_session.add(other_owner)
    db_session.commit()
    other = Proposal(client_id=other_owner.id, title="Other")
    db_session.add(other)
    db_session.commit()

    with pytest.raises(PermissionError, match="reload"):
        edit_document(db_session, proposal.id, document.id, {}, expected_version=2)
    with pytest.raises(LookupError, match="Planning document not found"):
        get_document(db_session, other.id, document.id)
    with pytest.raises(LookupError, match="Planning document not found"):
        edit_document(db_session, other.id, document.id, {})
    assert db_session.get(PlanningDocument, document.id).current_version == 1


def test_settings_change_profile_without_defaults_until_explicitly_applied(
    db_session: Session,
    proposal: Proposal,
) -> None:
    update_settings(
        db_session,
        proposal.id,
        kinds=["brd", "frd"],
        methodology="mixed",
        max_block_hours=80,
    )
    update_settings(db_session, proposal.id, profile="software_development")
    assert proposal.document_profile == "software_development"
    assert json.loads(proposal.planning_document_kinds_json) == ["brd", "frd"]
    assert proposal.bidding_methodology == "mixed"
    assert proposal.max_block_hours == 80

    update_settings(db_session, proposal.id, apply_profile=True)
    assert json.loads(proposal.planning_document_kinds_json) == [
        "lean_canvas", "brd", "frd", "nfr", "ux", "backend", "database", "jira_plan", "jira_register",
    ]  # the software preset names nine kinds: openapi is retired (FB-18), the service kinds belong to templates
    assert proposal.bidding_methodology == "story_points"
    assert proposal.max_block_hours == 100

    update_settings(db_session, proposal.id, profile="gov", apply_profile=True, kinds=["brd"], max_block_hours=None)
    assert json.loads(proposal.planning_document_kinds_json) == ["brd"]
    assert proposal.bidding_methodology == "sfp"
    assert proposal.max_block_hours is None


def test_apply_profile_reads_the_template_data(db_session: Session, proposal: Proposal) -> None:
    """Templates are data (FB-16): General is business requirements and a delivery plan; msp its six documents."""
    update_settings(db_session, proposal.id, profile="general", apply_profile=True)
    assert proposal.document_profile == "general"
    assert json.loads(proposal.planning_document_kinds_json) == ["brd", "delivery_plan"]
    assert (proposal.bidding_methodology, proposal.max_block_hours) == ("sfp", None)

    update_settings(db_session, proposal.id, profile="msp", apply_profile=True)
    assert json.loads(proposal.planning_document_kinds_json) == [
        "service_catalog", "assessment_scope", "service_levels", "raci", "delivery_plan", "governance",
    ]
    assert (proposal.bidding_methodology, proposal.max_block_hours) == ("sfp", None)

    update_settings(db_session, proposal.id, profile="planning", apply_profile=True)
    assert json.loads(proposal.planning_document_kinds_json) == ["lean_canvas", "brd", "frd", "nfr", "ux"]
    assert proposal.bidding_methodology == "bottom_up"

    with pytest.raises(ValueError, match="p16_unknown"):
        update_settings(db_session, proposal.id, profile="p16_unknown", apply_profile=True)
    db_session.rollback()
    db_session.refresh(proposal)
    assert proposal.document_profile == "planning"


def test_list_uses_catalog_order_and_download_formats_match_content(
    db_session: Session,
    proposal: Proposal,
) -> None:
    jira = add_document(db_session, proposal, "jira_plan")
    openapi = add_document(db_session, proposal, "openapi")
    database = add_document(db_session, proposal, "database")
    lean = add_document(db_session, proposal, "lean_canvas")
    assert [row.kind for row in list_documents(db_session, proposal.id)] == [
        "lean_canvas", "openapi", "database", "jira_plan",
    ]

    for document, export_format, media_type, suffix, marker in (
        (lean, "markdown", "text/markdown; charset=utf-8", ".md", "# Lean canvas"),
        (lean, "json", "application/json", ".json", '"problem"'),
        (openapi, "yaml", "application/yaml", ".yaml", "openapi:"),
        (database, "svg", "image/svg+xml", ".svg", "<svg"),
        (jira, "csv", "text/csv; charset=utf-8", ".csv", "ACME-101"),
    ):
        result = download(db_session, proposal.id, document.id, export_format)
        assert result.media_type == media_type
        assert result.filename == f"{document.kind}-v1{suffix}"
        assert marker in result.content

    with pytest.raises(ValueError, match="not available"):
        download(db_session, proposal.id, lean.id, "yaml")


def test_canonical_jira_content_rejects_missing_and_extra_block_dependencies() -> None:
    from tests.test_story_point_engine import jira_plan

    for problem in ("missing", "extra"):
        content = jira_plan()
        if problem == "missing":
            content["delivery_blocks"][1]["dependencies"] = []
        else:
            content["delivery_blocks"][2]["dependencies"] = ["BLOCK-B", "BLOCK-A"]
        for kind, value in (("jira_plan", content), ("jira_register", {"plan": content})):
            with pytest.raises(ValueError, match="dependencies do not match task dependencies"):
                canonical_content(kind, value)


def test_register_is_derived_linked_and_refreshed_by_plan_edits(
    db_session: Session,
    proposal: Proposal,
) -> None:
    plan = PlanningDocument(
        proposal_id=proposal.id,
        kind="jira_plan",
        title=DOCUMENT_CATALOG["jira_plan"]["title"],
    )
    db_session.add(plan)
    db_session.commit()
    db_session.refresh(plan)
    edit_document(db_session, proposal.id, plan.id, valid_contents()["jira_plan"], channel="agent")
    register = next(row for row in list_documents(db_session, proposal.id) if row.kind == "jira_register")
    first_plan_version = plan.versions[0]
    first_register_version = register.versions[0]
    assert first_register_version.content["plan_reference"] == {
        "version_id": str(first_plan_version.id),
        "content_sha256": first_plan_version.content_sha256,
    }

    with pytest.raises(PermissionError, match="edit the plan instead"):
        edit_document(db_session, proposal.id, register.id, first_register_version.content)
    draft_download = download(db_session, proposal.id, register.id, "markdown")
    assert draft_download.content.startswith("# Draft synthesis\n\n# Jira register")

    review_document(db_session, proposal.id, plan.id)
    review_document(db_session, proposal.id, register.id)
    old_source = current_source(db_session, first_register_version)
    reviewed_download = download(db_session, proposal.id, register.id, "markdown")
    assert reviewed_download.content.startswith("# Jira register")
    assert "Draft synthesis" not in reviewed_download.content

    changed = deepcopy(valid_contents()["jira_plan"])
    changed["tasks"][0]["title"] = "Edited plan task"
    second_plan_version = edit_document(db_session, proposal.id, plan.id, changed)
    db_session.refresh(register)
    second_register_version = next(version for version in register.versions if version.version == 2)
    assert second_register_version.status == "draft"
    assert second_register_version.content["plan_reference"] == {
        "version_id": str(second_plan_version.id),
        "content_sha256": second_plan_version.content_sha256,
    }
    assert second_register_version.content["plan"]["tasks"][0]["title"] == "Edited plan task"
    db_session.refresh(old_source)
    assert old_source.archived is True and old_source.selected is False

    divergent = deepcopy(second_register_version.content)
    divergent["plan"]["tasks"][0]["title"] = "DIVERGENT REGISTER PLAN"
    content_json, content_sha256 = canonical_content("jira_register", divergent)
    second_register_version.content_json = content_json
    second_register_version.content_sha256 = content_sha256
    db_session.add(second_register_version)
    db_session.commit()
    with pytest.raises(PermissionError, match="diverges from its referenced Jira plan"):
        download(db_session, proposal.id, register.id, "markdown")


def test_unlinked_register_cannot_be_reviewed_or_downloaded(
    db_session: Session,
    proposal: Proposal,
) -> None:
    register = add_document(db_session, proposal, "jira_register")
    with pytest.raises(PermissionError, match="exact Jira plan version reference"):
        review_document(db_session, proposal.id, register.id)
    with pytest.raises(PermissionError, match="exact Jira plan version reference"):
        download(db_session, proposal.id, register.id, "markdown")
