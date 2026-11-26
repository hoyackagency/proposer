"""Assign organization ownership to campaigns and offering keys."""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("campaign", sa.Column("organization_id", sa.Uuid(), nullable=True))
    op.drop_index("ix_campaign_offering_key", table_name="campaign")
    op.create_index("uq_campaign_org_offering_key", "campaign", ["organization_id", "offering_key"], unique=True)
    op.create_index(
        "uq_campaign_local_offering_key", "campaign", ["offering_key"], unique=True,
        postgresql_where=sa.text("organization_id IS NULL"),
        sqlite_where=sa.text("organization_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_campaign_local_offering_key", table_name="campaign")
    op.drop_index("uq_campaign_org_offering_key", table_name="campaign")
    op.create_index("ix_campaign_offering_key", "campaign", ["offering_key"], unique=True)
    op.drop_column("campaign", "organization_id")
