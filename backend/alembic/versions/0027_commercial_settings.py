"""the commercial settings group takes its final shape; client.billing_rate nullable; proposal.valid_until

Revision ID: 0027
Revises: 0026
Create Date: 2026-11-23

client.billing_rate becomes nullable (a client with no rate follows the organization default billing rate) and
proposal gains valid_until, a nullable date. No existing value changes: every client keeps its rate.

Every org_settings document is rewritten into the final commercial group (Unified Settings step 5). The group's
default_payment_terms is removed; its advance and due days become payment_terms.hourly (20 and none when it was
unset), whatever its type. The group gains the fixed-price terms (deposit 20, net 30), the subscription terms (net
15), the default billing rate (125), the weekly pace (15) and the short-bid cutoff (10000), the maximum pace (40),
the quote defaults (12 months, renew, labor only) and no validity. A document without a support percent gets 15.0,
the value it read as. The pace and the cutoff are read from the active proposal_writer agent config of the row's
organization (for the null row, the config with no organization) when they are usable numbers there: a pace above 0
and at most 40, a cutoff of 0 or more. These are frozen copies of app.services.org_settings_seed; the revision does
not import the app (as 0008). Each rewritten row's version goes up by one, with one settings_event by the system
for the commercial group that lists every added field and the removed default_payment_terms with its old value.
A row whose commercial group already has payment_terms is left alone, so running it again changes nothing.

downgrade puts every row's commercial group back in step 3's shape: default_payment_terms is rebuilt as
deposit_monthly from the hourly terms (none when they are the seed's 20 and none), the other added fields are
removed, and each row gets one more version and system event. valid_until is dropped and every client with no rate
is given 125 before billing_rate is NOT NULL again.
"""
import json
import math
import uuid
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "0027"
down_revision: Union[str, Sequence[str], None] = "0026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_DOCUMENT = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
SYSTEM = "system"
GROUP = "commercial"

SEED_HOURLY = {"advance_percent": 20, "net_days": None}
SEED_SUPPORT = 15.0
SEED_PACE = 15
SEED_MAX_PACE = 40
SEED_CUTOFF = 10000
SEED_FIELDS = {
    "default_billing_rate": 125,
    "max_pace_hours": SEED_MAX_PACE,
    "quote_defaults": {"term_months": 12, "renewal": "renew", "deposit_basis": "labor_only", "deposit_period": None},
    "validity_days": None,
}
FIXED_PRICE = {"deposit_percent": 20, "net_days": 30}
SUBSCRIPTION = {"net_days": 15}
ADDED = ("default_billing_rate", "payment_terms", "weekly_pace_hours", "max_pace_hours", "short_bid_budget_max",
         "quote_defaults", "validity_days")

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


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _writer_settings(bind, organization_id) -> dict:
    """The newest active proposal_writer config of the organization (None: the one with no organization), as a dict."""
    stored = bind.execute(sa.text(
        "SELECT settings_json FROM agentconfig WHERE agent_key = 'proposal_writer' AND is_active "
        "AND organization_id IS NOT DISTINCT FROM :organization_id ORDER BY updated_at DESC LIMIT 1"
    ).bindparams(sa.bindparam("organization_id", type_=sa.Uuid())), {"organization_id": organization_id}).scalar()
    try:
        parsed = json.loads(stored or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _rows(bind):
    return bind.execute(sa.select(org_settings.c.id, org_settings.c.organization_id, org_settings.c.settings,
                                  org_settings.c.version)).fetchall()


def _save(bind, row_id, organization_id, settings: dict, version: int, changes: list[dict], now) -> None:
    bind.execute(org_settings.update().where(org_settings.c.id == row_id).values(
        settings=settings, version=version, updated_by=SYSTEM, updated_at=now))
    bind.execute(settings_event.insert().values(
        id=uuid.uuid4(), organization_id=organization_id, version=version, actor_id=SYSTEM, actor_name="System",
        at=now, settings_group=GROUP, changes=changes))


def _hourly(old_terms) -> dict:
    """The advance and due days of a step 3 default_payment_terms, of any type; the seed's when it is unset."""
    if not isinstance(old_terms, dict):
        return dict(SEED_HOURLY)
    return {"advance_percent": old_terms.get("advance_percent", SEED_HOURLY["advance_percent"]),
            "net_days": old_terms.get("net_days")}


def upgrade() -> None:
    op.alter_column("client", "billing_rate", existing_type=sa.Float(), nullable=True)
    op.add_column("proposal", sa.Column("valid_until", sa.Date(), nullable=True))
    bind = op.get_bind()
    now = datetime.now(timezone.utc)
    for row_id, organization_id, settings, version in _rows(bind):
        settings = dict(settings or {})
        old = settings.get(GROUP) if isinstance(settings.get(GROUP), dict) else {}
        if "payment_terms" in old:
            continue
        commercial = dict(old)
        changes: list[dict] = []
        old_terms = commercial.pop("default_payment_terms", None)
        if "default_support_annual_percent" not in commercial:
            commercial["default_support_annual_percent"] = SEED_SUPPORT
            changes.append({"field": f"{GROUP}.default_support_annual_percent", "old": None, "new": SEED_SUPPORT})
        writer = _writer_settings(bind, organization_id)
        pace, cutoff = _number(writer.get("default_weekly_hours")), _number(writer.get("short_bid_budget_max"))
        commercial.update(SEED_FIELDS)
        commercial["payment_terms"] = {"hourly": _hourly(old_terms), "fixed_price": dict(FIXED_PRICE),
                                       "subscription": dict(SUBSCRIPTION)}
        commercial["weekly_pace_hours"] = pace if pace is not None and 0 < pace <= SEED_MAX_PACE else SEED_PACE
        commercial["short_bid_budget_max"] = cutoff if cutoff is not None and cutoff >= 0 else SEED_CUTOFF
        changes += [{"field": f"{GROUP}.{name}", "old": None, "new": commercial[name]} for name in ADDED]
        changes.append({"field": f"{GROUP}.default_payment_terms", "old": old_terms, "new": None})
        settings[GROUP] = commercial
        _save(bind, row_id, organization_id, settings, version + 1, changes, now)


def downgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(timezone.utc)
    for row_id, organization_id, settings, version in _rows(bind):
        settings = dict(settings or {})
        current = settings.get(GROUP)
        if not isinstance(current, dict) or "payment_terms" not in current:
            continue
        hourly = (current.get("payment_terms") or {}).get("hourly") or dict(SEED_HOURLY)
        terms = None if hourly == SEED_HOURLY else {
            "type": "deposit_monthly", "advance_percent": hourly.get("advance_percent", 20),
            "net_days": hourly.get("net_days")}
        commercial = {"default_support_annual_percent": current.get("default_support_annual_percent"),
                      "default_payment_terms": terms}
        changes = [{"field": f"{GROUP}.{name}", "old": current.get(name), "new": None} for name in ADDED]
        changes.append({"field": f"{GROUP}.default_payment_terms", "old": None, "new": terms})
        settings[GROUP] = commercial
        _save(bind, row_id, organization_id, settings, version + 1, changes, now)
    op.drop_column("proposal", "valid_until")
    op.execute("UPDATE client SET billing_rate = 125 WHERE billing_rate IS NULL")
    op.alter_column("client", "billing_rate", existing_type=sa.Float(), nullable=False)
