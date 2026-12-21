"""Revision 0040 (proposal_contract, per-bid contracts of phase 13): its place in the chain, its upgrade and downgrade
on SQLite, and the models matching what it creates."""

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

PATH = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0040_proposal_contract.py"


def _load():
    spec = importlib.util.spec_from_file_location("m0040", PATH)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _run(connection, step) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        step()


def _base(connection) -> None:
    """The tables 0040 refers to, as small as the foreign keys and the new column need."""
    connection.execute(sa.text("CREATE TABLE proposal (id CHAR(32) PRIMARY KEY)"))
    connection.execute(sa.text("CREATE TABLE contract_template (id CHAR(32) PRIMARY KEY)"))
    connection.execute(sa.text("CREATE TABLE campaign (id CHAR(32) PRIMARY KEY, name VARCHAR NOT NULL)"))


@pytest.fixture
def connection():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        yield conn


def test_0040_follows_0039():
    migration = _load()
    assert (migration.revision, migration.down_revision) == ("0040", "0039")


def test_0040_creates_the_table_and_column_and_downgrade_removes_them(connection):
    migration = _load()
    _run(connection, migration.upgrade)
    inspector = sa.inspect(connection)
    columns = {c["name"]: c["nullable"] for c in inspector.get_columns("proposal_contract")}
    assert columns == {
        "id": False, "proposal_id": False, "contract_id": False, "position": False, "body_snapshot": True,
        "version_snapshot": True, "snapshot_at": True, "created_at": False,
    }
    campaign = {c["name"]: c["nullable"] for c in inspector.get_columns("campaign")}
    assert campaign["default_contract_ids_json"] is True
    proposal, contract = uuid4().hex, uuid4().hex
    connection.execute(sa.text("INSERT INTO proposal (id) VALUES (:id)"), {"id": proposal})
    connection.execute(sa.text("INSERT INTO contract_template (id) VALUES (:id)"), {"id": contract})
    insert = sa.text("INSERT INTO proposal_contract (id, proposal_id, contract_id, position, created_at) "
                     "VALUES (:id, :proposal, :contract, 0, '2026-12-21')")
    connection.execute(insert, {"id": uuid4().hex, "proposal": proposal, "contract": contract})
    with pytest.raises(IntegrityError), connection.begin_nested():
        connection.execute(insert, {"id": uuid4().hex, "proposal": proposal, "contract": contract})
    _run(connection, migration.downgrade)
    inspector = sa.inspect(connection)
    assert "proposal_contract" not in inspector.get_table_names()
    assert "default_contract_ids_json" not in {c["name"] for c in inspector.get_columns("campaign")}


def test_the_models_match_the_migration():
    import app.models  # noqa: F401  (registers every table)

    table = SQLModel.metadata.tables["proposal_contract"]
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _base(conn)
        _run(conn, _load().upgrade)
        inspector = sa.inspect(conn)
        migrated = {c["name"]: c["nullable"] for c in inspector.get_columns("proposal_contract")}
        indexes = {index["name"] for index in inspector.get_indexes("proposal_contract")}
        uniques = {item["name"] for item in inspector.get_unique_constraints("proposal_contract")}
        foreign = {(item["referred_table"], item["options"].get("ondelete")) for item in
                   inspector.get_foreign_keys("proposal_contract")}
    assert {column.name: column.nullable for column in table.columns} == migrated
    assert {index.name for index in table.indexes} == indexes
    assert {constraint.name for constraint in table.constraints if isinstance(constraint, sa.UniqueConstraint)} == uniques
    assert foreign == {("proposal", "CASCADE"), ("contract_template", None)}
    campaign = SQLModel.metadata.tables["campaign"].c.default_contract_ids_json
    assert campaign.nullable is True and isinstance(campaign.type, sa.Text)
