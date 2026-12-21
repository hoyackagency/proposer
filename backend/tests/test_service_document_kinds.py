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
