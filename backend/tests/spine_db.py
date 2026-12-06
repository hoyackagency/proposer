"""A scratch Postgres database built the way the shared database is: the spine's `core` migrations, its app schemas and
roles. tests/test_auth_postgres.py and tests/test_proposal_owner_postgres.py use it.

    AUTH_TEST_POSTGRES_URL   a superuser URL of the server, e.g. postgresql://postgres:postgres@127.0.0.1:5432
    SPINE_PATH               the northstar-spine checkout (default ../northstar-spine, beside this repo)
"""
import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import URL, create_engine, make_url, text

REPO_ROOT = Path(__file__).resolve().parents[2]
SPINE_PATH = (REPO_ROOT / os.environ.get("SPINE_PATH", "../northstar-spine")).resolve()
SERVER = os.environ.get("AUTH_TEST_POSTGRES_URL")
APP_ROLE = "proposer_app"
AVAILABLE = bool(SERVER) and (SPINE_PATH / "alembic.ini").is_file()


def _server() -> URL:
    return make_url(SERVER).set(drivername="postgresql+psycopg")


def _maintenance(statement: str) -> None:
    engine = create_engine(_server().set(database="template1"), isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(text(statement))
    engine.dispose()


def drop_database(name: str) -> None:
    _maintenance(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def app_url(name: str, password: str) -> URL:
    return _server().set(database=name, username=APP_ROLE, password=password)


def fresh_spine_database(name: str, app_password: str) -> URL:
    """Drop and create the database `name`, build `core` in it, and return its superuser URL. proposer_app is given
    `app_password` where the role has no password yet (roles belong to the whole server)."""
    superuser_url = _server().set(database=name)
    drop_database(name)
    _maintenance(f"CREATE DATABASE {name} TEMPLATE template0")
    engine = create_engine(superuser_url)
    try:
        with engine.begin() as conn:
            conn.execute(text((SPINE_PATH / "scripts" / "supabase_stub.sql").read_text()))
        spine = subprocess.run(  # in its own process: the spine's alembic.ini reconfigures logging
            [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=SPINE_PATH, capture_output=True, text=True,
            env={**os.environ, "SPINE_DATABASE_URL": superuser_url.render_as_string(hide_password=False),
                 "PYTHONDONTWRITEBYTECODE": "1"},
        )
        assert spine.returncode == 0, f"the spine migrations failed:\n{spine.stdout}\n{spine.stderr}"
        with engine.begin() as conn:
            conn.execute(text((SPINE_PATH / "scripts" / "app_schemas.sql").read_text()))
            conn.execute(text((SPINE_PATH / "scripts" / "app_roles.sql").read_text()))
            if not conn.scalar(text("select rolpassword is not null from pg_authid where rolname = :r"),
                               {"r": APP_ROLE}):
                conn.execute(text(f"ALTER ROLE {APP_ROLE} PASSWORD '{app_password.replace(chr(39), chr(39) * 2)}'"))
    finally:
        engine.dispose()
    return superuser_url
