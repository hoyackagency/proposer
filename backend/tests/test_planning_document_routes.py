import json
from copy import deepcopy
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.db import get_session
from app.main import app
from app.models import Client, PlanningDocument, PlanningDocumentVersion, Proposal
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from app.services.planning_documents.service import canonical_content
from test_planning_document_schemas import valid_contents


@pytest.fixture
def http():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)

    def override():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = override
    try:
        with Session(engine) as session:
            owner = Client(company_name="Co")
            session.add(owner)
            session.commit()
            proposal = Proposal(client_id=owner.id, title="Planning")
            session.add(proposal)
            session.commit()
            proposal_id = proposal.id
        with TestClient(app) as client:
            yield client, engine, proposal_id
    finally:
        app.dependency_overrides.pop(get_session, None)
        engine.dispose()


def add_draft(engine, proposal_id, kind="lean_canvas", *, selected=True):
    with Session(engine) as session:
        if kind == "jira_register":
            from sqlmodel import select

            from app.services.planning_documents.service import edit_document

            plan = PlanningDocument(
                proposal_id=proposal_id,
                kind="jira_plan",
                title=DOCUMENT_CATALOG["jira_plan"]["title"],
            )
            session.add(plan)
            session.commit()
            session.refresh(plan)
            edit_document(session, proposal_id, plan.id, valid_contents()["jira_plan"], channel="agent")
            return session.exec(select(PlanningDocument).where(
                PlanningDocument.proposal_id == proposal_id,
                PlanningDocument.kind == "jira_register",
            )).one().id
        document = PlanningDocument(
            proposal_id=proposal_id,
            kind=kind,
            title=DOCUMENT_CATALOG[kind]["title"],
            selected=selected,
        )
        session.add(document)
        session.commit()
        content_json, content_sha256 = canonical_content(kind, valid_contents()[kind])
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
        return document.id


def test_catalog_list_and_settings_require_ownership_and_apply_explicitly(http) -> None:
    api, _, proposal_id = http
    base = f"/api/v1/proposals/{proposal_id}/planning-documents"
    missing = f"/api/v1/proposals/{uuid4()}/planning-documents"
    assert api.get(f"{missing}/catalog").status_code == 404
    assert api.get(missing).status_code == 404
    assert api.put(f"{missing}/settings", json={}).status_code == 404

    catalog = api.get(f"{base}/catalog")
    assert catalog.status_code == 200, catalog.text
    assert [row["kind"] for row in catalog.json()["items"]] == list(DOCUMENT_CATALOG)
    assert catalog.json()["settings"]["kinds"] == []
    assert api.get(base).json() == []

    changed = api.put(f"{base}/settings", json={
        "profile": "software_development", "kinds": ["brd"], "methodology": "mixed", "max_block_hours": 75,
    })
    assert changed.status_code == 200, changed.text
    assert changed.json() == {
        "profile": "software_development", "kinds": ["brd"], "methodology": "mixed", "max_block_hours": 75,
    }
    applied = api.put(f"{base}/settings", json={"apply_profile": True})
    assert applied.json()["kinds"] == [
        "lean_canvas", "brd", "frd", "nfr", "ux", "backend", "database", "jira_plan", "jira_register",
    ]  # the software preset names nine kinds: openapi is retired (FB-18)
    assert applied.json()["methodology"] == "story_points"
    assert applied.json()["max_block_hours"] == 100
    assert api.put(f"{base}/settings", json={"kinds": None}).status_code == 422
    assert api.put(f"{base}/settings", json={"max_block_hours": 0}).status_code == 422


