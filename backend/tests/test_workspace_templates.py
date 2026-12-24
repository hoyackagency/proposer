"""Workspace planning templates use the existing settings transaction, permissions and version."""
# ruff: noqa: F811 - pytest resolves the imported fixtures by parameter name.
from copy import deepcopy
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.models import Proposal
from app.schemas.org_settings import OrgSettings, to_profile
from app.services import settings_store as store
from app.services.planning_documents import templates
from tests.settings_fixtures import (  # noqa: F401
    _TEST_ACTOR,
    ACME,
    GLOBEX,
    http,
    key,
    owner_client,
    person,
    signed_in,
)

GROUP = "/api/v1/settings/planning_templates"
DEFAULTS = "/api/v1/settings/document_defaults"
READ = "/api/v1/planning-templates"
TEMPLATE = {
    "key": "ws_security", "name": "Managed security for clinics", "description": "For clinics", "based_on": "mssp",
    "methodology": "sfp", "max_block_hours": 75, "documents": [
        {"kind": "risk_register", "title": "Risk matrix", "guidance": "Review patient privacy."},
        {"kind": "brd", "title": "Business requirements"},
    ],
}


def save(client, *items, version=1):
    return client.patch(GROUP, json={"templates": list(items)}, headers={"If-Match": str(version)})


def test_legacy_settings_and_limits(db_session):
    from app.schemas.org_settings import PlanningTemplatesSettings

    old = store.get_org_settings(db_session, ACME).model_dump(exclude={"planning_templates"})
    assert OrgSettings.model_validate(old).planning_templates.templates == []
    doc = TEMPLATE["documents"][0]
    for items in (
        [TEMPLATE, TEMPLATE],
        [{**TEMPLATE, "key": f"ws_{i}"} for i in range(31)],
        *[[{**TEMPLATE, "key": name}] for name in ("ws_", "ws_MINE", "msp", "ws_" + "a" * 61)],
        [{**TEMPLATE, "documents": []}], [{**TEMPLATE, "documents": [doc] * 21}],
        [{**TEMPLATE, "documents": [doc, doc]}],
        [{**TEMPLATE, "methodology": "story_points"}],
        [{**TEMPLATE, "documents": [{**doc, "kind": "jira_register"}]}],
    ):
        with pytest.raises(ValidationError):
            PlanningTemplatesSettings(templates=items)


def test_list_scope_permissions_and_application(owner_client, signed_in, db_session):
    for actor in (person("member"), key()):
        assert save(signed_in(actor), TEMPLATE).status_code == 403
    saved = save(owner_client, TEMPLATE)
    assert saved.status_code == 200, saved.text
    assert save(owner_client, TEMPLATE).status_code == 409
    listed = owner_client.get(READ).json()["templates"]
    assert [t["key"] for t in listed] == [*templates.READY_MADE, "ws_security"]
    assert listed[-1]["source"] == "workspace"
    other = signed_in(person("owner", GLOBEX))
    assert all(t["source"] == "ready_made" for t in other.get(READ).json()["templates"])
    client = owner_client.post("/api/v1/clients", json={"company_name": "A"}).json()
    proposal = owner_client.post("/api/v1/proposals", json={
        "title": "Test", "client_id": client["id"], "msa_template": "none",
    }).json()
    base = f"/api/v1/proposals/{proposal['id']}/planning-documents"
    applied = owner_client.put(base + "/settings", json={"profile": "ws_security", "apply_profile": True})
    assert applied.json() == {"profile": "ws_security", "kinds": ["brd", "risk_register"],
                              "methodology": "sfp", "max_block_hours": 75}
    items = owner_client.get(base + "/catalog").json()["items"]
    assert next(i for i in items if i["kind"] == "risk_register")["title"] == "Risk matrix"
    row = db_session.get(Proposal, UUID(proposal["id"]))
    assert templates.document_names(db_session, row)["risk_register"].guidance == "Review patient privacy."
    offering = {"name": "Clinic", "profile": {"key": "clinic", "planning": {"document_profile": "ws_security"}}}
    assert other.post("/api/v1/offerings", json=offering).status_code == 422
    assert owner_client.post("/api/v1/offerings", json=offering).status_code == 201


