from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.models import SetupFill


def test_setup_fill_migration_and_only_head():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    assert scripts.get_heads() == ["0041"]
    revision = scripts.get_revision("0041")
    assert revision.down_revision == "0040"
    with sa.create_engine("sqlite://").begin() as connection, Operations.context(MigrationContext.configure(connection)):
        revision.module.upgrade()
        inspector = sa.inspect(connection)
        assert {c["name"]: c["nullable"] for c in inspector.get_columns("setup_fill")} == {
            c.name: c.nullable for c in SetupFill.__table__.columns}
        assert {i["name"] for i in inspector.get_indexes("setup_fill")} == {i.name for i in SetupFill.__table__.indexes}
        revision.module.downgrade()
        assert "setup_fill" not in sa.inspect(connection).get_table_names()
