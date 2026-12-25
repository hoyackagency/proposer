"""Accepted setup rows go through the same services as the offering and contract editors."""
import json

import pytest
from sqlmodel import select

from app.core import tenancy
from app.models import Campaign, ContractTemplate
from app.schemas.offering import OfferingUpdate
from app.schemas.setup_fill import SetupFieldRead
from app.services import offerings, settings_store
from app.services.setup_fill.apply_rows import apply_row
from app.services.setup_fill.sections import example
from tests.settings_fixtures import CLIENT_ORG, CLIENT_ORG_OWNER, GLOBEX, OLIVE

OFFER = "services.offerings"
CONTRACT = "contracts.library"


@pytest.fixture
def workspace(db_session):
    tenancy.scope(db_session, CLIENT_ORG, CLIENT_ORG_OWNER)
    return db_session


def save(workspace, section, value, current=None):
    field = SetupFieldRead(path=f"{section}[0]", label="Row", status="duplicate" if current else "new_item",
                           current=current, proposed=value, confidence="provided")
    result = apply_row(workspace, CLIENT_ORG, section, field, value, OLIVE)
    assert result["path"] == field.path and result["message"]
    return result


def test_rate_inheritance_json_columns_and_key_suffix(workspace):
    commercial = settings_store.get_org_settings(workspace, CLIENT_ORG).commercial
    commercial.default_billing_rate = 180
    settings_store.write_group(workspace, CLIENT_ORG, "commercial", commercial, actor=OLIVE, expected_version=None)
    draft = example("step:services")["services"]["offerings"][0]
    draft.pop("default_billing_rate")
    assert save(workspace, OFFER, draft)["key"] == "website_review"
    row = offerings.get_offering(workspace, "website_review")
    assert row.default_billing_rate == 180
    assert json.loads(row.default_deliverables_json) == draft["deliverables"]
    assert json.loads(row.default_pricing_table_json) == draft["pricing_table"]
    assert not offerings.offering_profile(row).planning.enabled
    assert save(workspace, OFFER, {"name": "Website / review"})["key"] == "website_review_2"
    assert save(workspace, OFFER, draft)["status"] == "skipped"


def test_no_rate_refuses_only_that_row_and_edits_are_revalidated(workspace):
    assert save(workspace, OFFER, {"name": "Support"})["status"] == "needs_rate"
    refusals = []
    for change in ({"default_billing_rate": -1}, {"profile": {"key": "other"}}, {"name": "   "},
                   {"match_criteria": {"updraft_lanes": ["private"]}}):
        result = save(workspace, OFFER, {"name": "Support", "default_billing_rate": 150, **change})
        assert result["status"] == "refused"
        refusals.append(result["message"])
    assert refusals == ["Default billing rate must be at least 0.", 'We do not read a detail called "profile" here. Remove it.',
                        "Give this offering a name.", 'We do not read a detail called "updraft_lanes" here. Remove it.']
    assert save(workspace, OFFER, {"name": "Support", "default_billing_rate": 150})["status"] == "created"
    assert len(workspace.exec(select(Campaign)).all()) == 1


def test_duplicate_updates_only_approved_fields_and_rechecks_snapshot(workspace):
    save(workspace, OFFER, {"name": "Support", "default_billing_rate": 155, "deliverables": ["Report"]})
    row = offerings.get_offering(workspace, "support")
    profile = offerings.offering_profile(row)
    profile.match_criteria.updraft_lanes = ["mine"]
    profile.review_gate_default = True
    row = offerings.update_offering(workspace, "support", OfferingUpdate(profile=profile))
    snapshot = {"key": row.offering_key, "id": str(row.id), "name": row.name, "updated_at": row.updated_at.isoformat()}
    update = {"name": "Support", "match_criteria": {"description": "Managed IT"}}
    assert save(workspace, OFFER, update, snapshot)["status"] == "updated"
    workspace.refresh(row)
    assert row.default_billing_rate == 155 and json.loads(row.default_deliverables_json) == ["Report"]
    current = offerings.offering_profile(row)
    assert current.match_criteria.description == "Managed IT" and current.match_criteria.updraft_lanes == ["mine"]
    assert current.review_gate_default
    stale = save(workspace, OFFER, {"name": "Changed"}, snapshot)
    assert stale["status"] == "skipped" and "changed" in stale["message"].lower()
    assert offerings.get_offering(workspace, "support").name == "Support"


