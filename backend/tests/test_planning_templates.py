"""Planning templates as data (Phase 16, FB-16, OD-7, FB-18): the ready-made templates in
app/data/planning_templates.yaml, their validation, GET /planning-templates and the template key type."""

import json
from copy import deepcopy
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core import auth
from app.core.config import get_settings
from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal
from app.schemas.org_settings import DocumentDefaults
from app.schemas.proposal import ProposalCreate
from app.services.planning_documents import templates
from app.services.planning_documents.catalog import DOCUMENT_CATALOG

LEGACY_KEYS = ("general", "software_development", "planning", "gov")
MSP_KINDS = ["service_catalog", "assessment_scope", "service_levels", "raci", "delivery_plan", "governance"]
SOFTWARE_KINDS = ["lean_canvas", "brd", "frd", "nfr", "ux", "backend", "database", "jira_plan", "jira_register"]


def _raw() -> dict:
    return yaml.safe_load(templates.TEMPLATE_FILE.read_text(encoding="utf-8"))


def _with_template(**changes) -> dict:
    data = deepcopy(_raw())
    template = next(item for item in data["templates"] if item["key"] == "msp")
    template.update(changes)
    return data


# Test 1: the data file loads into validated templates; broken templates fail with a clear message.

def test_the_data_file_loads_and_holds_the_legacy_keys_and_msp() -> None:
    loaded = templates.parse_templates(_raw())
    assert set(LEGACY_KEYS) | {"msp"} <= set(loaded)
    msp = loaded["msp"]
    assert msp.name == "Managed IT services (MSP)"
    assert [document.kind for document in msp.documents] == MSP_KINDS
    assert msp.methodology == "sfp" and msp.max_block_hours is None
    assert msp.sources, "msp keeps its source notes"
    assert templates.READY_MADE == loaded


@pytest.mark.parametrize("change, message", [
    ({"documents": [{"kind": "p16_nothing", "title": "X"}]}, "kind"),
    ({"documents": [{"kind": "openapi", "title": "API"}]}, "retired"),
    ({"documents": [{"kind": "raci", "title": "A"}, {"kind": "raci", "title": "B"}]}, "more than once"),
    ({"methodology": "story_points", "max_block_hours": 100}, "jira_plan"),
    ({"key": "ws_mine"}, "ws_"),
])
def test_a_broken_template_fails_validation_with_a_clear_message(change, message) -> None:
    with pytest.raises(ValueError, match=message):
        templates.parse_templates(_with_template(**change))


def test_repeated_keys_and_unknown_fields_fail() -> None:
    data = deepcopy(_raw())
    data["templates"].append(deepcopy(data["templates"][0]))
    with pytest.raises(ValueError, match="more than once"):
        templates.parse_templates(data)
    with pytest.raises(ValueError):
        templates.parse_templates(_with_template(colour="blue"))


def test_resolve_and_defaults() -> None:
    msp = templates.resolve(None, None, "msp")
    assert templates.template_defaults(msp) == {
        "profile": "msp", "kinds": MSP_KINDS, "methodology": "sfp", "max_block_hours": None,
    }
    for key in LEGACY_KEYS:
        assert templates.resolve(None, None, key).key == key
    with pytest.raises(ValueError, match="p16_unknown"):
        templates.resolve(None, None, "p16_unknown")


# Test 2: GET /api/v1/planning-templates.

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


def test_get_planning_templates_serves_templates_and_the_catalog_without_sources(http) -> None:
    api, _, _ = http
    response = api.get("/api/v1/planning-templates")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"templates", "documents"}
    by_key = {item["key"]: item for item in body["templates"]}
    assert set(LEGACY_KEYS) | {"msp"} <= set(by_key)
    msp = by_key["msp"]
    assert set(msp) == {"key", "name", "description", "source", "listed", "methodology", "max_block_hours",
                        "documents"}
    assert msp["source"] == "ready_made" and msp["listed"] is True
    assert [item["kind"] for item in msp["documents"]] == MSP_KINDS
    assert set(msp["documents"][0]) == {"kind", "title", "guidance"}
    assert by_key["planning"]["listed"] is False
    assert all("sources" not in item for item in body["templates"])
    assert '"sources"' not in response.text and "cisa.gov" not in response.text and "nist.gov" not in response.text
    assert [item["kind"] for item in body["documents"]] == list(DOCUMENT_CATALOG)
    openapi = next(item for item in body["documents"] if item["kind"] == "openapi")
    assert openapi["retired"] is True and openapi["description"]


