"""The identity, contract and document-defaults groups (settings step 6): their shape, the Hoyack seed, the neutral
blanks of a client or partner organization, and how a save keeps the server's own identity fields."""

import json

import pytest
from pydantic import ValidationError
from sqlmodel import select

from app.models import AgentConfig, OrgSettingsRow
from app.schemas.org_settings import (
    BrandColors, IdentitySettings, MsaFieldSettings, OrgSettings, PhoneLine, contrast_with_white, to_profile,
)
from app.services import company_profile, settings_store
from app.services.org_settings_seed import (
    DEFAULT_PROFILE, HOYACK_SIGNATURE, LEGACY_ADDRESS_VARIANTS, NEUTRAL_PROFILE, seed_identity, seed_settings,
)
from app.services.settings_store import LATER, NEUTRAL_SETTINGS, carry_identity_history, ensure_null_row, ensure_org_row
from tests.identity_fixtures import identity, identity_body, other_identity
from tests.settings_fixtures import ACME, CLIENT_ORG, OLIVE, events
from tests.settings_fixtures import http  # noqa: F401


def _save_identity(session, value: IdentitySettings, organization_id=None):
    return settings_store.write_group(session, organization_id, "identity", value, expected_version=None, actor=OLIVE)


def _stored(session, organization_id=None) -> OrgSettings:
    return settings_store.get_org_settings(session, organization_id)


def test_seed_identity_is_todays_hoyack_values():
    s = seed_settings().identity
    assert s.prepared_by == "Brandon Cross" and s.legal_name == "Hoyack, LLC" and s.footer == "Hoyack, LLC · Confidential"
    assert s.address_lines == ["118 Broadway", "Suite 221", "San Antonio, Texas 78205"]
    assert s.website == "www.hoyack.com" and s.logo_light is None and s.logo_dark is None
    assert (s.colors.primary, s.colors.accent, s.colors.highlight) == ("#0F1B3D", "#4465FB", "#F76A0C")
    assert s.signature.name == "Brandon Cross" and s.signature.title == "CEO, Hoyack LLC" and s.signature.email == "brandon@hoyack.com"
    assert s.signature.phones == [PhoneLine(number="(210)639-8324", label="Cell"), PhoneLine(number="(512) 967-3270", label="Office")]
    assert s.signature.scheduling_url == "https://calendly.com/hoyack" and s.signature_history == [] and s.address_history == []
    assert s.signature == HOYACK_SIGNATURE


def test_seed_contract_and_document_defaults_are_todays():
    c, d = seed_settings().contract, seed_settings().document_defaults
    assert c.default_msa_template == "MSA-2026.md"
    assert c.msa_field_defaults.as_placeholders() == {"governing_law_state": "Texas", "forum_location": "Bexar County, Texas",
        "initial_term_months": 12, "renewal_term_months": 12, "termination_notice_days": 30, "transition_assistance_days": 30,
        "strategic_extension_months": 6, "material_transition_percent": 25, "hoyack_project_manager": "Brandon Cross"}
    assert set(MsaFieldSettings.PLACEHOLDER_KEYS) == set(c.msa_field_defaults.as_placeholders())
    assert (d.proposal_template, d.document_profile, d.bidding_methodology, d.pricing_method) == ("default", "general", "sfp", "auto")
    assert (d.upwork_safe, d.include_charts, d.include_glance, d.include_visuals, d.hide_scope_limitations, d.source_backed) == (False, True, True, True, False, False)


def test_legacy_address_variants_are_todays_ten_in_order():
    # The ten the scrubber and the leak check used before identity was a setting (export_check/patterns.py), in order.
    assert LEGACY_ADDRESS_VARIANTS == (
        "118 Broadway, \\#221, San Antonio, TX 78205",
        "118 Broadway, #221, San Antonio, TX 78205",
        "118 Broadway, #221, San Antonio TX 78205",
        "118 Broadway, Suite 221, San Antonio, Texas 78205",
        "118 Broadway, Suite 221 San Antonio, Texas 78205",
        "118 Broadway",
        "Suite 221",
        "San Antonio, Texas 78205",
        "San Antonio TX 78205",
        "San Antonio, TX 78205",
    )


