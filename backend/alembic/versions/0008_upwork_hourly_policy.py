"""the Upwork payment policy names weekly hourly billing

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-30

Time-and-materials work on an Upwork-safe proposal is now billed weekly through an Upwork hourly contract (payment
terms type upwork_hourly) instead of milestone escrow. The stored company profile carries its own copy of the policy
sentence, so the exact previous sentence is replaced; a profile whose policies were edited by hand keeps them. No
schema change.
"""
import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD = "When the proposal is Upwork-safe, all payments run through Upwork milestone escrow; never ask for payment outside Upwork."
NEW = (
    "When the proposal is Upwork-safe, all payments run through Upwork: time-and-materials work is billed weekly through an "
    "Upwork hourly contract with no advance and no escrow, and fixed-price work is funded per milestone in Upwork milestone "
    "escrow; never ask for payment outside Upwork."
)


def _swap(before: str, after: str) -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, settings_json FROM agentconfig WHERE agent_key = 'company_profile'")).fetchall()
    for row_id, settings in rows:
        try:
            data = json.loads(settings)
        except (TypeError, ValueError):
            continue
        policies = data.get("policies") if isinstance(data, dict) else None
        if not isinstance(policies, list) or before not in policies:
            continue
        data["policies"] = [after if policy == before else policy for policy in policies]
        bind.execute(sa.text("UPDATE agentconfig SET settings_json = :settings WHERE id = :id"),
                     {"settings": json.dumps(data, indent=2), "id": row_id})


def upgrade() -> None:
    _swap(OLD, NEW)


def downgrade() -> None:
    _swap(NEW, OLD)
