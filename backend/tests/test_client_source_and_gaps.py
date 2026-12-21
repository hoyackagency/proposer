"""Deal source on clients, the legal-gap view, and the two list filters (spec 2026-10-18-ws17)."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.deps import get_session
from app.main import app
from app.models import Client, Proposal


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


def api(session) -> TestClient:
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def test_create_and_read_source_fields(session) -> None:
    body = {"company_name": "Acme Upwork Lead", "source": "upwork", "source_id": "~021234567890"}
    created = api(session).post("/api/v1/clients", json=body).json()
    assert created["source"] == "upwork" and created["source_id"] == "~021234567890"
    assert created["legal_fields_missing"] == ["entity_type", "formation_jurisdiction", "address"]
    patched = api(session).patch(f"/api/v1/clients/{created['id']}", json={"entity_type": "corporation", "address": "1 Main St"}).json()
    assert patched["legal_fields_missing"] == ["formation_jurisdiction"]


def test_list_filter_incomplete_and_422_on_unknown_value(session) -> None:
    complete = Client(company_name="Done Co", entity_type="LLC", formation_jurisdiction="Texas", address="2 Main St")
    gap = Client(company_name="Gap Co", address="   ")
    session.add_all([complete, gap]); session.commit()
    names = [c["company_name"] for c in api(session).get("/api/v1/clients", params={"legal_fields": "incomplete"}).json()]
    assert names == ["Gap Co"]
    assert api(session).get("/api/v1/clients", params={"legal_fields": "complete-ish"}).status_code == 422


def test_proposals_filter_by_client(session) -> None:
    a, b = Client(company_name="A"), Client(company_name="B")
    session.add_all([a, b]); session.commit()
    session.add_all([Proposal(client_id=a.id, title="A1"), Proposal(client_id=a.id, title="A2"), Proposal(client_id=b.id, title="B1")]); session.commit()
    titles = {p["title"] for p in api(session).get("/api/v1/proposals", params={"client_id": str(a.id)}).json()}
    assert titles == {"A1", "A2"}
    assert api(session).get("/api/v1/proposals", params={"client_id": str(uuid4())}).json() == []


def test_delete_client_204(session) -> None:
    client = Client(company_name="Gone Co")
    session.add(client); session.commit()
    cid = client.id
    assert api(session).delete(f"/api/v1/clients/{cid}").status_code == 204
    assert api(session).get(f"/api/v1/clients/{cid}").status_code == 404


def test_delete_client_404(session) -> None:
    assert api(session).delete(f"/api/v1/clients/{uuid4()}").status_code == 404


def test_delete_client_409_with_proposals(session) -> None:
    client = Client(company_name="Busy Co")
    session.add(client); session.commit()
    session.add_all([Proposal(client_id=client.id, title="P1"), Proposal(client_id=client.id, title="P2")]); session.commit()
    response = api(session).delete(f"/api/v1/clients/{client.id}")
    assert response.status_code == 409
    assert response.json()["detail"] == "The client still has 2 proposal(s); delete them first"
    assert api(session).get(f"/api/v1/clients/{client.id}").status_code == 200


def test_delete_client_removes_logo_file(session, tmp_path, monkeypatch) -> None:
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "client_assets_dir", str(tmp_path / "assets"))
    client = Client(company_name="Logo Co")
    session.add(client); session.commit()
    cid = client.id
    from io import BytesIO

    from PIL import Image

    png = BytesIO()
    Image.new("RGB", (10, 10), "red").save(png, format="PNG")
    up = api(session).post(f"/api/v1/clients/{cid}/logo", files={"logo": ("l.png", png.getvalue(), "image/png")})
    assert up.status_code == 200
    logo = tmp_path / "assets" / f"{cid}.png"
    assert logo.exists()
    assert api(session).delete(f"/api/v1/clients/{cid}").status_code == 204
    assert not logo.exists()


def test_delete_client_keeps_logo_outside_assets_dir(session, tmp_path, monkeypatch) -> None:
    from app.core.config import get_settings
    assets = tmp_path / "assets"
    assets.mkdir()
    monkeypatch.setattr(get_settings(), "client_assets_dir", str(assets))
    outside = tmp_path / "precious.txt"
    outside.write_text("keep")
    traversal = str(assets / ".." / "precious.txt")
    for logo_path in (str(outside), traversal):
        client = Client(company_name="Evil Co", logo_path=logo_path)
        session.add(client); session.commit()
        assert api(session).delete(f"/api/v1/clients/{client.id}").status_code == 204
        assert outside.exists()


def test_delete_client_survives_a_logo_path_that_cannot_be_resolved(session, tmp_path, monkeypatch) -> None:
    from pathlib import Path

    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "client_assets_dir", str(tmp_path / "assets"))
    client = Client(company_name="Loop Co", logo_path=str(tmp_path / "loop.png"))
    session.add(client); session.commit()

    def broken(self, strict=False):  # older Pythons raise RuntimeError on a symlink loop
        raise RuntimeError("Symlink loop from 'loop.png'")

    monkeypatch.setattr(Path, "resolve", broken)
    assert api(session).delete(f"/api/v1/clients/{client.id}").status_code == 204
    monkeypatch.undo()
    assert api(session).get(f"/api/v1/clients/{client.id}").status_code == 404
