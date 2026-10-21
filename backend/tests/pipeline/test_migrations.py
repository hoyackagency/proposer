"""Alembic on Postgres: head equals the models, downgrade, a repeated upgrade, and the baseline's pre-Alembic check.

Each test migrates an empty per-test schema (the conftest's bare_engine; search_path names the schema, so the tables
and alembic_version land there). Alembic owns the Postgres schema only; on SQLite these tests skip.
"""

import logging
import re

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import DateTime, event, inspect, text
from sqlmodel import SQLModel

from app.core.db import alembic_config, run_migrations

pytestmark = pytest.mark.pipeline

# The 17 timestamp columns the live database has without a time zone: the May 2026 SQLite to Postgres copy created
# them under an older SQLModel. The baseline keeps them so; 0003_timestamptz converts them. Until that revision
# exists they are the one difference between head and the models; from then on head must equal the models exactly.
NAIVE_UNTIL_0003 = {
    ("agentconfig", "created_at"), ("agentconfig", "updated_at"), ("agentrun", "completed_at"),
    ("agentrun", "created_at"), ("campaign", "created_at"), ("campaign", "updated_at"), ("client", "created_at"),
    ("client", "updated_at"), ("crossexamination", "created_at"), ("generateddocument", "created_at"),
    ("painchainanalysis", "created_at"), ("pricingmodel", "created_at"), ("pricingmodel", "updated_at"),
    ("proposal", "created_at"), ("proposal", "updated_at"), ("qarecord", "created_at"), ("transcript", "created_at"),
}
REFUSAL = ("pre-Alembic database is missing proposal.include_visuals: start the previous release once so its init_db "
           "adds it, then upgrade")


@pytest.fixture
def postgres(bare_engine):
    if bare_engine.dialect.name != "postgresql":
        pytest.skip("Alembic owns the Postgres schema only: set PIPELINE_DATABASE_URL to run the migration tests")
    return bare_engine


def _alembic(engine, action: str, revision: str) -> None:
    """An Alembic command in process on the engine, the way run_migrations runs upgrade."""
    config = alembic_config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        getattr(command, action)(config, revision)


def _revision(engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def _head() -> str:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def _naive_timestamp(change) -> bool:
    return change[0] == "modify_type" and isinstance(change[5], DateTime) and not change[5].timezone


def test_head_matches_models(postgres) -> None:
    run_migrations(postgres)
    with postgres.connect() as connection:
        diffs = compare_metadata(MigrationContext.configure(connection, opts={"compare_type": True}), SQLModel.metadata)
    changes = [change for diff in diffs for change in (diff if isinstance(diff, list) else [diff])]
    assert [change for change in changes if not _naive_timestamp(change)] == []
    assert {(change[2], change[3]) for change in changes if _naive_timestamp(change)} == NAIVE_UNTIL_0003


def test_downgrade_base_leaves_no_tables(postgres) -> None:
    run_migrations(postgres)
    _alembic(postgres, "downgrade", "base")
    assert _revision(postgres) is None
    assert inspect(postgres).get_table_names() == ["alembic_version"]  # Alembic's own, now empty


def test_upgrade_is_idempotent(postgres, caplog) -> None:
    """A restart against a migrated database is a no-op: no DDL, the same revision, one db.migrate line per run.

    In process env.py leaves logging alone: alembic.ini's fileConfig would swap the root handlers (and the redaction
    filter app.core.logging puts on them) and silence the app's loggers.
    """
    caplog.set_level(logging.INFO, logger="app.core.db")
    root_handlers = list(logging.getLogger().handlers)
    run_migrations(postgres)
    statements: list[str] = []

    def capture(_conn, _cursor, statement, *_):
        statements.append(statement)

    event.listen(postgres, "after_cursor_execute", capture)
    try:
        run_migrations(postgres)
    finally:
        event.remove(postgres, "after_cursor_execute", capture)
    assert statements, "the second run read nothing; the listener saw no statements"
    assert [s for s in statements if re.match(r"\s*(CREATE|ALTER|DROP)\b", s, re.IGNORECASE)] == []
    head = _head()
    assert _revision(postgres) == head
    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("db.migrate ")]
    assert len(lines) == 2
    assert re.fullmatch(rf"db\.migrate from=none to={head} seconds=\d+\.\d{{2}}", lines[0])
    assert re.fullmatch(rf"db\.migrate from={head} to={head} seconds=\d+\.\d{{2}}", lines[1])
    assert logging.getLogger().handlers == root_handlers


def test_baseline_detects_pre_alembic_schema(postgres) -> None:
    """A database the previous release built (every table, no alembic_version) is adopted as 0001, not rebuilt."""
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        connection.execute(text("DROP TABLE alembic_version"))
        connection.execute(text("INSERT INTO client (id, company_name, billing_rate, created_at, updated_at) "
                                "VALUES (gen_random_uuid(), 'Kept Co', 125, now(), now())"))
    run_migrations(postgres)
    assert _revision(postgres) == _head()
    assert "ix_campaign_variant" in {index["name"] for index in inspect(postgres).get_indexes("campaign")}
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT company_name FROM client")).scalars().all() == ["Kept Co"]


def test_baseline_refuses_incomplete_pre_alembic_schema(postgres) -> None:
    _alembic(postgres, "upgrade", "0001")
    with postgres.begin() as connection:
        connection.execute(text("DROP TABLE alembic_version"))
        connection.execute(text("ALTER TABLE proposal DROP COLUMN include_visuals"))
    with pytest.raises(RuntimeError, match=re.escape(REFUSAL)):
        run_migrations(postgres)
    assert not inspect(postgres).has_table("alembic_version")  # the refused upgrade rolled back whole