def test_contract_rules_duplicates_and_revalidation(workspace):
    draft = example("step:contracts")["contracts"]["library"][0]
    assert save(workspace, CONTRACT, draft)["status"] == "created"
    assert save(workspace, CONTRACT, {**draft, "title": "Service Agreement", "kind": "msa"})["status"] == "created"
    assert save(workspace, CONTRACT, {**draft, "title": draft["title"].upper()})["status"] == "skipped"
    result = save(workspace, CONTRACT, {**draft, "title": "Table of Contents"})
    assert result["status"] == "refused" and "proposal section" in result["message"]
    refusals = []
    for extra in ({"kind": "unknown"}, {"position": 123}, {"body_markdown": ""}):
        result = save(workspace, CONTRACT, {**draft, **extra})
        assert result["status"] == "refused"
        refusals.append(result["message"])
    assert refusals[1:] == ['We do not read a detail called "position" here. Remove it.', "The contract text is empty."]
    assert refusals[0].startswith("Kind must be Master services agreement (MSA), Statement of work terms,")
    assert len(workspace.exec(select(ContractTemplate)).all()) == 2


def test_a_completed_row_is_applied_and_an_unusable_one_is_not(workspace):
    gap = {"field": "name", "label": "Name", "help": "A short name for the service."}
    fields = {status: SetupFieldRead(path=f"{OFFER}[0]", label="Service 1", confidence="provided", status="invalid",
                                     missing_fields=missing)
              for status, missing in (("created", [gap]), ("refused", []))}
    value = {"name": "Support", "default_billing_rate": 150}
    # The refusal comes first: nothing is created by a row that was never usable.
    for status in ("refused", "created"):
        assert apply_row(workspace, CLIENT_ORG, OFFER, fields[status], value, OLIVE)["status"] == status


def test_wrong_tenant_cannot_create(workspace):
    field = SetupFieldRead(path=f"{OFFER}[0]", label="Offer", confidence="provided", status="new_item")
    result = apply_row(workspace, GLOBEX, OFFER, field, {"name": "Support", "default_billing_rate": 155}, OLIVE)
    assert result["status"] == "refused"
    assert not offerings.list_offerings(workspace)


def test_contract_duplicate_cannot_change_terms(workspace):
    draft = example("step:contracts")["contracts"]["library"][0]
    assert save(workspace, CONTRACT, draft)["status"] == "created"
    row = workspace.exec(select(ContractTemplate)).one()
    snapshot = {"id": str(row.id), "title": row.title, "version": row.version, "updated_at": row.updated_at.isoformat()}
    changed = {**draft, "title": "Changed title", "body_markdown": "New terms"}
    assert save(workspace, CONTRACT, changed, snapshot)["status"] == "skipped"
    workspace.refresh(row)
    assert row.body_markdown == draft["body_markdown"] and row.version == 1
    assert save(workspace, CONTRACT, {**changed, "body_markdown": "bad\0text"})["status"] == "refused"


def test_database_collision_rolls_back_and_allows_next_row(workspace, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    def collide(session, data, **more):
        session.add(Campaign(name="Conflict", kind="offering", offering_key=data.profile.key))
        session.flush()
        raise IntegrityError(None, None, ValueError())

    with monkeypatch.context() as patch:
        patch.setattr(offerings, "create_offering", collide)
        assert save(workspace, OFFER, {"name": "Conflict", "default_billing_rate": 150})["status"] == "refused"
    assert not offerings.list_offerings(workspace)
    assert save(workspace, OFFER, {"name": "Next", "default_billing_rate": 155})["status"] == "created"
