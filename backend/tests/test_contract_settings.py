"""The contract group: MSA field defaults and the default MSA template per organization (Unified Settings step 6)."""

import pytest

from app.core.config import get_settings
from app.schemas.org_settings import MsaFieldSettings
from app.services import msa_template_service as templates
from app.services.defaults_snapshot import LEGACY_MSA_DEFAULTS, current_defaults, msa_defaults_of
from app.services.msa_fields import msa_default_values, msa_values_and_gaps
from app.services.org_settings_seed import neutral_contract, seed_contract
from tests.identity_fixtures import with_contract
from tests.settings_fixtures import ACME, CLIENT_ORG, http, owner_client, signed_in  # noqa: F401

TODAYS_VALUES = {
    "effective_date": "the date of the last signature below",
    "sow_date": "the Effective Date",
    "governing_law_state": "Texas",
    "forum_location": "Bexar County, Texas",
    "initial_term_months": "twelve (12)",
    "renewal_term_months": "twelve (12)",
    "termination_notice_days": "thirty (30)",
    "transition_assistance_days": "thirty (30)",
    "early_termination_payment_days": "thirty (30)",
    "strategic_extension_months": "six (6)",
    "material_transition_percent": "25",
    "hoyack_project_manager": "Brandon Cross",
    "development_price_definition": "the total fees paid and payable under all Statements of Work issued under this Agreement",
    "hoyack_content_definition": (
        "the Development Tools and any other software, data, materials or content that Hoyack owns or licenses "
        "independently of this Agreement and provides in connection with the Services"
    ),
    "client_content_definition": "all data, content, materials, trademarks and information that Client or its agents provide to Hoyack in connection with this Agreement",
}


@pytest.fixture
def docs(tmp_path, monkeypatch):
    """ACME's templates live in tmp_path (the legacy docs directory), holding MSA-2026.md and MSA-Custom.md."""
    (tmp_path / "MSA-2026.md").write_text("# Master Services Agreement\n", encoding="utf-8")
    (tmp_path / "MSA-Custom.md").write_text("# Master Services Agreement\n", encoding="utf-8")
    monkeypatch.setattr(templates, "DOCS_DIR", tmp_path)
    monkeypatch.setattr(get_settings(), "legacy_msa_organization_id", ACME)
    monkeypatch.setattr(get_settings(), "storage_bucket", "")
    return tmp_path


def _contract(owner_client, **changes) -> dict:
    document = owner_client.get("/api/v1/settings").json()
    contract = {**document["settings"]["contract"], **changes}
    return owner_client.patch("/api/v1/settings/contract", json=contract, headers={"If-Match": str(document["version"])})


def test_snapshot_takes_the_organizations_msa_defaults(db_session):
    fields = seed_contract().msa_field_defaults.model_copy(update={"initial_term_months": 24})
    with_contract(db_session, ACME, msa_field_defaults=fields.model_dump())
    assert current_defaults(db_session, ACME).msa_fields.initial_term_months == 24


def test_a_neutral_organization_snapshot_has_no_governing_law_forum_or_manager(db_session):
    msa = current_defaults(db_session, CLIENT_ORG).msa_fields
    assert (msa.governing_law_state, msa.forum_location, msa.hoyack_project_manager) == ("", "", "")
    assert msa.early_termination_payment_days == 30 and msa.effective_date == TODAYS_VALUES["effective_date"]


def test_values_print_with_todays_wording():
    values = msa_default_values(msa_defaults_of(seed_contract()))
    assert values["initial_term_months"] == "twelve (12)" and values["material_transition_percent"] == "25"
    assert values == TODAYS_VALUES and msa_defaults_of(seed_contract()) == LEGACY_MSA_DEFAULTS


def test_the_neutral_contract_prints_blank_placeholders_as_gaps_values():
    values = msa_default_values(msa_defaults_of(neutral_contract()))
    assert (values["governing_law_state"], values["forum_location"], values["hoyack_project_manager"]) == ("", "", "")


def test_a_bare_template_fill_reads_the_seed():
    values = msa_values_and_gaps(None, None, None)[0]
    assert {key: values[key] for key in TODAYS_VALUES} == TODAYS_VALUES


def test_msa_defaults_cover_the_nine_settings_fields():
    assert len(MsaFieldSettings.PLACEHOLDER_KEYS) == 9


def test_default_template_must_exist(owner_client, docs):
    refused = _contract(owner_client, default_msa_template="Missing.md")
    assert refused.status_code == 422
    assert "MSA template Missing.md does not exist." in refused.text
    assert _contract(owner_client, default_msa_template="MSA-Custom.md").status_code == 200


def test_an_unchanged_template_name_is_not_checked(owner_client, docs):
    (docs / "MSA-2026.md").unlink()
    document = owner_client.get("/api/v1/settings").json()
    fields = {**document["settings"]["contract"]["msa_field_defaults"], "forum_location": "Travis County, Texas"}
    assert _contract(owner_client, msa_field_defaults=fields).status_code == 200


