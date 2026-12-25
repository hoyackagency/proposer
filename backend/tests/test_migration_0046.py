"""Revision 0046 (proposal_send, the days a proposal was marked Sent): add-only, its upgrade and downgrade on SQLite, and
the model matching what it creates."""

from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

SCRIPTS = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))


def _run(connection, step) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        step()


@pytest.fixture
def connection():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("PRAGMA foreign_keys=ON"))
        conn.execute(sa.text("CREATE TABLE proposal (id CHAR(32) PRIMARY KEY, title VARCHAR)"))
        yield conn


def test_0046_adds_one_empty_table_and_downgrade_removes_it(connection):
    migration = SCRIPTS.get_revision("0046")
    assert migration.down_revision == "0045" and SCRIPTS.get_heads() == ["0046"]
    proposal = uuid4().hex
    connection.execute(sa.text("INSERT INTO proposal (id, title) VALUES (:id, 'Sent before')"), {"id": proposal})
    _run(connection, migration.module.upgrade)
    inspector = sa.inspect(connection)
    assert {c["name"]: c["nullable"] for c in inspector.get_columns("proposal_send")} == {
        "id": False, "proposal_id": False, "sent_at": False, "quote_version": True}
    # Nothing is written for the proposals there are: they count from their last change.
    assert connection.execute(sa.text("SELECT count(*) FROM proposal_send")).scalar() == 0
    insert = sa.text("INSERT INTO proposal_send (id, proposal_id, sent_at) VALUES (:id, :proposal, '2026-12-25')")
    connection.execute(insert, {"id": uuid4().hex, "proposal": proposal})
    connection.execute(insert, {"id": uuid4().hex, "proposal": proposal})  # marked Sent twice: two days
    with pytest.raises(IntegrityError), connection.begin_nested():
        connection.execute(insert, {"id": uuid4().hex, "proposal": uuid4().hex})
    connection.execute(sa.text("DELETE FROM proposal"))
    assert connection.execute(sa.text("SELECT count(*) FROM proposal_send")).scalar() == 0  # they go with it
    _run(connection, migration.module.downgrade)
    assert sa.inspect(connection).get_table_names() == ["proposal"]


def test_the_model_matches_the_migration(connection):
    import app.models  # noqa: F401  (registers every table)

    table = SQLModel.metadata.tables["proposal_send"]
    _run(connection, SCRIPTS.get_revision("0046").module.upgrade)
    inspector = sa.inspect(connection)
    assert {c.name: c.nullable for c in table.columns} == {
        c["name"]: c["nullable"] for c in inspector.get_columns("proposal_send")}
    assert {index.name for index in table.indexes} == {i["name"] for i in inspector.get_indexes("proposal_send")}
    assert {(key["referred_table"], key["options"].get("ondelete")) for key in
            inspector.get_foreign_keys("proposal_send")} == {("proposal", "CASCADE")}
