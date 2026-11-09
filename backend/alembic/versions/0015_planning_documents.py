"""Proposal planning document settings and versioned persistence

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-09
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0015"
down_revision: Union[str, Sequence[str], None] = "0014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("proposal", sa.Column(
        "document_profile", sa.String(), nullable=False, server_default="general"))
    op.add_column("proposal", sa.Column(
        "planning_document_kinds_json", sa.Text(), nullable=False, server_default="[]"))
    op.add_column("proposal", sa.Column(
        "bidding_methodology", sa.String(), nullable=False, server_default="sfp"))
    op.add_column("proposal", sa.Column("max_block_hours", sa.Integer(), nullable=True))

    op.create_table(
        "planning_document",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("selected", sa.Boolean(), nullable=False),
        sa.Column("current_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("proposal_id", "kind", name="uq_planning_document_proposal_kind"),
    )
    op.create_index("ix_planning_document_proposal_id", "planning_document", ["proposal_id"])

    op.create_table(
        "planning_document_version",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "document_id", sa.Uuid(), sa.ForeignKey("planning_document.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("content_json", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(), nullable=False),
        sa.Column("definition_snapshot_id", sa.Uuid(), sa.ForeignKey(
            "proposaldefinitionsnapshot.id", ondelete="SET NULL"), nullable=True),
        sa.Column("agent_run_id", sa.Uuid(), sa.ForeignKey("agentrun.id", ondelete="SET NULL"), nullable=True),
        sa.Column("channel", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("document_id", "version", name="uq_planning_document_version_document_version"),
    )
    op.create_index(
        "ix_planning_document_version_document_id", "planning_document_version", ["document_id"])


def downgrade() -> None:
    op.drop_index("ix_planning_document_version_document_id", table_name="planning_document_version")
    op.drop_table("planning_document_version")
    op.drop_index("ix_planning_document_proposal_id", table_name="planning_document")
    op.drop_table("planning_document")
    op.drop_column("proposal", "max_block_hours")
    op.drop_column("proposal", "bidding_methodology")
    op.drop_column("proposal", "planning_document_kinds_json")
    op.drop_column("proposal", "document_profile")