def test_none_is_allowed_as_the_default_template(owner_client, docs):
    assert _contract(owner_client, default_msa_template="none").status_code == 200


def test_the_organizations_default_template_is_archived_not_deleted_and_a_rename_keeps_its_file(owner_client, docs):
    """Phase 13 (13-04): the old routes act on the contract library. A rename changes the title only, so the default
    keeps its file name; deleting the default archives it (still readable by that file name)."""
    assert _contract(owner_client, default_msa_template="MSA-Custom.md").status_code == 200
    renamed = owner_client.post("/api/v1/msa-templates/MSA-Custom.md/rename", json={"new_filename": "MSA-Other.md"})
    assert renamed.status_code == 200 and renamed.json()["filename"] == "MSA-Custom.md"
    assert renamed.json()["label"] == "MSA-Other"
    deleted = owner_client.delete("/api/v1/msa-templates/MSA-Custom.md")
    assert deleted.status_code == 200 and deleted.json() == {"status": "archived", "filename": "MSA-Custom.md"}
    assert owner_client.get("/api/v1/msa-templates/MSA-Custom.md").json()["content"] == "# Master Services Agreement"
    # MSA-2026.md is not the default and no proposal names it, so it goes.
    assert owner_client.delete("/api/v1/msa-templates/MSA-2026.md").json()["status"] == "deleted"


def test_with_no_default_template_nothing_is_protected_or_marked(owner_client, docs):
    assert _contract(owner_client, default_msa_template="none").status_code == 200
    assert not any(item["is_default"] for item in owner_client.get("/api/v1/msa-templates").json())
    assert owner_client.delete("/api/v1/msa-templates/MSA-2026.md").status_code == 200


def test_templates_list_marks_the_organizations_default(owner_client, docs):
    assert [item["filename"] for item in owner_client.get("/api/v1/msa-templates").json() if item["is_default"]] == ["MSA-2026.md"]
    assert _contract(owner_client, default_msa_template="MSA-Custom.md").status_code == 200
    listed = owner_client.get("/api/v1/msa-templates").json()
    assert [item["filename"] for item in listed if item["is_default"]] == ["MSA-Custom.md"]
    assert listed[0]["filename"] == "MSA-Custom.md"


def test_external_provider_definition_on_new_and_existing_snapshots(db_session):
    from app.services.identity import ExportIdentity, identity_scope
    from app.services.settings_store import write_group
    from tests.identity_fixtures import other_identity
    from tests.settings_fixtures import OLIVE, make_proposal

    provider = other_identity()
    write_group(db_session, CLIENT_ORG, "identity", provider, expected_version=None, actor=OLIVE)
    new = current_defaults(db_session, CLIENT_ORG)
    assert provider.legal_name in new.msa_fields.hoyack_content_definition
    assert provider.legal_name in new.msa_fields.client_content_definition

    proposal = make_proposal(db_session, CLIENT_ORG)
    old = new.model_dump(mode="json")
    old["msa_fields"]["hoyack_content_definition"] = TODAYS_VALUES["hoyack_content_definition"]
    old["msa_fields"]["client_content_definition"] = "A custom definition referencing Hoyack."
    proposal.defaults_snapshot = old
    with identity_scope(ExportIdentity(provider, CLIENT_ORG)):
        resolved, _ = msa_values_and_gaps(proposal, None, None)
    assert provider.legal_name in resolved["hoyack_content_definition"]
    assert resolved["client_content_definition"] == "A custom definition referencing Hoyack."
    assert proposal.defaults_snapshot["msa_fields"]["hoyack_content_definition"] == TODAYS_VALUES["hoyack_content_definition"]


def test_unconfigured_provider_uses_neutral_contract_definitions(db_session):
    fields = current_defaults(db_session, CLIENT_ORG).msa_fields
    assert "the provider owns" in fields.hoyack_content_definition
    assert "to the provider" in fields.client_content_definition


def test_template_preview_uses_current_workspace_contract(db_session, signed_in, monkeypatch, tmp_path):
    from app.services.settings_store import write_group
    from tests.identity_fixtures import other_identity
    from tests.settings_fixtures import OLIVE, person

    monkeypatch.setattr(get_settings(), "generated_documents_dir", tmp_path)
    provider = other_identity()
    write_group(db_session, CLIENT_ORG, "identity", provider, expected_version=None, actor=OLIVE)
    client = signed_in(person("owner", CLIENT_ORG))
    text = "{{hoyack_content_definition}}\n\n{{client_content_definition}}\n\n{{hoyack_project_manager}}"
    assert client.post("/api/v1/msa-templates", json={"filename": "Custom.md", "content": text}).is_success
    response = client.get("/api/v1/msa-templates/Custom.md/preview")
    assert response.is_success
    content = response.json()["content"]
    assert content.count(provider.legal_name) == 2
    assert "Hoyack" not in content and "Brandon Cross" not in content
