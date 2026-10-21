"""cascades: on delete cascade for every child of a proposal, restrict for a client's proposals

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-21

The 22 foreign keys were created with no ON DELETE action, so deleting a proposal meant deleting its children first,
by hand, in the right order. Each is dropped and recreated under its own name: the 21 that point at a proposal, a
review panel, a review round or a review job cascade; proposal.client_id restricts, so a client with proposals cannot
be deleted. llm_call has no foreign keys and keeps its rows. downgrade recreates the 22 with no ON DELETE action.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0004'
down_revision: Union[str, Sequence[str], None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (table, column, referenced table, ON DELETE)
FKS = (
    ("agentrun", "proposal_id", "proposal", "CASCADE"),
    ("crossexamination", "proposal_id", "proposal", "CASCADE"),
    ("engine_run", "proposal_id", "proposal", "CASCADE"),
    ("generateddocument", "proposal_id", "proposal", "CASCADE"),
    ("painchainanalysis", "proposal_id", "proposal", "CASCADE"),
    ("pricingmodel", "proposal_id", "proposal", "CASCADE"),
    ("proposal_visual_candidate", "proposal_id", "proposal", "CASCADE"),
    ("proposal_visual_request", "proposal_id", "proposal", "CASCADE"),
    ("proposal_visual_slot", "proposal_id", "proposal", "CASCADE"),
    ("qarecord", "proposal_id", "proposal", "CASCADE"),
    ("reviewanswerpass", "proposal_id", "proposal", "CASCADE"),
    ("reviewdispatch", "proposal_id", "proposal", "CASCADE"),
    ("reviewpanel", "proposal_id", "proposal", "CASCADE"),
    ("transcript", "proposal_id", "proposal", "CASCADE"),
    ("reviewround", "panel_id", "reviewpanel", "CASCADE"),
    ("reviewanswerpass", "panel_id", "reviewpanel", "CASCADE"),
    ("reviewjob", "round_id", "reviewround", "CASCADE"),
    ("reviewfinding", "round_id", "reviewround", "CASCADE"),
    ("reviewcorrection", "round_id", "reviewround", "CASCADE"),
    ("reviewanswerpass", "round_id", "reviewround", "CASCADE"),
    ("reviewattempt", "job_id", "reviewjob", "CASCADE"),
    ("proposal", "client_id", "client", "RESTRICT"),
)


def _recreate(with_ondelete: bool) -> None:
    for table, column, reftable, ondelete in FKS:
        name = f"{table}_{column}_fkey"
        op.drop_constraint(name, table, type_="foreignkey")
        op.create_foreign_key(name, table, reftable, [column], ["id"], ondelete=ondelete if with_ondelete else None)


def upgrade() -> None:
    _recreate(with_ondelete=True)


def downgrade() -> None:
    _recreate(with_ondelete=False)
