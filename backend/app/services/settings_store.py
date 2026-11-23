"""The organization settings store: the only code that reads or writes org_settings and settings_event.

Rows are ``OrgSettingsRow`` (one per organization, plus the null row with no organization) and each version of a row
has one ``SettingsEvent``. This module starts with the startup seeder; resolution and writes follow (Task 3).
"""

import json
import logging

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models import AgentConfig, OrgSettingsRow, SettingsEvent
from app.schemas.org_settings import GROUPS, from_profile
from app.services.profile_defaults import DEFAULT_PROFILE

LOGGER = logging.getLogger(__name__)

PROFILE_AGENT_KEY = "company_profile"  # the agentconfig rows the store replaced (alembic 0025)
CREATED_GROUP = "created"  # settings_group of the event that records a row's first version
SYSTEM_ACTOR_ID = "system"
SYSTEM_ACTOR_NAME = "System"
_ATTEMPTS = 3


def _null_rows(session: Session) -> list[OrgSettingsRow]:
    return list(session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id.is_(None))
                             .order_by(OrgSettingsRow.updated_at, OrgSettingsRow.id)).all())


def _created(session: Session, organization_id, settings: dict) -> OrgSettingsRow:
    """A new row at version 1 and its "created" event by the system; the caller commits."""
    row = OrgSettingsRow(organization_id=organization_id, settings=settings, version=1, updated_by=SYSTEM_ACTOR_ID)
    session.add(row)
    session.add(SettingsEvent(organization_id=organization_id, version=1, actor_id=SYSTEM_ACTOR_ID,
                              actor_name=SYSTEM_ACTOR_NAME, settings_group=CREATED_GROUP, changes=[]))
    return row


def _known_fields(profile: AgentConfig) -> dict:
    """A stored profile regrouped, with only the fields the groups have: alembic 0025's rule, on SQLite."""
    try:
        stored = json.loads(profile.settings_json)
    except (TypeError, ValueError):
        stored = None
    if not isinstance(stored, dict):
        LOGGER.warning("org_settings.copy_failed organization_id=%s", profile.organization_id or "none")
        return {}
    grouped = {group: {name: stored[name] for name in model.model_fields if name in stored}
               for group, model in GROUPS.items()}
    return {group: values for group, values in grouped.items() if values}


def _seed(session: Session) -> None:
    profiles = session.exec(select(AgentConfig).where(AgentConfig.agent_key == PROFILE_AGENT_KEY)).all()
    have = set(session.exec(select(OrgSettingsRow.organization_id)).all())
    for profile in profiles:
        if profile.organization_id not in have:
            _created(session, profile.organization_id, _known_fields(profile))
            have.add(profile.organization_id)
        session.delete(profile)
    if None not in have:
        _created(session, None, from_profile(DEFAULT_PROFILE).model_dump(mode="json"))
    session.commit()


def ensure_null_row(session: Session) -> OrgSettingsRow:
    """The null row, after the startup seed: every `company_profile` agent-config row left (SQLite never runs 0025)
    is copied into its organization's row unless that row exists, and all of them are deleted; a missing null row is
    created from the default profile. Each new row is version 1 with a "created" event. It commits.

    Another process seeding at the same time wins the insert: this one rolls back and reads again. Where two null rows
    exist (SQLite does not hold NULLs unique) the oldest is the one.
    """
    for attempt in range(_ATTEMPTS):
        try:
            _seed(session)
            break
        except IntegrityError:
            session.rollback()
            if attempt == _ATTEMPTS - 1:
                raise
    return _null_rows(session)[0]
