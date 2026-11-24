"""the identity, contract and document-defaults settings groups are added to every stored row

Revision ID: 0028
Revises: 0027
Create Date: 2026-11-23

Every org_settings document gains the identity group's full shape, the contract group and the document-defaults
group (Unified Settings step 6). No schema changes.

The revision cannot ask core for an organization's kind (auth.organization_kind uses its own connection), so it
classifies a row by what step 3 stored: the null row and an organization row whose identity.prepared_by is
"Brandon Cross" (the internal copy ensure_org_row made) take the Hoyack seed; every other organization row ("Proposal
team", no identity group, an owner-edited name) takes the neutral blanks of a client or partner organization, so a
client never prints Hoyack. The identity values are deep-merged into the stored identity (stored keys win; a missing
prepared_by is "Brandon Cross" on the null row and "Proposal team" on an organization row); the contract group and
the document defaults are added whole when missing. These are frozen copies of app.services.org_settings_seed
(seed_identity, seed_contract, seed_document_defaults, neutral_identity, neutral_contract); the revision does not
import the app (as 0008 and 0027). Each changed row's version goes up by one, with one settings_event by the system
whose settings_group is "settings_upgrade" (it spans three groups) and which lists every added field as
{group}.{field} with old null. A row that already holds every key is left alone, so running it again changes nothing.
The writer, commercial and internal pricing groups are untouched.

downgrade removes the keys this revision adds: every identity key but prepared_by, the contract group and the
document defaults, with one more version and system event for each changed row.
"""
import copy
import uuid
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "0028"
down_revision: Union[str, Sequence[str], None] = "0027"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_DOCUMENT = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
SYSTEM = "system"
UPGRADE_GROUP = "settings_upgrade"
SEED_PREPARED_BY = "Brandon Cross"
NEUTRAL_PREPARED_BY = "Proposal team"

SEED_COLORS = {"primary": "#0F1B3D", "accent": "#4465FB", "highlight": "#F76A0C"}
SEED_IDENTITY = {
    "prepared_by": SEED_PREPARED_BY,
    "legal_name": "Hoyack, LLC",
    "address_lines": ["118 Broadway", "Suite 221", "San Antonio, Texas 78205"],
    "website": "www.hoyack.com",
    "footer": "Hoyack, LLC · Confidential",
    "logo_light": None,
    "logo_dark": None,
    "colors": SEED_COLORS,
    "signature": {
        "name": SEED_PREPARED_BY, "title": "CEO, Hoyack LLC", "email": "brandon@hoyack.com",
        "phones": [{"number": "(210)639-8324", "label": "Cell"}, {"number": "(512) 967-3270", "label": "Office"}],
        "scheduling_url": "https://calendly.com/hoyack",
    },
    "signature_history": [],
    "address_history": [],
}
SEED_CONTRACT = {
    "default_msa_template": "MSA-2026.md",
    "msa_field_defaults": {
        "governing_law_state": "Texas", "forum_location": "Bexar County, Texas", "initial_term_months": 12,
        "renewal_term_months": 12, "termination_notice_days": 30, "transition_assistance_days": 30,
        "strategic_extension_months": 6, "material_transition_percent": 25, "project_manager": SEED_PREPARED_BY,
    },
}
SEED_DOCUMENT_DEFAULTS = {
    "proposal_template": "default", "document_profile": "general", "bidding_methodology": "sfp",
    "pricing_method": "auto", "upwork_safe": False, "include_charts": True, "include_glance": True,
    "include_visuals": True, "hide_scope_limitations": False, "source_backed": False,
}
# A client or partner organization: blanks it fills in, the seed palette; prepared_by is the row's own (or the
# neutral name when it has none).
NEUTRAL_IDENTITY = {
    "legal_name": "", "address_lines": [], "website": None, "footer": "", "logo_light": None, "logo_dark": None,
    "colors": SEED_COLORS, "signature": None, "signature_history": [], "address_history": [],
}
NEUTRAL_CONTRACT = {
    "default_msa_template": "none",
    "msa_field_defaults": {**SEED_CONTRACT["msa_field_defaults"],
                           "governing_law_state": "", "forum_location": "", "project_manager": ""},
}
ADDED_GROUPS = ("contract", "document_defaults")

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


