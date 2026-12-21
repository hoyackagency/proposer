"""Planning documents for service businesses (Phase 16, OD-7) and the retired OpenAPI document (FB-18)."""

from __future__ import annotations

import json
import re
from copy import deepcopy

import pytest
from app.models import ProposalSource
from app.services import write_jobs
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from app.services.planning_documents.generate import NO_PRICES_RULE
from app.services.planning_documents.render import render_markdown
from app.services.planning_documents.schemas import CONTENT_MODELS, validate_content
from app.services.planning_documents.service import canonical_content
from pydantic import ValidationError
from sqlmodel import Session, select
from test_planning_document_generation import (  # noqa: F401
    api,
    documents,
    engine,
    request,
    scripted,
    seed,
)
from test_planning_document_schemas import valid_contents

SERVICE_KINDS = ("service_catalog", "service_levels")


def _property_names(schema: dict) -> set[str]:
    names: set[str] = set()

    def walk(value) -> None:
        if isinstance(value, dict):
            properties = value.get("properties")
            if isinstance(properties, dict):
                names.update(properties)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(schema)
    return names


def test_catalog_has_service_catalog_and_service_levels_and_every_entry_is_described() -> None:
    catalog = DOCUMENT_CATALOG["service_catalog"]
    levels = DOCUMENT_CATALOG["service_levels"]
    assert (catalog["title"], catalog["order"], catalog["dependencies"]) == ("Service catalog", 110, ())
    assert (levels["title"], levels["order"], levels["dependencies"]) == (
        "Service level matrix", 120, ("service_catalog",))
    assert catalog["description"].endswith("No prices.")
    assert levels["description"].startswith("Priority levels with response and resolution targets")
    for kind, entry in DOCUMENT_CATALOG.items():
        assert isinstance(entry["description"], str) and entry["description"].strip(), kind
        assert isinstance(entry["retired"], bool), kind


def test_service_level_and_catalog_models_are_strict_and_carry_no_prices() -> None:
    levels = valid_contents()["service_levels"]
    assert len(levels["priorities"]) == 2
    validate_content("service_levels", levels)

    repeated = deepcopy(levels)
    repeated["priorities"][1]["level"] = repeated["priorities"][0]["level"]
    with pytest.raises(ValidationError, match="duplicate priority level"):
        validate_content("service_levels", repeated)
    with pytest.raises(ValidationError, match="unexpected"):
        validate_content("service_levels", deepcopy(levels) | {"unexpected": True})
    with pytest.raises(ValidationError):
        validate_content("service_levels", deepcopy(levels) | {"priorities": []})
    with pytest.raises(ValidationError):
        validate_content("service_catalog", deepcopy(valid_contents()["service_catalog"]) | {"services": []})

    for kind in SERVICE_KINDS:
        names = _property_names(CONTENT_MODELS[kind].model_json_schema())
        assert names, kind
        assert not [name for name in names if re.search(r"price|fee|rate", name)], kind


def test_service_levels_generate_after_the_catalog_with_it_as_upstream(engine, scripted) -> None:  # noqa: F811
    proposal, snapshot = seed(engine)
    with Session(engine) as session:
        run = write_jobs.run_write(
            session, proposal.id, "planning_documents", request(snapshot, ["service_levels", "service_catalog"]))
    assert run.status == "completed", run.error_message
    assert [call["kind"] for call in scripted["calls"]] == ["service_catalog", "service_levels"]
    catalog_call, levels_call = scripted["calls"]
    assert catalog_call["prompt"]["upstream_documents"] == {}
    canonical, _ = canonical_content("service_catalog", valid_contents()["service_catalog"])
    assert levels_call["prompt"]["upstream_documents"] == {"service_catalog": json.loads(canonical)}
    assert levels_call["prompt"]["document_title"] == "Service level matrix"
    for call in (catalog_call, levels_call):
        assert NO_PRICES_RULE in call["system"]
        assert call["system"].endswith(json.dumps(CONTENT_MODELS[call["kind"]].model_json_schema(), sort_keys=True))
    assert "one priorities row per priority level" in levels_call["system"]
    assert [row.kind for row in documents(engine, proposal.id)] == ["service_catalog", "service_levels"]


