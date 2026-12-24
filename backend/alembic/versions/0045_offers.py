"""What a person granted on a proposal and on a quote line, and how the client accepted it. Add-only."""

import sqlalchemy as sa
from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None

COLUMNS = (("quote_line", "offer_json"), ("proposal", "offer_json"), ("proposal", "acceptance_json"))


def upgrade():
    # Null on every row there is: no proposal has an offer until a person grants one.
    for table, column in COLUMNS:
        op.add_column(table, sa.Column(column, sa.Text(), nullable=True))


def downgrade():
    for table, column in reversed(COLUMNS):
        op.drop_column(table, column)
