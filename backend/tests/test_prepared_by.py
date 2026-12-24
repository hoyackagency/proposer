"""The "Prepared by" name is the vendor's own, stated once in the company profile (owner ruling 2026-11-17). The proposal
row's prepared_by column is legacy: nothing reads it. The exports are covered in test_services.py (standard) and
test_gov.py (Gov)."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.db import get_session
from app.main import app
from app.models import Client, Proposal
from app.schemas.company_profile import CompanyProfile
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import company_profile as cp
from app.services import proposal_writer_service as pws


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        app.dependency_overrides[get_session] = lambda: s
        try:
            yield s, TestClient(app)
        finally:
            app.dependency_overrides.clear()


@pytest.fixture
def default_msa(tmp_path, monkeypatch) -> None:
    """A stand-in MSA-2026.md, so POST /proposals passes its template check on a checkout without the owner's docs/."""
    import app.services.msa_template_service as service

    monkeypatch.setattr(service, "DOCS_DIR", tmp_path)
    (tmp_path / service.DEFAULT_MSA_FILENAME).write_text("# **Master Services Agreement**\n", encoding="utf-8")


def _stale_proposal(s: Session) -> Proposal:
    """A proposal whose legacy column holds its client's contact name, as one live row did."""
    client = Client(company_name="Acme", contact_name="James Rutland")
    s.add(client)
    s.commit()
    proposal = Proposal(client_id=client.id, title="Candidate Proposal", prepared_by="James Rutland", msa_template="")
    s.add(proposal)
    s.commit()
    return proposal


def test_profile_field_defaults_strips_and_bounds() -> None:
    assert cp.DEFAULT_PROFILE.prepared_by == "Brandon Cross"
    assert CompanyProfile.model_validate({"policies": []}).prepared_by == "Brandon Cross"  # a profile stored before the field
    assert CompanyProfile(prepared_by="  Hoyack Proposals Desk \n").prepared_by == "Hoyack Proposals Desk"
    assert CompanyProfile(prepared_by="x" * 120).prepared_by == "x" * 120
    for bad in ("", "   ", "x" * 121):
        with pytest.raises(ValidationError):
            CompanyProfile(prepared_by=bad)


def test_put_stores_the_name_and_an_omitted_field_resets_it(db) -> None:
    s, http = db
    body = http.get("/api/v1/company-profile").json()
    assert body["prepared_by"] == "Brandon Cross"
    body["prepared_by"] = "Hoyack Proposals Desk"
    assert http.put("/api/v1/company-profile", json=body).status_code == 200
    assert cp.get_profile(s).prepared_by == "Hoyack Proposals Desk"
    assert http.get("/api/v1/company-profile").json()["prepared_by"] == "Hoyack Proposals Desk"
    assert http.put("/api/v1/company-profile", json={**body, "prepared_by": " "}).status_code == 422
    del body["prepared_by"]  # PUT is a full replace
    assert http.put("/api/v1/company-profile", json=body).json()["prepared_by"] == "Brandon Cross"


def test_the_lookup_reads_the_stored_profile_and_never_seeds_one(db) -> None:
    from sqlmodel import select

    from app.models import OrgSettingsRow

    s, _ = db
    proposal = _stale_proposal(s)
    assert cp.prepared_by(s) == cp.prepared_by(proposal) == "Brandon Cross"
    assert s.exec(select(OrgSettingsRow)).first() is None  # a render writes nothing
    cp.save_profile(s, cp.DEFAULT_PROFILE.model_copy(update={"prepared_by": "Hoyack Proposals Desk"}))
    assert cp.prepared_by(s) == cp.prepared_by(proposal) == "Hoyack Proposals Desk"
    # A row that is in no session (a test's bare Proposal) and no row at all read the default.
    assert cp.prepared_by(Proposal(client_id=proposal.client_id, title="T", prepared_by="James Rutland")) == "Brandon Cross"
    assert cp.prepared_by(None) == "Brandon Cross"


def test_proposal_api_no_longer_returns_the_legacy_column(db, default_msa) -> None:
    s, http = db
    client = Client(company_name="Acme")
    s.add(client)
    s.commit()
    created = http.post("/api/v1/proposals", json={"client_id": str(client.id), "title": "T"}).json()
    assert "id" in created and "prepared_by" not in created
    assert "prepared_by" not in http.get(f"/api/v1/proposals/{created['id']}").json()
    assert all("prepared_by" not in row for row in http.get("/api/v1/proposals").json())


