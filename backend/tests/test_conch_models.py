"""Conch persistence: unique keys, tombstone on proposal delete, and migration 0009."""

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

import app.core.db as db
from app.models import (ConchEventInbox, ConchSubmission, Client, Proposal, ProposalDefinitionSnapshot,
                        ProposalSource)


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


def _submission(proposal, **kw) -> ConchSubmission:
    values = dict(proposal_id=proposal.id, proposal_ref=proposal.id, service_id="svc", submission_key=str(uuid4()),
                  filename="a.mp3", content_type="audio/mpeg", size_bytes=3, sha256="0" * 64, outcome="uploading")
    values.update(kw)
    return ConchSubmission(**values)


def _source(proposal, **kw) -> ProposalSource:
    values = dict(proposal_id=proposal.id, kind="conch_transcript", title="T", text="x", revision="r1",
                  service_id="svc", job_id="j1")
    values.update(kw)
    return ProposalSource(**values)


def test_submission_key_and_job_mapping_are_unique(session):
    p = _proposal(session)
    session.add(_submission(p, submission_key="k1", job_id="j1"))
    session.commit()
    session.add(_submission(p, submission_key="k1"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    session.add(_submission(p, job_id="j1"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    session.add(_submission(p))
    session.add(_submission(p))
    session.commit()  # job_id None twice is fine
    assert len(session.exec(select(ConchSubmission)).all()) == 3


def test_inbox_event_id_unique_per_service(session):
    def event(service, event_id):
        return ConchEventInbox(service_id=service, event_id=event_id, event_type="transcript.ready", job_id="j",
                               attempt=1, payload="{}", payload_sha256="0" * 64, state="pending")

    session.add(event("a", "e1"))
    session.add(event("b", "e1"))
    session.commit()
    session.add(event("a", "e1"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_conch_source_unique_per_revision_documents_unconstrained(session):
    p = _proposal(session)
    session.add(_source(p))
    session.commit()
    session.add(_source(p))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    session.add(_source(p, revision="r2"))  # a new revision of the same job is a new row
    # documents and notes carry no service/job: NULLs never collide
    session.add(_source(p, kind="document", service_id=None, job_id=None, revision="h"))
    session.add(_source(p, kind="document", service_id=None, job_id=None, revision="h"))
    session.commit()
    assert len(session.exec(select(ProposalSource)).all()) == 4


def test_proposal_delete_keeps_submission_tombstone_and_removes_sources(session):
    p = _proposal(session)
    proposal_id = p.id
    submission = _submission(p, job_id="j1")
    session.add(submission)
    session.add(_source(p))
    session.add(ProposalDefinitionSnapshot(proposal_id=proposal_id, text="t", manifest_json="{}", definition_hash="h"))
    session.commit()
    session.delete(p)
    session.commit()
    session.expire_all()
    kept = session.exec(select(ConchSubmission)).one()
    assert kept.proposal_id is None and kept.proposal_ref == proposal_id
    assert session.exec(select(ProposalSource)).all() == []
    assert session.exec(select(ProposalDefinitionSnapshot)).all() == []


def test_proposal_source_backed_defaults_false(session):
    assert _proposal(session).source_backed is False


def test_migration_0009_upgrades_and_downgrades_on_sqlite():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0009_conch_sources.py"
    spec = importlib.util.spec_from_file_location("m0009", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "0009" and migration.down_revision == "0008"

    new_tables = ["conchsubmission", "concheventinbox", "proposalsource", "proposaldefinitionsnapshot"]
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    # the schema 0008 left: no 0009/0011/0015 tables, engine_run without its 0011 columns
    later = new_tables + ["estimate_baseline", "estimation_artifact", "engine_run_trace", "estimate_audit_event",
                          "engine_run", "planning_document", "planning_document_version"]
    SQLModel.metadata.create_all(engine, tables=[t for n, t in SQLModel.metadata.tables.items() if n not in later])
    with engine.begin() as conn:  # no new tables, no source_backed
        conn.exec_driver_sql(
            "CREATE TABLE engine_run (id CHAR(32) PRIMARY KEY, proposal_id CHAR(32) NOT NULL REFERENCES proposal (id) "
            "ON DELETE CASCADE, created_at DATETIME NOT NULL, created_by VARCHAR NOT NULL, status VARCHAR NOT NULL, "
            "reason VARCHAR, inputs_json VARCHAR NOT NULL, outputs_json VARCHAR NOT NULL, versions_json VARCHAR NOT "
            "NULL, adopted BOOLEAN NOT NULL)")
        conn.exec_driver_sql("ALTER TABLE proposal DROP COLUMN source_backed")

    def migrate(step):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()

    def shape():
        inspector = inspect(engine)
        return set(inspector.get_table_names()), {c["name"] for c in inspector.get_columns("proposal")}

    tables, columns = shape()
    assert not set(new_tables) & tables and "source_backed" not in columns

    migrate(migration.upgrade)
    tables, columns = shape()
    assert set(new_tables) <= tables and "source_backed" in columns
    inspector = inspect(engine)
    assert {c["name"] for c in inspector.get_columns("conchsubmission")} == {
        c.name for c in SQLModel.metadata.tables["conchsubmission"].columns}
    assert {c["name"] for c in inspector.get_columns("proposalsource")} == {
        c.name for c in SQLModel.metadata.tables["proposalsource"].columns}

    migrate(migration.downgrade)
    tables, columns = shape()
    assert not set(new_tables) & tables and "source_backed" not in columns
    engine.dispose()
