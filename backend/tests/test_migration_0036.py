"""Revision 0036 (catalog_item.target_margin): its place in the chain and its upgrade and downgrade on SQLite.
The same steps run on Postgres in tests/pipeline/test_migrations.py (test_0036_catalog_item_target_margin_up_down)."""

import importlib.util
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

from app.models.quote import CatalogItem

PATH = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0036_catalog_item_target_margin.py"


def _load():
    spec = importlib.util.spec_from_file_location("m0036", PATH)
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
        meta = sa.MetaData()
        sa.Table("catalog_item", meta, sa.Column("id", sa.Integer, primary_key=True), sa.Column("name", sa.String, nullable=False),
                 sa.Column("unit_cost", sa.Numeric(14, 2), nullable=True))
        meta.create_all(conn)
        conn.execute(sa.text("INSERT INTO catalog_item (id, name, unit_cost) VALUES (1, 'old', 9.5)"))
        yield conn


def _columns(conn) -> dict[str, bool]:
    return {c["name"]: c["nullable"] for c in sa.inspect(conn).get_columns("catalog_item")}


def test_0036_follows_0035():
    migration = _load()
    assert (migration.revision, migration.down_revision) == ("0036", "0035")


def test_0036_adds_a_nullable_checked_column_and_downgrade_drops_it_with_its_values(connection):
    migration = _load()
    _run(connection, migration.upgrade)
    assert _columns(connection) == {"id": False, "name": False, "unit_cost": True, "target_margin": True}
    assert connection.execute(sa.text("SELECT target_margin FROM catalog_item WHERE id = 1")).scalar() is None   # old rows stay unset
    for good in ("0", "0.5", "0.999999"):
        with connection.begin_nested():
            connection.execute(sa.text("INSERT INTO catalog_item (id, name, target_margin) VALUES (:id, 'n', :m)"), {"id": 100 + len(good), "m": good})
    for bad in ("1", "-0.1", "1.5"):
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(sa.text("INSERT INTO catalog_item (id, name, target_margin) VALUES (500, 'bad', :m)"), {"m": bad})
    _run(connection, migration.downgrade)
    assert _columns(connection) == {"id": False, "name": False, "unit_cost": True}
    assert connection.execute(sa.text("SELECT name, unit_cost FROM catalog_item WHERE id = 1")).one() == ("old", 9.5)


def test_the_model_carries_the_same_column():
    column = SQLModel.metadata.tables["catalog_item"].columns["target_margin"]
    assert column.nullable and (column.type.precision, column.type.scale) == (7, 6)
    assert CatalogItem(name="x", kind="k", billing="b", unit_price=Decimal("1")).target_margin is None
