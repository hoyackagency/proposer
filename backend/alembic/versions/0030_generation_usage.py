"""generation_usage: one row per proposal generation that counts against an organization's plan

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-03

Written when a proposal write produces a draft (app.services.generation_usage). The rows of a calendar month (UTC) are
compared with the plan's proposal_generations_per_month. Nothing is backfilled: generations before this revision are
not counted.

No foreign keys. A row outlives its proposal and its writer run, so deleting a proposal does not give the generation
back, and organizations and memberships are in the shared `core` schema, which a standalone installation does not have.
"""
import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "generation_usage",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("membership_id", sa.Uuid(), nullable=True),
        sa.Column("written_proposal_id", sa.Uuid(), nullable=False),
        sa.Column("agent_run_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_run_id"),
    )
    op.create_index("ix_generation_usage_organization_created", "generation_usage", ["organization_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_generation_usage_organization_created", table_name="generation_usage")
    op.drop_table("generation_usage")
