"""organization on client and proposal (NRST-17)

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-16

client and proposal say which organization of the shared `core` schema they belong to; every other proposal table is
reached through proposal_id (app/core/tenancy.py). The column is nullable and has no foreign key to
core.organizations: a deployment with sign-in off has one tenant and no `core`. Rows that exist stay null, which a
signed-in caller does not see; `python -m scripts.assign_organization <organization id>` gives them one.

proposal gains a second key to its client, (organization_id, client_id), so the database refuses a proposal whose
client belongs to another organization; client gains the unique (organization_id, id) that key points at. downgrade
drops all of it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "0021"
down_revision: Union[str, Sequence[str], None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("client", sa.Column("organization_id", sa.Uuid(), nullable=True))
    op.create_index("ix_client_organization_id", "client", ["organization_id"])
    op.create_unique_constraint("uq_client_organization_id_id", "client", ["organization_id", "id"])
    op.add_column("proposal", sa.Column("organization_id", sa.Uuid(), nullable=True))
    op.create_index("ix_proposal_organization_id", "proposal", ["organization_id"])
    op.create_foreign_key("fk_proposal_organization_client", "proposal", "client",
                          ["organization_id", "client_id"], ["organization_id", "id"], ondelete="RESTRICT")


def downgrade() -> None:
    op.drop_constraint("fk_proposal_organization_client", "proposal", type_="foreignkey")
    op.drop_index("ix_proposal_organization_id", table_name="proposal")
    op.drop_column("proposal", "organization_id")
    op.drop_constraint("uq_client_organization_id_id", "client", type_="unique")
    op.drop_index("ix_client_organization_id", table_name="client")
    op.drop_column("client", "organization_id")
