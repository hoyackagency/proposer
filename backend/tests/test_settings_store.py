"""The settings store: resolution, starting values by kind, lazy rows, versioned group writes, history."""

from uuid import uuid4

import pytest
from sqlmodel import Session, select

import app.core.db as db
from app.core import tenancy
from app.models import OrgSettingsRow
from app.schemas.org_settings import InternalPricingSettings, OrgSettings
from app.services import company_profile, settings_store
from app.services.profile_defaults import DEFAULT_PROFILE
from app.services.settings_store import SIGN_IN_OFF, Actor, VersionConflict
from tests.identity_fixtures import identity
from tests.settings_fixtures import ACME, GLOBEX, CLIENT_ORG, OLIVE, key, make_proposal, events  # noqa: F401


def test_resolution_is_argument_then_session_then_null_row(db_session):
    settings_store.ensure_null_row(db_session)
    settings_store.write_group(db_session, ACME, "identity", identity(prepared_by="Acme Desk"), expected_version=None, actor=OLIVE)
    proposal = make_proposal(db_session, ACME)
    assert settings_store.get_org_settings(db_session, proposal).identity.prepared_by == "Acme Desk"
    assert settings_store.get_org_settings(db_session, ACME).identity.prepared_by == "Acme Desk"
    assert settings_store.get_org_settings(db_session, GLOBEX).identity.prepared_by == "Brandon Cross"  # internal, no row: the null row
    tenancy.scope(db_session, ACME)
    assert settings_store.get_org_settings(db_session, None).identity.prepared_by == "Acme Desk"


def test_a_proposal_with_no_organization_reads_the_null_row(db_session):
    """Pre-0021 proposals keep organization_id NULL until assign_organization runs (F9)."""
    settings_store.ensure_null_row(db_session)
    settings_store.write_group(db_session, ACME, "identity", identity(prepared_by="Acme Desk"), expected_version=None, actor=OLIVE)
    orphan = make_proposal(db_session, None)
    assert settings_store.get_org_settings(db_session, orphan).identity.prepared_by == "Brandon Cross"
    assert company_profile.get_profile(db_session, orphan.organization_id).prepared_by == "Brandon Cross"  # unscoped session


def test_a_client_organization_without_a_row_starts_from_neutral_defaults(db_session):
    settings_store.ensure_null_row(db_session)
    doc = settings_store.get_org_settings(db_session, CLIENT_ORG)
    assert (doc.identity.prepared_by, doc.commercial.default_support_annual_percent, doc.internal_pricing.rate_floor) == ("Proposal team", None, 0)
    row = settings_store.ensure_org_row(db_session, CLIENT_ORG)
    assert OrgSettings.model_validate(row.settings) == settings_store.NEUTRAL_SETTINGS


def test_an_organization_of_unknown_kind_starts_from_neutral_defaults(db_session):
    """A background job with sign-in off, or an id core does not know: never copy the internal row."""
    settings_store.ensure_null_row(db_session)
    assert settings_store.get_org_settings(db_session, uuid4()) == settings_store.NEUTRAL_SETTINGS


def test_an_internal_organization_without_a_row_copies_the_null_row(db_session):
    null = settings_store.write_group(db_session, None, "identity", identity(prepared_by="Hoyack Desk"), expected_version=None, actor=OLIVE)
    row = settings_store.ensure_org_row(db_session, GLOBEX)
    assert row.settings == null.settings and row.version == 1


@pytest.mark.unseeded
def test_reading_never_writes(db_session):
    assert settings_store.get_org_settings(db_session, ACME) == settings_store.DEFAULT_SETTINGS  # internal, no null row
    assert db_session.exec(select(OrgSettingsRow)).all() == [] and set(db_session.new) == set()  # session.new is an IdentitySet, never == set()


def test_a_first_read_copies_the_starting_values_as_version_1_with_a_system_event(db_session):
    settings_store.ensure_null_row(db_session)
    row = settings_store.ensure_org_row(db_session, ACME)
    assert (row.organization_id, row.version, row.updated_by) == (ACME, 1, "system")
    assert [(e.organization_id, e.version, e.actor_id, e.settings_group) for e in settings_store.history(db_session, ACME)] == [(ACME, 1, "system", "created")]


def test_a_racing_first_read_keeps_one_row_and_one_event(db_session, monkeypatch):
    settings_store.ensure_null_row(db_session)
    real_row = settings_store._row
    calls = []

    def racing_row(session, organization_id):
        if organization_id != ACME:  # the null row, read for ACME's starting values
            return real_row(session, organization_id)
        calls.append(organization_id)
        if len(calls) == 1:  # another request creates the row, and its event, between this one's read and insert
            with Session(db.engine) as other:
                settings_store._created(other, ACME, settings_store.DEFAULT_SETTINGS.model_dump(mode="json"))
                other.commit()
            return None
        return real_row(session, organization_id)

    monkeypatch.setattr(settings_store, "_row", racing_row)
    row = settings_store.ensure_org_row(db_session, ACME)
    assert len(calls) == 2  # the loser read again after its insert failed
    assert len(db_session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id == ACME)).all()) == 1
    assert len(settings_store.history(db_session, ACME)) == 1 and row.version == 1


def test_a_group_write_bumps_the_version_and_records_old_and_new(db_session):
    settings_store.ensure_org_row(db_session, ACME)
    row = settings_store.write_group(db_session, ACME, "internal_pricing", InternalPricingSettings(rate_floor=190),
                                     expected_version=1, actor=OLIVE)
    assert (row.version, row.updated_by) == (2, OLIVE.id)
    event = settings_store.history(db_session, ACME)[0]
    assert (event.version, event.actor_name, event.settings_group) == (2, "Olive Owner", "internal_pricing")
    assert event.changes == [{"field": "internal_pricing.rate_floor", "old": 175.0, "new": 190.0}]


