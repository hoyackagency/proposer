"""visual originals are no longer stored

Revision ID: 0007
Revises: 0006
Create Date: 2026-10-21

The 21:9 original PNG written for each visual candidate (4.3-4.6 MB) was never read. The worker stops writing it and
the column goes NULL for existing rows; scripts/prune_visual_originals.py removes the files already on disk. No schema
change: the column stays, always NULL for new candidates.

downgrade does nothing: the originals were never read and the files are not recoverable from the database.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0007'
down_revision: Union[str, Sequence[str], None] = '0006'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE proposal_visual_candidate SET original_file = NULL")


def downgrade() -> None:
    """The names of files nothing reads cannot be restored; the column is still there."""
