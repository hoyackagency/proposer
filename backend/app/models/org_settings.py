"""The organization settings store (alembic 0025): one settings document per organization and its change log.

``org_settings`` holds one row per organization plus one row with no organization (the null row, what an install
without sign-in and every legacy reader uses). ``settings`` is the ``OrgSettings`` document (app/schemas/org_settings.py)
as JSON, grouped; ``version`` counts its writes. ``settings_event`` records each write, one event per
(organization_id, version), and is append-only: the listeners below refuse any ORM update or delete, and on Postgres
the trigger 0025 creates refuses one made in SQL. Postgres holds NULLs equal in both unique constraints, so there is
one null row; SQLite does not, and app.services.settings_store copes with a second one. ``organization_id`` has no
foreign key: the unit suite and a host dev server have no ``core``.
"""

from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import JSON, UniqueConstraint, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Column, Field, SQLModel

JSON_DOCUMENT = JSON().with_variant(JSONB(), "postgresql")


class SettingsEventImmutable(ValueError):
    """A settings event was to be changed or deleted: the log is append-only."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


class OrgSettingsRow(SQLModel, table=True):
    __tablename__ = "org_settings"
    __table_args__ = (
        UniqueConstraint("organization_id", name="uq_org_settings_organization_id", postgresql_nulls_not_distinct=True),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = None
    settings: dict[str, Any] = Field(sa_column=Column(JSON_DOCUMENT, nullable=False))
    version: int
    updated_by: str
    updated_at: datetime = Field(default_factory=_now)


class SettingsEvent(SQLModel, table=True):
    __tablename__ = "settings_event"
    __table_args__ = (
        UniqueConstraint("organization_id", "version", name="uq_settings_event_organization_version",
                         postgresql_nulls_not_distinct=True),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = Field(default=None, index=True)
    version: int
    actor_id: str
    actor_name: str
    at: datetime = Field(default_factory=_now)
    settings_group: str
    changes: list[Any] = Field(sa_column=Column(JSON_DOCUMENT, nullable=False))


@event.listens_for(SettingsEvent, "before_update")
def _settings_event_is_not_changed(mapper, connection, target) -> None:
    raise SettingsEventImmutable("settings_event is append-only; record a new event instead")


@event.listens_for(SettingsEvent, "before_delete")
def _settings_event_is_not_deleted(mapper, connection, target) -> None:
    raise SettingsEventImmutable("settings_event is append-only; events are never deleted")