def test_reviewed_service_levels_become_a_selected_source_and_download(api, engine, scripted) -> None:  # noqa: F811
    proposal, snapshot = seed(engine)
    with Session(engine) as session:
        run = write_jobs.run_write(
            session, proposal.id, "planning_documents", request(snapshot, ["service_catalog", "service_levels"]))
    assert run.status == "completed", run.error_message
    levels = next(row for row in documents(engine, proposal.id) if row.kind == "service_levels")
    base = f"/api/v1/proposals/{proposal.id}/planning-documents/{levels.id}"

    draft = api.get(f"{base}/download?format=markdown")
    assert draft.status_code == 200, draft.text
    assert draft.text.startswith("# Draft synthesis\n\n# Service level matrix\n")

    reviewed = api.post(f"{base}/review", json={"channel": "owner"})
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["versions"][0]["status"] == "reviewed"
    with Session(engine) as session:
        source = session.exec(select(ProposalSource).where(ProposalSource.proposal_id == proposal.id)).one()
    assert source.kind == "planning_document" and source.selected is True
    assert str(source.id) == reviewed.json()["source_id"]
    assert source.text.startswith("# Service level matrix\n")
    assert "P1" in source.text

    final = api.get(f"{base}/download?format=markdown")
    assert final.status_code == 200 and final.text.startswith("# Service level matrix\n")
    as_json = api.get(f"{base}/download?format=json")
    assert as_json.status_code == 200
    assert json.loads(as_json.text)["priorities"][0]["level"] == "P1"


def test_catalog_route_lists_service_kinds_with_description_and_retired_flag(api, engine) -> None:  # noqa: F811
    proposal, _ = seed(engine)
    response = api.get(f"/api/v1/proposals/{proposal.id}/planning-documents/catalog")
    assert response.status_code == 200, response.text
    items = {item["kind"]: item for item in response.json()["items"]}
    for kind in SERVICE_KINDS:
        assert items[kind]["description"] == DOCUMENT_CATALOG[kind]["description"]
        assert items[kind]["retired"] is False
        assert items[kind]["formats"] == ["markdown", "json"]
    assert all(item["description"] for item in items.values())
    assert [item["order"] for item in response.json()["items"]] == sorted(
        entry["order"] for entry in DOCUMENT_CATALOG.values())


@pytest.mark.parametrize("kind", SERVICE_KINDS)
def test_service_kind_markdown_is_headed_with_its_catalog_title(kind: str) -> None:
    assert render_markdown(kind, valid_contents()[kind]).startswith(f"# {DOCUMENT_CATALOG[kind]['title']}\n")


# Task 2: the other eight service kinds, openapi retired, presets without it (OD-7, FB-18).

NEW_KINDS = {
    "creative_brief": ("Creative brief", 105, ()),
    "service_catalog": ("Service catalog", 110, ()),
    "assessment_scope": ("Assessment scope", 115, ("service_catalog",)),
    "service_levels": ("Service level matrix", 120, ("service_catalog",)),
    "raci": ("Roles and responsibilities (RACI)", 125, ("service_catalog",)),
    "delivery_plan": ("Delivery plan and milestones", 130, ("brd", "creative_brief", "service_catalog", "assessment_scope")),
    "governance": ("Governance and reporting plan", 135, ("service_levels", "raci")),
    "incident_response": ("Incident response runbook outline", 140, ("service_levels", "raci")),
    "compliance_mapping": ("Compliance mapping", 145, ("service_catalog", "raci", "nfr")),
    "risk_register": ("Risk register", 150, ("brd", "delivery_plan")),
}
LEGACY_KINDS = ["lean_canvas", "brd", "frd", "nfr", "ux", "backend", "openapi", "database", "jira_plan", "jira_register"]
SOFTWARE_KINDS = ["lean_canvas", "brd", "frd", "nfr", "ux", "backend", "database", "jira_plan", "jira_register"]


