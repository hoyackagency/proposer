"""Estimation evidence: baselines, artifacts, run traces, audit events and the replayable engine_run columns

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-03

estimate_baseline is the reviewed, versioned statement of what is estimated (frozen baselines are immutable).
estimation_artifact is content-addressed bytes keyed by sha256. engine_run_trace holds one run's node trace and goes
with its run. estimate_audit_event is the append-only action log. engine_run gains baseline_id, schema_version,
inputs_sha256, outputs_sha256, artifacts_json, artifacts_sha256 and legacy_evidence_status; server defaults fill every existing run as
schema_version 1 / legacy_evidence_status 'not_assessed', so older runs stay readable and are never claimed as
replayable. downgrade drops the columns, then the tables.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0011'
down_revision: Union[str, Sequence[str], None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "estimate_baseline",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("purpose", sa.String(), nullable=False),
        sa.Column("maturity", sa.String(), nullable=False),
        sa.Column("validity_conditions", sa.String(), nullable=False),
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("boundary", sa.String(), nullable=False),
        sa.Column("exclusions_json", sa.String(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("definition_snapshot_id", sa.Uuid(),
                  sa.ForeignKey("proposaldefinitionsnapshot.id", ondelete="SET NULL"), nullable=True),
        sa.Column("definition_hash", sa.String(), nullable=False),
        sa.Column("requirements_json", sa.Text(), nullable=False),
        sa.Column("requirements_sha256", sa.String(), nullable=False),
        sa.Column("canonical_sha256", sa.String(), nullable=True),
        sa.Column("supersedes_id", sa.Uuid(), sa.ForeignKey("estimate_baseline.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        _ts("created_at", nullable=False),
        _ts("frozen_at"),
        sa.UniqueConstraint("proposal_id", "revision", name="uq_estimate_baseline_revision"),
    )
    op.create_index("ix_estimate_baseline_proposal_id", "estimate_baseline", ["proposal_id"])

    op.create_table(
        "estimation_artifact",
        sa.Column("sha256", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        _ts("created_at", nullable=False),
    )

    op.create_table(
        "engine_run_trace",
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("engine_run.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("nodes_json", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("node_count", sa.Integer(), nullable=False),
    )

    op.create_table(
        "estimate_audit_event",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity", sa.String(), nullable=False),
        sa.Column("entity_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("channel", sa.String(), nullable=False),
        sa.Column("actor_verified", sa.Boolean(), nullable=False),
        sa.Column("detail_json", sa.String(), nullable=False),
        _ts("created_at", nullable=False),
    )
    op.create_index("ix_estimate_audit_event_proposal_id", "estimate_audit_event", ["proposal_id"])

    with op.batch_alter_table("engine_run") as batch:
        batch.add_column(sa.Column("baseline_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"))
        batch.add_column(sa.Column("inputs_sha256", sa.String(), nullable=True))
        batch.add_column(sa.Column("outputs_sha256", sa.String(), nullable=True))
        batch.add_column(sa.Column("artifacts_json", sa.String(), nullable=True))
        batch.add_column(sa.Column("artifacts_sha256", sa.String(), nullable=True))
        batch.add_column(sa.Column("legacy_evidence_status", sa.String(), nullable=False,
                                   server_default="not_assessed"))
        batch.create_foreign_key("fk_engine_run_baseline_id", "estimate_baseline", ["baseline_id"], ["id"],
                                 ondelete="SET NULL")


def downgrade() -> None:
    with op.batch_alter_table("engine_run") as batch:
        batch.drop_constraint("fk_engine_run_baseline_id", type_="foreignkey")
        for column in ("legacy_evidence_status", "artifacts_sha256", "artifacts_json", "outputs_sha256", "inputs_sha256",
                       "schema_version", "baseline_id"):
            batch.drop_column(column)
    op.drop_index("ix_estimate_audit_event_proposal_id", table_name="estimate_audit_event")
    op.drop_table("estimate_audit_event")
    op.drop_table("engine_run_trace")
    op.drop_table("estimation_artifact")
    op.drop_index("ix_estimate_baseline_proposal_id", table_name="estimate_baseline")
    op.drop_table("estimate_baseline")
