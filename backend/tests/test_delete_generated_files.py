"""Deleting a proposal removes its generated files from the configured directory, a PDF's by-products included
(roadmap quick win 3; WS5 follow-ups; review fixes 2-6). A storage key is a file name in that directory, and a file
stays while a live row (superseded_by IS NULL) of another proposal names it (WS15 Task 8)."""

import os
from pathlib import Path

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

from app.api.routes.proposals import _delete_generated_file, delete_proposal
from app.core.config import get_settings
from app.core.db import make_engine
from app.models import Client, GeneratedDocument, Proposal


@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)  # foreign keys on: the delete cascades as on Postgres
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


def another_proposal(session) -> Proposal:
    """A second proposal with the same title and version: its exports land on the same file names."""
    proposal = Proposal(client_id=session.exec(select(Client)).first().id, title="Acme build")
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    return proposal


def row(session, proposal, fmt: str, path: Path, superseded_by: GeneratedDocument | None = None) -> GeneratedDocument:
    """A row as 0006 leaves it: the bare file name, superseded by the newest row on that name, if any."""
    document = GeneratedDocument(proposal_id=proposal.id, format=fmt, storage_key=path.name, filename=path.name,
                                 superseded_by=superseded_by.id if superseded_by else None)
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


def test_two_rows_of_one_proposal_never_protect_each_other(db, out):
    # Re-exporting a version writes the same path again and adds a second row; all of it goes with the proposal.
    session, proposal = db
    pdf, print_html, markdown = pdf_export(out)
    row(session, proposal, "pdf", pdf, superseded_by=row(session, proposal, "pdf", pdf))
    row(session, proposal, "md", markdown)
    delete_proposal(proposal.id, session)
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()


def test_delete_keeps_file_named_by_live_row_of_other_proposal(db, out):
    # Before WS15 the second proposal's export wrote over the first's file: the first's rows are superseded by the
    # second's, which now owns the file.
    session, first = db
    second = another_proposal(session)
    pdf, print_html, markdown = pdf_export(out)
    row(session, first, "pdf", pdf, superseded_by=row(session, second, "pdf", pdf))
    row(session, first, "md", markdown, superseded_by=row(session, second, "md", markdown))
    delete_proposal(first.id, session)
    assert pdf.exists() and print_html.exists() and markdown.exists()
    assert {document.proposal_id for document in session.exec(select(GeneratedDocument)).all()} == {second.id}
    delete_proposal(second.id, session)
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()


def test_delete_removes_file_named_only_by_superseded_rows_of_other_proposal(db, out):
    # The converse: the first proposal holds the live row; the other proposal's rows on the name are superseded and
    # protect nothing (their download answers 410).
    session, first = db
    second = another_proposal(session)
    pdf, print_html, markdown = pdf_export(out)
    live = row(session, first, "pdf", pdf)
    row(session, second, "pdf", pdf, superseded_by=live)
    row(session, second, "md", markdown, superseded_by=live)
    delete_proposal(first.id, session)
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()
    assert len(session.exec(select(GeneratedDocument)).all()) == 2


def test_a_by_product_named_by_another_proposal_is_kept(db, out):
    # The other proposal has only a Markdown export of its same-named version: the PDF and its print HTML go, the
    # Markdown the PDF was rendered from stays because that row owns the file.
    session, first = db
    second = another_proposal(session)
    pdf, print_html, markdown = pdf_export(out)
    row(session, first, "pdf", pdf)
    row(session, second, "md", markdown)
    delete_proposal(first.id, session)
    assert not pdf.exists() and not print_html.exists()
    assert markdown.exists()


def test_a_gov_pdf_takes_its_html_leftover_with_it(db, out):
    # gov_document_service.export renders <slug>-gov-<hex>.html beside the PDF and leaves it there.
    session, proposal = db
    pdf = out / "acme-rfp-gov-0123456789ab.pdf"
    html = out / "acme-rfp-gov-0123456789ab.html"
    pdf.write_text("pdf")
    html.write_text("<html>")
    row(session, proposal, "pdf", pdf)
    delete_proposal(proposal.id, session)
    assert not pdf.exists() and not html.exists()


def test_a_gov_pdf_shared_with_another_proposal_keeps_its_html(db, out):
    session, first = db
    second = another_proposal(session)
    pdf = out / "acme-rfp-gov-0123456789ab.pdf"
    html = out / "acme-rfp-gov-0123456789ab.html"
    pdf.write_text("pdf")
    html.write_text("<html>")
    row(session, first, "pdf", pdf, superseded_by=row(session, second, "pdf", pdf))
    delete_proposal(first.id, session)
    assert pdf.exists() and html.exists()


def test_files_outside_the_configured_directory_are_never_touched(db, out, tmp_path):
    session, proposal = db
    elsewhere = tmp_path / "elsewhere.pdf"
    elsewhere.write_text("not ours")
    (tmp_path / "elsewhere.md").write_text("not ours either")
    # A pre-0006 absolute key outside the directory names only the file of that name inside it (there is none here).
    document = GeneratedDocument(proposal_id=proposal.id, format="pdf", storage_key=str(elsewhere), filename="e.pdf")
    session.add(document)
    session.commit()
    _delete_generated_file(session, document)
    assert elsewhere.exists() and (tmp_path / "elsewhere.md").exists()


def test_a_symlink_loop_is_skipped_quietly(db, out):
    session, proposal = db
    pdf, print_html, markdown = pdf_export(out)
    os.symlink(out / "b.pdf", out / "a.pdf")
    os.symlink(out / "a.pdf", out / "b.pdf")
    _delete_generated_file(session, row(session, proposal, "pdf", out / "a.pdf"))
    assert pdf.exists() and print_html.exists() and markdown.exists()
    assert (out / "a.pdf").is_symlink() and (out / "b.pdf").is_symlink()


def test_the_shared_file_match_is_on_the_exact_name(db, out):
    # `_` and `%` would be LIKE wildcards: a shared name containing them is still protected, and a different name that
    # the wildcards would have matched protects nothing.
    session, first = db
    second = another_proposal(session)
    shared = out / "acme_build-100%-1.0.pdf"
    shared.write_text("pdf")
    row(session, first, "pdf", shared, superseded_by=row(session, second, "pdf", shared))
    lookalike = out / "acmeXbuild-100%-1.0.pdf"
    lookalike.write_text("pdf")
    lookalike_row = row(session, first, "pdf", lookalike)
    row(session, second, "pdf", out / "acme_build-100Y-1.0.pdf")
    _delete_generated_file(session, lookalike_row)
    assert not lookalike.exists()
    delete_proposal(first.id, session)
    assert shared.exists()
