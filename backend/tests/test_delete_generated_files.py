"""Deleting a proposal removes its generated files from the configured directory, a PDF's by-products included
(roadmap quick win 3; WS5 follow-ups)."""

from pathlib import Path

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.routes.proposals import _delete_generated_file, delete_proposal
from app.core.config import get_settings
from app.models import Client, GeneratedDocument, Proposal


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Acme build")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        yield session, proposal
    engine.dispose()


@pytest.fixture
def out(tmp_path, monkeypatch) -> Path:
    """The configured generated-documents directory, absolute as the Docker stack sets it."""
    directory = tmp_path / "out"
    directory.mkdir()
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(directory))
    return directory


def row(session, proposal, fmt: str, path: Path) -> GeneratedDocument:
    document = GeneratedDocument(proposal_id=proposal.id, format=fmt, storage_key=str(path), filename=path.name)
    session.add(document)
    session.commit()
    session.refresh(document)
    return document


def pdf_export(directory: Path, stem: str = "acme-build-1.0") -> tuple[Path, Path, Path]:
    """What generate_pdf leaves behind: the PDF, its print HTML and the Markdown it was rendered from."""
    files = (directory / f"{stem}.pdf", directory / f"{stem}.print.html", directory / f"{stem}.md")
    for file in files:
        file.write_text(file.name)
    return files


def test_deleting_a_proposal_removes_the_pdf_and_its_by_products(db, out):
    session, proposal = db
    pdf, print_html, markdown = pdf_export(out)
    row(session, proposal, "pdf", pdf)
    delete_proposal(proposal.id, session)
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()
    assert session.exec(select(GeneratedDocument)).all() == []


def test_markdown_named_by_another_document_row_is_kept(db, out):
    session, proposal = db
    pdf, print_html, markdown = pdf_export(out)
    pdf_row = row(session, proposal, "pdf", pdf)
    markdown_row = row(session, proposal, "md", markdown)  # a Markdown export of the same version shares the file
    _delete_generated_file(session, pdf_row)
    assert not pdf.exists() and not print_html.exists()
    assert markdown.exists()
    _delete_generated_file(session, markdown_row)
    assert not markdown.exists()


def test_relative_storage_keys_resolve_under_the_configured_directory_not_the_cwd(db, out, tmp_path, monkeypatch):
    session, proposal = db
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    decoy = cwd / "acme-build-1.0.pdf"
    decoy.write_text("not a generated document")
    pdf, print_html, markdown = pdf_export(out)
    _delete_generated_file(session, row(session, proposal, "pdf", Path("acme-build-1.0.pdf")))
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()
    assert decoy.exists()


def test_keys_written_with_a_relative_directory_setting_still_resolve(db, tmp_path, monkeypatch):
    # finish() stores str(directory / name): with the default relative setting that is generated_documents/<file>,
    # relative to the working directory the export ran in. Such rows keep working.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(get_settings(), "generated_documents_dir", "generated_documents")
    directory = tmp_path / "generated_documents"
    directory.mkdir()
    session, proposal = db
    pdf, print_html, markdown = pdf_export(directory)
    _delete_generated_file(session, row(session, proposal, "pdf", Path("generated_documents") / pdf.name))
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()


def test_files_outside_the_configured_directory_are_never_touched(db, out, tmp_path):
    session, proposal = db
    elsewhere = tmp_path / "elsewhere.pdf"
    elsewhere.write_text("not ours")
    (tmp_path / "elsewhere.md").write_text("not ours either")
    _delete_generated_file(session, row(session, proposal, "pdf", elsewhere))
    assert elsewhere.exists() and (tmp_path / "elsewhere.md").exists()
