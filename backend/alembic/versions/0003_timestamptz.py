"""timestamptz: the 17 naive timestamp columns become timestamp with time zone

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-21

The May 2026 SQLite to Postgres copy created these columns without a time zone; the models declare them aware.
The stored values are UTC, so the cast reads them as UTC. Only columns that are naive at run time are converted: a
database the previous release built fresh with create_all already has aware columns, and casting an aware column
AT TIME ZONE 'UTC' would shift its values.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0003'
down_revision: Union[str, Sequence[str], None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = (
    ("agentconfig", "created_at"), ("agentconfig", "updated_at"), ("agentrun", "completed_at"),
    ("agentrun", "created_at"), ("campaign", "created_at"), ("campaign", "updated_at"), ("client", "created_at"),
    ("client", "updated_at"), ("crossexamination", "created_at"), ("generateddocument", "created_at"),
    ("painchainanalysis", "created_at"), ("pricingmodel", "created_at"), ("pricingmodel", "updated_at"),
    ("proposal", "created_at"), ("proposal", "updated_at"), ("qarecord", "created_at"), ("transcript", "created_at"),
)


def _convert(from_aware: bool) -> None:
    bind = op.get_bind()
    for table, column in COLUMNS:
        current = next(c["type"] for c in sa.inspect(bind).get_columns(table) if c["name"] == column)
        if bool(getattr(current, "timezone", False)) != from_aware:
            continue
        op.alter_column(table, column, type_=sa.DateTime(timezone=not from_aware),
                        existing_type=sa.DateTime(timezone=from_aware),
                        postgresql_using=f"{column} AT TIME ZONE 'UTC'")


def upgrade() -> None:
    _convert(from_aware=False)


def downgrade() -> None:
    _convert(from_aware=True)
