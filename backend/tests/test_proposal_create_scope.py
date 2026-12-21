"""Scope of work at creation (Phase 12 FB-29): POST /proposals with `scope` stores it in the same request as one selected
note source titled "Scope of work", so the writer reads it from the first write through the source-backed definition."""

from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.main import app
from app.models import Client, Proposal, ProposalSource
from tests.settings_fixtures import ACME, GLOBEX, bound_key, http, person, signed_in  # noqa: F401
from tests.test_offering_binding import offering

SCOPE = "Build a client portal\nwith single sign-on and a status page."


@pytest.fixture(autouse=True)
def _no_msa_check(monkeypatch):
    # The MSA template files live in the gitignored docs directory; the template check is not under test here.
    monkeypatch.setattr("app.api.routes.proposals._validate_msa_template", lambda *args, **kwargs: None)


@pytest.fixture
def api(db_session):
    return TestClient(app)


def _client(session: Session, organization_id=None) -> str:
    client = Client(company_name="Co", organization_id=organization_id)
    session.add(client)
    session.commit()
    return str(client.id)


def _sources(session: Session, proposal_id: str) -> list[ProposalSource]:
    session.expire_all()
    return list(session.exec(select(ProposalSource).where(ProposalSource.proposal_id == UUID(proposal_id))).all())


def _create(api, client_id: str, **extra):
    return api.post("/api/v1/proposals", json={"client_id": client_id, "title": "Portal", **extra})


def test_scope_is_stored_as_one_selected_scope_of_work_note(api, db_session):
    response = _create(api, _client(db_session), scope=f"  {SCOPE}\x00  ")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source_backed"] is True
    [source] = _sources(db_session, body["id"])
    assert (source.kind, source.title, source.selected, source.text, source.archived) == (
        "notes", "Scope of work", True, SCOPE, False)


def test_scope_reaches_the_definition_and_its_manifest(api, db_session):
    proposal_id = _create(api, _client(db_session), scope=SCOPE).json()["id"]
    [source] = _sources(db_session, proposal_id)
    definition = api.get(f"/api/v1/proposals/{proposal_id}/definition")
    assert definition.status_code == 200, definition.text
    assert SCOPE in definition.json()["text"]
    assert str(source.id) in {entry.get("source_id") for entry in definition.json()["manifest"]}


@pytest.mark.parametrize("extra", [{"scope": " \n\t "}, {"scope": ""}, {"scope": None}, {}])
def test_blank_or_missing_scope_creates_no_source(api, db_session, extra):
    response = _create(api, _client(db_session), **extra)
    assert response.status_code == 200, response.text
    assert _sources(db_session, response.json()["id"]) == []
    assert response.json()["source_backed"] is False  # the creation default (null-row document defaults)


def test_scope_over_the_limit_is_refused_and_nothing_is_written(api, db_session):
    response = _create(api, _client(db_session), scope="x" * 100_001)
    assert response.status_code == 422, response.text
    db_session.expire_all()
    assert db_session.exec(select(Proposal)).all() == []
    assert db_session.exec(select(ProposalSource)).all() == []


def test_scope_and_offering_binding_both_apply(api, db_session):
    offering(api)
    response = _create(api, _client(db_session), scope=SCOPE, msa_template="none", offering_key="greenfield")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["offering_key"] == "greenfield"
    assert body["source_backed"] is True
    [source] = _sources(db_session, body["id"])
    assert (source.title, source.text, source.selected) == ("Scope of work", SCOPE, True)


def test_private_only_create_with_scope_stores_it(signed_in, db_session):
    client = signed_in(bound_key("member"), membership_role="member")
    response = _create(client, _client(db_session, ACME), scope=SCOPE)
    assert response.status_code == 200, response.text
    assert response.json()["proposal_template"] == "default"
    [source] = _sources(db_session, response.json()["id"])
    assert (source.title, source.text) == ("Scope of work", SCOPE)


def test_another_organization_cannot_read_the_scope(signed_in, db_session):
    acme = signed_in(person("owner"))
    globex = signed_in(person("owner", GLOBEX))
    proposal_id = _create(acme, _client(db_session, ACME), scope=SCOPE).json()["id"]
    assert [s["title"] for s in acme.get(f"/api/v1/proposals/{proposal_id}/sources").json()] == ["Scope of work"]
    assert globex.get(f"/api/v1/proposals/{proposal_id}/sources").status_code == 404
    assert globex.get(f"/api/v1/proposals/{proposal_id}/definition").status_code == 404
