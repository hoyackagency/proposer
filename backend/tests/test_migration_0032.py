"""Migration 0032 (proposal owner): its place in the chain. Its behaviour runs on Postgres:
tests/pipeline/test_migrations.py (no `core`) and tests/test_proposal_owner_postgres.py (with `core`)."""

import importlib.util
from pathlib import Path


def _load():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0032_proposal_owner.py"
    spec = importlib.util.spec_from_file_location("m0032", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_0032_follows_0031():
    migration = _load()
    assert (migration.revision, migration.down_revision) == ("0032", "0031")


def test_0032_messages_name_the_fix():
    migration = _load()
    assert "owner membership" in migration.OWNERLESS and "{ids}" in migration.OWNERLESS
    assert "core schema" in migration.NO_CORE
