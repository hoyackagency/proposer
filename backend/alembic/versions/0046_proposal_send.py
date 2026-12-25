"""proposal_send: the days a proposal was marked Sent

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-25

Add-only. One row each time a proposal's status changes to Sent: when, and the number of the quote version frozen with
it. Home's wheel counts a client's wait from the newest row. No rows are written here: a proposal marked Sent before
this table has none, and its wait counts from its last change. Rows go with their proposal (ON DELETE CASCADE).

Downgrade drops the table and its rows.
"""
import sqlalchemy as sa

from alembic import op

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "proposal_send",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("quote_version", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_proposal_send_proposal_id", "proposal_send", ["proposal_id"])


def downgrade() -> None:
    op.drop_index("ix_proposal_send_proposal_id", table_name="proposal_send")
    op.drop_table("proposal_send")
