"""Offerings: campaign kind and profile columns, proposal offering link and review gate

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-10
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0016"
down_revision: Union[str, Sequence[str], None] = "0015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Server defaults backfill every existing campaign as kind="campaign" with empty profile JSON.
    with op.batch_alter_table("campaign") as batch:
        batch.add_column(sa.Column("kind", sa.String(), nullable=False, server_default="campaign"))
        batch.add_column(sa.Column("offering_key", sa.String(), nullable=True))
        batch.add_column(sa.Column("match_criteria_json", sa.String(), nullable=False, server_default="{}"))
        batch.add_column(sa.Column("planning_json", sa.String(), nullable=False, server_default="{}"))
        batch.add_column(sa.Column("structure_json", sa.String(), nullable=False, server_default="{}"))
        batch.add_column(sa.Column(
            "review_gate_default", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("ix_campaign_kind", "campaign", ["kind"])
    op.create_index("ix_campaign_offering_key", "campaign", ["offering_key"], unique=True)

    with op.batch_alter_table("proposal") as batch:
        batch.add_column(sa.Column("offering_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("review_gate", sa.Boolean(), nullable=True))
        batch.create_foreign_key(
            "proposal_offering_id_fkey", "campaign", ["offering_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    # Dropping offering_id takes its foreign key with it, on Postgres and in SQLite's batch rebuild alike.
    with op.batch_alter_table("proposal") as batch:
        batch.drop_column("review_gate")
        batch.drop_column("offering_id")

    op.drop_index("ix_campaign_offering_key", table_name="campaign")
    op.drop_index("ix_campaign_kind", table_name="campaign")
    with op.batch_alter_table("campaign") as batch:
        batch.drop_column("review_gate_default")
        batch.drop_column("structure_json")
        batch.drop_column("planning_json")
        batch.drop_column("match_criteria_json")
        batch.drop_column("offering_key")
        batch.drop_column("kind")
