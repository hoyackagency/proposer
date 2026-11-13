"""Links to the shared core schema: client.account_id, proposal.account_id and proposal.opportunity_id

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-13

NRST-17. core.accounts and core.opportunities are the shared company and deal tables owned by the northstar-spine
repo. A client points at its company; a proposal points at the company and at the deal it was written for. All three
columns are nullable and none is backfilled here: existing rows are linked by the spine backfill (NRST-13).

The foreign keys are added only where the core schema exists. In the shared Northstar database it does (apply the
spine migrations first, and the role running this needs REFERENCES on both tables, which the app roles have through
northstar_service). A standalone database (local development, the test suites) has no core schema and gets the plain
columns. Deleting an account or an opportunity unlinks the rows; it never deletes a client or a proposal.

The models declare the columns without the foreign keys: core is not in this app's metadata, and SQLite, which the
unit tests build with create_all, has no schemas.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0011'
down_revision: Union[str, Sequence[str], None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (table, column, core table, constraint name)
LINKS = (
    ("client", "account_id", "accounts", "fk_client_account_id_accounts"),
    ("proposal", "account_id", "accounts", "fk_proposal_account_id_accounts"),
    ("proposal", "opportunity_id", "opportunities", "fk_proposal_opportunity_id_opportunities"),
)


def _core_has(table: str) -> bool:
    return op.get_bind().execute(sa.text("SELECT to_regclass(:name)"), {"name": f"core.{table}"}).scalar() is not None


def upgrade() -> None:
    for table, column, core_table, constraint in LINKS:
        op.add_column(table, sa.Column(column, sa.Uuid(), nullable=True))
        op.create_index(f"ix_{table}_{column}", table, [column])
        if _core_has(core_table):
            op.create_foreign_key(
                constraint, table, core_table, [column], ["id"], referent_schema="core", ondelete="SET NULL"
            )


def downgrade() -> None:
    for table, column, _core_table, constraint in reversed(LINKS):
        op.execute(f'ALTER TABLE "{table}" DROP CONSTRAINT IF EXISTS {constraint}')
        op.drop_index(f"ix_{table}_{column}", table_name=table)
        op.drop_column(table, column)