def test_writer_prompt_and_review_binding_carry_the_profile_name(db, monkeypatch) -> None:
    from app.services.adversarial.packet import proposal_binding

    s, _ = db
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"hermes_profile": "proposal-writer"})
    cp.save_profile(s, cp.DEFAULT_PROFILE.model_copy(update={"prepared_by": "Hoyack Proposals Desk"}))
    proposal = _stale_proposal(s)
    client = s.get(Client, proposal.client_id)
    for excerpt_chars in (None, 200):
        prompt = pws._proposal_context(proposal, client, [], None, ProposalWriterRequest(), excerpt_chars=excerpt_chars, session=s)
        assert '"prepared_by":"Hoyack Proposals Desk"' in prompt and '"prepared_by":"James Rutland"' not in prompt
    assert proposal_binding(proposal)["prepared_by"] == "Hoyack Proposals Desk"


def _workspace_proposal(s: Session, organization_id) -> Proposal:
    client = Client(company_name="Riverside Clinic", organization_id=organization_id)
    s.add(client)
    s.commit()
    proposal = Proposal(client_id=client.id, title="Managed Security", organization_id=organization_id, msa_template="none")
    s.add(proposal)
    s.commit()
    return proposal


def test_documents_print_the_workspaces_own_name_until_somebody_types_one(db, monkeypatch) -> None:
    """17-16, 6.1 item 8. "Proposal team" is what a new workspace starts with, not a name anyone chose."""
    from docx import Document

    from app.services import document_service as docs
    from app.services import document_storage
    from app.services.adversarial.packet import proposal_binding
    from app.services.identity import identity_for, vendor_name
    from app.services.settings_store import get_org_settings, merge_group
    from tests.settings_fixtures import CLIENT_ORG, OLIVE

    def refused(_config):
        raise RuntimeError("no gateway in tests")

    s, http = db
    monkeypatch.setattr(pws, "_prepare_hermes", refused)
    names: dict = {}
    monkeypatch.setattr(cp, "workspace_name", names.get, raising=False)
    proposal = _workspace_proposal(s, CLIENT_ORG)

    def printed(name: str) -> None:
        row = f"| {proposal.version} | {name} | Initial Draft |"
        saved = docs.generate_markdown(s, proposal.id, force=True)
        markdown = document_storage.resolve(saved.storage_key, proposal).read_text(encoding="utf-8")
        assert f"Prepared by: {name}" in markdown and row in markdown and saved.created_by == name
        html = docs.render_preview_html(s, proposal.id)
        assert f"Prepared by: {name}" in html and f"<td>{name}</td>" in html
        word = Document(document_storage.resolve(docs.generate_docx(s, proposal.id, force=True).storage_key, proposal))
        assert f"Prepared by: {name}" in [paragraph.text for paragraph in word.paragraphs]
        assert any(name == cell.text for table in word.tables for line in table.rows for cell in line.cells)
        assert proposal_binding(proposal)["prepared_by"] == name  # what the review reads is what prints

    printed("Proposal team")  # the workspace's name cannot be read: as before
    sent = docs.generate_markdown(s, proposal.id, force=True)

    names[CLIENT_ORG] = "Northwind Security"
    printed("Northwind Security")
    # Only the printed name follows the workspace: the setting is still the seed, so setup still asks for a name and
    # the prompts' own sentences still say "the vendor".
    assert get_org_settings(s, CLIENT_ORG).identity.prepared_by == cp.get_profile(s, CLIENT_ORG).prepared_by == "Proposal team"
    assert vendor_name(identity_for(s, proposal=proposal)) == "the vendor"
    # A document already made is the file that was made.
    old = http.get(f"/api/v1/proposals/{proposal.id}/documents/{sent.id}")
    assert old.status_code == 200 and "Prepared by: Proposal team" in old.text and "Northwind" not in old.text
    s.refresh(sent)
    assert sent.created_by == "Proposal team"

    merge_group(s, CLIENT_ORG, "identity", lambda _: {"prepared_by": "Dana Reyes"}, actor=OLIVE)
    printed("Dana Reyes")


def test_a_workspace_name_that_cannot_be_read_is_no_name(monkeypatch, caplog) -> None:
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    from app.core import auth
    from tests.settings_fixtures import CLIENT_ORG

    def unreachable():
        raise OperationalError("select name", {}, Exception("connection refused"))

    monkeypatch.setattr(auth, "_connect", unreachable)
    assert cp.workspace_name(None) is None and cp.workspace_name(CLIENT_ORG) is None  # sign-in is off: nothing to ask
    assert not caplog.records
    monkeypatch.setattr(auth, "enabled", lambda: True)
    assert cp.workspace_name(CLIENT_ORG) is None and not caplog.records  # SQLite has no core
    monkeypatch.setattr(auth.db, "engine", SimpleNamespace(dialect=SimpleNamespace(name="postgresql")))
    assert cp.workspace_name(CLIENT_ORG) is None and "workspace_name_unread" in caplog.text
    # A row in no session still knows its organization.
    monkeypatch.setattr(cp, "workspace_name", {CLIENT_ORG: "Northwind Security"}.get)
    assert cp.prepared_by(Proposal(title="T", organization_id=CLIENT_ORG)) == "Northwind Security"
