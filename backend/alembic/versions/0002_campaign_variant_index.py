"""campaign_variant_index: the index the models declare on campaign.variant

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-21 05:52:32.346084

Campaign.variant has index=True, but the live column arrived through an ALTER TABLE (the pre-Alembic
_ensure_campaign_columns) and create_all never adds an index to a table that already exists, so the live database
never got ix_campaign_variant.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0002'
down_revision: Union[str, Sequence[str], None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index("ix_campaign_variant", "campaign", ["variant"], if_not_exists=True)  # create_all already made it


def downgrade() -> None:
    op.drop_index("ix_campaign_variant", table_name="campaign")
