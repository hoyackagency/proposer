"""Every export is a new file named by its row: <slug>-<version>-<id8>.<ext>, stored as a bare key under the configured
directory, never written over an existing file, and a PDF export leaves nothing beside its PDF (WS15 Task 7)."""

import json
import re
import shutil
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

import app.services.document_service as docs_module
import app.services.document_storage as document_storage
from app.core.config import get_settings
from app.models import Client, GeneratedDocument
from app.services.layout.holes import LIMITS
from app.services.layout.measure import SENTINEL_PREFIX

from tests.test_msa_2026 import api, bound  # noqa: F401  (fixtures)


def rows(s) -> list[GeneratedDocument]:
    return list(s.exec(select(GeneratedDocument)).all())


def complete(s, proposal) -> None:
    """Fill the client's legal details, so the bound MSA has no blocking gap and the export saves a row."""
    client = s.get(Client, proposal.client_id)
    client.entity_type, client.formation_jurisdiction, client.contact_title = "corporation", "Ohio", "President"
    s.add(client)
    s.commit()


@pytest.fixture
def out(bound, tmp_path, monkeypatch):
    http, s, proposal, draft, _ = bound
    directory = tmp_path / "out"
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(directory))
    complete(s, proposal)
    return http, s, proposal, directory


@pytest.fixture
def pdf_dir(monkeypatch):
    """Snap Chromium cannot see pytest's private /tmp, so PDF tests render under tests/ and clean up."""
    directory = Path(tempfile.mkdtemp(prefix="artifacts-pdf-", dir=Path(__file__).resolve().parent))
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(directory))
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


def test_markdown_export_name_and_key(out) -> None:
    _, s, proposal, directory = out
    document = docs_module.generate_markdown(s, proposal.id)
    assert document.filename == document.storage_key
    assert re.fullmatch(r"lmi-1\.0-[0-9a-f]{8}\.md", document.storage_key)
    assert document.storage_key.endswith(f"-{document.id.hex[:8]}.md")
    assert (document_storage.root() / document.storage_key).is_file()
    assert document_storage.root() == directory.resolve()


def test_reexport_never_overwrites(out) -> None:
    _, s, proposal, directory = out
    first = docs_module.generate_markdown(s, proposal.id)
    second = docs_module.generate_markdown(s, proposal.id)
    assert len(rows(s)) == 2
    assert first.storage_key != second.storage_key
    assert (directory / first.storage_key).is_file() and (directory / second.storage_key).is_file()


def test_docx_title_with_slash_stays_flat(out) -> None:
    _, s, proposal, directory = out
    proposal.title = "Find/Replace Tool"
    s.add(proposal)
    s.commit()
    document = docs_module.generate_docx(s, proposal.id)
    assert document.storage_key == f"find-replace-tool-1.0-{document.id.hex[:8]}.docx"
    path = document_storage.resolve(document.storage_key)
    assert path.parent == document_storage.root() and path.is_file()
    assert sorted(p.name for p in directory.iterdir()) == [document.storage_key]  # the TOC pass's files are gone


def test_pdf_export_leaves_no_byproducts(bound, pdf_dir) -> None:
    _, s, proposal, _, _ = bound
    complete(s, proposal)
    document = docs_module.generate_pdf(s, proposal.id)
    assert re.fullmatch(r"lmi-1\.0-[0-9a-f]{8}\.pdf", document.storage_key)
    assert sorted(p.name for p in pdf_dir.iterdir()) == [document.storage_key]


def test_pdf_without_a_writer_run_reports_kit_absent(out, monkeypatch) -> None:
    """The bound fixture stores no proposal_writer AgentRun: the layout pass must not assume one (draft_raw is {} and the
    kit is absent), and the export still completes with its layout block."""
    from pypdf import PdfWriter

    _, s, proposal, directory = out

    def fake_print(html_path, pdf_path):
        writer = PdfWriter()
        writer.add_blank_page(612, 792)
        with open(pdf_path, "wb") as handle:
            writer.write(handle)

    monkeypatch.setattr(docs_module, "_render_html_to_pdf", fake_print)
    record = docs_module.generate_pdf(s, proposal.id, force=True, output_dir=directory, persist=False)
    layout = json.loads(record.check_report_json)["layout"]
    assert layout["kit_state"] == "absent" and layout["renders"] == 2 and layout["pages"] == [{"page": 1, "fill": 0.0, "sections": []}]


