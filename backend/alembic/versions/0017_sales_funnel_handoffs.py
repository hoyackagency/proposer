"""Signed Sales-Funnel-Hub discovery handoffs.

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-15
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: Union[str, Sequence[str], None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sales_funnel_handoff",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("submission_revision", sa.Integer(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("write_job_id", sa.Uuid(), nullable=False),
        sa.Column("brief_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["proposal_id"], ["proposal.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["write_job_id"], ["write_job.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("proposal_id"),
        sa.UniqueConstraint("write_job_id"),
        sa.UniqueConstraint("source_id", "submission_revision", name="uq_sales_funnel_handoff_revision"),
    )
    op.create_index(
        "ix_sales_funnel_handoff_idempotency_key", "sales_funnel_handoff", ["idempotency_key"], unique=True
    )
    op.create_index("ix_sales_funnel_handoff_source_id", "sales_funnel_handoff", ["source_id"])


def downgrade() -> None:
    op.drop_index("ix_sales_funnel_handoff_source_id", table_name="sales_funnel_handoff")
    op.drop_index("ix_sales_funnel_handoff_idempotency_key", table_name="sales_funnel_handoff")
    op.drop_table("sales_funnel_handoff")
