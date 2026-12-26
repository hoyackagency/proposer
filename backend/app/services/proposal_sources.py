"""Durable proposal sources: supporting documents, versioned owner notes and explicitly bound Conch recordings.

Owner-supplied documents and notes start selected at the end of the list; an imported transcript starts
unselected and needs review plus an explicit PATCH before it reaches the definition. Nothing here logs source
text, calls the writer or starts/retries a Conch job.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import Proposal, ProposalSource, QARecord
from app.models.conch import ConchSubmission
from app.services import conch_import_service
from app.services.conch_client import ConchClient, ConchError, validate_job_id
from app.services.import_service import extract_import_text, strip_nul_bytes
from app.services.proposal_questions import is_trade_key

LOG = logging.getLogger(__name__)
DOCUMENT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".log", ".docx", ".pdf"}


class BindingConflict(Exception):
    """The Conch job is already bound to another proposal (409)."""


class RecordingImportFailed(Exception):
    """Conch could not provide the recording; ``message`` is safe to show and ``status`` is the HTTP status."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.message = message
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _proposal(session: Session, proposal_id: UUID) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise LookupError("Proposal not found")
    return proposal


def _next_position(session: Session, proposal_id: UUID) -> int:
    top = session.exec(select(func.max(ProposalSource.position)).where(ProposalSource.proposal_id == proposal_id)).one()
    return (top or 0) + 1


def _owned_source(session: Session, proposal_id: UUID, source_id: UUID) -> ProposalSource:
    source = session.get(ProposalSource, source_id)
    if source is None or source.proposal_id != proposal_id:
        raise LookupError("Source not found")
    return source


def list_sources(session: Session, proposal_id: UUID) -> list[ProposalSource]:
    _proposal(session, proposal_id)
    return list(session.exec(select(ProposalSource).where(ProposalSource.proposal_id == proposal_id)
                             .order_by(ProposalSource.position, ProposalSource.id)).all())


def document_text(filename: str, data: bytes) -> tuple[str, str]:
    """The name and the text of an uploaded document; ValueError with a plain sentence when there is none to read."""
    name = Path(filename or "").name or "document"
    suffix = Path(name).suffix.lower()
    if suffix not in DOCUMENT_EXTENSIONS:
        raise ValueError(f"Unsupported file type: {name}. Import .pdf, .docx, .txt, .md, .csv, .json or .log files.")
    text = strip_nul_bytes(extract_import_text(name, data)).strip()
    if not text:
        raise ValueError(f"{name} has no text to import")
    return name, text


def put_document(session: Session, proposal: Proposal, name: str, text: str) -> ProposalSource:
    """A document that was read, in the caller's transaction."""
    source = ProposalSource(proposal_id=proposal.id, kind="document", title=name, text=text, revision=_sha256(text),
                            selected=True, position=_next_position(session, proposal.id))
    proposal.source_backed = True
    session.add(source)
    session.add(proposal)
    return source


def add_document(session: Session, proposal_id: UUID, filename: str, data: bytes) -> ProposalSource:
    proposal = _proposal(session, proposal_id)
    source = put_document(session, proposal, *document_text(filename, data))
    session.commit()
    session.refresh(source)
    return source


def add_note(session: Session, proposal_id: UUID, title: str, text: str,
             supersedes_id: UUID | None = None, selected: bool | None = None, *, commit: bool = True) -> ProposalSource:
    """A new note starts selected (R9) unless the caller asks otherwise; a revision keeps its predecessor's choice.

    selected=False is for text that needs review first, e.g. the legacy discovery input imported as a note.
    commit=False leaves the note in the caller's transaction (create_proposal stores the scope with the proposal)."""
    proposal = _proposal(session, proposal_id)
    title = strip_nul_bytes(title or "").strip()
    text = strip_nul_bytes(text or "").strip()
    if not title:
        raise ValueError("A note needs a title")
    if not text:
        raise ValueError("A note needs some text")
    source = ProposalSource(proposal_id=proposal_id, kind="notes", title=title, text=text, revision=_sha256(text),
                            selected=True, position=_next_position(session, proposal_id))
    if supersedes_id is not None:
        previous = _owned_source(session, proposal_id, supersedes_id)
        if previous.kind != "notes":
            raise ValueError("Only a note can be superseded by a note")
        successor = session.exec(select(ProposalSource.id).where(ProposalSource.supersedes_id == previous.id)).first()
        if successor is not None:
            raise PermissionError("This note version was already revised; edit the latest version")
        source.supersedes_id = previous.id
        source.selected, source.position = previous.selected and not previous.archived, previous.position
        previous.selected = False
        session.add(previous)
    if selected is not None:
        source.selected = selected
    proposal.source_backed = True
    session.add(source)
    session.add(proposal)
    if not commit:
        return source
    session.commit()
    session.refresh(source)
    return source


