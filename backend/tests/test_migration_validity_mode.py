"""Revision 0044 only adds a column: every existing proposal is on the workspace default, as it works today."""

from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.models import Proposal
from app.services.adversarial.packet import proposal_binding


def test_existing_proposals_are_on_the_default_and_nothing_else_changes():
    backend = Path(__file__).resolve().parents[1]
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("script_location", str(backend / "alembic"))
    module = ScriptDirectory.from_config(config).get_revision("0044").module
    with sa.create_engine("sqlite://").begin() as connection:
        connection.execute(sa.text("CREATE TABLE proposal (id INTEGER, valid_until DATE)"))
        connection.execute(sa.text("INSERT INTO proposal VALUES (1, '2026-12-31'), (2, NULL)"))
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
        rows = connection.execute(sa.text("SELECT id, valid_until, validity_mode FROM proposal ORDER BY id")).all()
    assert [tuple(row) for row in rows] == [(1, "2026-12-31", "default"), (2, None, "default")]


def test_the_mode_is_no_part_of_what_a_review_binds():
    assert "validity_mode" not in proposal_binding(Proposal(title="t", client_id=None))
