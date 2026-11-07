"""Independent estimate checks and their reconciliations (MET-07)

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-06

estimate_check is one separately authored check of a run's estimate (its package, the divergence from the run's P50 and
what it shared with the primary estimate). estimate_check_reconciliation is the owner's recorded answer to a divergence.
Both are append-only and go with their proposal (checks also with their run). downgrade drops both tables.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0012'
down_revision: Union[str, Sequence[str], None] = '0011'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "estimate_check",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("engine_run.id", ondelete="CASCADE"), nullable=False),
        sa.Column("method", sa.String(), nullable=False),
        sa.Column("author", sa.String(), nullable=False),
        sa.Column("authored_independently", sa.Boolean(), nullable=False),
        sa.Column("shared_inputs_json", sa.String(), nullable=False),
        sa.Column("independence", sa.String(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("payload_sha256", sa.String(), nullable=False),
        sa.Column("total_hours", sa.String(), nullable=False),
        sa.Column("primary_p50_hours", sa.String(), nullable=False),
        sa.Column("divergence", sa.String(), nullable=False),
        sa.Column("threshold", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("channel", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_estimate_check_proposal_id", "estimate_check", ["proposal_id"])
    op.create_index("ix_estimate_check_run_id", "estimate_check", ["run_id"])

    op.create_table(
        "estimate_check_reconciliation",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("check_id", sa.Uuid(), sa.ForeignKey("estimate_check.id", ondelete="CASCADE"), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("channel", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_estimate_check_reconciliation_check_id", "estimate_check_reconciliation", ["check_id"])


def downgrade() -> None:
    op.drop_index("ix_estimate_check_reconciliation_check_id", table_name="estimate_check_reconciliation")
    op.drop_table("estimate_check_reconciliation")
    op.drop_index("ix_estimate_check_run_id", table_name="estimate_check")
    op.drop_index("ix_estimate_check_proposal_id", table_name="estimate_check")
    op.drop_table("estimate_check")
