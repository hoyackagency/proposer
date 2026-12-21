"""Older readers of a contract by file name, on the contract library (phase 13, plan 13-04; FB-22, OD-3).

A proposal names its contract by file name (`Proposal.msa_template`). A library contract keeps a frozen file name with
no file behind it, so every reader that used to open the file (the preview/PDF Markdown, the Word export, the export
checks, the formal-bid MSA freeze) reads the library first, through the caller's session, and falls back to today's
file chain. Proposals naming files print exactly as before. No contract save path calls the storage bucket.
"""

import json

import pytest
from app.core.config import get_settings
from app.models import Client
from app.services import document_service as docs
from app.services import file_store
from app.services import msa_template_service as templates
from docx import Document
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine
from tests.settings_fixtures import ACME, GLOBEX, http, owner_client, person, signed_in  # noqa: F401

LIBRARY_ONLY = "Library-only consulting terms"
CONSULTING = {
    "title": "Consulting Agreement",
    "kind": "msa",
    "body_markdown": (
        "# Consulting Agreement\n\n"
        f"1. {LIBRARY_ONLY}.\n\n"
        "2. This Agreement is governed by the laws of {{governing_law_state}}.\n"
    ),
}


@pytest.fixture(autouse=True)
def _no_bucket(monkeypatch, tmp_path):
    """No bucket, and every template directory (the legacy docs one included) is an empty temporary directory."""
    monkeypatch.setattr(get_settings(), "storage_bucket", "")
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(tmp_path / "exports"))
    monkeypatch.setattr(templates, "DOCS_DIR", tmp_path / "docs")


def _refuse(*_args, **_kwargs):
    raise file_store.StorageError("bucket refused")


@pytest.fixture
def refusing_bucket(monkeypatch):
    for name in ("publish", "materialize", "stored", "pull_tree", "discard"):
        monkeypatch.setattr(file_store, name, _refuse)


def _create(client, **changes) -> dict:
    created = client.post("/api/v1/contracts", json={**CONSULTING, **changes})
    assert created.status_code == 200, created.text
    return created.json()


@pytest.fixture
def named(owner_client, db_session):
    """ACME's library contract "Consulting Agreement" (no file anywhere) and an ACME proposal naming its file name."""
    from tests.settings_fixtures import make_proposal

    contract = _create(owner_client)
    proposal = make_proposal(db_session, ACME)
    proposal.msa_template = contract["filename"]
    db_session.add(proposal)
    db_session.commit()
    client = db_session.get(Client, proposal.client_id)
    return contract, proposal, client


# Task 1: every reader prints a library contract ----------------------------------------------------------------------


def test_a_proposal_naming_a_library_contract_prints_it_everywhere(named, tmp_path):
    from app.services.export_check.facts import _msa_gaps

    contract, proposal, client = named
    assert not templates.resolve_msa_path(contract["filename"], ACME).exists()  # the library row is all there is

    markdown = docs._render_markdown(proposal, client, [], None, None, tmp_path)
    assert LIBRARY_ONLY in markdown and "MSA template not found." not in markdown

    doc = Document()
    docs.docx_theme.apply_styles(doc, docs.HOYACK)
    docs._append_msa(doc, proposal.msa_template, client, proposal)
    paragraphs = [paragraph.text for paragraph in doc.paragraphs]
    assert any(LIBRARY_ONLY in text for text in paragraphs)
    assert "MSA template not found." not in paragraphs

    proposal.msa_fields_json = json.dumps({"governing_law_state": ""})
    missing, _generic = _msa_gaps(proposal, client, None)
    assert "governing_law_state" in missing


def test_the_library_lookup_is_by_file_name_and_organization(named, db_session, signed_in):
    contract, _proposal, _client = named
    filename = contract["filename"]
    assert templates.read_msa_template(filename, ACME, session=db_session) == CONSULTING["body_markdown"].strip()

    # Archived (a proposal still names it): still read by its file name.
    archived = signed_in(person("owner")).delete(f"/api/v1/contracts/{contract['id']}")
    assert archived.json()["status"] == "archived"
    db_session.expire_all()
    assert LIBRARY_ONLY in templates.read_msa_template(filename, ACME, session=db_session)

    # A file name with no row reads today's file chain: the file, else MSA-2026.md, else the stub.
    directory = templates.template_directory(ACME)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "File Terms.md").write_text("# File terms\n\nFrom the file.\n", encoding="utf-8")
    assert templates.read_msa_template("File Terms.md", ACME, session=db_session) == "# File terms\n\nFrom the file."
    assert templates.read_msa_template("Unknown.md", ACME, session=db_session) == (
        "# Master Services Agreement\n\nMSA template not found.")

    # Another workspace naming ACME's frozen file name falls through to its own file chain, never to ACME's text.
    other = templates.read_msa_template(filename, GLOBEX, session=db_session)
    assert LIBRARY_ONLY not in other and other == "# Master Services Agreement\n\nMSA template not found."
    # Without a session the reader is exactly today's file chain.
    assert LIBRARY_ONLY not in templates.read_msa_template(filename, ACME)


