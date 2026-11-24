"""Migration 0016 on SQLite against the real tables (Alembic's chain itself is Postgres-only: the baseline refuses
SQLite, see tests/pipeline/test_migrations.py::test_0016_offerings_up_down for the chain on Postgres)."""

import importlib.util
from pathlib import Path

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlmodel import SQLModel

import app.core.db as db
import app.models  # noqa: F401

CAMPAIGN_NEW = {"kind", "offering_key", "match_criteria_json", "planning_json", "structure_json",
                "review_gate_default"}
PROPOSAL_NEW = {"offering_id", "review_gate"}


def _load():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0016_offerings.py"
    spec = importlib.util.spec_from_file_location("m0016", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_0016_downgrade_then_upgrade_on_real_tables_sqlite(tmp_path):
    migration = _load()
    assert migration.revision == "0016" and migration.down_revision == "0015"
    engine = db.make_engine(f"sqlite:///{tmp_path / 't.db'}")
    SQLModel.metadata.create_all(engine)  # the real tables at head, 0016 columns included

    def migrate(step):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()

    def columns(table):
        return {c["name"] for c in inspect(engine).get_columns(table)}

    assert CAMPAIGN_NEW <= columns("campaign") and PROPOSAL_NEW <= columns("proposal")
    with engine.begin() as conn:  # back to the 0016 index shape, as 0022's downgrade leaves it
        conn.execute(text("DROP INDEX uq_campaign_local_offering_key"))
        conn.execute(text("DROP INDEX uq_campaign_org_offering_key"))
        conn.execute(text("CREATE UNIQUE INDEX ix_campaign_offering_key ON campaign (offering_key)"))
    migrate(migration.downgrade)  # to the 0015 shape
    assert not CAMPAIGN_NEW & columns("campaign") and not PROPOSAL_NEW & columns("proposal")
    assert "client_id" in columns("proposal")  # the batch rebuild kept the rest

    with engine.begin() as conn:
        conn.execute(text("INSERT INTO campaign (id, name, variant, is_active, default_pricing_method, "
                          "default_billing_rate, tools_json, workflow_schema_json, pricing_schema_json, "
                          "win_themes_json, default_deliverables_json, default_exclusions_json, "
                          "default_pricing_table_json, thunderstaff_defaults_json, created_at, updated_at) "
                          "VALUES ('c1', 'Old', 'v', 1, 'auto', 125, '[]', '{}', '{}', '[]', '[]', '[]', '[]', '{}', "
                          "'2026-01-01', '2026-01-01')"))
    migrate(migration.upgrade)
    assert CAMPAIGN_NEW <= columns("campaign") and PROPOSAL_NEW <= columns("proposal")
    with engine.begin() as conn:
        row = conn.execute(text("SELECT kind, offering_key, match_criteria_json, planning_json, structure_json, "
                                "review_gate_default FROM campaign WHERE id = 'c1'")).one()
        assert tuple(row)[:5] == ("campaign", None, "{}", "{}", "{}") and not row[5]
    inspector = inspect(engine)
    fks = [f for f in inspector.get_foreign_keys("proposal") if f["constrained_columns"] == ["offering_id"]]
    assert fks and fks[0]["referred_table"] == "campaign" and fks[0]["options"].get("ondelete") == "SET NULL"
    index = {i["name"]: i for i in inspector.get_indexes("campaign")}
    assert index["ix_campaign_offering_key"]["unique"] and "ix_campaign_kind" in index
    engine.dispose()
