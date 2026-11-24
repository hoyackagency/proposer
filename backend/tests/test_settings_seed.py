"""The startup seeder of the settings store (SQLite): the null row, the copy of leftover profile rows, the events."""

import json

import pytest
from sqlmodel import select

from app.models import AgentConfig, OrgSettingsRow, SettingsEventImmutable
from app.schemas.org_settings import OrgSettings, from_profile
from app.services import settings_store
from app.services.profile_defaults import DEFAULT_PROFILE
from tests.settings_fixtures import ACME, events


def test_the_seeder_creates_the_null_row_from_the_default_profile(db_session):
    row = settings_store.ensure_null_row(db_session)
    assert (row.organization_id, row.version, row.updated_by) == (None, 1, "system")
    assert OrgSettings.model_validate(row.settings) == from_profile(DEFAULT_PROFILE)
    assert [(e.version, e.settings_group, e.actor_id) for e in events(db_session)] == [(1, "created", "system")]


def test_the_seeder_copies_known_fields_only_and_removes_the_old_rows(db_session):
    stored = {"prepared_by": "Hoyack Proposals Desk", "rate_floor": 180, "retired_setting": True}
    db_session.add(AgentConfig(name="p", agent_key="company_profile", settings_json=json.dumps(stored)))
    db_session.add(AgentConfig(name="p", agent_key="company_profile", organization_id=ACME,
                               settings_json=json.dumps({"prepared_by": "Acme Desk"})))
    db_session.commit()
    null = OrgSettings.model_validate(settings_store.ensure_null_row(db_session).settings)
    assert null.identity.prepared_by == "Hoyack Proposals Desk" and null.internal_pricing.rate_floor == 180
    assert null.writer.policies == [] and null.commercial.default_support_annual_percent == 15.0  # as CompanyProfile reads it today
    acme = db_session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id == ACME)).one()
    assert OrgSettings.model_validate(acme.settings).identity.prepared_by == "Acme Desk" and acme.version == 1
    assert db_session.exec(select(AgentConfig).where(AgentConfig.agent_key == "company_profile")).all() == []
    assert sorted((e.organization_id is None, e.version) for e in events(db_session)) == [(False, 1), (True, 1)]


def test_the_seeder_is_idempotent(db_session):
    first = settings_store.ensure_null_row(db_session); second = settings_store.ensure_null_row(db_session)
    assert first.id == second.id and len(events(db_session)) == 1


def test_the_seeder_keeps_the_first_null_row_when_two_exist(db_session):
    """SQLite does not hold NULLs unique; a startup race there may leave two."""
    a = settings_store.ensure_null_row(db_session)
    db_session.add(OrgSettingsRow(organization_id=None, settings={}, version=1, updated_by="system")); db_session.commit()
    assert settings_store.ensure_null_row(db_session).id == a.id


def test_an_event_cannot_be_changed_or_deleted(db_session):
    settings_store.ensure_null_row(db_session); event = events(db_session)[0]
    event.actor_name = "Someone"
    with pytest.raises(SettingsEventImmutable):
        db_session.commit()
    db_session.rollback()
    db_session.delete(events(db_session)[0])
    with pytest.raises(SettingsEventImmutable):
        db_session.commit()
