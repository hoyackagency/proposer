"""Migration 0017 on SQLite; the full chain also runs on Postgres in pipeline tests."""

import hashlib
import importlib.util
from pathlib import Path

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlmodel import SQLModel

import app.core.db as db
import app.models  # noqa: F401
from app.models import SalesFunnelHandoff


def test_0017_downgrade_then_upgrade_on_real_tables_sqlite(tmp_path):
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0017_sales_funnel_handoffs.py"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "fbd2cafc3b489053a4346ad286ff8ad96997205a34d32c783e001d704ef87c4a"
    )
    spec = importlib.util.spec_from_file_location("m0017", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "0017" and migration.down_revision == "0016"
    engine = db.make_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    SQLModel.metadata.create_all(engine)

    def migrate(step):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()

    # Current metadata is at 0018. Rebuild only this table through the immutable 0017
    # migration so this test continues to exercise 0017's actual schema.
    SalesFunnelHandoff.__table__.drop(engine)
    assert not inspect(engine).has_table("sales_funnel_handoff")
    migrate(migration.upgrade)
    migrate(migration.downgrade)
    assert not inspect(engine).has_table("sales_funnel_handoff")
    migrate(migration.upgrade)
    assert inspect(engine).has_table("sales_funnel_handoff")

    indexes = {index["name"]: index for index in inspect(engine).get_indexes("sales_funnel_handoff")}
    assert indexes["ix_sales_funnel_handoff_idempotency_key"]["unique"]
    assert "ix_sales_funnel_handoff_source_id" in indexes
    unique_columns = [
        constraint["column_names"]
        for constraint in inspect(engine).get_unique_constraints("sales_funnel_handoff")
    ]
    assert ["source_id", "submission_revision"] in unique_columns
    foreign_keys = inspect(engine).get_foreign_keys("sales_funnel_handoff")
    assert {key["referred_table"] for key in foreign_keys} == {"proposal", "write_job"}
    assert all(key["options"].get("ondelete") == "CASCADE" for key in foreign_keys)
    engine.dispose()