def test_default_protected_and_profile_preserves_templates(owner_client, db_session):
    saved = save(owner_client, TEMPLATE).json()
    defaults = {**saved["settings"]["document_defaults"], "document_profile": "ws_security"}
    changed = owner_client.patch(DEFAULTS, json=defaults, headers={"If-Match": "2"})
    assert changed.status_code == 200, changed.text
    refusal = save(owner_client, version=3)
    assert refusal.status_code == 422 and TEMPLATE["name"] in refusal.text
    settings = store.get_org_settings(db_session, ACME)
    profile = to_profile(settings).model_copy(update={"prepared_by": "Our Team"})
    row = store.write_profile(db_session, ACME, profile, expected_version=3, actor=_TEST_ACTOR)
    assert row.settings["planning_templates"] == saved["settings"]["planning_templates"]
    assert {**row.settings["document_defaults"], **store.LATER["document_defaults"]} == defaults


def test_write_guard_protects_all_paths_and_legacy_values(owner_client, db_session):
    retired = {**TEMPLATE, "documents": [{"kind": "openapi", "title": "Old API"}]}
    refused = save(owner_client, retired)
    assert refused.status_code == 422 and "openapi" in refused.text
    defaults = store.get_org_settings(db_session, ACME).document_defaults.model_copy(
        update={"document_profile": "ws_missing"})
    with pytest.raises(ValidationError):
        store.write_group(db_session, ACME, "document_defaults", defaults, actor=_TEST_ACTOR, expected_version=1)
    with pytest.raises(ValidationError):
        store._write(db_session, ACME, lambda old: old.model_copy(update={"document_defaults": defaults}),
                     "document_defaults", actor=_TEST_ACTOR, expected_version=1)
    row = store.ensure_org_row(db_session, ACME)
    assert row.version == 1
    data = deepcopy(row.settings)
    data["document_defaults"]["document_profile"] = "ws_missing"
    data["planning_templates"] = {"templates": [retired]}
    row.settings = data
    db_session.add(row)
    db_session.commit()
    assert owner_client.get(READ).json()["templates"][-1]["key"] == "ws_security"
    assert save(owner_client, {**retired, "name": "Earlier version"}).status_code == 200
    identity = store.get_org_settings(db_session, ACME).identity.model_copy(update={"prepared_by": "Team"})
    store.write_group(db_session, ACME, "identity", identity, actor=_TEST_ACTOR, expected_version=2)


def test_internal_workspace_never_inherits_local_templates(db_session):
    from app.schemas.org_settings import PlanningTemplatesSettings

    group = PlanningTemplatesSettings(templates=[TEMPLATE])
    store.write_group(db_session, None, "planning_templates", group, actor=_TEST_ACTOR, expected_version=None)
    defaults = store.get_org_settings(db_session, None).document_defaults.model_copy(
        update={"document_profile": "ws_security"})
    store.write_group(db_session, None, "document_defaults", defaults, actor=_TEST_ACTOR, expected_version=None)
    settings = store.get_org_settings(db_session, ACME)
    assert not settings.planning_templates.templates
    assert settings.document_defaults.document_profile == "general"
    with pytest.raises(ValueError):
        templates.resolve(db_session, ACME, "ws_security")


def test_offering_bound_after_template_removed(owner_client):
    save(owner_client, TEMPLATE)
    planning = {"enabled": True, "document_profile": "ws_security", "kinds": ["risk_register"]}
    saved = owner_client.post("/api/v1/offerings", json={"name": "IT", "profile": {"key": "it", "planning": planning}})
    assert saved.status_code == 201
    assert save(owner_client, version=2).status_code == 200
    client = owner_client.post("/api/v1/clients", json={"company_name": "A"}).json()
    proposal = owner_client.post("/api/v1/proposals", json={
        "title": "Test", "client_id": client["id"], "msa_template": "none", "offering_key": "it",
    })
    assert proposal.status_code == 200, proposal.text
    assert proposal.json()["planning_document_kinds"] == ["risk_register"]
    assert proposal.json()["document_profile"] == "general"
    assert owner_client.get("/api/v1/offerings/it").json()["profile"]["planning"]["document_profile"] == "ws_security"
