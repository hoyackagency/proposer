"""proposal.defaults_snapshot: the organization defaults a proposal was written with (settings step 4)

Revision ID: 0026
Revises: 0025
Create Date: 2026-11-23

proposal gains defaults_snapshot, a jsonb DefaultsSnapshot (app/schemas/defaults_snapshot.py): the payment terms,
quote terms and MSA field defaults of its organization, and the org_settings version they were read from. The column
is nullable and rows that exist stay null; `python -m scripts.defaults_snapshot_backfill` fills them. No data changes
here. downgrade drops the column.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "0026"
down_revision: Union[str, Sequence[str], None] = "0025"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("proposal", sa.Column("defaults_snapshot", postgresql.JSONB(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("proposal", "defaults_snapshot")
