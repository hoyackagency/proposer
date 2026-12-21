from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.models.oauth import (
    OAuthAssertionJti,
    OAuthAuthorizationRequest,
    OAuthClient,
    OAuthCode,
    OAuthGrant,
    OAuthToken,
)


def test_oauth_migration():
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    assert scripts.get_heads() == ["0042"]
    revision = scripts.get_revision("0042")
    assert revision.down_revision == "0041"
    with sa.create_engine("sqlite://").begin() as connection, Operations.context(MigrationContext.configure(connection)):
        revision.module.upgrade()
        for model in (OAuthClient, OAuthAuthorizationRequest, OAuthCode, OAuthGrant, OAuthToken, OAuthAssertionJti):
            meta = model.__table__
            inspector = sa.inspect(connection)
            assert {c["name"]: c["nullable"] for c in inspector.get_columns(meta.name)} == {
                c.name: c.nullable for c in meta.columns}
            assert {i["name"] for i in inspector.get_indexes(meta.name)} == {i.name for i in meta.indexes}
        revision.module.downgrade()
        assert not sa.inspect(connection).get_table_names()