def test_gov_export_name(monkeypatch, tmp_path, pdf_dir) -> None:
    from tests.test_gov import generate, seed
    from tests.test_gov import session as gov_fixture

    sessions = gov_fixture.__wrapped__(monkeypatch, tmp_path)
    session = next(sessions)
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(pdf_dir))  # the fixture points it at /tmp
    proposal = seed(session)
    generate(session, proposal)
    document = docs_module.generate_pdf(session, proposal.id, force=True)
    assert document.storage_key == f"synthetic-acme-rfp-response-gov-1.0-{document.id.hex[:8]}.pdf"
    assert document.filename == document.storage_key
    assert sorted(p.name for p in pdf_dir.iterdir()) == [document.storage_key]
    sessions.close()


def test_claim_refuses_existing_path(tmp_path) -> None:
    path = tmp_path / "taken.md"
    assert document_storage.claim(path) == path
    path.write_text("first")
    with pytest.raises(FileExistsError):
        document_storage.claim(path)
    assert path.read_text() == "first"


def test_artifact_name() -> None:
    document_id = UUID("0123456789abcdef0123456789abcdef")
    assert document_storage.artifact_name("Acme  Build", "1.0", document_id, "md") == "acme-build-1.0-01234567.md"
    assert document_storage.artifact_name("Acme", "2.1", document_id, "pdf", kind="gov") == "acme-gov-2.1-01234567.pdf"


def test_export_collision_is_500(out, monkeypatch) -> None:
    http, s, proposal, directory = out
    taken = UUID("0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(docs_module, "uuid4", lambda: taken)
    directory.mkdir(parents=True, exist_ok=True)
    existing = directory / document_storage.artifact_name(proposal.title, proposal.version, taken, "md")
    existing.write_text("an earlier export")
    response = http.post(f"/api/v1/proposals/{proposal.id}/documents/markdown")
    assert response.status_code == 500 and response.json() == {"detail": "artifact name collision"}
    assert existing.read_text() == "an earlier export" and rows(s) == []


def test_download_missing_file_is_404(out) -> None:
    http, s, proposal, directory = out
    document = GeneratedDocument(proposal_id=proposal.id, format="md", storage_key=f"lmi-1.0-{uuid4().hex[:8]}.md", filename="lmi.md")
    s.add(document)
    s.commit()
    response = http.get(f"/api/v1/proposals/{proposal.id}/documents/{document.id}")
    assert response.status_code == 404


def test_download_resolves_relative_host_era_key(out, tmp_path, monkeypatch) -> None:
    http, s, proposal, _ = out
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(get_settings(), "generated_documents_dir", "generated_documents")
    (tmp_path / "generated_documents").mkdir()
    (tmp_path / "generated_documents" / "x.md").write_text("host era")
    document = GeneratedDocument(proposal_id=proposal.id, format="md", storage_key="generated_documents/x.md", filename="x.md")
    s.add(document)
    s.commit()
    response = http.get(f"/api/v1/proposals/{proposal.id}/documents/{document.id}")
    assert response.status_code == 200 and response.text == "host era"


def test_pdf_title_has_no_row_id(bound, pdf_dir) -> None:
    from pypdf import PdfReader

    _, s, proposal, _, _ = bound
    complete(s, proposal)
    document = docs_module.generate_pdf(s, proposal.id)
    assert PdfReader(pdf_dir / document.storage_key).metadata.title == "lmi-1.0"  # as the preview's <title>, no id


def test_pdf_render_failure_leaves_nothing(bound, pdf_dir, monkeypatch) -> None:
    _, s, proposal, _, _ = bound
    complete(s, proposal)
    real, calls = docs_module._render_html_to_pdf, []

    def final_render_fails(html_path, pdf_path):
        calls.append(pdf_path)
        if SENTINEL_PREFIX not in html_path.read_text(encoding="utf-8"):  # the first render without sentinels is the final one
            pdf_path.write_bytes(b"%PDF partial")
            raise RuntimeError("chromium crashed")
        real(html_path, pdf_path)

    monkeypatch.setattr(docs_module, "_render_html_to_pdf", final_render_fails)
    with pytest.raises(RuntimeError, match="chromium crashed"):
        docs_module.generate_pdf(s, proposal.id)
    assert 2 <= len(calls) <= LIMITS.max_renders  # the measuring renders, then the final
    assert list(pdf_dir.iterdir()) == [] and rows(s) == []


def test_layout_pass_off_prints_two_renders_without_sentinels_and_no_layout_block(bound, pdf_dir, monkeypatch) -> None:
    _, s, proposal, _, _ = bound
    complete(s, proposal)
    real, htmls = docs_module._render_html_to_pdf, []

    def counting(html_path, pdf_path):
        htmls.append(html_path.read_text(encoding="utf-8"))
        real(html_path, pdf_path)

    monkeypatch.setattr(docs_module, "_render_html_to_pdf", counting)
    monkeypatch.setattr(docs_module, "LAYOUT_PASS_ENABLED", False)
    document = docs_module.generate_pdf(s, proposal.id)
    assert len(htmls) == 2 and all(SENTINEL_PREFIX not in html for html in htmls)
    assert json.loads(document.check_report_json)["layout"] is None


def test_markdown_failure_after_the_write_leaves_nothing(bound, pdf_dir, monkeypatch) -> None:
    _, s, proposal, _, _ = bound
    complete(s, proposal)

    def fails(*args, **kwargs):
        raise RuntimeError("fact check crashed")

    monkeypatch.setattr(docs_module, "standard_facts", fails)
    with pytest.raises(RuntimeError, match="fact check crashed"):
        docs_module.generate_markdown(s, proposal.id)
    assert list(pdf_dir.iterdir()) == [] and rows(s) == []


def test_pdf_collision_writes_nothing(out, monkeypatch) -> None:
    _, s, proposal, directory = out
    taken = UUID("0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(docs_module, "uuid4", lambda: taken)
    directory.mkdir(parents=True, exist_ok=True)
    existing = directory / document_storage.artifact_name(proposal.title, proposal.version, taken, "pdf")
    existing.write_text("an earlier export")
    with pytest.raises(FileExistsError):
        docs_module.generate_pdf(s, proposal.id)
    assert list(directory.iterdir()) == [existing] and existing.read_text() == "an earlier export"


def test_docx_failure_before_its_row_leaves_nothing(out, monkeypatch) -> None:
    _, s, proposal, directory = out
    monkeypatch.setattr(docs_module, "standard_facts", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("facts failed")))
    with pytest.raises(RuntimeError, match="facts failed"):
        docs_module.generate_docx(s, proposal.id)
    assert list(directory.iterdir()) == [] and rows(s) == []


def test_gov_pdf_render_failure_leaves_nothing(monkeypatch, tmp_path, pdf_dir) -> None:
    from tests.test_gov import generate, seed
    from tests.test_gov import session as gov_fixture

    sessions = gov_fixture.__wrapped__(monkeypatch, tmp_path)
    session = next(sessions)
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(pdf_dir))
    proposal = seed(session)
    generate(session, proposal)

    def render_fails(html_path, pdf_path):
        pdf_path.write_bytes(b"%PDF partial")
        raise RuntimeError("chromium crashed")

    monkeypatch.setattr(docs_module, "_render_html_to_pdf", render_fails)
    with pytest.raises(RuntimeError, match="chromium crashed"):
        docs_module.generate_pdf(session, proposal.id, force=True)
    assert list(pdf_dir.iterdir()) == [] and rows(session) == []
    sessions.close()


