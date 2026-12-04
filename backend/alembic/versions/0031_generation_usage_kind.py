"""generation_usage.kind: what kind of generation a row records, and the indexes the per-proposal counts read

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-04

'write' is a full proposal write (what the older monthly limit counts); 'section' is a section regeneration. A CHECK
constraint holds the column to those two values. Rows written before this revision are all writes, which is the
column's default.

ix_generation_usage_written_proposal_created (written_proposal_id, created_at) serves the per-proposal reads: whether a
proposal has started, its revisions, and whether its earliest row falls before the month asked about.

Downgrade deletes the 'section' rows before it drops the column: code from before this revision has no kind and would
read every remaining row as a full write.
"""
import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

INDEX = "ix_generation_usage_written_proposal_created"
CHECK = "ck_generation_usage_kind"


def upgrade() -> None:
    op.add_column("generation_usage", sa.Column("kind", sa.Text(), nullable=False, server_default="write"))
    with op.batch_alter_table("generation_usage") as batch:  # SQLite adds a constraint by copying the table
        batch.create_check_constraint(CHECK, "kind IN ('write', 'section')")
    op.create_index(INDEX, "generation_usage", ["written_proposal_id", "created_at"])


def downgrade() -> None:
    op.execute("DELETE FROM generation_usage WHERE kind = 'section'")
    op.drop_index(INDEX, table_name="generation_usage")
    with op.batch_alter_table("generation_usage") as batch:
        batch.drop_constraint(CHECK, type_="check")
        batch.drop_column("kind")
