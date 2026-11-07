"""Background write jobs (spec B1)

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-07

write_job is one write queued to run in the background: the route's payload, its status (queued, running, completed,
failed), the writer run it produced and a redacted error. It goes with its proposal. A partial unique index allows at
most one queued or running job per proposal. downgrade drops the table.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0013'
down_revision: Union[str, Sequence[str], None] = '0012'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIVE = sa.text("status IN ('queued', 'running')")


def upgrade() -> None:
    op.create_table(
        "write_job",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("agent_run_id", sa.Uuid(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_write_job_proposal_id", "write_job", ["proposal_id"])
    op.create_index("ix_write_job_status", "write_job", ["status"])
    op.create_index("uq_write_job_active_proposal", "write_job", ["proposal_id"], unique=True,
                    postgresql_where=ACTIVE, sqlite_where=ACTIVE)


def downgrade() -> None:
    op.drop_index("uq_write_job_active_proposal", table_name="write_job")
    op.drop_index("ix_write_job_status", table_name="write_job")
    op.drop_index("ix_write_job_proposal_id", table_name="write_job")
    op.drop_table("write_job")
