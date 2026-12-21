"""PDF briefs (Phase 12 FB-29): a text PDF is extracted with page and character caps and can be a proposal source;
password-protected, unreadable and text-less PDFs are refused with plain messages."""

from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlmodel import Session

from app.models import Client, Proposal
from app.services import import_service, proposal_sources
from app.services.import_service import extract_import_text


def pdf_bytes(*pages: str, password: str | None = None) -> bytes:
    """A PDF with one page per string, each drawn in Helvetica ('' gives a blank page)."""
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica")}))
    for text in pages:
        page = writer.add_blank_page(612, 792)
        if text:
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1"))
            page[NameObject("/Contents")] = writer._add_object(stream)
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    if password is not None:
        writer.encrypt(password)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _proposal(session: Session) -> Proposal:
    client = Client(company_name="Co")
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Bid")
    session.add(proposal)
    session.commit()
    return proposal


def test_a_one_page_text_pdf_is_extracted():
    assert extract_import_text("Brief.PDF", pdf_bytes("Build a client portal")) == "Build a client portal"


def test_pages_are_joined_with_blank_lines():
    assert extract_import_text("rfp.pdf", pdf_bytes("Section one", "", "Section three")) == \
        "Section one\n\nSection three"


def test_a_pdf_becomes_a_selected_document_source(db_session):
    proposal = _proposal(db_session)
    source = proposal_sources.add_document(db_session, proposal.id, "rfp.pdf", pdf_bytes("Scope: a status page"))
    assert (source.kind, source.title, source.text, source.selected) == ("document", "rfp.pdf", "Scope: a status page",
                                                                          True)
    db_session.refresh(proposal)
    assert proposal.source_backed is True


def test_a_password_protected_pdf_is_refused():
    with pytest.raises(ValueError, match="password-protected; remove the password or paste the text as a note"):
        extract_import_text("locked.pdf", pdf_bytes("secret scope", password="s3cret"))


def test_bytes_that_are_not_a_pdf_are_refused():
    with pytest.raises(ValueError, match="^Could not read the PDF"):
        extract_import_text("fake.pdf", b"this is not a pdf at all")


def test_a_pdf_with_no_text_is_refused_as_a_source(db_session):
    proposal = _proposal(db_session)
    assert extract_import_text("scan.pdf", pdf_bytes("", "")) == ""
    with pytest.raises(ValueError, match="has no text"):
        proposal_sources.add_document(db_session, proposal.id, "scan.pdf", pdf_bytes(""))


def test_the_caps_are_300_pages_and_400000_characters():
    assert (import_service.PDF_MAX_PAGES, import_service.PDF_MAX_CHARS) == (300, 400_000)


def test_extraction_stops_at_the_page_cap(monkeypatch):
    monkeypatch.setattr(import_service, "PDF_MAX_PAGES", 2)
    assert extract_import_text("long.pdf", pdf_bytes("P1", "P2", "P3")) == "P1\n\nP2"


def test_extraction_stops_at_the_character_cap(monkeypatch):
    monkeypatch.setattr(import_service, "PDF_MAX_CHARS", 13)
    assert extract_import_text("long.pdf", pdf_bytes("abcdefghij", "klmnopqrst", "uvwxyz")) == "abcdefghij\n\nk"


def test_other_unsupported_types_still_name_pdf_as_accepted(db_session):
    proposal = _proposal(db_session)
    with pytest.raises(ValueError, match=r"Import \.pdf, \.docx"):
        proposal_sources.add_document(db_session, proposal.id, "deck.pptx", b"x")
