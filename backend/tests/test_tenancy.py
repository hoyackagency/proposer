"""One organization per session (NRST-17, app/core/tenancy.py), on the suite's SQLite: what a scoped session sees,
what it stamps, and what it refuses. tests/test_auth_postgres.py asks the same over HTTP with real sign-ins."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, update
from sqlmodel import Session, select

from app.core import db, tenancy
from app.models import (Campaign, CatalogCostVersion, Client, LaborRole, OfferingBlueprint, OfferingCommercial,
                        OfferingTemplateActivation, OfferingVersion, Proposal, QARecord)
from app.models.quote import CatalogItem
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


def test_offer_template_tables_are_stamped_and_scoped(scoped):
    acme, globex = uuid4(), uuid4()
    ours = scoped(acme)
    campaign = Campaign(name="O", kind="offering", offering_key="o")
    item = CatalogItem(name="I", kind="recurring_service", billing="monthly", unit_price=Decimal("0"))
    ours.add_all([campaign, item]); ours.commit()
    rows = [OfferingTemplateActivation(commercial_template="stub"),
            OfferingCommercial(offering_id=campaign.id, commercial_template="stub", template_version="1"),
            OfferingVersion(offering_id=campaign.id, number=1, commercial_template="stub", template_version="1",
                            content_json="{}", content_hash="h"),
            CatalogCostVersion(catalog_item_id=item.id, unit_cost=Decimal("1"), effective_from=date(2026, 1, 1)),
            LaborRole(key="l1", name="L1")]
    ours.add_all(rows); ours.commit()
    for row in rows:
        assert row.organization_id == acme
        assert scoped(globex).exec(select(type(row))).all() == [] and scoped(globex).get(type(row), row.id) is None
        assert len(scoped(acme).exec(select(type(row))).all()) == 1
    theirs = scoped(globex); theirs.add(LaborRole(key="x", name="X", organization_id=acme))
    with pytest.raises(HTTPException) as refused: theirs.flush()
    assert refused.value.status_code == 404


def _blueprint(**fields) -> OfferingBlueprint:
    return OfferingBlueprint(**{"name": "B", "commercial_template": "stub", "template_version": "1", "content_json": "{}",
                                "content_hash": "h", **fields})


def test_a_blueprint_is_private_until_shared_and_never_writable_elsewhere(scoped):
    acme, globex = uuid4(), uuid4()
    ours = scoped(acme)
    private, shared = _blueprint(name="Private"), _blueprint(name="Shared", shared=True)
    ours.add_all([private, shared]); ours.commit()
    assert (private.organization_id, shared.organization_id, private.shared, private.status) == (acme, acme, False, "active")
    assert OfferingBlueprint not in tenancy.OFFER_TEMPLATE_MODELS            # its read rule is its own
    private_id, shared_id = private.id, shared.id
    def seen(organization_id):
        session = scoped(organization_id)
        return sorted(row.name for row in session.exec(select(OfferingBlueprint)).all())
    assert seen(acme) == ["Private", "Shared"] and seen(globex) == ["Shared"]
    assert scoped(globex).get(OfferingBlueprint, private_id) is None
    assert scoped(globex).exec(select(func.count()).select_from(OfferingBlueprint)).one() == 1
    # readable there, never writable: a loaded row, a bulk update and a bulk delete
    theirs = scoped(globex)
    row = theirs.get(OfferingBlueprint, shared_id); row.shared = False; theirs.add(row)
    with pytest.raises(HTTPException) as refused: theirs.flush()
    assert refused.value.status_code == 404
    theirs.rollback()
    theirs.exec(update(OfferingBlueprint).values(name="Taken", shared=False)); theirs.commit()
    theirs.exec(delete(OfferingBlueprint)); theirs.commit()
    assert seen(acme) == ["Private", "Shared"] and seen(globex) == ["Shared"]
    forged = scoped(globex); forged.add(_blueprint(name="Forged", organization_id=acme, shared=True))
    with pytest.raises(HTTPException): forged.flush()
    # unsharing or archiving removes it elsewhere; the owner still has both
    for change in ({"shared": False}, {"shared": True, "status": "archived"}):
        mine = scoped(acme); row = mine.get(OfferingBlueprint, shared_id)
        for name, value in change.items(): setattr(row, name, value)
        mine.add(row); mine.commit()
        assert seen(globex) == [] and scoped(globex).get(OfferingBlueprint, shared_id) is None and len(seen(acme)) == 2
    with Session(db.engine) as everything:                                  # a session nobody scoped sees and writes all
        everything.add(_blueprint(name="Local")); everything.commit()
        assert len(everything.exec(select(OfferingBlueprint)).all()) == 3
    assert seen(globex) == [] and len(seen(acme)) == 2                      # a private row with no organization is nobody's


def test_a_shared_blueprint_cannot_be_deleted_by_the_organization_that_only_reads_it(scoped):
    """A shared, active blueprint loads in another organization's session, so `session.delete` on the loaded row has to
    be refused at the flush like any other write of it: 404, and the row stays. The owner's own deletes still go through."""
    acme, globex = uuid4(), uuid4()
    ours = scoped(acme)
    shared, campaign, client = _blueprint(name="Shared", shared=True), Campaign(name="O", kind="offering", offering_key="o"), \
        Client(company_name="Ours Co")
    ours.add_all([shared, campaign, client]); ours.commit()
    shared_id, campaign_id, client_id = shared.id, campaign.id, client.id
    theirs = scoped(globex)
    row = theirs.get(OfferingBlueprint, shared_id)
    assert row is not None and row.organization_id == acme                  # readable there
    theirs.delete(row)
    with pytest.raises(HTTPException) as refused: theirs.commit()
    assert (refused.value.status_code, refused.value.detail) == (404, "OfferingBlueprint not found")
    theirs.rollback()
    with Session(db.engine) as everything:
        assert everything.get(OfferingBlueprint, shared_id).name == "Shared"
    assert scoped(globex).get(OfferingBlueprint, shared_id) is not None and scoped(acme).get(OfferingBlueprint, shared_id) is not None
    # a row of the session's own organization is deleted as before: a blueprint, a campaign and a client
    mine = scoped(acme)
    for model, row_id in ((OfferingBlueprint, shared_id), (Campaign, campaign_id), (Client, client_id)):
        mine.delete(mine.get(model, row_id))
    mine.commit()
    with Session(db.engine) as everything:
        assert [everything.get(model, row_id) for model, row_id in (
            (OfferingBlueprint, shared_id), (Campaign, campaign_id), (Client, client_id))] == [None, None, None]


