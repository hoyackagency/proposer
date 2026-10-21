"""agentconfig.agent_key is unique

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-21

Every reader looks an agent config up by agent_key and takes the first row, so a second row with the same key was
read arbitrarily. The index ix_agentconfig_agent_key stays; the unique constraint is added beside it.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0005'
down_revision: Union[str, Sequence[str], None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_unique_constraint("uq_agentconfig_agent_key", "agentconfig", ["agent_key"])


def downgrade() -> None:
    op.drop_constraint("uq_agentconfig_agent_key", "agentconfig", type_="unique")
