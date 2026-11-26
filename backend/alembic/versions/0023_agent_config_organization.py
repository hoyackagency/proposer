"""Scope agent configuration keys to an organization."""

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agentconfig", sa.Column("organization_id", sa.Uuid(), nullable=True))
    op.drop_constraint("uq_agentconfig_agent_key", "agentconfig", type_="unique")
    op.create_index("uq_agentconfig_org_key", "agentconfig", ["organization_id", "agent_key"], unique=True)
    op.create_index(
        "uq_agentconfig_local_key", "agentconfig", ["agent_key"], unique=True,
        postgresql_where=sa.text("organization_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_agentconfig_local_key", table_name="agentconfig")
    op.drop_index("uq_agentconfig_org_key", table_name="agentconfig")
    op.create_unique_constraint("uq_agentconfig_agent_key", "agentconfig", ["agent_key"])
    op.drop_column("agentconfig", "organization_id")
