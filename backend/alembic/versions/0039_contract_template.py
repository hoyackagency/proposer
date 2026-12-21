"""contract_template: the contract library, named contracts of five kinds stored in the database

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-21

One new table and nothing else (phase 13, plan 13-02: contract library, OD-3 and FB-22).

Until now an organization's contracts were Markdown files under its MSA template directory, mirrored to the storage
bucket, so a save failed whenever the bucket refused and a contract had to be named like an MSA file. A row here is one
contract: a human ``title`` (any wording, up to 120 characters), a ``kind`` (msa, sow_terms, nda, terms or dpa), the
``body_markdown`` and a ``filename`` derived once from the title when the row is created and never changed, because
proposals name their contract by file name (``proposal.msa_template``). ``include_by_default`` and ``position`` are the
workspace's defaults for new proposals and the library order; ``version`` counts body edits; ``archived_at`` marks a
contract that was deleted while a proposal or the workspace default still named it (kept for them, hidden from the
library). ``source_filename`` names the file a row was adopted from or uploaded as.

organization_id is nullable and has no foreign key (organizations live in the shared ``core`` schema, which a
standalone installation does not have). The file name is unique per organization through two partial-index twins, one
scoped to the organization and one for rows with no organization, as ``catalog_item`` does.

Existing files are not copied here: the library adopts them on a workspace's first library read, and leaves them in
place. Downgrade drops the table with its rows.
"""
import sqlalchemy as sa
from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contract_template",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("filename", sa.String(length=200), nullable=False),
        sa.Column("body_markdown", sa.Text(), nullable=False),
        sa.Column("source_filename", sa.String(length=200), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("include_by_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_contract_template_organization_id", "contract_template", ["organization_id"])
    op.create_index("uq_contract_template_org_filename", "contract_template", ["organization_id", "filename"],
                    unique=True)
    op.create_index("uq_contract_template_local_filename", "contract_template", ["filename"], unique=True,
                    postgresql_where=sa.text("organization_id IS NULL"),
                    sqlite_where=sa.text("organization_id IS NULL"))


def downgrade() -> None:
    op.drop_index("uq_contract_template_local_filename", table_name="contract_template")
    op.drop_index("uq_contract_template_org_filename", table_name="contract_template")
    op.drop_index("ix_contract_template_organization_id", table_name="contract_template")
    op.drop_table("contract_template")
