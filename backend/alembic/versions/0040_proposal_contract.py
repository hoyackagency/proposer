"""proposal_contract: the contracts each proposal includes, and an offering's default contracts

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-21

Phase 13, plan 13-05 (per-bid contracts, FB-33 and OD-3). Additive only.

``proposal_contract`` is the ordered list of library contracts (``contract_template``) a proposal includes: one row per
contract with its ``position``, plus ``body_snapshot``, ``version_snapshot`` and ``snapshot_at``, which freeze the text
a saved export printed. Rows go with their proposal (ON DELETE CASCADE); the contract key has no cascade, because a
contract a proposal names is archived instead of deleted. Existing proposals get no rows and keep their single
``msa_template``.

``campaign.default_contract_ids_json`` is an offering's default contract list (a JSON list of contract ids): NULL means
the offering follows the workspace's "include on new proposals" contracts, ``[]`` means no contracts.

Downgrade drops the table (and its rows) and the column.
"""
import sqlalchemy as sa

from alembic import op

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "proposal_contract",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contract_id", sa.Uuid(), sa.ForeignKey("contract_template.id"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("body_snapshot", sa.Text(), nullable=True),
        sa.Column("version_snapshot", sa.Integer(), nullable=True),
        sa.Column("snapshot_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("proposal_id", "contract_id", name="uq_proposal_contract_proposal_contract"),
    )
    op.create_index("ix_proposal_contract_proposal_id", "proposal_contract", ["proposal_id"])
    op.create_index("ix_proposal_contract_contract_id", "proposal_contract", ["contract_id"])
    with op.batch_alter_table("campaign") as batch:
        batch.add_column(sa.Column("default_contract_ids_json", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("campaign") as batch:
        batch.drop_column("default_contract_ids_json")
    op.drop_index("ix_proposal_contract_contract_id", table_name="proposal_contract")
    op.drop_index("ix_proposal_contract_proposal_id", table_name="proposal_contract")
    op.drop_table("proposal_contract")