def test_neutral_settings_are_blank_identity_with_their_own_name():
    i, c = NEUTRAL_SETTINGS.identity, NEUTRAL_SETTINGS.contract
    assert (i.prepared_by, i.legal_name, i.address_lines, i.website, i.footer, i.logo_light, i.logo_dark, i.signature) == \
        ("Proposal team", "", [], None, "", None, None, None)
    assert i.signature_history == [] and i.address_history == [] and i.colors == seed_settings().identity.colors
    m, seed_m = c.msa_field_defaults, seed_settings().contract.msa_field_defaults
    assert c.default_msa_template == "none" and (m.governing_law_state, m.forum_location, m.project_manager) == ("", "", "")
    assert m.initial_term_months == seed_m.initial_term_months and m.material_transition_percent == seed_m.material_transition_percent
    assert NEUTRAL_SETTINGS.document_defaults == seed_settings().document_defaults
    dumped = NEUTRAL_SETTINGS.model_dump_json()
    for needle in ("Hoyack", "Brandon", "118 Broadway", "hoyack.com", "calendly", "639-8324", "Bexar", "Texas"):
        assert needle not in dumped


def test_a_client_organization_row_starts_neutral(db_session):
    ensure_null_row(db_session)
    client = OrgSettings.model_validate(ensure_org_row(db_session, CLIENT_ORG).settings)
    assert client.identity == NEUTRAL_SETTINGS.identity and client.contract == NEUTRAL_SETTINGS.contract
    internal = OrgSettings.model_validate(ensure_org_row(db_session, ACME).settings)
    assert internal == seed_settings()


def test_profile_round_trip_is_unchanged():
    assert to_profile(seed_settings()) == DEFAULT_PROFILE and to_profile(NEUTRAL_SETTINGS) == NEUTRAL_PROFILE


@pytest.mark.parametrize("value", ["#12345", "0F1B3D", "#GGGGGG", "#0F1B3D "])
def test_colour_must_be_hash_and_six_hex_digits(value):
    with pytest.raises(ValidationError):
        BrandColors(primary=value, accent="#4465FB", highlight="#F76A0C")


def test_accent_too_light_for_white_text_is_refused():
    with pytest.raises(ValidationError, match="accent colour must have a contrast of at least 4.5:1 with white"):
        BrandColors(primary="#0F1B3D", accent="#FFFF00", highlight="#F76A0C")


def test_contrast_with_white_is_the_wcag_ratio():
    assert contrast_with_white("#FFFFFF") == pytest.approx(1.0)
    assert contrast_with_white("#000000") == pytest.approx(21.0)
    assert contrast_with_white("#4465FB") >= 4.5 and contrast_with_white("#F76A0C") >= 2.5
    other = other_identity().colors  # the made-up organization passes too
    assert contrast_with_white(other.accent) >= 4.5 and contrast_with_white(other.highlight) >= 2.5


def test_unknown_identity_key_is_refused():
    with pytest.raises(ValidationError):
        IdentitySettings.model_validate({**identity_body(), "slogan": "x"})


def test_identity_has_no_python_defaults():
    with pytest.raises(ValidationError):
        IdentitySettings(prepared_by="Desk")
    assert identity(prepared_by="  Desk ").prepared_by == "Desk"


def test_identity_save_carries_the_old_signature_and_address_into_history(db_session):
    seed = seed_identity()
    _save_identity(db_session, other_identity())
    stored = _stored(db_session).identity
    assert stored.signature_history == [HOYACK_SIGNATURE] and stored.address_history == [seed.address_lines]
    assert stored.model_copy(update={"signature_history": [], "address_history": []}) == other_identity()
    version = settings_store.current_version(db_session, None)
    _save_identity(db_session, other_identity())  # the same identity again: no version
    assert settings_store.current_version(db_session, None) == version
    assert _stored(db_session).identity.signature_history == [HOYACK_SIGNATURE]  # once
    back = other_identity().model_copy(update={"signature": HOYACK_SIGNATURE})
    _save_identity(db_session, back)
    again = _stored(db_session).identity
    assert again.signature == HOYACK_SIGNATURE and again.signature_history == [other_identity().signature]
    assert again.address_history == [seed.address_lines]


def test_carry_never_records_a_missing_signature_or_an_empty_address():
    blank = NEUTRAL_SETTINGS.identity
    carried = carry_identity_history(blank, other_identity())
    assert carried.signature_history == [] and carried.address_history == []
    dropped = carry_identity_history(other_identity(), blank)
    assert dropped.signature is None and dropped.signature_history == [other_identity().signature]
    assert dropped.address_history == [other_identity().address_lines]


