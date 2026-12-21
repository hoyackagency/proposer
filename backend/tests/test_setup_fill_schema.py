import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.company_profile import ExperienceEntry
from app.schemas.contract import ContractCreate
from app.schemas.offering import OfferingCreate
from app.schemas.setup_fill import SetupDocument, SetupFillRead
from app.services.settings_store import NEUTRAL_SETTINGS
from app.services.setup_fill import sections, targets


def test_registry_and_destinations():
    expected = {
        "account.person", "business.identity", "services.commercial", "services.offerings",
        "experience.past_performance", "facts.rules", "facts.facts", "contracts.details", "contracts.library",
        "proposal.defaults", "proposal.visual_style", "proposal.brief",
    }
    assert set(sections.SECTIONS) == expected
    assert len(sections.SCOPES) == 20
    for item in sections.SECTIONS.values():
        assert item.title and item.description and item.card and item.example and item.target
        assert item in sections.for_scope("step:" + item.step)
    document = SetupDocument.model_validate(sections.example("master"))
    assert targets.validate_against(document, NEUTRAL_SETTINGS) == {}
    actual = targets.to_targets(document, NEUTRAL_SETTINGS)
    assert actual["identity"]["signature"]["name"] == document.account.person.full_name
    assert actual["contract"]["msa_field_defaults"]["project_manager"] == document.contracts.details.project_manager
    assert actual["visuals"]["style_prompt"] == document.proposal.visual_style
    assert actual["writer"]["policies"] == document.facts.rules
    assert actual["brief"] == document.proposal.brief
    offer = OfferingCreate.model_validate(actual["offerings"][0])
    assert json.loads(offer.default_deliverables_json) == document.services.offerings[0].deliverables
    assert json.loads(offer.default_pricing_table_json)[0]["hours"] == 8
    assert offer.profile.match_criteria.include_signals
    ExperienceEntry.model_validate(actual["writer"]["past_performance"][0])
    ContractCreate.model_validate(actual["contracts"][0])


def test_project_manager_fallback_only_when_blank_and_no_hidden_defaults():
    doc = SetupDocument(format="northstar-setup", version=1, account={"person": {"full_name": "Pat Field"}},
                        services={"offerings": [{"name": "Readiness"}]})
    result = targets.to_targets(doc, NEUTRAL_SETTINGS)
    assert result["contract"]["msa_field_defaults"]["project_manager"] == "Pat Field"
    assert "default_billing_rate" not in result["offerings"][0]
    existing = NEUTRAL_SETTINGS.model_copy(deep=True)
    existing.contract.msa_field_defaults.project_manager = "A different person"
    assert "contract" not in targets.to_targets(doc, existing)


@pytest.mark.parametrize(("path", "value", "message"), [
    ("business.identity", {"colors": {"primary": "#FFFFFF"}}, "contrast"),
    ("business.identity", {"typo": "value"}, "typo"),
    ("services.commercial", {"weekly_pace_hours": 70, "max_pace_hours": 50}, "max_pace_hours"),
    ("services.commercial", {"quote_defaults": {"deposit_basis": "recurring_periods"}}, "deposit_period"),
    ("experience.past_performance", [{"title": "Needs more"}], "client_type"),
    ("contracts.library", [{"title": "NDA", "kind": "nda", "body_markdown": " "}], "empty"),
    ("proposal.defaults", {"document_profile": "no_such_template"}, "Unknown planning template"),
    ("proposal.visual_style", "x" * 1501, "1500"),
    ("proposal.brief", "x" * 4001, "4000"),
])
def test_errors_belong_to_the_section(path, value, message):
    step, name = path.split(".")
    raw = {"format": "northstar-setup", "version": 1, step: {name: value}}
    issues = targets.validate_against(raw, NEUTRAL_SETTINGS)
    assert set(issues) == {path}
    assert message in str(issues[path])


def test_schema_excludes_private_and_server_fields():
    schema = json.dumps(SetupDocument.model_json_schema())
    for name in ("rate_floor", "labor_cost_rates", "margin_defaults", "upwork_fee_percent", "check_severities",
                 "upwork_safe", "updraft_lanes", "logo_light", "logo_dark", "signature_history", "address_history"):
        assert name not in schema
    with pytest.raises(ValidationError):
        SetupDocument(format="northstar-setup", version=2)
    with pytest.raises(ValidationError):
        SetupDocument(format="northstar-setup", version=1, business={"identity": {"logo_light": "bad"}})


def test_fill_read_round_trip():
    now = datetime.now(UTC)
    fill = SetupFillRead(id=uuid4(), status="completed", path="structured", source_kind="paste", scope=["master"],
                         created_at=now, updated_at=now, sections=[
                             {"id": item.id, "step": item.step, "title": item.title, "state": "ready",
                              "fields": [{"path": item.id, "label": item.title, "proposed": item.example,
                                          "status": "empty", "confidence": "provided", "default_accept": True}]}
                             for item in sections.SECTIONS.values()])
    assert SetupFillRead.model_validate_json(fill.model_dump_json()) == fill
    schema = json.dumps(SetupFillRead.model_json_schema())
    for value in ("queued", "waiting", "running", "completed", "failed", "structured", "csv", "model", "website",
                  "empty", "same", "differs", "new_item", "duplicate", "invalid", "provided", "high", "medium", "low"):
        assert f'"{value}"' in schema