@pytest.mark.parametrize("kind", list(NEW_KINDS))
def test_new_kind_is_catalogued_validates_renders_and_has_no_price_field(kind: str) -> None:
    entry = DOCUMENT_CATALOG[kind]
    assert (entry["title"], entry["order"], entry["dependencies"]) == NEW_KINDS[kind]
    assert entry["formats"] == ("markdown", "json") and entry["retired"] is False and entry["description"]
    model = validate_content(kind, valid_contents()[kind])
    assert isinstance(model, CONTENT_MODELS[kind])
    assert render_markdown(kind, valid_contents()[kind]).startswith(f"# {entry['title']}\n")
    names = _property_names(CONTENT_MODELS[kind].model_json_schema())
    assert not [name for name in names if re.search(r"price|fee|rate", name)], kind


def test_catalog_lists_every_kind_in_order_with_the_new_kinds_after_the_legacy_ones() -> None:
    assert list(DOCUMENT_CATALOG) == LEGACY_KINDS + list(NEW_KINDS)
    orders = [entry["order"] for entry in DOCUMENT_CATALOG.values()]
    assert orders == sorted(orders) and len(set(orders)) == len(orders)


def test_reference_checks_of_the_service_kinds() -> None:
    raci = deepcopy(valid_contents()["raci"])
    raci["activities"][0]["consulted"] = ["Nobody we know"]
    with pytest.raises(ValidationError, match="unknown role"):
        validate_content("raci", raci)
    raci = deepcopy(valid_contents()["raci"])
    raci["activities"][0]["accountable"] = "Ghost"
    with pytest.raises(ValidationError, match="unknown role"):
        validate_content("raci", raci)
    raci = deepcopy(valid_contents()["raci"])
    raci["roles"].append(deepcopy(raci["roles"][0]))
    with pytest.raises(ValidationError, match="duplicate role"):
        validate_content("raci", raci)

    plan = deepcopy(valid_contents()["delivery_plan"])
    plan["phases"][1]["depends_on"] = ["PH-9"]
    with pytest.raises(ValidationError, match="unknown phases"):
        validate_content("delivery_plan", plan)
    plan = deepcopy(valid_contents()["delivery_plan"])
    plan["phases"][0]["depends_on"] = [plan["phases"][0]["id"]]
    with pytest.raises(ValidationError, match="cannot depend on itself"):
        validate_content("delivery_plan", plan)
    plan = deepcopy(valid_contents()["delivery_plan"])
    plan["phases"][0]["depends_on"] = [plan["phases"][1]["id"]]
    with pytest.raises(ValidationError, match="cycle"):
        validate_content("delivery_plan", plan)
    plan = deepcopy(valid_contents()["delivery_plan"])
    plan["phases"][1]["id"] = plan["phases"][0]["id"]
    plan["phases"][1]["depends_on"] = []
    with pytest.raises(ValidationError, match="duplicate delivery phase"):
        validate_content("delivery_plan", plan)

    mapping = deepcopy(valid_contents()["compliance_mapping"])
    mapping["controls"][0]["framework"] = "ISO 27001"
    with pytest.raises(ValidationError, match="not one of frameworks"):
        validate_content("compliance_mapping", mapping)

    risks = deepcopy(valid_contents()["risk_register"])
    risks["risks"][1]["id"] = risks["risks"][0]["id"]
    with pytest.raises(ValidationError, match="duplicate risk"):
        validate_content("risk_register", risks)

    incident = deepcopy(valid_contents()["incident_response"])
    incident["phases"] = []
    with pytest.raises(ValidationError):
        validate_content("incident_response", incident)


def test_generation_rules_of_the_service_kinds() -> None:
    from app.services.planning_documents.generate import _system

    for kind in ("service_catalog", "service_levels", "creative_brief"):
        assert NO_PRICES_RULE in _system(kind)
    assert "notification timing" in _system("incident_response")
    compliance = _system("compliance_mapping")
    assert "certified" in compliance and "exactly as" in compliance and "one of frameworks" in compliance
    assert "exact name of an item in roles" in _system("raci")
    assert "ids of other items in phases" in _system("delivery_plan")
    assert "RISK-001" in _system("risk_register")
    for kind in NEW_KINDS:
        assert _system(kind).endswith(json.dumps(CONTENT_MODELS[kind].model_json_schema(), sort_keys=True))