def test_identity_save_keeps_server_owned_fields(db_session):
    _save_identity(db_session, other_identity())
    before = _stored(db_session).identity
    body = identity_body(**{**other_identity().model_dump(), "logo_light": "../../etc/passwd",
                            "logo_dark": "/etc/shadow", "signature_history": [], "address_history": []})
    _save_identity(db_session, IdentitySettings.model_validate(body))
    assert _stored(db_session).identity == before
    row = db_session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id.is_(None))).one()
    row.settings = {**row.settings, "identity": {**row.settings["identity"], "logo_light": "branding/default/logo-light.png"}}
    db_session.add(row)
    db_session.commit()
    assert _stored(db_session).identity.logo_light == "branding/default/logo-light.png"
    keep = before.model_copy(update={"logo_light": "elsewhere.png"})
    _save_identity(db_session, keep)
    assert _stored(db_session).identity.logo_light == "branding/default/logo-light.png"
    _save_identity(db_session, before.model_copy(update={"logo_light": None}))
    assert _stored(db_session).identity.logo_light is None


def test_identity_patch_keeps_server_owned_fields(http):
    body = identity_body(logo_light="../../etc/passwd", signature_history=[], address_history=[], legal_name="Hoyack Two")
    saved = http.patch("/api/v1/settings/identity", json=body, headers={"If-Match": "1"})
    assert saved.status_code == 200
    got = saved.json()["settings"]["identity"]
    assert got["logo_light"] is None and got["legal_name"] == "Hoyack Two"


def test_profile_put_keeps_the_rest_of_the_identity(db_session):
    _save_identity(db_session, other_identity())
    before = _stored(db_session)
    company_profile.save_profile(db_session, company_profile.get_profile(db_session, None)
                                 .model_copy(update={"prepared_by": "Desk"}))
    after = _stored(db_session)
    assert after.identity == before.identity.model_copy(update={"prepared_by": "Desk"})
    assert after.identity.signature_history == [HOYACK_SIGNATURE]
    assert after.contract == before.contract and after.document_defaults == before.document_defaults
    assert {c["field"] for c in events(db_session)[-1].changes} == {"identity.prepared_by"}


@pytest.mark.unseeded
def test_the_sqlite_seed_fills_the_new_groups_of_a_leftover_profile(db_session):
    db_session.add(AgentConfig(name="p", agent_key="company_profile", organization_id=ACME,
                               settings_json=json.dumps({"prepared_by": "Desk"})))
    db_session.commit()
    ensure_null_row(db_session)
    row = db_session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id == ACME)).one()
    acme, seed = OrgSettings.model_validate(row.settings), seed_settings()
    assert acme.identity == seed.identity.model_copy(update={"prepared_by": "Desk"})
    assert acme.contract == seed.contract and acme.document_defaults == seed.document_defaults


@pytest.mark.unseeded
def test_the_sqlite_seed_gives_a_client_leftover_profile_the_neutral_identity(db_session):
    db_session.add(AgentConfig(name="p", agent_key="company_profile", organization_id=CLIENT_ORG,
                               settings_json=json.dumps({"prepared_by": "Shop Desk"})))
    db_session.commit()
    ensure_null_row(db_session)
    row = db_session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id == CLIENT_ORG)).one()
    shop = OrgSettings.model_validate(row.settings)
    assert shop.identity == NEUTRAL_SETTINGS.identity.model_copy(update={"prepared_by": "Shop Desk"})
    assert shop.contract == NEUTRAL_SETTINGS.contract


def test_0028_follows_0027_and_freezes_the_seed():
    """Revision 0028 holds frozen copies of the seed and the neutral blanks; they must equal what the app gives."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0028_identity_contract_document_settings.py"
    spec = importlib.util.spec_from_file_location("migration_0028", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert (m.revision, m.down_revision) == ("0028", "0027")
    seed = seed_settings(None).model_dump(mode="json")
    assert (m.SEED_IDENTITY, m.SEED_CONTRACT, m.SEED_DOCUMENT_DEFAULTS) == (
        seed["identity"], seed["contract"],
        {key: value for key, value in seed["document_defaults"].items() if key not in LATER["document_defaults"]})
    neutral = NEUTRAL_SETTINGS.model_dump(mode="json")
    assert m.NEUTRAL_IDENTITY == {k: v for k, v in neutral["identity"].items() if k != "prepared_by"}
    assert m.NEUTRAL_CONTRACT == neutral["contract"]
    assert (m.SEED_PREPARED_BY, m.UPGRADE_GROUP) == ("Brandon Cross", "settings_upgrade")
    assert neutral["identity"]["prepared_by"] == m.NEUTRAL_PREPARED_BY
