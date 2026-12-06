"""offer templates foundation: activations, commercial config, immutable versions, cost versions, labor roles

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-06

Five new tables and nothing else. organization_id is nullable and has no foreign key (organizations live in the shared
`core` schema, which a standalone installation does not have). A unique key is two partial-index twins: one scoped to
the organization, one for rows with no organization.
"""
import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def _twin_indexes(table: str, what: str, column: str) -> None:
    op.create_index(f"uq_{table}_org_{what}", table, ["organization_id", column], unique=True)
    op.create_index(f"uq_{table}_local_{what}", table, [column], unique=True,
                    postgresql_where=sa.text("organization_id IS NULL"), sqlite_where=sa.text("organization_id IS NULL"))


def _drop_twin_indexes(table: str, what: str) -> None:
    op.drop_index(f"uq_{table}_local_{what}", table_name=table)
    op.drop_index(f"uq_{table}_org_{what}", table_name=table)


def upgrade() -> None:
    op.create_table(
        "offering_template_activation",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("commercial_template", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    _twin_indexes("offering_template_activation", "template", "commercial_template")

    op.create_table(
        "offering_commercial",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("campaign.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("commercial_template", sa.String(), nullable=False),
        sa.Column("template_version", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("config_json", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("sample_key", sa.String(), nullable=True),
        sa.Column("import_key", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("offering_id", name="uq_offering_commercial_offering_id"),
    )
    _twin_indexes("offering_commercial", "import_key", "import_key")

    op.create_table(
        "offering_version",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("offering_id", sa.Uuid(), sa.ForeignKey("campaign.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("commercial_template", sa.String(), nullable=False),
        sa.Column("template_version", sa.String(), nullable=False),
        sa.Column("content_json", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_by", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("offering_id", "number", name="uq_offering_version_offering_number"),
    )
    op.create_index("ix_offering_version_offering_id", "offering_version", ["offering_id"])

    op.create_table(
        "catalog_cost_version",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("catalog_item_id", sa.Uuid(), sa.ForeignKey("catalog_item.id", ondelete="CASCADE"), nullable=False),
        sa.Column("unit_cost", sa.Numeric(14, 4), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("supplier_json", sa.Text(), nullable=False),
        sa.Column("note", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_catalog_cost_version_catalog_item_id", "catalog_cost_version", ["catalog_item_id"])

    op.create_table(
        "labor_role",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("hourly_cost", sa.Numeric(14, 2), nullable=True),
        sa.Column("annual_loaded_cost", sa.Numeric(14, 2), nullable=True),
        sa.Column("annual_paid_hours", sa.Numeric(8, 2), nullable=True),
        sa.Column("productive_utilization", sa.Numeric(5, 4), nullable=True),
        sa.Column("bill_rate", sa.Numeric(14, 2), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    _twin_indexes("labor_role", "key", "key")


def downgrade() -> None:
    _drop_twin_indexes("labor_role", "key")
    op.drop_table("labor_role")
    op.drop_index("ix_catalog_cost_version_catalog_item_id", table_name="catalog_cost_version")
    op.drop_table("catalog_cost_version")
    op.drop_index("ix_offering_version_offering_id", table_name="offering_version")
    op.drop_table("offering_version")
    _drop_twin_indexes("offering_commercial", "import_key")
    op.drop_table("offering_commercial")
    _drop_twin_indexes("offering_template_activation", "template")
    op.drop_table("offering_template_activation")