def test_assign_organization_moves_the_offer_template_tables_with_their_parents(scoped, capsys):
    acme, globex = uuid4(), uuid4()
    def five_tables(session, key):
        campaign = Campaign(name=key, kind="offering", offering_key=key)
        item = CatalogItem(name=key, kind="recurring_service", billing="monthly", unit_price=Decimal("0"))
        session.add_all([campaign, item]); session.commit()
        session.add_all([OfferingTemplateActivation(commercial_template="stub"),
                         OfferingCommercial(offering_id=campaign.id, commercial_template="stub", template_version="1"),
                         OfferingVersion(offering_id=campaign.id, number=1, commercial_template="stub", template_version="1",
                                         content_json="{}", content_hash="h"),
                         CatalogCostVersion(catalog_item_id=item.id, unit_cost=Decimal("1"), effective_from=date(2026, 1, 1)),
                         LaborRole(key="l1", name=key)])
        session.commit()
    with Session(db.engine) as everything:
        five_tables(everything, "legacy")                               # from before sign-in: no organization
    five_tables(scoped(globex), "theirs")
    new = (OfferingTemplateActivation, OfferingCommercial, OfferingVersion, CatalogCostVersion, LaborRole)
    assert assign_organization.main([str(acme), "--campaigns", "--catalog", "--dry-run"]) == 0
    assert all(scoped(acme).exec(select(model)).all() == [] for model in new)
    assert assign_organization.main([str(acme), "--campaigns", "--catalog"]) == 0
    printed = capsys.readouterr().out
    for table in ("offering_commercial", "offering_version", "offering_template_activation", "catalog_cost_version", "labor_role"):
        assert f"{table}: 1 given {acme}" in printed, table
    for model in new:
        assert len(scoped(acme).exec(select(model)).all()) == 1 and len(scoped(globex).exec(select(model)).all()) == 1, model
    with Session(db.engine) as everything:
        assert all(everything.exec(select(model).where(model.organization_id.is_(None))).all() == [] for model in new)


def test_assign_organization_moves_blueprints_saved_without_an_organization(scoped, capsys):
    """A blueprint saved while sign-in was off has no organization; --campaigns gives it one, with the offerings it
    was captured from, and leaves another organization's alone."""
    acme, globex = uuid4(), uuid4()
    def blueprint(session, name):
        session.add(OfferingBlueprint(name=name, commercial_template="stub", template_version="1", content_json="{}",
                                      content_hash="h"))
        session.commit()
    with Session(db.engine) as everything:
        blueprint(everything, "Legacy")
    blueprint(scoped(globex), "Theirs")
    names = lambda organization: [each.name for each in scoped(organization).exec(select(OfferingBlueprint)).all()]
    assert assign_organization.main([str(acme)]) == 0 and names(acme) == []            # not without --campaigns
    assert assign_organization.main([str(acme), "--campaigns", "--dry-run"]) == 0 and names(acme) == []
    assert "offering_blueprint: 1 would be given" in capsys.readouterr().out
    assert assign_organization.main([str(acme), "--campaigns"]) == 0
    assert f"offering_blueprint: 1 given {acme}" in capsys.readouterr().out
    assert names(acme) == ["Legacy"] and names(globex) == ["Theirs"]
