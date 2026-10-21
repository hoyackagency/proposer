"""Deleting a proposal removes its generated files from the configured directory, a PDF's by-products included
(roadmap quick win 3; WS5 follow-ups; review fixes 2-6)."""

import os
from pathlib import Path

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, select

import app.services.document_storage as document_storage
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


def test_two_rows_of_one_proposal_never_protect_each_other(db, out):
    # Re-exporting a version writes the same path again and adds a second row; all of it goes with the proposal.
    session, proposal = db
    pdf, print_html, markdown = pdf_export(out)
    row(session, proposal, "pdf", pdf)
    row(session, proposal, "pdf", pdf)
    row(session, proposal, "md", markdown)
    delete_proposal(proposal.id, session)
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()


def test_files_shared_with_another_proposal_stay_until_the_last_proposal_goes(db, out):
    session, first = db
    second = another_proposal(session)
    pdf, print_html, markdown = pdf_export(out)
    for proposal in (first, second):
        row(session, proposal, "pdf", pdf)
        row(session, proposal, "md", markdown)
    delete_proposal(first.id, session)
    assert pdf.exists() and print_html.exists() and markdown.exists()
    assert {document.proposal_id for document in session.exec(select(GeneratedDocument)).all()} == {second.id}
    delete_proposal(second.id, session)
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()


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
    row(session, first, "pdf", pdf)
    row(session, second, "pdf", pdf)
    delete_proposal(first.id, session)
    assert pdf.exists() and html.exists()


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


def test_a_nested_directory_cannot_shadow_the_real_file(db, tmp_path, monkeypatch):
    # The working-directory reading of a relative key wins whenever it lands inside the root, so a stray
    # generated_documents/generated_documents/<file> is never taken for the real one.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(get_settings(), "generated_documents_dir", "generated_documents")
    directory = tmp_path / "generated_documents"
    nested = directory / "generated_documents"
    nested.mkdir(parents=True)
    session, proposal = db
    pdf, print_html, markdown = pdf_export(directory)
    decoy = nested / pdf.name
    decoy.write_text("decoy")
    _delete_generated_file(session, row(session, proposal, "pdf", Path("generated_documents") / pdf.name))
    assert not pdf.exists() and not print_html.exists() and not markdown.exists()
    assert decoy.exists()


def test_files_outside_the_configured_directory_are_never_touched(db, out, tmp_path):
    session, proposal = db
    elsewhere = tmp_path / "elsewhere.pdf"
    elsewhere.write_text("not ours")
    (tmp_path / "elsewhere.md").write_text("not ours either")
    _delete_generated_file(session, row(session, proposal, "pdf", elsewhere))
    assert elsewhere.exists() and (tmp_path / "elsewhere.md").exists()


def test_a_symlink_loop_is_skipped_quietly(db, out, monkeypatch):
    session, proposal = db
    pdf, print_html, markdown = pdf_export(out)

    # Python 3.12 (the Docker image) raises RuntimeError from Path.resolve() on a symlink loop; 3.13 returns the
    # unresolved path. Force the 3.12 behaviour for one key, and run a real loop through whatever this Python does.
    class LoopingPath(type(Path())):
        def resolve(self, strict=False):
            if "loop" in self.name:
                raise RuntimeError(f"Symlink loop from {self}")
            return super().resolve(strict)

    monkeypatch.setattr(document_storage, "Path", LoopingPath)
    _delete_generated_file(session, row(session, proposal, "pdf", out / "loop.pdf"))
    os.symlink(out / "b", out / "a")
    os.symlink(out / "a", out / "b")
    _delete_generated_file(session, row(session, proposal, "pdf", out / "a" / "x.pdf"))
    assert pdf.exists() and print_html.exists() and markdown.exists()


def test_the_shared_file_match_is_on_the_exact_name(db, out):
    # `_` and `%` are LIKE wildcards: a shared name containing them is still protected, and a different name that the
    # wildcards would have matched protects nothing.
    session, first = db
    second = another_proposal(session)
    shared = out / "acme_build-100%-1.0.pdf"
    shared.write_text("pdf")
    row(session, first, "pdf", shared)
    row(session, second, "pdf", shared)
    lookalike = out / "acmeXbuild-100%-1.0.pdf"
    lookalike.write_text("pdf")
    lookalike_row = row(session, first, "pdf", lookalike)
    row(session, second, "pdf", out / "acme_build-100Y-1.0.pdf")
    _delete_generated_file(session, lookalike_row)
    assert not lookalike.exists()
    delete_proposal(first.id, session)
    assert shared.exists()
