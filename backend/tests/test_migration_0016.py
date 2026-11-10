"""Migration 0016: offering columns on campaign and proposal on SQLite (Postgres head-equals-models is covered by tests/pipeline/test_migrations.py)."""

import importlib.util
from pathlib import Path

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

CAMPAIGN_NEW = {"kind", "offering_key", "match_criteria_json", "planning_json", "structure_json",
                "review_gate_default"}
PROPOSAL_NEW = {"offering_id", "review_gate"}


def _load():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0016_offerings.py"
    spec = importlib.util.spec_from_file_location("m0016", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _exercise(engine):
    migration = _load()
    assert migration.revision == "0016" and migration.down_revision == "0015"

    def migrate(step):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()

    def columns(table):
        return {c["name"] for c in inspect(engine).get_columns(table)}

    with engine.begin() as conn:  # the schema 0015 left, with one existing campaign
        conn.execute(text("CREATE TABLE campaign (id VARCHAR(36) PRIMARY KEY, name VARCHAR NOT NULL)"))
        conn.execute(text("CREATE TABLE proposal (id VARCHAR(36) PRIMARY KEY, title VARCHAR NOT NULL)"))
        conn.execute(text("INSERT INTO campaign (id, name) VALUES ('c1', 'Old')"))
    assert not CAMPAIGN_NEW & columns("campaign") and not PROPOSAL_NEW & columns("proposal")

    migrate(migration.upgrade)
    assert CAMPAIGN_NEW <= columns("campaign") and PROPOSAL_NEW <= columns("proposal")
    with engine.begin() as conn:
        row = conn.execute(text(
            "SELECT kind, offering_key, match_criteria_json, planning_json, structure_json, review_gate_default "
            "FROM campaign WHERE id = 'c1'")).one()
        assert tuple(row)[:5] == ("campaign", None, "{}", "{}", "{}") and not row[5]
        conn.execute(text("INSERT INTO campaign (id, name, offering_key) VALUES ('c2', 'A', 'k')"))
    with pytest.raises(Exception):  # offering_key is unique
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO campaign (id, name, offering_key) VALUES ('c3', 'B', 'k')"))
    assert "ix_campaign_offering_key" in {i["name"] for i in inspect(engine).get_indexes("campaign")}

    with engine.begin() as conn:  # the unique index blocks the downgrade only through leftover data; clear it
        conn.execute(text("DELETE FROM campaign WHERE id = 'c2'"))
    migrate(migration.downgrade)
    assert not CAMPAIGN_NEW & columns("campaign") and not PROPOSAL_NEW & columns("proposal")


def test_0016_upgrade_downgrade_sqlite():
    engine = create_engine("sqlite://")
    try:
        _exercise(engine)
    finally:
        engine.dispose()