def _rows(bind):
    return bind.execute(sa.select(org_settings.c.id, org_settings.c.organization_id, org_settings.c.settings,
                                  org_settings.c.version)).fetchall()


def _save(bind, row_id, organization_id, settings: dict, version: int, changes: list[dict], now) -> None:
    bind.execute(org_settings.update().where(org_settings.c.id == row_id).values(
        settings=settings, version=version, updated_by=SYSTEM, updated_at=now))
    bind.execute(settings_event.insert().values(
        id=uuid.uuid4(), organization_id=organization_id, version=version, actor_id=SYSTEM, actor_name="System",
        at=now, settings_group=UPGRADE_GROUP, changes=changes))


def _is_internal(organization_id, identity: dict) -> bool:
    """The null row, or the internal copy ensure_org_row made (it carries the seed's prepared_by)."""
    return organization_id is None or identity.get("prepared_by") == SEED_PREPARED_BY


def _merge(stored: dict, values: dict, group: str, changes: list[dict]) -> dict:
    """`values` deep-merged under `stored` (stored keys win), recording each added field in `changes`."""
    merged = dict(stored)
    for name, value in values.items():
        if name not in merged:
            merged[name] = copy.deepcopy(value)
            changes.append({"field": f"{group}.{name}", "old": None, "new": merged[name]})
        elif isinstance(merged[name], dict) and isinstance(value, dict):
            inner = {**copy.deepcopy(value), **merged[name]}
            if inner != merged[name]:
                changes.append({"field": f"{group}.{name}", "old": merged[name], "new": inner})
                merged[name] = inner
    return merged


def upgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(timezone.utc)
    for row_id, organization_id, settings, version in _rows(bind):
        settings = dict(settings or {})
        identity = settings.get("identity") if isinstance(settings.get("identity"), dict) else {}
        internal = _is_internal(organization_id, identity)
        if internal:
            identity_values, contract = SEED_IDENTITY, SEED_CONTRACT
        else:
            identity_values = {"prepared_by": NEUTRAL_PREPARED_BY, **NEUTRAL_IDENTITY}
            contract = NEUTRAL_CONTRACT
        changes: list[dict] = []
        settings["identity"] = _merge(identity, identity_values, "identity", changes)
        for group, values in (("contract", contract), ("document_defaults", SEED_DOCUMENT_DEFAULTS)):
            if not isinstance(settings.get(group), dict):
                settings[group] = copy.deepcopy(values)
                changes += [{"field": f"{group}.{name}", "old": None, "new": value}
                            for name, value in settings[group].items()]
        if changes:
            _save(bind, row_id, organization_id, settings, version + 1, changes, now)


def downgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(timezone.utc)
    for row_id, organization_id, settings, version in _rows(bind):
        settings = dict(settings or {})
        changes: list[dict] = []
        identity = settings.get("identity")
        if isinstance(identity, dict):
            kept = {name: value for name, value in identity.items() if name not in NEUTRAL_IDENTITY}
            changes += [{"field": f"identity.{name}", "old": value, "new": None}
                        for name, value in identity.items() if name in NEUTRAL_IDENTITY]
            settings["identity"] = kept
        for group in ADDED_GROUPS:
            if group in settings:
                old = settings.pop(group)
                values = old.items() if isinstance(old, dict) else [(None, old)]
                changes += [{"field": f"{group}.{name}" if name else group, "old": value, "new": None}
                            for name, value in values]
        if changes:
            _save(bind, row_id, organization_id, settings, version + 1, changes, now)
