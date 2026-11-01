"""Cover judge: candidate batches, who picked the cover, judgements and the judge cut-off

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-01

proposal_visual_candidate.batch_id groups the candidates one queue call queued (not backfilled: older rows keep NULL).
proposal_visual_slot.picked_by records who picked (owner | agent | judge); every existing pick becomes the owner's, so
the judge never replaces it. proposal_visual_slot.owner_reset_at is the owner's last own action (the retry budget's
start). proposal_visual_judgement holds one verdict per batch and goes with its proposal. cover_judge_state's single
row (id 1) records this migration's run time: only proposals created at or after it are judged. downgrade drops the
tables and the columns.
"""
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0010'
down_revision: Union[str, Sequence[str], None] = '0009'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.add_column("proposal_visual_candidate", sa.Column("batch_id", sa.Uuid(), nullable=True))
    op.create_index("ix_proposal_visual_candidate_batch_id", "proposal_visual_candidate", ["batch_id"])
    op.add_column("proposal_visual_slot", sa.Column("picked_by", sa.String(), nullable=True))
    op.add_column("proposal_visual_slot", _ts("owner_reset_at"))
    op.execute("UPDATE proposal_visual_slot SET picked_by = 'owner' WHERE approved_candidate_id IS NOT NULL")

    op.create_table(
        "proposal_visual_judgement",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("slot", sa.String(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("candidate_ids_json", sa.String(), nullable=False),
        sa.Column("index", sa.Integer(), nullable=True),
        sa.Column("candidate_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("revised_scene", sa.String(), nullable=True),
        sa.Column("retry_number", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("profile", sa.String(), nullable=True),
        sa.Column("model", sa.String(), nullable=True),
        sa.Column("lease_owner", sa.String(), nullable=True),
        _ts("lease_expires_at"),
        _ts("created_at", nullable=False),
        _ts("finished_at"),
        sa.UniqueConstraint("batch_id"),
    )
    op.create_index("ix_proposal_visual_judgement_proposal_id", "proposal_visual_judgement", ["proposal_id"])
    op.create_index("ix_proposal_visual_judgement_status", "proposal_visual_judgement", ["status"])

    state = op.create_table(
        "cover_judge_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        _ts("since_at", nullable=False),
    )
    op.bulk_insert(state, [{"id": 1, "since_at": datetime.now(timezone.utc)}])


def downgrade() -> None:
    op.drop_table("cover_judge_state")
    op.drop_table("proposal_visual_judgement")
    with op.batch_alter_table("proposal_visual_slot") as batch:
        batch.drop_column("owner_reset_at")
        batch.drop_column("picked_by")
    op.drop_index("ix_proposal_visual_candidate_batch_id", table_name="proposal_visual_candidate")
    with op.batch_alter_table("proposal_visual_candidate") as batch:
        batch.drop_column("batch_id")
