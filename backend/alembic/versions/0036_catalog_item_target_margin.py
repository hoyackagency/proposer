"""catalog item target margin: the margin a catalog item's price is built to

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-09

One nullable column and nothing else. NULL means the item sets no margin of its own, so a quote falls back to the
organization's category or default margin (Plan 2b, decision 2). The check keeps a margin a fraction: zero up to, not
including, one. Downgrade drops the column with its values.
"""
import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

CHECK = "ck_catalog_item_target_margin_range"


def upgrade() -> None:
    with op.batch_alter_table("catalog_item") as batch:
        batch.add_column(sa.Column("target_margin", sa.Numeric(7, 6), nullable=True))
        batch.create_check_constraint(CHECK, "target_margin IS NULL OR (target_margin >= 0 AND target_margin < 1)")


def downgrade() -> None:
    with op.batch_alter_table("catalog_item") as batch:
        batch.drop_constraint(CHECK, type_="check")
        batch.drop_column("target_margin")