def test_review_edit_selection_and_definition_routes_enforce_lifecycle(http) -> None:
    api, engine, proposal_id = http
    document_id = add_draft(engine, proposal_id)
    base = f"/api/v1/proposals/{proposal_id}/planning-documents/{document_id}"

    selected = api.post(f"{base}/selection", json={"selected": True})
    assert selected.status_code == 409
    reviewed = api.post(f"{base}/review", json={"channel": "agent"})
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["versions"][0]["status"] == "reviewed"
    assert reviewed.json()["versions"][0]["channel"] == "agent"
    source_id = reviewed.json()["source_id"]
    source = api.get(f"/api/v1/proposals/{proposal_id}/sources").json()[0]
    assert source["id"] == source_id and source["selected"] is True
    definition = api.get(f"/api/v1/proposals/{proposal_id}/definition")
    assert source["text"].strip() in definition.json()["text"]

    deselected = api.post(f"{base}/selection", json={"selected": False})
    assert deselected.status_code == 200 and deselected.json()["selected"] is False
    assert source["text"] not in api.get(f"/api/v1/proposals/{proposal_id}/definition").json()["text"]
    assert api.post(f"{base}/selection", json={"selected": True}).status_code == 200

    content = deepcopy(valid_contents()["lean_canvas"])
    content["problem"] = ["Edited through HTTP"]
    edited = api.put(f"{base}", json={"content": content, "expected_version": 1})
    assert edited.status_code == 200, edited.text
    assert edited.json()["current_version"] == 2
    assert edited.json()["content"]["problem"] == ["Edited through HTTP"]
    assert [row["status"] for row in edited.json()["versions"]] == ["draft", "reviewed"]
    assert edited.json()["source_id"] is None
    assert "Edited through HTTP" not in api.get(f"/api/v1/proposals/{proposal_id}/definition").json()["text"]
    assert api.put(f"{base}", json={"content": {}, "expected_version": 1}).status_code == 409
    assert api.post(f"{base}/selection", json={"selected": True}).status_code == 409


def test_generic_source_update_cannot_reselect_deselected_planning_document(http) -> None:
    api, engine, proposal_id = http
    document_id = add_draft(engine, proposal_id)
    planning_url = f"/api/v1/proposals/{proposal_id}/planning-documents/{document_id}"
    reviewed = api.post(f"{planning_url}/review").json()
    source_url = f"/api/v1/proposals/{proposal_id}/sources/{reviewed['source_id']}"
    source_text = api.get(f"/api/v1/proposals/{proposal_id}/sources").json()[0]["text"]
    assert api.post(f"{planning_url}/selection", json={"selected": False}).status_code == 200

    moved = api.patch(source_url, json={"position": 7})
    assert moved.status_code == 200 and moved.json()["position"] == 7
    refused = api.patch(source_url, json={"selected": True})
    assert refused.status_code == 409
    assert "planning review/selection operations" in refused.json()["detail"]
    source = api.get(f"/api/v1/proposals/{proposal_id}/sources").json()[0]
    assert source["selected"] is False and source["position"] == 7
    assert source_text not in api.get(f"/api/v1/proposals/{proposal_id}/definition").json()["text"]


def test_generic_source_update_cannot_unarchive_and_reselect_old_planning_version(http) -> None:
    api, engine, proposal_id = http
    document_id = add_draft(engine, proposal_id)
    planning_url = f"/api/v1/proposals/{proposal_id}/planning-documents/{document_id}"
    reviewed = api.post(f"{planning_url}/review").json()
    source_url = f"/api/v1/proposals/{proposal_id}/sources/{reviewed['source_id']}"
    source_text = api.get(f"/api/v1/proposals/{proposal_id}/sources").json()[0]["text"]
    content = deepcopy(valid_contents()["lean_canvas"])
    content["problem"] = ["Version two draft"]
    assert api.put(planning_url, json={"content": content}).status_code == 200

    refused = api.patch(source_url, json={"archived": False, "selected": True})
    assert refused.status_code == 409
    source = api.get(f"/api/v1/proposals/{proposal_id}/sources").json()[0]
    assert source["archived"] is True and source["selected"] is False
    definition = api.get(f"/api/v1/proposals/{proposal_id}/definition").json()["text"]
    assert source_text not in definition and "Version two draft" not in definition


