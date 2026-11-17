"""Machine keys (NRST-26)

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-16

api_credential is one `prop_` key for a machine caller (Updraft, the MCP server): the first 20 characters to find it
by, the SHA-256 of the whole key, the organization of the shared `core` schema it acts for and its role (member or
viewer). organization_id carries no foreign key, because a database without `core` runs these revisions too (the
pipeline tests, CI); northstar-auth checks the organization on every request. downgrade drops the table.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "0020"
down_revision: Union[str, Sequence[str], None] = "0019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "api_credential",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("key_prefix", sa.String(), nullable=False),
        sa.Column("secret_hash", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("key_prefix", name="uq_api_credential_key_prefix"),
        sa.CheckConstraint("role IN ('member', 'viewer')", name="ck_api_credential_role"),
    )
    op.create_index("ix_api_credential_organization_id", "api_credential", ["organization_id"])


def downgrade() -> None:
    op.drop_index("ix_api_credential_organization_id", table_name="api_credential")
    op.drop_table("api_credential")
