"""Alembic's environment for the Proposer schema: SQLModel's metadata, migrated on the connection the app hands in.

In process (app.core.db.run_migrations: the app at startup, the migration tests) the caller opens a transaction with
engine.begin() and passes its connection as config.attributes["connection"]. begin_transaction() below joins that
transaction instead of opening its own, so an upgrade commits or rolls back as one unit; the tables and
alembic_version go to the connection's default schema, which is how the pipeline tests migrate a per-test schema
through search_path. Logging stays as app.core.logging configured it: fileConfig would replace the root logger's
handlers and their redaction filter.

From the CLI (alembic -c backend/alembic.ini ...) nothing is handed in: the engine is make_engine on
settings.database_url (DATABASE_URL), and alembic.ini's logging applies.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection
from sqlmodel import SQLModel
from sqlmodel.sql.sqltypes import UTCDateTime

import app.models  # noqa: F401 -- registers every table on SQLModel.metadata
from app.core.config import get_settings
from app.core.db import make_engine

config = context.config
target_metadata = SQLModel.metadata


def render_item(type_, obj, autogen_context):
    """Write SQLModel's UTCDateTime as the column type it creates, so a revision depends on SQLAlchemy alone.

    No import is added: the revision template (script.py.mako) imports sqlalchemy as sa in every revision.
    """
    if type_ == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime(timezone=True)"
    return False


def migrate(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True, render_item=render_item)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("offline (--sql) migrations are not supported: the baseline inspects the database it upgrades")

handed_in = config.attributes.get("connection")
if handed_in is not None:
    migrate(handed_in)
else:
    if config.config_file_name is not None:
        fileConfig(config.config_file_name)
    engine = make_engine(get_settings().database_url)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        raise RuntimeError("SQLite never runs Alembic: set DATABASE_URL to a PostgreSQL URL "
                           "(settings.database_url defaults to a SQLite file when it is unset)")
    try:
        with engine.connect() as connection:
            migrate(connection)
    finally:
        engine.dispose()
