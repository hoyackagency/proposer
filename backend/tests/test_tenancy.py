"""One organization per session (NRST-17, app/core/tenancy.py), on the suite's SQLite: what a scoped session sees,
what it stamps, and what it refuses. tests/test_auth_postgres.py asks the same over HTTP with real sign-ins."""

from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, update
from sqlmodel import Session, select

from app.core import db, tenancy
from app.models import Campaign, Client, Proposal, QARecord
from scripts import assign_organization


@pytest.fixture
def scoped():
    """scoped(organization_id) -> a session held to that organization; all are closed afterwards."""
    sessions = []

    def make(organization_id):
        session = Session(db.engine)
        tenancy.scope(session, organization_id)
        sessions.append(session)
        return session

    yield make
    for session in sessions:
        session.close()


def _proposal(session, title="Website") -> Proposal:
    client = Client(company_name=f"{title} Co")
    session.add(client)
    session.flush()
    proposal = Proposal(client_id=client.id, title=title)
    session.add(proposal)
    session.flush()
    session.add(QARecord(proposal_id=proposal.id, section="s", question_key="k", question="q", answer="a"))
    session.commit()
    return proposal


def test_new_clients_and_proposals_are_given_the_sessions_organization(scoped):
    acme = uuid4()
    proposal = _proposal(scoped(acme))
    with Session(db.engine) as everything:
        assert everything.get(Proposal, proposal.id).organization_id == acme
        assert everything.exec(select(Client.organization_id)).all() == [acme]


def test_a_session_sees_only_its_organization_however_it_asks(scoped):
    acme, globex = uuid4(), uuid4()
    ours = _proposal(scoped(acme), "Ours")
    theirs = _proposal(scoped(globex), "Theirs")
    session = scoped(acme)
    assert [each.title for each in session.exec(select(Proposal)).all()] == ["Ours"]
    assert [each.company_name for each in session.exec(select(Client)).all()] == ["Ours Co"]
    assert session.get(Proposal, theirs.id) is None and session.get(Client, theirs.client_id) is None
    assert session.get(Proposal, ours.id) is not None
    assert session.exec(select(func.count()).select_from(Proposal)).one() == 1
    assert session.exec(select(Proposal.id)).all() == [ours.id]
    # A table that hangs off proposal_id, asked directly, joined, and by another organization's id.
    assert [each.proposal_id for each in session.exec(select(QARecord)).all()] == [ours.id]
    assert session.exec(select(QARecord).where(QARecord.proposal_id == theirs.id)).all() == []
    assert session.exec(select(Proposal.title).join(QARecord, QARecord.proposal_id == Proposal.id)).all() == ["Ours"]
    with Session(db.engine) as everything:
        assert len(everything.exec(select(Proposal)).all()) == 2 and len(everything.exec(select(QARecord)).all()) == 2


def test_rows_with_no_organization_are_seen_only_by_a_session_that_sees_everything(scoped):
    with Session(db.engine) as everything:
        legacy = _proposal(everything, "Legacy")
        assert legacy.organization_id is None
    assert scoped(uuid4()).exec(select(Proposal)).all() == []


def test_a_proposal_cannot_be_written_with_another_organizations_client(scoped):
    acme, globex = uuid4(), uuid4()
    theirs = _proposal(scoped(globex))
    session = scoped(acme)
    session.add(Proposal(client_id=theirs.client_id, title="Borrowed"))
    with pytest.raises(HTTPException) as refused:
        session.flush()
    assert (refused.value.status_code, refused.value.detail) == (404, "Client not found")


def test_the_database_refuses_a_proposal_whose_client_is_another_organizations():
    from sqlalchemy.exc import IntegrityError

    acme, globex = uuid4(), uuid4()
    with Session(db.engine) as everything:  # nothing in the app stands in the way here: the key has to
        client = Client(company_name="Globex", organization_id=globex)
        everything.add(client)
        everything.flush()
        everything.add(Proposal(client_id=client.id, title="Crossed", organization_id=acme))
        with pytest.raises(IntegrityError):
            everything.flush()


def test_assign_organization_gives_the_unowned_rows_one_and_leaves_the_rest(scoped):
    acme, globex = uuid4(), uuid4()
    with Session(db.engine) as everything:
        _proposal(everything, "Legacy")
    _proposal(scoped(globex), "Theirs")
    with Session(db.engine) as everything:
        assert assign_organization.assign(everything, acme) == {"client": 1, "proposal": 1}
        everything.commit()
        assert assign_organization.assign(everything, acme) == {"client": 0, "proposal": 0}
    assert [each.title for each in scoped(acme).exec(select(Proposal)).all()] == ["Legacy"]
    assert [each.title for each in scoped(globex).exec(select(Proposal)).all()] == ["Theirs"]


def test_every_table_with_a_proposal_id_is_filtered():
    covered = {child.__tablename__ for child in tenancy._proposal_children()}
    assert len(covered) >= 25 and {"qarecord", "write_job"} <= covered  # a new table with a proposal_id joins by itself
    assert "proposal" not in covered and "client" not in covered

def test_bulk_writes_do_not_touch_another_organization(scoped):
    our_org, their_org = uuid4(), uuid4()
    ours = _proposal(scoped(our_org), "Ours")
    theirs = _proposal(scoped(their_org), "Theirs")
    session = scoped(our_org)
    session.execute(update(Proposal).values(title="Updated"))
    session.execute(delete(QARecord))
    session.commit()
    with Session(db.engine) as all_rows:
        assert all_rows.get(Proposal, ours.id).title == "Updated"
        assert all_rows.get(Proposal, theirs.id).title == "Theirs"
        assert all_rows.exec(select(QARecord.proposal_id)).all() == [theirs.id]


def test_campaign_keys_are_unique_per_organization_and_workers_check_ownership(scoped):
    ours, theirs = uuid4(), uuid4()
    first, second = scoped(ours), scoped(theirs)
    first.add(Campaign(name="Our offering", kind="offering", offering_key="standard"))
    second.add(Campaign(name="Their offering", kind="offering", offering_key="standard"))
    first.commit()
    second.commit()
    our_campaign = first.exec(select(Campaign)).one()
    their_campaign = second.exec(select(Campaign)).one()
    assert first.get(Campaign, their_campaign.id) is None
    proposal = _proposal(first)
    with Session(db.engine) as worker:
        assert tenancy.campaign_for_proposal(worker, proposal, their_campaign.id) is None
        assert tenancy.campaign_for_proposal(worker, proposal, our_campaign.id).id == our_campaign.id


def test_company_profiles_follow_organization_even_in_unscoped_workers(scoped):
    from app.schemas.company_profile import CompanyProfile
    from app.services.company_profile import get_profile, save_profile

    ours, theirs = uuid4(), uuid4()
    save_profile(scoped(ours), CompanyProfile(prepared_by="Our team"))
    save_profile(scoped(theirs), CompanyProfile(prepared_by="Their team"))
    with Session(db.engine) as worker:
        assert get_profile(worker, ours).prepared_by == "Our team"
        assert get_profile(worker, theirs).prepared_by == "Their team"
        assert get_profile(worker, uuid4()).past_performance == []
