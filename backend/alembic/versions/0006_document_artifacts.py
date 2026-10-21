"""generateddocument: superseded rows and one live row per file

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-21

Before WS15 a re-export of a proposal version wrote over the same file, and two proposals with the same title and
version exported to the same paths: 239 rows named 94 files. Keys become bare file names (the configured directory is
the only place a file lives); for each name the newest row (created_at, then id) keeps the file and every older one is
superseded by it; then a partial unique index allows one live row per name. Re-running the updates changes nothing.

downgrade drops the index and the column only: the keys stay bare names, which document_storage.resolve reads the same.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0006'
down_revision: Union[str, Sequence[str], None] = '0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LIVE = "superseded_by IS NULL"


def upgrade() -> None:
    op.add_column("generateddocument", sa.Column("superseded_by", sa.Uuid(), nullable=True))
    op.create_index("ix_generateddocument_superseded_by", "generateddocument", ["superseded_by"])
    op.execute("UPDATE generateddocument SET storage_key = regexp_replace(storage_key, '^.*/', '')")
    op.execute(
        "UPDATE generateddocument AS document SET superseded_by = ranked.newest "
        "FROM (SELECT id, first_value(id) OVER (PARTITION BY storage_key ORDER BY created_at DESC, id DESC) AS newest "
        "FROM generateddocument) AS ranked "
        "WHERE document.id = ranked.id AND ranked.id <> ranked.newest AND document.superseded_by IS NULL"
    )
    op.create_index("uq_generateddocument_storage_key_live", "generateddocument", ["storage_key"], unique=True,
                    postgresql_where=sa.text(LIVE), sqlite_where=sa.text(LIVE))


def downgrade() -> None:
    op.drop_index("uq_generateddocument_storage_key_live", table_name="generateddocument")
    op.drop_index("ix_generateddocument_superseded_by", table_name="generateddocument")
    op.drop_column("generateddocument", "superseded_by")
