"""Meeting recordings are an internal-workspace integration (OD-6): every recordings route, and importing a recording as
a proposal source, refuses a client or partner workspace (403) and works as before for an internal one. The deployment
switch stays `conch_enabled` (503 when off). Other proposal source routes are unaffected for a client workspace."""

from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from northstar_auth import Principal
from sqlmodel import Session, SQLModel

import app.core.db as db
from app.core import auth
from app.core.config import get_settings
from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal
from app.services import conch_client
from tests.conch_fakes import FakeConch
from tests.settings_fixtures import ACME, CLIENT_ORG, KINDS

REFUSAL = "This operation requires an internal workspace."
PARTNER_ORG = uuid4()
SUBMISSION = uuid4()


def recordings_routes(proposal_id: UUID) -> list[tuple[str, str, dict | None]]:
    base = f"/api/v1/proposals/{proposal_id}/recordings"
    return [
        ("GET", base, None),
        ("POST", base, None),
        ("POST", f"{base}/{SUBMISSION}/start", {"attempt": 1, "approved": True}),
        ("POST", f"{base}/{SUBMISSION}/cancel", None),
        ("POST", f"{base}/{SUBMISSION}/retry", None),
        ("POST", f"{base}/{SUBMISSION}/reconcile", None),
        ("POST", f"/api/v1/proposals/{proposal_id}/sources/recordings", {"job_id": str(uuid4())}),
    ]


class _Key:
    """A machine key of the given organization: no person, so no membership lookup."""

    def __init__(self, organization_id) -> None:
        self.principal = Principal(person=None, organization_id=organization_id, organization_slug="org", role="member",
                                   via="api_key")

    def get_principal(self, _request) -> Principal:
        return self.principal

    def check_app(self, principal: Principal, app_key: str, *_needed) -> None:
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'recordings.db'}")
    SQLModel.metadata.create_all(engine)

    def override():
        with Session(engine) as session:
            yield session

    settings = get_settings()
    monkeypatch.setattr(settings, "supabase_url", "https://project.supabase.test")
    monkeypatch.setattr(settings, "conch_enabled", True)
    monkeypatch.setattr(settings, "conch_service_id", "conch")
    monkeypatch.setattr(settings, "conch_max_upload_size_mb", 1)
    monkeypatch.setattr(settings, "conch_spool_dir", str(tmp_path / "spool"))
    monkeypatch.setitem(KINDS, PARTNER_ORG, "partner")
    fake = FakeConch()
    monkeypatch.setattr(conch_client, "TRANSPORT", fake.transport)
    app.dependency_overrides[get_session] = override

    def sign_in(organization_id) -> TestClient:
        key = _Key(organization_id)
        monkeypatch.setattr(auth, "get_auth", lambda: key)
        return TestClient(app)

    yield sign_in, engine, fake
    app.dependency_overrides.pop(get_session, None)
    engine.dispose()


def make_proposal(engine, organization_id) -> UUID:
    with Session(engine) as session:
        client = Client(company_name="Golden Co", organization_id=organization_id)
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Pilot", organization_id=organization_id)
        session.add(proposal)
        session.commit()
        return proposal.id


@pytest.mark.parametrize("organization_id", [CLIENT_ORG, PARTNER_ORG], ids=["client", "partner"])
@pytest.mark.parametrize("index", range(7))
def test_a_client_or_partner_workspace_is_refused_every_recordings_route(env, organization_id, index):
    sign_in, engine, fake = env
    method, path, body = recordings_routes(make_proposal(engine, organization_id))[index]
    refused = sign_in(organization_id).request(method, path, json=body)
    assert refused.status_code == 403, (path, refused.text)
    assert refused.json()["code"] == "insufficient_role"
    assert refused.json()["detail"] == REFUSAL
    assert fake.calls == []  # refused before any call to the recordings service


@pytest.mark.parametrize("index", range(7))
def test_an_internal_workspace_reaches_every_recordings_route(env, index):
    sign_in, engine, _ = env
    method, path, body = recordings_routes(make_proposal(engine, ACME))[index]
    answer = sign_in(ACME).request(method, path, json=body)
    # Past the gate: the list answers, the empty upload fails validation, the unknown recording is not found.
    assert answer.status_code != 403, (path, answer.text)
    assert answer.status_code < 500 or answer.status_code == 503


def test_an_internal_workspace_keeps_the_deployment_switch(env, monkeypatch):
    sign_in, engine, _ = env
    proposal_id = make_proposal(engine, ACME)
    http = sign_in(ACME)
    assert http.get(f"/api/v1/proposals/{proposal_id}/recordings").status_code == 200
    monkeypatch.setattr(get_settings(), "conch_enabled", False)
    assert http.post(f"/api/v1/proposals/{proposal_id}/recordings").status_code == 503
    imported = http.post(f"/api/v1/proposals/{proposal_id}/sources/recordings", json={"job_id": str(uuid4())})
    assert imported.status_code == 503


def test_a_client_workspace_keeps_its_other_source_routes(env):
    sign_in, engine, _ = env
    proposal_id = make_proposal(engine, CLIENT_ORG)
    http = sign_in(CLIENT_ORG)
    assert http.get(f"/api/v1/proposals/{proposal_id}/sources").status_code == 200
    note = http.post(f"/api/v1/proposals/{proposal_id}/sources/notes", json={"title": "Call", "text": "Scope notes."})
    assert note.status_code == 201, note.text
    document = http.post(f"/api/v1/proposals/{proposal_id}/sources/documents",
                         files={"file": ("scope.txt", b"Scope of work.", "text/plain")})
    assert document.status_code != 403, document.text


def test_capabilities_say_disabled_to_a_client_workspace(env):
    sign_in, _, fake = env
    answer = sign_in(CLIENT_ORG).get("/api/v1/integrations/conch/capabilities")
    assert answer.status_code == 200
    assert answer.json()["enabled"] is False and answer.json()["ok"] is False
    assert "Conch" not in (answer.json()["error"] or "")
    assert fake.calls == []
    assert sign_in(ACME).get("/api/v1/integrations/conch/capabilities").json()["enabled"] is True
