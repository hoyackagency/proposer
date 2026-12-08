"""offering blueprint: a saved starting point captured from a templated offering

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-08

One new table and nothing else. As in 0034, organization_id is nullable and has no foreign key (organizations live in
the shared `core` schema, which a standalone installation does not have). source_offering_key has no foreign key
either: a blueprint outlives its offering. The two indexes serve the two halves of the read rule: an organization's
own rows by status, and the shared ones.
"""
import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "offering_blueprint",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("industry", sa.String(), nullable=False),
        sa.Column("commercial_template", sa.String(), nullable=False),
        sa.Column("template_version", sa.String(), nullable=False),
        sa.Column("content_json", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(), nullable=False),
        sa.Column("shared", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("source_offering_key", sa.String(), nullable=True),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_offering_blueprint_organization_status", "offering_blueprint", ["organization_id", "status"])
    op.create_index("ix_offering_blueprint_shared", "offering_blueprint", ["shared"])


def downgrade() -> None:
    op.drop_index("ix_offering_blueprint_shared", table_name="offering_blueprint")
    op.drop_index("ix_offering_blueprint_organization_status", table_name="offering_blueprint")
    op.drop_table("offering_blueprint")