def test_generic_source_update_cannot_clear_planning_review_metadata(http) -> None:
    api, engine, proposal_id = http
    document_id = add_draft(engine, proposal_id)
    planning_url = f"/api/v1/proposals/{proposal_id}/planning-documents/{document_id}"
    reviewed = api.post(f"{planning_url}/review").json()
    source_url = f"/api/v1/proposals/{proposal_id}/sources/{reviewed['source_id']}"
    before = api.get(f"/api/v1/proposals/{proposal_id}/sources").json()[0]
    assert api.post(f"{planning_url}/selection", json={"selected": False}).status_code == 200

    refused = api.patch(source_url, json={"reviewed": False})
    assert refused.status_code == 409
    source = api.get(f"/api/v1/proposals/{proposal_id}/sources").json()[0]
    assert source["reviewed"] is True and source["reviewed_at"] == before["reviewed_at"]
    assert source["selected"] is False
    assert before["text"] not in api.get(f"/api/v1/proposals/{proposal_id}/definition").json()["text"]


def test_wrong_proposal_document_routes_are_404(http) -> None:
    api, engine, proposal_id = http
    document_id = add_draft(engine, proposal_id)
    other = f"/api/v1/proposals/{uuid4()}/planning-documents/{document_id}"
    assert api.get(other).status_code == 404
    assert api.put(other, json={"content": {}}).status_code == 404
    assert api.post(f"{other}/review").status_code == 404
    assert api.post(f"{other}/selection", json={"selected": False}).status_code == 404
    assert api.get(f"{other}/download?format=json").status_code == 404

    with Session(engine) as session:
        owner = Client(company_name="Other")
        session.add(owner)
        session.commit()
        proposal = Proposal(client_id=owner.id, title="Other")
        session.add(proposal)
        session.commit()
        foreign = f"/api/v1/proposals/{proposal.id}/planning-documents/{document_id}"
    assert api.get(foreign).status_code == 404
    assert api.post(f"{foreign}/review").status_code == 404


def test_invalid_content_and_unavailable_format_are_422(http) -> None:
    api, engine, proposal_id = http
    document_id = add_draft(engine, proposal_id)
    base = f"/api/v1/proposals/{proposal_id}/planning-documents/{document_id}"
    assert api.put(base, json={"content": {"unexpected": True}}).status_code == 422
    assert api.get(f"{base}/download?format=yaml").status_code == 422
    assert api.get(f"{base}/download?format=exe").status_code == 422
    assert api.get(f"{base}/download").status_code == 422


@pytest.mark.parametrize(
    ("kind", "export_format", "media_type", "extension"),
    [
        ("lean_canvas", "markdown", "text/markdown", "md"),
        ("lean_canvas", "json", "application/json", "json"),
        ("openapi", "yaml", "application/yaml", "yaml"),
        ("database", "svg", "image/svg+xml", "svg"),
        ("jira_plan", "csv", "text/csv", "csv"),
        ("jira_register", "csv", "text/csv", "csv"),
    ],
)
def test_download_media_types_filenames_and_payloads(http, kind, export_format, media_type, extension) -> None:
    api, engine, proposal_id = http
    document_id = add_draft(engine, proposal_id, kind)
    response = api.get(
        f"/api/v1/proposals/{proposal_id}/planning-documents/{document_id}/download?format={export_format}"
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(media_type)
    assert response.headers["content-disposition"] == (
        f'attachment; filename="{kind}-v1.{extension}"'
    )
    if export_format == "json":
        assert json.loads(response.text)["problem"] == valid_contents()[kind]["problem"]
    elif export_format == "yaml":
        assert yaml.safe_load(response.text)["openapi"] == "3.1.0"
    elif export_format == "svg":
        assert "<svg" in response.text
    elif export_format == "csv":
        assert "ACME-101" in response.text
    else:
        assert response.text.startswith("# Draft synthesis\n\n# Lean canvas")