SUPERSEDED = "This export's file was overwritten by a later export before artifacts became immutable (2026-10-20)."


def test_superseded_download_is_410(out) -> None:
    # Before WS15 a re-export wrote over the same path: the older row's file holds the newer export's content.
    http, s, proposal, directory = out
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "lmi-1.0.md").write_text("the newer export")
    newer = GeneratedDocument(proposal_id=proposal.id, format="md", storage_key="lmi-1.0.md", filename="lmi-1.0.md")
    older = GeneratedDocument(proposal_id=proposal.id, format="md", storage_key="lmi-1.0.md", filename="lmi-1.0.md",
                              superseded_by=newer.id)
    s.add_all([newer, older])
    s.commit()
    response = http.get(f"/api/v1/proposals/{proposal.id}/documents/{older.id}")
    assert response.status_code == 410
    assert response.json() == {"detail": SUPERSEDED, "superseded_by": str(newer.id)}
    assert http.get(f"/api/v1/proposals/{proposal.id}/documents/{newer.id}").text == "the newer export"
    listed = {row["id"]: row["superseded_by"] for row in http.get(f"/api/v1/proposals/{proposal.id}/documents").json()}
    assert listed == {str(newer.id): None, str(older.id): str(newer.id)}


def test_live_index_allows_one_live_row_per_key(out) -> None:
    _, s, proposal, _ = out
    live = GeneratedDocument(proposal_id=proposal.id, format="md", storage_key="lmi-1.0.md", filename="lmi-1.0.md")
    s.add(live)
    s.commit()
    s.add(GeneratedDocument(proposal_id=proposal.id, format="md", storage_key="lmi-1.0.md", filename="lmi-1.0.md",
                            superseded_by=live.id))
    s.commit()  # a superseded duplicate is fine
    s.add(GeneratedDocument(proposal_id=proposal.id, format="md", storage_key="lmi-1.0.md", filename="lmi-1.0.md"))
    with pytest.raises(IntegrityError):
        s.commit()
    s.rollback()
    assert len(rows(s)) == 2
