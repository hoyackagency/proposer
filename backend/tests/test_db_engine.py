"""The application engine pre-pings pooled connections (roadmap quick win 2; WS15 pre-ping)."""

import sys
import types

from sqlalchemy.pool import QueuePool

import app.core.db as db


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
    engine = db.build_engine("postgresql+psycopg2://proposer:secret@db:5432/proposer")
    try:
        assert engine.dialect.name == "postgresql"
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool._pre_ping is True
    finally:
        engine.dispose()


def test_sqlite_engine_is_unchanged_apart_from_pre_ping(tmp_path):
    engine = db.build_engine(f"sqlite:///{tmp_path / 'proposer.db'}")
    try:
        assert engine.dialect.name == "sqlite"
        assert engine.pool._pre_ping is True  # harmless on SQLite, which never loses a connection to a server
        with engine.connect() as connection:
            assert connection.exec_driver_sql("select 1").scalar() == 1
    finally:
        engine.dispose()
