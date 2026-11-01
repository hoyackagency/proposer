"""Conch transcription integration: submissions, callback inbox, proposal sources and definition snapshots

Revision ID: 0009
Revises: 0008
Create Date: 2026-10-31

Four new tables and proposal.source_backed (false for every existing proposal, so legacy generation is unchanged).
conchsubmission.proposal_id is SET NULL on proposal delete while proposal_ref keeps the id as the tombstone; sources and
snapshots go with the proposal. downgrade drops the tables and the column (imported sources are not recoverable from
older code, which never read them).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0009'
down_revision: Union[str, Sequence[str], None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.add_column("proposal", sa.Column("source_backed", sa.Boolean(), nullable=False, server_default=sa.false()))

    op.create_table(
        "conchsubmission",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="SET NULL"), nullable=True),
        sa.Column("proposal_ref", sa.Uuid(), nullable=False),
        sa.Column("service_id", sa.String(), nullable=False),
        sa.Column("submission_key", sa.String(), nullable=False),
        sa.Column("filename", sa.String(), nullable=False),
        sa.Column("content_type", sa.String(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=True),
        sa.Column("language_hint", sa.String(), nullable=True),
        sa.Column("speaker_count_hint", sa.Integer(), nullable=True),
        sa.Column("spool_path", sa.String(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("job_id", sa.String(), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("remote_status", sa.String(), nullable=True),
        sa.Column("execution_state", sa.String(), nullable=True),
        sa.Column("approved_attempt", sa.Integer(), nullable=True),
        _ts("approved_at"),
        _ts("cancel_requested_at"),
        sa.Column("retry_from_attempt", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        _ts("created_at", nullable=False),
        _ts("updated_at", nullable=False),
        sa.UniqueConstraint("submission_key"),
        sa.UniqueConstraint("service_id", "job_id", name="uq_conchsubmission_service_job"),
    )
    op.create_index("ix_conchsubmission_proposal_id", "conchsubmission", ["proposal_id"])

    op.create_table(
        "concheventinbox",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("service_id", sa.String(), nullable=False),
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("payload_sha256", sa.String(), nullable=False),
        sa.Column("submission_id", sa.Uuid(), sa.ForeignKey("conchsubmission.id", ondelete="SET NULL"), nullable=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _ts("next_attempt_at"),
        sa.Column("lease_owner", sa.String(), nullable=True),
        _ts("lease_expires_at"),
        sa.Column("error", sa.String(), nullable=True),
        _ts("received_at", nullable=False),
        _ts("processed_at"),
        sa.UniqueConstraint("service_id", "event_id", name="uq_conchevent_service_event"),
    )
    op.create_index("ix_conchevent_state_next", "concheventinbox", ["state", "next_attempt_at"])

    op.create_table(
        "proposalsource",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("revision", sa.String(), nullable=False),
        sa.Column("bundle_json", sa.Text(), nullable=True),
        sa.Column("service_id", sa.String(), nullable=True),
        sa.Column("job_id", sa.String(), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=True),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("warnings_json", sa.String(), nullable=False, server_default="[]"),
        sa.Column("selected", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        _ts("reviewed_at"),
        sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("supersedes_id", sa.Uuid(), sa.ForeignKey("proposalsource.id", ondelete="SET NULL"), nullable=True),
        _ts("created_at", nullable=False),
        sa.UniqueConstraint("proposal_id", "service_id", "job_id", "revision", name="uq_proposalsource_revision"),
    )
    op.create_index("ix_proposalsource_proposal_id", "proposalsource", ["proposal_id"])

    op.create_table(
        "proposaldefinitionsnapshot",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("manifest_json", sa.Text(), nullable=False),
        sa.Column("definition_hash", sa.String(), nullable=False),
        sa.Column("agent_run_id", sa.Uuid(), sa.ForeignKey("agentrun.id", ondelete="SET NULL"), nullable=True),
        _ts("created_at", nullable=False),
    )
    op.create_index("ix_proposaldefinitionsnapshot_proposal_id", "proposaldefinitionsnapshot", ["proposal_id"])


def downgrade() -> None:
    op.drop_table("proposaldefinitionsnapshot")
    op.drop_table("proposalsource")
    op.drop_table("concheventinbox")
    op.drop_table("conchsubmission")
    with op.batch_alter_table("proposal") as batch:
        batch.drop_column("source_backed")