def test_a_library_contract_renders_without_the_bucket(named, tmp_path, monkeypatch):
    _contract, proposal, client = named
    monkeypatch.setattr(file_store, "materialize", _refuse)
    markdown = docs._render_markdown(proposal, client, [], None, None, tmp_path)
    assert LIBRARY_ONLY in markdown
    doc = Document()
    docs.docx_theme.apply_styles(doc, docs.HOYACK)
    docs._append_msa(doc, proposal.msa_template, client, proposal)
    assert any(LIBRARY_ONLY in paragraph.text for paragraph in doc.paragraphs)
    assert docs._schedules_bound(proposal) is False  # read from the library: no bucket call, no SOW schedules


def test_a_proposal_naming_a_file_prints_as_before(owner_client, db_session, tmp_path):
    """A file with no library row: today's path, read and materialize lines; the stub paragraph when it is missing."""
    from tests.settings_fixtures import make_proposal

    _create(owner_client)  # ACME has a library, but not for this file
    directory = templates.template_directory(ACME)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "MSA-Legacy.md").write_text("# Master Services Agreement\n\nLegacy file terms.\n", encoding="utf-8")
    proposal = make_proposal(db_session, ACME)
    proposal.msa_template = "MSA-Legacy.md"
    db_session.add(proposal)
    db_session.commit()
    client = db_session.get(Client, proposal.client_id)
    assert "Legacy file terms." in docs._render_markdown(proposal, client, [], None, None, tmp_path)

    proposal.msa_template = "Missing.md"
    doc = Document()
    docs.docx_theme.apply_styles(doc, docs.HOYACK)
    docs._append_msa(doc, proposal.msa_template, client, proposal)
    assert [paragraph.text for paragraph in doc.paragraphs][-1] == "MSA template not found."


# The formal-bid (Gov) MSA freeze ---------------------------------------------------------------------------------------


@pytest.fixture
def gov_session(monkeypatch, tmp_path):
    from app.services import gov_writer_service as gov
    from app.services import proposal_writer_service as pws
    from tests.test_gov import acme_narrative

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(pws, "_active_agent_settings",
                        lambda _session, _key, _organization=None: {"hermes_profile": "test-profile"})
    monkeypatch.setattr(pws, "_proposal_campaigns", lambda _: [])
    monkeypatch.setattr(gov, "_generate_narrative", acme_narrative)
    with Session(engine) as db:
        yield db


def test_the_formal_bid_freezes_the_library_text(gov_session, monkeypatch):
    from app.schemas.contract import ContractCreate
    from app.services import contract_library
    from tests.test_gov import generate, seed

    row = contract_library.create_contract(gov_session, ContractCreate(**CONSULTING))
    monkeypatch.setattr(file_store, "materialize", _refuse)  # a library hit makes no bucket call
    proposal = seed(gov_session)
    proposal.gov_attach_msa, proposal.msa_template = True, row.filename
    gov_session.add(proposal)
    gov_session.commit()
    _run, draft = generate(gov_session, proposal)
    assert LIBRARY_ONLY in draft.msa_text and "{{" not in draft.msa_text


# Task 2: the old /msa-templates routes and the Contract details save, on the library -----------------------------------


def _contracts(client) -> dict:
    return {item["filename"]: item for item in client.get("/api/v1/contracts").json()}


def _settings_contract(client, **changes):
    document = client.get("/api/v1/settings").json()
    contract = {**document["settings"]["contract"], **changes}
    return client.patch("/api/v1/settings/contract", json=contract, headers={"If-Match": str(document["version"])})


