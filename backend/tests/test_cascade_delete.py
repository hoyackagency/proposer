"""Deleting a proposal deletes every row that hangs off it, in the database (WS15 Task 4); a client with proposals
cannot be deleted. SQLite with foreign keys on, through make_engine; the Postgres twin is in
tests/pipeline/test_migrations.py."""

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import make_engine
from tests.full_proposal import assert_client_with_proposals_is_restricted, assert_delete_cascades, build_full_proposal


@pytest.fixture
def engine():
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.mark.parametrize("loaded", [False, True], ids=["database-cascade", "children-loaded"])
def test_session_delete_cascades_every_child(engine, loaded) -> None:
    assert_delete_cascades(engine, loaded=loaded)


def test_client_with_proposals_is_restricted(engine) -> None:
    assert_client_with_proposals_is_restricted(engine)


def test_relationships_are_not_serialized(engine) -> None:
    with Session(engine) as session:
        proposal = build_full_proposal(session)
        assert len(proposal.agent_runs) == 1  # the relationship exists and loads
        dumped = proposal.model_dump()
    assert "agent_runs" not in dumped and "review_panels" not in dumped
    assert dumped["title"] == "Everything attached"
