"""Every path that creates a proposal sets its owner membership (staging plan 4, alembic 0032)."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlmodel import Session

from app.core import auth, tenancy
from app.models import ApiCredential, Client, Proposal
from app.services import api_credentials, owners
from tests.settings_fixtures import (  # noqa: F401  (fixtures)
    ACME, ACME_OWNER, OWNERS, bound_key, http, key, person, signed_in,
)


@pytest.fixture(autouse=True)
def _no_msa_check(monkeypatch):
    monkeypatch.setattr("app.api.routes.proposals._validate_msa_template", lambda *args, **kwargs: None)


def _client_of(db_session: Session, organization_id=ACME, membership_id=None) -> UUID:
    client = Client(company_name="Co", organization_id=organization_id, membership_id=membership_id)
    db_session.add(client)
    db_session.commit()
    return client.id


def _owner(db_session: Session, proposal_id: str) -> UUID | None:
    db_session.expire_all()
    return db_session.get(Proposal, UUID(proposal_id)).owner_membership_id


@pytest.fixture
def member_membership(monkeypatch):
    """The signed-in person's membership has a real id (the shared fake answers id=None)."""
    membership = uuid4()

    def resolve(_session, organization_id, *, person_id=None, **_):
        return SimpleNamespace(id=membership, role="member")

    def install():
        monkeypatch.setattr(auth, "resolve_membership", resolve)

    return membership, install


def test_member_owns_the_proposal_they_create(signed_in, db_session, member_membership):
    membership, install = member_membership
    client = signed_in(person("member"))
    install()
    response = client.post("/api/v1/proposals", json={"client_id": str(_client_of(db_session)), "title": "Mine"})
    assert response.status_code == 200, response.text
    assert _owner(db_session, response.json()["id"]) == membership


def test_import_sets_the_owner(signed_in, db_session, member_membership):
    membership, install = member_membership
    client = signed_in(person("member"))
    install()
    response = client.post("/api/v1/proposals/import", json={
        "client_id": str(_client_of(db_session)), "report": {"title": "Scanned"}, "msa_template": "none"})
    assert response.status_code == 200, response.text
    assert _owner(db_session, response.json()["id"]) == membership


def test_org_key_proposal_owned_by_key_creator(signed_in, db_session, monkeypatch):
    creator = uuid4()
    monkeypatch.setattr(api_credentials, "creator_of", lambda session, bearer: creator)
    client = signed_in(key("member"))
    client.headers["Authorization"] = "Bearer prop_test"
    response = client.post("/api/v1/proposals", json={"client_id": str(_client_of(db_session)), "title": "Key"})
    assert response.status_code == 200, response.text
    assert _owner(db_session, response.json()["id"]) == creator


def test_org_key_without_creator_owned_by_org_owner(signed_in, db_session):
    client = signed_in(key("member"))
    response = client.post("/api/v1/proposals", json={"client_id": str(_client_of(db_session)), "title": "Key"})
    assert response.status_code == 200, response.text
    assert _owner(db_session, response.json()["id"]) == ACME_OWNER


def test_membership_bound_key_owner_is_its_membership(db_session):
    membership = uuid4()
    client_id = _client_of(db_session, membership_id=membership)
    tenancy.scope(db_session, ACME, membership, private_only=True)
    proposal = Proposal(client_id=client_id, title="Bound")
    db_session.add(proposal)
    db_session.commit()
    assert (proposal.membership_id, proposal.owner_membership_id) == (membership, membership)


def test_sign_in_off_proposal_has_no_owner(http, db_session):
    response = http.post("/api/v1/proposals", json={"client_id": str(_client_of(db_session, None)), "title": "Off"})
    assert response.status_code == 200, response.text
    db_session.expire_all()
    row = db_session.get(Proposal, UUID(response.json()["id"]))
    assert (row.organization_id, row.owner_membership_id) == (None, None)


def test_scoped_create_with_no_owner_anywhere_is_409(db_session, monkeypatch):
    monkeypatch.setattr(owners, "has_core", lambda session: True)  # as on Postgres
    orphan = uuid4()  # not in OWNERS
    client_id = _client_of(db_session, orphan)
    tenancy.scope(db_session, orphan)
    db_session.add(Proposal(client_id=client_id, title="Nobody"))
    with pytest.raises(HTTPException) as refused:
        db_session.commit()
    assert refused.value.status_code == 409
    db_session.rollback()


def test_api_key_create_records_creator(db_session, monkeypatch):
    creator = uuid4()
    monkeypatch.setattr(api_credentials, "resolve_membership", lambda *a, **k: SimpleNamespace(id=creator))
    made, _ = api_credentials.create(db_session, ACME, "bot", created_by=creator)
    defaulted, _ = api_credentials.create(db_session, ACME, "bot2")
    db_session.commit()
    assert db_session.get(ApiCredential, made.id).created_by_membership_id == creator
    assert db_session.get(ApiCredential, defaulted.id).created_by_membership_id == ACME_OWNER


def test_creator_of_falls_back_to_the_org_owner(db_session):
    credential, secret = api_credentials.create(db_session, ACME, "bot")
    credential.created_by_membership_id = None
    db_session.commit()
    assert api_credentials.creator_of(db_session, secret) == ACME_OWNER
    assert api_credentials.creator_of(db_session, "prop_unknown") is None


def test_assign_organization_sets_owner_and_refuses_ownerless(db_session, monkeypatch):
    monkeypatch.setattr(owners, "has_core", lambda session: True)  # as on Postgres
    from scripts.assign_organization import assign

    client_id = _client_of(db_session, None)
    proposal = Proposal(client_id=client_id, title="Legacy")
    db_session.add(proposal)
    db_session.commit()
    with pytest.raises(owners.NoOwner):
        assign(db_session, uuid4())
    db_session.rollback()
    assign(db_session, ACME)
    db_session.commit()
    db_session.refresh(proposal)
    assert (proposal.organization_id, proposal.owner_membership_id) == (ACME, OWNERS[ACME])


def test_creator_of_uses_an_active_creator(db_session, monkeypatch):
    creator = uuid4()
    credential, secret = api_credentials.create(db_session, ACME, "bot")
    credential.created_by_membership_id = creator
    db_session.commit()
    asked = []

    def active(session, organization_id, membership_id):
        asked.append((organization_id, membership_id))
        return True

    monkeypatch.setattr(owners, "membership_active", active)
    assert api_credentials.creator_of(db_session, secret) == creator
    assert asked == [(ACME, creator)]  # checked against the key's own organization


def test_creator_of_ignores_a_creator_who_left(db_session, monkeypatch):
    credential, secret = api_credentials.create(db_session, ACME, "bot")
    credential.created_by_membership_id = uuid4()  # ended, or a membership of another organization
    db_session.commit()
    monkeypatch.setattr(owners, "membership_active", lambda session, organization_id, membership_id: False)
    assert api_credentials.creator_of(db_session, secret) == ACME_OWNER


def test_scoped_create_without_core_leaves_no_owner(db_session):
    """SQLite has no `core` and no ck_proposal_owner_required: a proposal with no owner to find keeps none."""
    orphan = uuid4()
    client_id = _client_of(db_session, orphan)
    tenancy.scope(db_session, orphan)
    proposal = Proposal(client_id=client_id, title="Nobody")
    db_session.add(proposal)
    db_session.commit()
    assert proposal.owner_membership_id is None