def test_a_stale_version_is_a_conflict_carrying_the_current_row(db_session):
    settings_store.ensure_org_row(db_session, ACME)
    settings_store.write_group(db_session, ACME, "identity", identity(prepared_by="A"), expected_version=1, actor=OLIVE)
    with pytest.raises(VersionConflict) as caught:
        settings_store.write_group(db_session, ACME, "identity", identity(prepared_by="B"), expected_version=1, actor=OLIVE)
    assert caught.value.current.version == 2 and caught.value.current.settings["identity"]["prepared_by"] == "A"


def test_an_unchanged_group_writes_no_version_and_no_event(db_session):
    settings_store.ensure_org_row(db_session, ACME)
    row = settings_store.write_group(db_session, ACME, "identity", identity(), expected_version=1, actor=OLIVE)
    assert row.version == 1 and len(settings_store.history(db_session, ACME)) == 1


def test_a_profile_write_is_one_version_and_one_event_across_groups(db_session):
    settings_store.ensure_null_row(db_session)
    profile = DEFAULT_PROFILE.model_copy(update={"prepared_by": "Desk", "rate_floor": 200})
    row = settings_store.write_profile(db_session, None, profile, expected_version=None, actor=SIGN_IN_OFF)
    event = settings_store.history(db_session, None)[0]
    assert row.version == 2 and event.settings_group == "company_profile"
    assert {c["field"] for c in event.changes} == {"identity.prepared_by", "internal_pricing.rate_floor"}


def test_one_organizations_write_does_not_reach_another(db_session):
    settings_store.write_group(db_session, ACME, "identity", identity(prepared_by="Acme"), expected_version=None, actor=OLIVE)
    assert settings_store.get_org_settings(db_session, GLOBEX).identity.prepared_by == "Brandon Cross"


def test_actor_of_a_key_names_its_organization():
    assert settings_store.actor_of(key()) == Actor("api-key", "acme")


@pytest.mark.unseeded
def test_an_unknown_group_is_a_key_error_and_writes_nothing(db_session):
    with pytest.raises(KeyError):
        settings_store.write_group(db_session, ACME, "branding", identity(), expected_version=None, actor=OLIVE)
    assert db_session.exec(select(OrgSettingsRow)).all() == [] and events(db_session) == []


def test_customer_campaign_and_offering_rates_are_explicit_or_inherited(db_session):
    from app.schemas.campaign import CampaignCreate
    from app.schemas.offering import OfferingCreate
    from app.services.creation_defaults import MissingCampaignRate, campaign_billing_rate

    tenancy.scope(db_session, CLIENT_ORG)
    payloads = [CampaignCreate(name="Pilot"), OfferingCreate(name="Pilot", profile={"key": "pilot"})]
    for payload in payloads:
        with pytest.raises(MissingCampaignRate):
            campaign_billing_rate(db_session, payload)
        assert campaign_billing_rate(db_session, payload.model_copy(update={"default_billing_rate": 90})) == 90
    commercial = settings_store.get_org_settings(db_session, CLIENT_ORG).commercial
    settings_store.write_group(db_session, CLIENT_ORG, "commercial",
                               commercial.model_copy(update={"default_billing_rate": 145}),
                               expected_version=None, actor=OLIVE)
    assert [campaign_billing_rate(db_session, payload) for payload in payloads] == [145, 145]


def test_every_organization_starts_with_the_default_visual_style_and_no_facts(db_session):
    """FB-23 and OD-5: internal and client organizations alike start from the default style and an empty facts list."""
    from app.services.visuals.prompts import DEFAULT_STYLE_PROMPT
    for organization in (None, ACME, CLIENT_ORG):
        settings = settings_store.get_org_settings(db_session, organization)
        assert settings.visuals.style_prompt == DEFAULT_STYLE_PROMPT and settings.writer.facts == []


def test_review_merge_is_locked_partial_validated_and_records_one_event(db_session):
    from pydantic import ValidationError

    settings_store.ensure_org_row(db_session, ACME)
    before = settings_store.get_org_settings(db_session, ACME)
    change = {"payment_terms": {"hourly": {"net_days": 17}}, "validity_days": 40}
    saved = settings_store.merge_group(db_session, ACME, "commercial", lambda old: change, actor=OLIVE)
    assert saved.version == 2
    after = settings_store.get_org_settings(db_session, ACME)
    assert after.commercial.payment_terms.hourly.net_days == 17
    assert after.commercial.payment_terms.fixed_price == before.commercial.payment_terms.fixed_price
    assert after.commercial.validity_days == 40
    same = settings_store.merge_group(db_session, ACME, "commercial", lambda old: change, actor=OLIVE)
    assert same.version == 2
    with pytest.raises(ValidationError):
        settings_store.merge_group(db_session, ACME, "commercial", lambda old: {"validity_days": -1}, actor=OLIVE)
    assert len(settings_store.history(db_session, ACME)) == 2
    assert settings_store.get_org_settings(db_session, ACME) == after


def test_review_merge_preserves_identity_history_and_rejects_logo_replacement(db_session):
    settings_store.ensure_org_row(db_session, ACME)
    before = settings_store.get_org_settings(db_session, ACME).identity
    settings_store.merge_group(db_session, ACME, "identity", lambda group: {
        "prepared_by": "Acme Sales", "address_lines": ["Main St"], "address_history": [],
        "logo_light": "someone-else.png"}, actor=OLIVE)
    identity_after = settings_store.get_org_settings(db_session, ACME).identity
    assert identity_after.prepared_by == "Acme Sales"
    assert identity_after.logo_light == before.logo_light
    assert before.address_lines in identity_after.address_history