def test_software_and_gov_templates_name_their_kinds_and_none_offers_openapi() -> None:
    from app.services.planning_documents.templates import READY_MADE, template_defaults

    assert template_defaults(READY_MADE["software_development"]) == {
        "profile": "software_development", "kinds": SOFTWARE_KINDS, "methodology": "story_points", "max_block_hours": 100,
    }
    assert template_defaults(READY_MADE["gov"]) == {
        "profile": "gov", "kinds": ["brd", "frd", "nfr", "backend", "database", "compliance_mapping", "risk_register"],
        "methodology": "sfp", "max_block_hours": None,
    }
    assert template_defaults(READY_MADE["general"])["kinds"] == ["brd", "delivery_plan"]
    assert template_defaults(READY_MADE["planning"])["kinds"] == ["lean_canvas", "brd", "frd", "nfr", "ux"]
    for template in READY_MADE.values():
        assert "openapi" not in template.kinds


def _stored_openapi(db_engine, proposal_id):
    from app.models import PlanningDocument, PlanningDocumentVersion

    with Session(db_engine) as session:
        document = PlanningDocument(proposal_id=proposal_id, kind="openapi", title=DOCUMENT_CATALOG["openapi"]["title"])
        session.add(document)
        session.commit()
        content_json, content_sha256 = canonical_content("openapi", valid_contents()["openapi"])
        session.add(PlanningDocumentVersion(
            document_id=document.id, version=1, content_json=content_json, content_sha256=content_sha256,
            channel="agent",
        ))
        document.current_version = 1
        session.add(document)
        session.commit()
        return document.id


def test_retired_openapi_still_reads_reviews_downloads_and_is_accepted(api, engine) -> None:  # noqa: F811
    import yaml

    proposal, _ = seed(engine)
    base = f"/api/v1/proposals/{proposal.id}/planning-documents"
    catalog = api.get(f"{base}/catalog").json()["items"]
    openapi = next(item for item in catalog if item["kind"] == "openapi")
    assert openapi["retired"] is True and openapi["description"] == DOCUMENT_CATALOG["openapi"]["description"]
    assert [item["kind"] for item in catalog if item["retired"]] == ["openapi"]

    document_id = _stored_openapi(engine, proposal.id)
    listed = api.get(base)
    assert listed.status_code == 200 and [row["kind"] for row in listed.json()] == ["openapi"]
    assert api.get(f"{base}/{document_id}").json()["formats"] == ["markdown", "json", "yaml"]
    reviewed = api.post(f"{base}/{document_id}/review", json={"channel": "owner"})
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["versions"][0]["status"] == "reviewed" and reviewed.json()["source_id"]
    as_yaml = api.get(f"{base}/{document_id}/download?format=yaml")
    assert as_yaml.status_code == 200, as_yaml.text
    assert yaml.safe_load(as_yaml.text)["openapi"] == "3.1.0"

    accepted = api.put(f"{base}/settings", json={"kinds": ["brd", "openapi"]})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["kinds"] == ["brd", "openapi"]
    assert next(item for item in api.get(f"{base}/catalog").json()["items"] if item["kind"] == "openapi")["retired"]


def test_offering_whose_planning_names_openapi_still_lists_and_reads(api) -> None:  # noqa: F811
    created = api.post("/api/v1/offerings", json={
        "name": "Legacy API work",
        "description": "An offering saved before OpenAPI was retired",
        "profile": {
            "key": "legacy_api",
            "match_criteria": {"description": "api jobs"},
            "planning": {"enabled": True, "kinds": ["brd", "openapi"], "methodology": "sfp"},
        },
    })
    assert created.status_code == 201, created.text
    assert created.json()["profile"]["planning"]["kinds"] == ["brd", "openapi"]
    listed = api.get("/api/v1/offerings")
    assert listed.status_code == 200
    assert [row["profile"]["planning"]["kinds"] for row in listed.json() if row["profile"]["key"] == "legacy_api"] == [
        ["brd", "openapi"]]
    read = api.get("/api/v1/offerings/legacy_api")
    assert read.status_code == 200 and read.json()["profile"]["planning"]["kinds"] == ["brd", "openapi"]
