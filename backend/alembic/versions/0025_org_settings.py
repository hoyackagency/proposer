"""the organization settings store: org_settings and settings_event; every company profile row is copied into it

Revision ID: 0025
Revises: 0024
Create Date: 2026-11-22

org_settings holds one settings document per organization and one with no organization (the null row); Postgres holds
NULLs equal in its unique constraint, so there is one null row. settings_event records each version of a document,
one event per (organization_id, version), and is append-only: a trigger refuses any UPDATE or DELETE on it (TRUNCATE
does not fire it).

Every `company_profile` row of agentconfig (one per organization since 0023, NULL for the null row) is copied into
the org_settings row of its organization at version 1, with one "created" event by the system. Only the profile
fields listed in GROUP_FIELDS are copied, each into its group; a key the profile no longer has is dropped and a
missing one is left to the model's default, so every value reads as it did. A row that is not a JSON object is
copied as {} and logged (org_settings.copy_failed). The agentconfig rows are then deleted.

downgrade puts a `company_profile` agentconfig row back, flattened from the groups, for every org_settings row whose
organization has none, then drops the trigger, its function and both tables.

Self-contained: the grouping is frozen here and no app code is imported (as 0008).
"""
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "0025"
down_revision: Union[str, Sequence[str], None] = "0024"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOGGER = logging.getLogger("alembic.runtime.migration")

GROUP_FIELDS = {
    "commercial": ("default_support_annual_percent", "default_payment_terms"),
    "internal_pricing": ("upwork_fee_percent", "rate_floor", "labor_cost_rates"),
    "identity": ("prepared_by",),
    "writer": ("policies", "past_performance", "check_severities"),
}
JSON_DOCUMENT = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
SYSTEM = "system"

org_settings = sa.table(
    "org_settings",
    sa.column("id", sa.Uuid()), sa.column("organization_id", sa.Uuid()), sa.column("settings", JSON_DOCUMENT),
    sa.column("version", sa.Integer()), sa.column("updated_by", sa.String()),
    sa.column("updated_at", sa.DateTime(timezone=True)),
)
settings_event = sa.table(
    "settings_event",
    sa.column("id", sa.Uuid()), sa.column("organization_id", sa.Uuid()), sa.column("version", sa.Integer()),
    sa.column("actor_id", sa.String()), sa.column("actor_name", sa.String()),
    sa.column("at", sa.DateTime(timezone=True)), sa.column("settings_group", sa.String()),
    sa.column("changes", JSON_DOCUMENT),
)
agentconfig = sa.table(
    "agentconfig",
    sa.column("id", sa.Uuid()), sa.column("name", sa.String()), sa.column("agent_key", sa.String()),
    sa.column("organization_id", sa.Uuid()), sa.column("description", sa.String()),
    sa.column("settings_json", sa.String()), sa.column("is_active", sa.Boolean()),
    sa.column("created_at", sa.DateTime(timezone=True)), sa.column("updated_at", sa.DateTime(timezone=True)),
)


def _grouped(stored: dict) -> dict:
    """The groups and keys present in a stored profile; anything else is dropped."""
    grouped = {group: {name: stored[name] for name in fields if name in stored} for group, fields in GROUP_FIELDS.items()}
    return {group: values for group, values in grouped.items() if values}


def _parsed(organization_id, settings_json) -> dict:
    try:
        stored = json.loads(settings_json)
    except (TypeError, ValueError):
        stored = None
    if not isinstance(stored, dict):
        LOGGER.warning("org_settings.copy_failed organization_id=%s", organization_id or "none")
        return {}
    return stored


def upgrade() -> None:
    op.create_table(
        "org_settings",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("settings", JSON_DOCUMENT, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.String(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", name="uq_org_settings_organization_id",
                            postgresql_nulls_not_distinct=True),
    )
    op.create_table(
        "settings_event",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("actor_name", sa.String(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settings_group", sa.String(), nullable=False),
        sa.Column("changes", JSON_DOCUMENT, nullable=False),
        sa.UniqueConstraint("organization_id", "version", name="uq_settings_event_organization_version",
                            postgresql_nulls_not_distinct=True),
    )
    op.create_index("ix_settings_event_organization_id", "settings_event", ["organization_id"])
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            "CREATE FUNCTION settings_event_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN RAISE EXCEPTION 'settings_event is append-only'; END $$"
        )
        op.execute(
            "CREATE TRIGGER settings_event_immutable BEFORE UPDATE OR DELETE ON settings_event "
            "FOR EACH ROW EXECUTE FUNCTION settings_event_immutable()"
        )

    rows = bind.execute(sa.text(
        "SELECT organization_id, settings_json FROM agentconfig WHERE agent_key = 'company_profile'")).fetchall()
    now = datetime.now(timezone.utc)
    for organization_id, settings_json in rows:
        bind.execute(org_settings.insert().values(
            id=uuid.uuid4(), organization_id=organization_id, settings=_grouped(_parsed(organization_id, settings_json)),
            version=1, updated_by=SYSTEM, updated_at=now,
        ))
        bind.execute(settings_event.insert().values(
            id=uuid.uuid4(), organization_id=organization_id, version=1, actor_id=SYSTEM, actor_name="System", at=now,
            settings_group="created", changes=[],
        ))
    bind.execute(sa.text("DELETE FROM agentconfig WHERE agent_key = 'company_profile'"))


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT s.organization_id, s.settings FROM org_settings s WHERE NOT EXISTS ("
        "SELECT 1 FROM agentconfig a WHERE a.agent_key = 'company_profile' "
        "AND a.organization_id IS NOT DISTINCT FROM s.organization_id)"
    ).columns(sa.column("organization_id", sa.Uuid()), sa.column("settings", JSON_DOCUMENT))).fetchall()
    now = datetime.now(timezone.utc)
    for organization_id, settings in rows:
        flat: dict = {}
        for group in GROUP_FIELDS:
            values = (settings or {}).get(group)
            if isinstance(values, dict):
                flat.update(values)
        bind.execute(agentconfig.insert().values(
            id=uuid.uuid4(), name="Company profile", agent_key="company_profile", organization_id=organization_id,
            description="Policies, past performance and defaults.", settings_json=json.dumps(flat, indent=2),
            is_active=True, created_at=now, updated_at=now,
        ))
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS settings_event_immutable ON settings_event")
        op.execute("DROP FUNCTION IF EXISTS settings_event_immutable()")
    op.drop_index("ix_settings_event_organization_id", table_name="settings_event")
    op.drop_table("settings_event")
    op.drop_table("org_settings")
