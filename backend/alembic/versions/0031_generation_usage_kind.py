"""generation_usage.kind: what kind of generation a row records

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-04

'write' is a full proposal write (what the monthly limit counts); 'section' is a section regeneration. Rows written
before this revision are all writes, which is the column's default.
"""
import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("generation_usage", sa.Column("kind", sa.Text(), nullable=False, server_default="write"))


def downgrade() -> None:
    op.drop_column("generation_usage", "kind")
