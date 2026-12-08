"""The one engine factory (WS15): pre-ping, SQLite foreign keys, the caller's connect_args, and the timestamp mapping
the schema depends on."""

import sys
import types
from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy import DateTime, event
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.pool import QueuePool, StaticPool
from sqlalchemy.types import TypeDecorator
from sqlmodel import Session, SQLModel

import app.core.db as db
from app.models import AgentRun, Client, Proposal


def stub_psycopg2(monkeypatch) -> None:
    """A psycopg2 that imports but never connects. Building a Postgres engine reads the driver's __version__ and
    paramstyle and imports its extras/extensions modules for the on-connect hooks; no socket is opened until a
    connection is requested, and none is here."""
    module = types.ModuleType("psycopg2")
    module.__version__ = "2.9.9"
    module.paramstyle = "pyformat"
    module.extras = types.ModuleType("psycopg2.extras")
    module.extensions = types.ModuleType("psycopg2.extensions")
    monkeypatch.setitem(sys.modules, "psycopg2", module)
    monkeypatch.setitem(sys.modules, "psycopg2.extras", module.extras)
    monkeypatch.setitem(sys.modules, "psycopg2.extensions", module.extensions)


def test_postgres_engine_pre_pings_pooled_connections(monkeypatch):
    stub_psycopg2(monkeypatch)
    engine = db.make_engine("postgresql+psycopg2://proposer:secret@db:5432/proposer")
    try:
        assert engine.dialect.name == "postgresql"
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool._pre_ping is True
    finally:
        engine.dispose()


def test_sqlite_file_engine_pre_pings_and_connects(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'proposer.db'}")
    try:
        assert engine.dialect.name == "sqlite"
        assert engine.pool._pre_ping is True  # harmless on SQLite, which never loses a connection to a server
        with engine.connect() as connection:
            assert connection.exec_driver_sql("select 1").scalar() == 1
    finally:
        engine.dispose()


def test_sqlite_engine_enforces_foreign_keys():
    """SQLite checks foreign keys only on connections that ask; the factory makes every connection ask."""
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add(AgentRun(proposal_id=uuid4(), agent_name="x", input_json="{}", output_json="{}"))
            with pytest.raises(IntegrityError, match="FOREIGN KEY"):
                session.commit()
    finally:
        engine.dispose()


def datetime_columns():
    """Every (table.column, DateTime type) in the schema, looking through TypeDecorators such as UTCDateTime."""
    for table in SQLModel.metadata.sorted_tables:
        for column in table.columns:
            kind = column.type
            while isinstance(kind, TypeDecorator):
                kind = kind.impl
            if isinstance(kind, DateTime):
                yield f"{table.name}.{column.name}", kind


def test_every_datetime_column_is_timezone_aware():
    """sqlmodel 0.0.48 maps a bare datetime field to UTCDateTime(timezone=True). A different mapping (an older sqlmodel
    on a host, a field annotated for naive storage) must fail here rather than store timestamps without a zone."""
    columns = dict(datetime_columns())
    assert [name for name, kind in columns.items() if kind.timezone is not True] == []
    # 97: offering blueprints add created_at and updated_at.
    # 95: offer templates add eight (activation, commercial and labor_role created_at/updated_at, offering_version.published_at, catalog_cost_version.created_at).
    # 87: generation usage adds created_at (NRST-121); 86: the settings store adds org_settings.updated_at and
    # settings_event.at.
    # 84: machine keys add four (NRST-26); 80: quote lines add created_at/updated_at on catalog_item, offering_item and quote_line, and quote_version
    # created_at; 73: Sales-Funnel-Hub handoffs add created_at; 72: planning documents add created_at/updated_at and
    # version created_at/reviewed_at; 68: estimate comparisons added created_at; 67: write jobs added three; 64:
    # estimate checks added two; 62: estimation evidence added four.
    assert len(columns) == 97


def test_naive_datetime_bind_raises():
    """A naive datetime is refused at the bind, never stored as a guess at its zone."""
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            client = Client(company_name="Acme")
            session.add(client)
            session.commit()
            proposal = Proposal(client_id=client.id, title="Naive")
            session.add(proposal)
            session.commit()

            proposal.created_at = datetime(2026, 1, 1)
            with pytest.raises(StatementError) as refused:
                session.commit()
            assert isinstance(refused.value.orig, ValueError)
    finally:
        engine.dispose()


def test_make_engine_keeps_caller_connect_args():
    """The caller's connect_args are merged with the factory's own check_same_thread entry, not replaced by it."""
    engine = db.make_engine("sqlite://", connect_args={"timeout": 5})
    seen: dict = {}

    @event.listens_for(engine, "do_connect")
    def record(dialect, connection_record, args, kwargs):
        seen.update(kwargs)

    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        engine.dispose()
    assert seen["timeout"] == 5
    assert seen["check_same_thread"] is False
