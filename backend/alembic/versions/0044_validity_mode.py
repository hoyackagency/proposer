"""How a proposal's expiration date is set: the workspace default, a chosen date or none."""

import sqlalchemy as sa
from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade():
    # Every existing proposal is on the default, which is how it works today.
    op.add_column("proposal", sa.Column("validity_mode", sa.String(), nullable=False, server_default="default"))


def downgrade():
    op.drop_column("proposal", "validity_mode")
