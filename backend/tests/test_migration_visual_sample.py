from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.models import VisualSample


def test_visual_sample_migration_and_only_head():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    assert scripts.get_heads() == ["0046"]
    assert scripts.get_revision("0046").down_revision == "0045"
    assert scripts.get_revision("0045").down_revision == "0044" and scripts.get_revision("0044").down_revision == "0043"
    revision = scripts.get_revision("0043")
    assert revision.down_revision == "0042"
    with sa.create_engine("sqlite://").begin() as connection, Operations.context(MigrationContext.configure(connection)):
        revision.module.upgrade()
        inspector = sa.inspect(connection)
        assert {c["name"]: c["nullable"] for c in inspector.get_columns("visual_sample")} == {
            c.name: c.nullable for c in VisualSample.__table__.columns}
        assert {i["name"] for i in inspector.get_indexes("visual_sample")} == {i.name for i in VisualSample.__table__.indexes}
        revision.module.downgrade()
        assert "visual_sample" not in sa.inspect(connection).get_table_names()


def test_postgresql_sample_times_have_timezones():
    from io import StringIO

    output = StringIO()
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    with Operations.context(MigrationContext.configure(dialect_name="postgresql",
                                                        opts={"as_sql": True, "output_buffer": output})):
        scripts.get_revision("0043").module.upgrade()
    assert "image BYTEA" in output.getvalue()
    assert "WHERE status IN" in output.getvalue()
    for name in ("created_at", "next_check"):
        assert VisualSample.__table__.c[name].type.timezone
        assert f"{name} TIMESTAMP WITH TIME ZONE" in output.getvalue()
