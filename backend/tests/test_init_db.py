"""init_db: Postgres is migrated by Alembic, any other database is built with create_all; the seeds follow either way."""

from types import SimpleNamespace

from sqlalchemy import inspect
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

import app.core.db as db
from app.models import AgentConfig, Campaign, OrgSettingsRow


def test_init_db_on_sqlite_uses_create_all_and_seeds(monkeypatch) -> None:
    engine = db.make_engine("sqlite://", poolclass=StaticPool)
    monkeypatch.setattr(db, "engine", engine)
    try:
        db.init_db()
        tables = set(inspect(engine).get_table_names())
        with Session(engine) as session:
            keys = set(session.exec(select(AgentConfig.agent_key)).all())
            campaigns = set(session.exec(select(Campaign.name)).all())
            null_row = session.exec(select(OrgSettingsRow)).one()
    finally:
        engine.dispose()
    assert tables == set(SQLModel.metadata.tables)  # every model table and no alembic_version: SQLite never migrates
    assert keys == {"proposal_writer", "visual_art_director", "thunderstaff_writer"}
    assert null_row.organization_id is None
    assert campaigns == {"AI Automation", "ThunderStaff Subscription", "Founding Design Partner"}


def test_init_db_dispatches_on_dialect(monkeypatch) -> None:
    postgres = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    migrated, created = [], []
    monkeypatch.setattr(db, "run_migrations", migrated.append)
    monkeypatch.setattr(SQLModel.metadata, "create_all", lambda *args, **kwargs: created.append(args))
    db.init_db(postgres)
    assert migrated == [postgres]
    assert created == []