def test_get_planning_templates_needs_a_caller(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    auth.get_auth.cache_clear()
    try:
        assert TestClient(app).get("/api/v1/planning-templates").status_code == 401
    finally:
        auth.get_auth.cache_clear()


# Tests 3 and 4: applying a template through the settings route; unknown keys; stored legacy keys.

def test_apply_msp_and_software_templates_through_settings(http) -> None:
    api, _, proposal_id = http
    base = f"/api/v1/proposals/{proposal_id}/planning-documents"
    msp = api.put(f"{base}/settings", json={"profile": "msp", "apply_profile": True})
    assert msp.status_code == 200, msp.text
    assert msp.json() == {"profile": "msp", "kinds": MSP_KINDS, "methodology": "sfp", "max_block_hours": None}
    software = api.put(f"{base}/settings", json={"profile": "software_development", "apply_profile": True})
    assert software.json() == {
        "profile": "software_development", "kinds": SOFTWARE_KINDS, "methodology": "story_points",
        "max_block_hours": 100,
    }


def test_unknown_template_key_is_422_and_changes_nothing(http) -> None:
    api, _, proposal_id = http
    base = f"/api/v1/proposals/{proposal_id}/planning-documents"
    before = api.put(f"{base}/settings", json={"profile": "msp", "apply_profile": True}).json()
    for body in ({"profile": "p16_unknown"}, {"profile": "p16_unknown", "apply_profile": True},
                 {"profile": "p16_unknown", "kinds": ["brd"]}):
        refused = api.put(f"{base}/settings", json=body)
        assert refused.status_code == 422, refused.text
        assert "p16_unknown" in refused.text
    assert api.put(f"{base}/settings", json={"profile": "Not A Key"}).status_code == 422
    assert api.get(f"{base}/catalog").json()["settings"] == before


def test_proposals_stored_with_each_legacy_key_still_read(http) -> None:
    api, engine, _ = http
    with Session(engine) as session:
        owner = Client(company_name="Legacy")
        session.add(owner)
        session.commit()
        ids = []
        for key in LEGACY_KEYS:
            row = Proposal(client_id=owner.id, title=f"Legacy {key}", document_profile=key)
            session.add(row)
            session.commit()
            ids.append((key, row.id))
    for key, proposal_id in ids:
        read = api.get(f"/api/v1/proposals/{proposal_id}")
        assert read.status_code == 200, read.text
        assert read.json()["document_profile"] == key
        catalog = api.get(f"/api/v1/proposals/{proposal_id}/planning-documents/catalog")
        assert catalog.status_code == 200 and catalog.json()["settings"]["profile"] == key


# Test 5: the key type names the template keys in every schema derived from it.

@pytest.mark.parametrize("schema", [
    DocumentDefaults.model_json_schema()["properties"]["document_profile"],
    ProposalCreate.model_json_schema()["properties"]["document_profile"],
])
def test_document_profile_schema_has_the_pattern_and_names_the_keys(schema) -> None:
    text = json.dumps(schema)
    assert "^[a-z][a-z0-9_]{0,63}$" in text
    for word in ("msp", "mssp", "ws_", "GET /planning-templates"):
        assert word in text


def test_document_defaults_still_takes_legacy_keys_and_refuses_a_bad_shape() -> None:
    assert templates.KEY_PATTERN == "^[a-z][a-z0-9_]{0,63}$"
    for key in (*LEGACY_KEYS, "msp", "ws_anything"):
        ProposalCreate(client_id=uuid4(), title="t", document_profile=key)
    with pytest.raises(ValueError):
        ProposalCreate(client_id=uuid4(), title="t", document_profile="Bad Key")


# Task 2: every ready-made template; names per kind for a proposal; the per-proposal catalog read.

LISTED = [
    ("general", "General"),
    ("msp", "Managed IT services (MSP)"),
    ("mssp", "Managed security services (MSSP)"),
    ("consulting", "Business consulting"),
    ("agency", "Agency and creative"),
    ("software_development", "Software development"),
    ("it_integration", "IT consulting and systems integration"),
    ("cloud_devops", "Cloud and DevOps"),
    ("ai_automation", "AI automation"),
    ("data_engineering", "Data engineering"),
    ("erp_crm", "ERP and CRM"),
    ("gov", "Government contracting"),
]


def test_the_listed_templates_in_order_none_retired_none_naming_internal_products() -> None:
    found = templates.list_templates(None, None)
    assert [(item.key, item.name) for item in found if item.listed] == LISTED
    assert [item.key for item in found if not item.listed] == ["planning"]
    assert templates.READY_MADE["planning"].name == "Discovery and requirements"
    assert [document.kind for document in templates.READY_MADE["mssp"].documents] == [
        "service_catalog", "assessment_scope", "service_levels", "raci", "delivery_plan", "incident_response",
        "compliance_mapping",
    ]
    assert templates.READY_MADE["mssp"].sources
    assert [document.kind for document in templates.READY_MADE["consulting"].documents] == [
        "brd", "raci", "delivery_plan", "governance", "risk_register",
    ]
    assert [document.kind for document in templates.READY_MADE["agency"].documents] == [
        "creative_brief", "service_catalog", "raci", "delivery_plan",
    ]
    for template in found:
        assert "openapi" not in template.kinds
        assert template.methodology == ("story_points" if "jira_plan" in template.kinds else
                                        "bottom_up" if template.key == "planning" else "sfp")
        served = [template.name, template.description] + [
            text for document in template.documents for text in (document.title, document.guidance)]
        for text in served:
            assert "hoyack" not in text.lower() and "updraft" not in text.lower(), text


def test_document_names_for_a_proposal(db_session) -> None:
    owner = Client(company_name="Co")
    db_session.add(owner)
    db_session.commit()
    proposal = Proposal(client_id=owner.id, title="MSP", document_profile="msp")
    db_session.add(proposal)
    db_session.commit()
    names = templates.document_names(db_session, proposal)
    assert names["delivery_plan"].title == "Onboarding and transition plan"
    assert names["delivery_plan"].guidance.startswith("Phases from kickoff")
    assert "lean_canvas" not in names
    proposal.document_profile = "p16_gone"
    assert templates.document_names(db_session, proposal) == {}


def test_the_per_proposal_catalog_titles_items_from_the_template(http) -> None:
    api, _, proposal_id = http
    base = f"/api/v1/proposals/{proposal_id}/planning-documents"

    def title(kind):
        items = api.get(f"{base}/catalog").json()["items"]
        return next(item["title"] for item in items if item["kind"] == kind)

    api.put(f"{base}/settings", json={"profile": "msp"})
    assert title("delivery_plan") == "Onboarding and transition plan"
    assert title("lean_canvas") == DOCUMENT_CATALOG["lean_canvas"]["title"]
    api.put(f"{base}/settings", json={"profile": "software_development"})
    assert title("delivery_plan") == DOCUMENT_CATALOG["delivery_plan"]["title"]


def test_unknown_profile_rejected_by_proposal_and_offering_writes(http):
    api, engine, proposal_id = http
    with Session(engine) as session:
        client_id = str(session.get(Proposal, proposal_id).client_id)
    bad = {"document_profile": "msp_typo"}
    offering = {"name": "IT", "profile": {"key": "it", "planning": bad}}
    proposal = {"client_id": client_id, "title": "Test", **bad}
    for path, body in (("proposals", proposal), ("offerings", offering)):
        refused = api.post(f"/api/v1/{path}", json=body)
        assert refused.status_code == 422 and "msp_typo" in refused.text, refused.text
    assert api.post("/api/v1/offerings", json={"name": "IT", "profile": {"key": "it"}}).status_code == 201
    for path, body in ((f"proposals/{proposal_id}", bad), ("offerings/it", offering)):
        refused = api.patch(f"/api/v1/{path}", json=body)
        assert refused.status_code == 422 and "msp_typo" in refused.text, refused.text
    assert api.get("/api/v1/offerings/it").json()["profile"]["planning"]["document_profile"] == "general"
    with Session(engine) as session:
        assert session.get(Proposal, proposal_id).document_profile == "general"


def test_unknown_workspace_default_refused_without_bumping_version(http):
    api, _, _ = http
    before = api.get("/api/v1/settings").json()
    bad = {**before["settings"]["document_defaults"], "document_profile": "msp_typo"}
    refusal = api.patch("/api/v1/settings/document_defaults", json=bad, headers={"If-Match": str(before["version"])})
    assert refusal.status_code == 422 and "msp_typo" in refusal.text, refusal.text
    assert refusal.json()["detail"][0]["loc"] == ["body", "document_profile"]
    assert api.get("/api/v1/settings").json() == before