def test_the_old_msa_template_routes_read_and_write_the_library(owner_client, signed_in, db_session):
    from tests.identity_fixtures import with_contract
    from tests.settings_fixtures import make_proposal

    fields = owner_client.get("/api/v1/settings").json()["settings"]["contract"]["msa_field_defaults"]
    with_contract(db_session, ACME, msa_field_defaults={**fields, "governing_law_state": "Oregon"})
    nda = _create(owner_client, title="Mutual NDA", kind="nda", body_markdown="# Mutual NDA\n\nConfidential.")
    consulting = _create(owner_client, include_by_default=True)

    listed = owner_client.get("/api/v1/msa-templates")
    assert listed.status_code == 200, listed.text
    assert listed.json() == [
        {"filename": consulting["filename"], "label": "Consulting Agreement", "is_default": True},
        {"filename": nda["filename"], "label": "Mutual NDA", "is_default": False},
    ]
    read = owner_client.get(f"/api/v1/msa-templates/{consulting['filename']}").json()
    assert read == {"filename": consulting["filename"], "content": CONSULTING["body_markdown"].strip()}
    preview = owner_client.get(f"/api/v1/msa-templates/{consulting['filename']}/preview").json()
    assert set(preview) == {"filename", "client", "is_sample", "content"} and preview["is_sample"] is True
    assert "governed by the laws of Oregon." in preview["content"] and "{{" not in preview["content"]

    # Create: a library MSA titled by the file stem, under the requested file name.
    created = owner_client.post("/api/v1/msa-templates",
                                json={"filename": "MSA - P13 Legacy.md", "content": "Law: {{governing_law_state}}."})
    assert created.status_code == 200, created.text
    assert created.json() == {"filename": "MSA - P13 Legacy.md", "label": "MSA - P13 Legacy", "is_default": False}
    row = _contracts(owner_client)["MSA - P13 Legacy.md"]
    assert (row["title"], row["kind"]) == ("MSA - P13 Legacy", "msa")
    # A second POST of the same file name replaces its text, as it replaced the file before.
    again = owner_client.post("/api/v1/msa-templates", json={"filename": "MSA - P13 Legacy.md", "content": "New text."})
    assert again.status_code == 200 and again.json()["filename"] == "MSA - P13 Legacy.md"
    assert owner_client.get(f"/api/v1/contracts/{row['id']}").json()["body_markdown"] == "New text."
    assert len(_contracts(owner_client)) == 3

    # Rename: the title only; the same file name comes back.
    renamed = owner_client.post("/api/v1/msa-templates/MSA - P13 Legacy.md/rename",
                                json={"new_filename": "P13 Legacy Agreement"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json() == {"filename": "MSA - P13 Legacy.md", "label": "P13 Legacy Agreement", "is_default": False}
    suffixed = owner_client.post("/api/v1/msa-templates/MSA - P13 Legacy.md/rename",
                                 json={"new_filename": "Legacy Terms.md"}).json()
    assert suffixed["label"] == "Legacy Terms" and suffixed["filename"] == "MSA - P13 Legacy.md"
    assert owner_client.post("/api/v1/msa-templates/Unknown.md/rename",
                             json={"new_filename": "X"}).status_code == 404

    # Delete: as DELETE /contracts does, an unused one goes and one a proposal names is archived.
    assert owner_client.delete("/api/v1/msa-templates/MSA - P13 Legacy.md").json() == {
        "status": "deleted", "filename": "MSA - P13 Legacy.md"}
    proposal = make_proposal(db_session, ACME)
    proposal.msa_template = nda["filename"]
    db_session.add(proposal)
    db_session.commit()
    assert owner_client.delete(f"/api/v1/msa-templates/{nda['filename']}").json() == {
        "status": "archived", "filename": nda["filename"]}
    assert owner_client.delete("/api/v1/msa-templates/Unknown.md").status_code == 404
    assert list(_contracts(owner_client)) == [consulting["filename"]]

    # Writes stay an owner's.
    member = signed_in(person("member"))
    assert member.post("/api/v1/msa-templates", json={"filename": "Mine.md", "content": "x"}).status_code == 403
    assert member.get("/api/v1/msa-templates").status_code == 200


def test_an_old_route_refusal_names_the_field(owner_client):
    _create(owner_client)
    taken = owner_client.post("/api/v1/msa-templates", json={"filename": "Pricing.md", "content": "x"})
    assert taken.status_code == 422 and taken.json()["detail"][0]["loc"] == ["body", "filename"]
    empty = owner_client.post("/api/v1/msa-templates", json={"filename": "Blank.md", "content": "  "})
    assert empty.status_code == 422 and empty.json()["detail"][0]["loc"] == ["body", "content"]


def test_the_contract_details_default_sets_included_on_new_proposals(owner_client):
    first = _create(owner_client, include_by_default=True)
    second = _create(owner_client, title="Second Agreement")
    nda = _create(owner_client, title="Mutual NDA", kind="nda", include_by_default=True)

    def flags() -> dict:
        return {item["filename"]: item["include_by_default"] for item in _contracts(owner_client).values()}

    assert _settings_contract(owner_client, default_msa_template=second["filename"]).status_code == 200
    assert flags() == {first["filename"]: False, second["filename"]: True, nda["filename"]: True}
    assert _settings_contract(owner_client, default_msa_template="none").status_code == 200
    assert flags() == {first["filename"]: False, second["filename"]: False, nda["filename"]: True}
    refused = _settings_contract(owner_client, default_msa_template="Missing.md")
    assert refused.status_code == 422 and "MSA template Missing.md does not exist." in refused.text
    assert flags() == {first["filename"]: False, second["filename"]: False, nda["filename"]: True}


def test_contract_saves_make_no_bucket_call(owner_client, refusing_bucket):
    """Diagnosis cause 4: a refusing bucket no longer turns a contract save into 502 storage.unavailable."""
    created = owner_client.post("/api/v1/msa-templates",
                                json={"filename": "MSA - No Bucket.md", "content": "w" * 6_000})
    assert created.status_code == 200, created.text
    renamed = owner_client.post("/api/v1/msa-templates/MSA - No Bucket.md/rename",
                                json={"new_filename": "No Bucket Agreement"})
    assert renamed.status_code == 200, renamed.text
    saved = _settings_contract(owner_client, default_msa_template="MSA - No Bucket.md")
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["contract"]["default_msa_template"] == "MSA - No Bucket.md"
    assert _contracts(owner_client)["MSA - No Bucket.md"]["include_by_default"] is True