EARLIER_INPUT_TITLE = "Earlier input"
MOVED_TO_SOURCES = "moved-to-sources"  # QARecord.source of a meeting_notes row whose text was moved into the brief
_BLANK_RUNS = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")


def _interview_blocks(session: Session, proposal_id: UUID) -> list[str]:
    """The "Discovery interview" block the old web Writer prepended to every free-text write, built from today's answers
    (ProposalWorkspace.tsx: answered records other than meeting_notes, "Q: question\\nA: answer", blank-line joined, then
    Writer.tsx: "Discovery interview\\n" + that, trimmed). The page read the records in the database's own order; the
    creation order is tried as well, so a block is found whichever order the page saw."""
    base = select(QARecord).where(QARecord.proposal_id == proposal_id, QARecord.question_key != "meeting_notes")
    blocks: list[str] = []
    for records in (session.exec(base).all(),
                    session.exec(base.order_by(QARecord.created_at, QARecord.id)).all()):
        discovery = "\n\n".join(f"Q: {record.question or record.question_key}\nA: {record.answer}"
                                for record in records if isinstance(record.answer, str) and record.answer
                                and not is_trade_key(record.question_key)).strip()
        if discovery and "Discovery interview\n" + discovery not in blocks:
            blocks.append("Discovery interview\n" + discovery)
    return blocks


def adopt_earlier_input(session: Session, proposal_id: UUID) -> tuple[ProposalSource | None, bool]:
    """Move earlier free-text input into the brief, once, on request (FB-31).

    The text is the meeting_notes answer (unless already moved) with every copy of the current interview block removed,
    plus proposal.notes when the answer does not already contain it. It becomes one unselected "Earlier input" note for
    the person to review; the meeting_notes row is kept (MCP free-text writes use it) and marked moved, and notes is
    cleared so no text the person cannot see keeps reaching the writer. Nothing to move: (None, False), nothing written.
    """
    proposal = _proposal(session, proposal_id)
    record = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id,
                                                 QARecord.question_key == "meeting_notes")).first()
    moving = record is not None and record.source != MOVED_TO_SOURCES and isinstance(record.answer, str)
    text = strip_nul_bytes(record.answer) if moving else ""
    for block in _interview_blocks(session, proposal_id):
        text = text.replace(block, "")
    text = _BLANK_RUNS.sub("\n\n", text).strip()
    notes = strip_nul_bytes(proposal.notes or "").strip()
    if notes and notes not in text:
        text = f"{text}\n\n{notes}" if text else notes
    if not text:
        return None, False
    source = add_note(session, proposal_id, EARLIER_INPUT_TITLE, text, selected=False, commit=False)
    if moving:
        record.source = MOVED_TO_SOURCES
        session.add(record)
    proposal.notes = None
    session.add(proposal)
    session.commit()
    session.refresh(source)
    return source, True


