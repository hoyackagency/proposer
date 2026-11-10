"""Immutable sensitivity comparisons (Phase 3)

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-09

Each comparison owns one materialized scenario run and records the base/scenario payload hashes plus the typed driver
and separately unit-ed delta payload. A scenario run belongs to at most one comparison. downgrade drops the table.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0014"
down_revision: Union[str, Sequence[str], None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "estimate_comparison",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("base_run_id", sa.Uuid(), sa.ForeignKey("engine_run.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scenario_run_id", sa.Uuid(), sa.ForeignKey("engine_run.id", ondelete="CASCADE"), nullable=False,
                  unique=True),
        sa.Column("row_id", sa.String(), nullable=False),
        sa.Column("driver_json", sa.Text(), nullable=False),
        sa.Column("delta_json", sa.Text(), nullable=False),
        sa.Column("driver_sha256", sa.String(), nullable=False),
        sa.Column("delta_sha256", sa.String(), nullable=False),
        sa.Column("base_run_sha256", sa.String(), nullable=False),
        sa.Column("scenario_run_sha256", sa.String(), nullable=False),
        sa.Column("channel", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_estimate_comparison_proposal_id", "estimate_comparison", ["proposal_id"])
    op.create_index("ix_estimate_comparison_base_run_id", "estimate_comparison", ["base_run_id"])


def downgrade() -> None:
    op.drop_index("ix_estimate_comparison_base_run_id", table_name="estimate_comparison")
    op.drop_index("ix_estimate_comparison_proposal_id", table_name="estimate_comparison")
    op.drop_table("estimate_comparison")
