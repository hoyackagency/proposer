"""Quote lines: item catalog, offering items, proposal quote lines and versions, proposal quote terms

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-15
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0017"
down_revision: Union[str, Sequence[str], None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("proposal", sa.Column("quote_terms_json", sa.Text(), nullable=True))

    op.create_table(
        "catalog_item",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("sku", sa.String(), nullable=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("unit", sa.String(), nullable=False),
        sa.Column("billing", sa.String(), nullable=False),
        sa.Column("unit_price", sa.Numeric(14, 2), nullable=False),
        sa.Column("unit_cost", sa.Numeric(14, 2), nullable=True),
        sa.Column("taxable", sa.Boolean(), nullable=False),
        sa.Column("default_term_months", sa.Integer(), nullable=True),
        sa.Column("deposit_included", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_catalog_item_sku", "catalog_item", ["sku"], unique=True)

    op.create_table(
        "offering_item",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("campaign.id", ondelete="CASCADE"), nullable=False),
        sa.Column("item_id", sa.Uuid(), sa.ForeignKey("catalog_item.id", ondelete="CASCADE"), nullable=False),
        sa.Column("quantity", sa.Numeric(14, 4), nullable=False),
        sa.Column("requirement", sa.String(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("scope_note", sa.String(), nullable=False),
        sa.Column("unit_price", sa.Numeric(14, 2), nullable=True),
        sa.Column("term_months", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("offering_id", "item_id", name="uq_offering_item_offering_item"),
    )
    op.create_index("ix_offering_item_offering_id", "offering_item", ["offering_id"])
    op.create_index("ix_offering_item_item_id", "offering_item", ["item_id"])

    op.create_table(
        "quote_line",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("item_id", sa.Uuid(), sa.ForeignKey("catalog_item.id", ondelete="SET NULL"), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("unit", sa.String(), nullable=False),
        sa.Column("billing", sa.String(), nullable=False),
        sa.Column("quantity", sa.Numeric(14, 4), nullable=False),
        sa.Column("unit_price", sa.Numeric(14, 2), nullable=False),
        sa.Column("unit_cost", sa.Numeric(14, 2), nullable=True),
        sa.Column("taxable", sa.Boolean(), nullable=False),
        sa.Column("term_months", sa.Integer(), nullable=True),
        sa.Column("deposit_included", sa.Boolean(), nullable=False),
        sa.Column("optional", sa.Boolean(), nullable=False),
        sa.Column("quantity_basis", sa.String(), nullable=False),
        sa.Column("scope_ref", sa.String(), nullable=False),
        sa.Column("clin", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_quote_line_proposal_id", "quote_line", ["proposal_id"])

    op.create_table(
        "quote_version",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal.id", ondelete="CASCADE"), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("draft_run_id", sa.Uuid(), nullable=True),
        sa.Column("content_json", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("proposal_id", "number", name="uq_quote_version_proposal_number"),
    )
    op.create_index("ix_quote_version_proposal_id", "quote_version", ["proposal_id"])


def downgrade() -> None:
    op.drop_index("ix_quote_version_proposal_id", table_name="quote_version")
    op.drop_table("quote_version")
    op.drop_index("ix_quote_line_proposal_id", table_name="quote_line")
    op.drop_table("quote_line")
    op.drop_index("ix_offering_item_item_id", table_name="offering_item")
    op.drop_index("ix_offering_item_offering_id", table_name="offering_item")
    op.drop_table("offering_item")
    op.drop_index("ix_catalog_item_sku", table_name="catalog_item")
    op.drop_table("catalog_item")
    op.drop_column("proposal", "quote_terms_json")