def import_existing_recording(session: Session, client: ConchClient, proposal_id: UUID, job_id: str) -> ProposalSource:
    """Bind an already-completed Conch job to this proposal and import its current transcript (unselected).

    The explicit request is the authorization; the (service_id, job_id) uniqueness of ConchSubmission keeps a
    job bound to one proposal. Only reads Conch. A failure leaves no binding behind.
    """
    proposal = _proposal(session, proposal_id)
    job_id = validate_job_id(job_id.strip().lower() if isinstance(job_id, str) else job_id)
    settings = get_settings()
    service_id = settings.conch_service_id
    existing = session.exec(select(ConchSubmission).where(
        ConchSubmission.service_id == service_id, ConchSubmission.job_id == job_id)).first()
    if existing is not None and existing.proposal_id != proposal_id:
        raise BindingConflict("This recording is already linked to another proposal")
    if existing is not None and not existing.submission_key.startswith("existing:"):
        # An uploaded recording imports only its pinned revisions through the inbox; never the current bundle.
        raise BindingConflict("This recording was uploaded here; its transcript arrives through the upload")
    try:
        job = client.get_job(job_id)
    except ConchError as exc:
        if exc.status == 404:
            raise RecordingImportFailed("Conch has no recording with that job id", 404) from None
        raise RecordingImportFailed("Conch could not provide the recording", 502) from None
    try:
        bundle = client.get_bundle(job_id, None)
    except ConchError as exc:
        message, _ = conch_import_service.bundle_error_message(exc)
        status = 409 if exc.code in ("TRANSCRIPT_NOT_READY", "LEGACY_TRANSCRIPT_AMBIGUOUS") else \
            422 if exc.status == 422 else 404 if exc.status == 404 else 502
        raise RecordingImportFailed(message, status) from None
    try:
        conch_import_service.validate_bundle(bundle, job_id=job_id, attempt=None, revision=None,
                                             max_chars=settings.conch_max_transcript_chars)
    except conch_import_service.BundleInvalid:
        raise
    except Exception as exc:  # an odd bundle (TypeError, OverflowError, ...) is unusable, not a server error
        LOG.warning("conch bundle validation raised (%s)", type(exc).__name__)
        raise RecordingImportFailed("Transcript bundle could not be validated", 422) from None
    if existing is None:
        attempt = job.get("attempt")
        submission = ConchSubmission(
            proposal_id=proposal_id, proposal_ref=proposal_id, service_id=service_id,
            submission_key=f"existing:{service_id}:{job_id}",
            filename=str(job.get("source_filename") or bundle.get("source_filename") or "recording"),
            content_type="application/octet-stream", size_bytes=0, sha256=str(bundle.get("source_sha256") or ""),
            title=job.get("title") or bundle.get("title"), outcome="submitted", job_id=job_id,
            attempt=attempt if isinstance(attempt, int) and not isinstance(attempt, bool) else 0,
            remote_status=job.get("status"), execution_state=job.get("execution_state"))
        try:
            with session.begin_nested():
                session.add(submission)
        except IntegrityError:  # a concurrent binding won; only the same proposal may continue
            raced = session.exec(select(ConchSubmission).where(
                ConchSubmission.service_id == service_id, ConchSubmission.job_id == job_id)).first()
            if raced is None or raced.proposal_id != proposal_id:
                session.rollback()
                raise BindingConflict("This recording is already linked to another proposal") from None
    source = conch_import_service.import_bundle(session, proposal_id=proposal_id, service_id=service_id, bundle=bundle)
    proposal.source_backed = True
    session.add(proposal)
    session.commit()
    session.refresh(source)
    return source


def update_source(session: Session, proposal_id: UUID, source_id: UUID, *, selected: bool | None = None,
                  position: int | None = None, reviewed: bool | None = None,
                  archived: bool | None = None) -> ProposalSource:
    _proposal(session, proposal_id)
    source = _owned_source(session, proposal_id, source_id)
    if source.kind == "planning_document" and any(
        value is not None for value in (selected, reviewed, archived)
    ):
        raise PermissionError(
            "Use planning review/selection operations to change planning document sources"
        )
    if selected is True:  # judge the request against the state it asks for, before changing anything
        will_be_archived = source.archived if archived is None else archived
        will_be_reviewed = source.reviewed_at is not None if reviewed is None else reviewed
        if will_be_archived:
            raise PermissionError("Restore the source before including it")
        if source.kind == "conch_transcript" and not will_be_reviewed:
            raise PermissionError("Review the transcript before including it")
    if reviewed is True and source.reviewed_at is None:
        source.reviewed_at = _now()
    elif reviewed is False:
        source.reviewed_at = None
        if source.kind == "conch_transcript":
            source.selected = False
    if archived is not None:
        source.archived = archived
        if archived:
            source.selected = False
    if position is not None:
        source.position = position
    if selected is True:
        source.selected = True
    elif selected is False:
        source.selected = False
    session.add(source)
    session.commit()
    session.refresh(source)
    return source
