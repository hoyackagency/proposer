"""Estimation evidence tables: immutability listeners and migration 0011."""

import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

import app.core.db as db
from app.models import (Client, EngineRun, EstimateBaseline, EstimationArtifact, ImmutablePayloadError, Proposal)


@pytest.fixture
def session():
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
    engine.dispose()


def _proposal(s) -> Proposal:
    client = Client(company_name="Acme")
    s.add(client)
    s.commit()
    proposal = Proposal(client_id=client.id, title="Bid")
    s.add(proposal)
    s.commit()
    return proposal


def _run(s, proposal) -> EngineRun:
    run = EngineRun(proposal_id=proposal.id, status="ok", inputs_json="{}", outputs_json="{}", versions_json="{}")
    s.add(run)
    s.commit()
    return run


def _baseline(s, proposal, **kw) -> EstimateBaseline:
    values = dict(proposal_id=proposal.id, maturity="rough", boundary="b", status="frozen")
    values.update(kw)
    baseline = EstimateBaseline(**values)
    s.add(baseline)
    s.commit()
    return baseline


def test_run_payload_cannot_be_updated(session):
    run = _run(session, _proposal(session))
    assert run.schema_version == 1 and run.legacy_evidence_status == "not_assessed"
    run.outputs_json = '{"x": 1}'
    with pytest.raises(ImmutablePayloadError):
        session.commit()
    session.rollback()
    run.artifacts_json = "[]"
    with pytest.raises(ImmutablePayloadError):
        session.commit()
    session.rollback()
    run.adopted = True
    session.commit()
    assert run.adopted is True and run.outputs_json == "{}"


def test_run_artifacts_json_set_before_insert_is_kept(session):
    proposal = _proposal(session)
    run = EngineRun(proposal_id=proposal.id, status="ok", inputs_json="{}", outputs_json="{}", versions_json="{}",
                    artifacts_json=json.dumps(["a"]))
    session.add(run)
    session.commit()
    assert run.artifacts_json == '["a"]'


def test_frozen_baseline_only_supersedes(session):
    baseline = _baseline(session, _proposal(session))
    baseline.boundary = "changed"
    with pytest.raises(ImmutablePayloadError):
        session.commit()
    session.rollback()
    baseline.status = "working"
    with pytest.raises(ImmutablePayloadError):
        session.commit()
    session.rollback()
    baseline.status = "superseded"
    baseline.version = 2
    session.commit()
    baseline.version = 3
    with pytest.raises(ImmutablePayloadError):
        session.commit()
    session.rollback()
    baseline.boundary = "again"
    with pytest.raises(ImmutablePayloadError):
        session.commit()


def test_working_baseline_is_editable_and_freezes(session):
    baseline = _baseline(session, _proposal(session), status="working")
    baseline.boundary = "edited"
    baseline.status = "frozen"
    baseline.canonical_sha256 = "abc"
    session.commit()
    assert baseline.status == "frozen"


def test_artifact_never_updates(session):
    artifact = EstimationArtifact(sha256="a" * 64, name="n", content=b"x")
    session.add(artifact)
    session.commit()
    artifact.name = "other"
    with pytest.raises(ImmutablePayloadError):
        session.commit()


def test_migration_0011_upgrades_and_marks_existing_runs():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0011_estimation_evidence.py"
    spec = importlib.util.spec_from_file_location("m0011", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "0011" and migration.down_revision == "0010"

    new_tables = ["estimate_baseline", "estimation_artifact", "engine_run_trace", "estimate_audit_event"]
    new_columns = ["baseline_id", "schema_version", "inputs_sha256", "outputs_sha256", "artifacts_json",
                   "legacy_evidence_status"]
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine, tables=[t for n, t in SQLModel.metadata.tables.items() if n not in new_tables])
    run_id = uuid4().hex
    with Session(engine) as seeding:
        proposal_id = _proposal(seeding).id.hex
    with engine.begin() as conn:  # the schema 0010 left
        conn.exec_driver_sql("DROP TABLE engine_run")
        conn.exec_driver_sql(
            "CREATE TABLE engine_run (id CHAR(32) PRIMARY KEY, proposal_id CHAR(32) NOT NULL REFERENCES proposal (id) "
            "ON DELETE CASCADE, created_at DATETIME NOT NULL, created_by VARCHAR NOT NULL, status VARCHAR NOT NULL, "
            "reason VARCHAR, inputs_json VARCHAR NOT NULL, outputs_json VARCHAR NOT NULL, versions_json VARCHAR NOT "
            "NULL, adopted BOOLEAN NOT NULL)")
        conn.exec_driver_sql(  # an existing run, written before the new columns existed
            "INSERT INTO engine_run (id, proposal_id, created_at, created_by, status, inputs_json, outputs_json, "
            f"versions_json, adopted) VALUES ('{run_id}', '{proposal_id}', '2026-01-01 00:00:00', 'mcp', 'ok', '{{}}', "
            "'{}', '{}', 0)")

    def migrate(step):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()

    def shape():
        inspector = inspect(engine)
        return set(inspector.get_table_names()), {c["name"] for c in inspector.get_columns("engine_run")}

    tables, columns = shape()
    assert not set(new_tables) & tables and not set(new_columns) & columns

    migrate(migration.upgrade)
    tables, columns = shape()
    assert set(new_tables) <= tables and set(new_columns) <= columns
    with engine.connect() as conn:
        row = conn.exec_driver_sql(
            f"SELECT legacy_evidence_status, schema_version, baseline_id FROM engine_run WHERE id = '{run_id}'").one()
    assert tuple(row) == ("not_assessed", 1, None)
    inspector = inspect(engine)
    for name in new_tables:
        assert {c["name"] for c in inspector.get_columns(name)} == {
            c.name for c in SQLModel.metadata.tables[name].columns}
    assert {c["name"] for c in inspector.get_columns("engine_run")} == {
        c.name for c in SQLModel.metadata.tables["engine_run"].columns}

    migrate(migration.downgrade)
    tables, columns = shape()
    assert not set(new_tables) & tables and not set(new_columns) & columns
    engine.dispose()
