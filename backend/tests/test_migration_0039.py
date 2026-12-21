"""Revision 0039 (contract_template, the contract library of phase 13): its place in the chain, its upgrade and
downgrade on SQLite, and the model matching the table it creates."""

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

from app.models import ContractTemplate

PATH = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0039_contract_template.py"


def _load():
    spec = importlib.util.spec_from_file_location("m0039", PATH)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _run(connection, step) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        step()


@pytest.fixture
def connection():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        yield conn


def _insert(conn, organization_id, filename: str) -> None:
    conn.execute(sa.text(
        "INSERT INTO contract_template (id, organization_id, title, kind, filename, body_markdown, version, "
        "include_by_default, position, created_at, updated_at) VALUES (:id, :org, 't', 'msa', :filename, 'b', 1, 0, 0, "
        "'2026-12-21', '2026-12-21')"), {"id": uuid4().hex, "org": organization_id, "filename": filename})


def test_0039_follows_0038():
    migration = _load()
    assert (migration.revision, migration.down_revision) == ("0039", "0038")


def test_0039_creates_the_table_with_its_unique_file_names_and_downgrade_drops_it(connection):
    migration = _load()
    _run(connection, migration.upgrade)
    columns = {c["name"]: c["nullable"] for c in sa.inspect(connection).get_columns("contract_template")}
    assert columns == {
        "id": False, "organization_id": True, "title": False, "kind": False, "filename": False, "body_markdown": False,
        "source_filename": True, "version": False, "include_by_default": False, "position": False, "archived_at": True,
        "created_at": False, "updated_at": False,
    }
    organization = uuid4().hex
    _insert(connection, organization, "A.md")
    _insert(connection, uuid4().hex, "A.md")      # the same file name in another organization
    _insert(connection, None, "A.md")             # and with no organization
    for duplicate in (organization, None):
        with pytest.raises(IntegrityError), connection.begin_nested():
            _insert(connection, duplicate, "A.md")
    _run(connection, migration.downgrade)
    assert "contract_template" not in sa.inspect(connection).get_table_names()


def test_the_model_matches_the_migration():
    table = SQLModel.metadata.tables["contract_template"]
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        _run(conn, _load().upgrade)
        migrated = {c["name"]: c["nullable"] for c in sa.inspect(conn).get_columns("contract_template")}
        indexes = {index["name"] for index in sa.inspect(conn).get_indexes("contract_template")}
    assert {column.name: column.nullable for column in table.columns} == migrated
    assert {index.name for index in table.indexes} == indexes
    assert ContractTemplate(title="t", kind="msa", filename="t.md", body_markdown="b").version == 1
