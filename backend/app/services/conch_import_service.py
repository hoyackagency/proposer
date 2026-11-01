"""Validate a pinned Conch transcript bundle and import it as an immutable ProposalSource (guide section 6).

Nothing here logs transcript text, and nothing truncates it: an oversized transcript is rejected, never sliced.
"""

from __future__ import annotations

import hashlib
import json
import math
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models import Proposal, ProposalSource
from app.services.conch_client import ConchError


class BundleInvalid(ValueError):
    """The bundle failed validation. The message is safe to show in the UI."""


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite_nonnegative(value) -> bool:
    try:
        return _is_number(value) and math.isfinite(value) and value >= 0
    except OverflowError:  # an int too large for a float is no usable time
        return False


def _computed_revision(bundle: dict) -> str:
    payload = {key: value for key, value in bundle.items() if key != "revision"}
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                             allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise BundleInvalid("Transcript bundle could not be verified") from exc
    return hashlib.sha256(encoded).hexdigest()


def _timestamp(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600:02}:{whole % 3600 // 60:02}:{whole % 60:02}"


def render_transcript(bundle: dict) -> str:
    """One line per utterance, every utterance kept: "[HH:MM:SS] <label>: <text>"."""
    labels = {s["id"]: (s.get("display_name") or s.get("label")) for s in bundle.get("speakers") or []}
    lines = []
    for utterance in bundle["utterances"]:
        label = labels.get(utterance.get("speaker_id")) if utterance.get("speaker_id") is not None else None
        lines.append(f"[{_timestamp(utterance['start'])}] {label or 'Unknown speaker'}: {utterance['text']}")
    return "\n".join(lines)


def validate_bundle(bundle: dict, *, job_id: str, attempt: int | None, revision: str | None, max_chars: int) -> None:
    if not isinstance(bundle, dict):
        raise BundleInvalid("Transcript bundle is not a JSON object")
    if bundle.get("schema_version") != 1 or isinstance(bundle.get("schema_version"), bool):
        raise BundleInvalid("Unsupported transcript bundle version")
    claimed = bundle.get("revision")
    if not isinstance(claimed, str) or not claimed:
        raise BundleInvalid("Transcript bundle has no revision")
    if revision is not None and claimed != revision:
        raise BundleInvalid("Transcript revision does not match the one requested")
    if _computed_revision(bundle) != claimed:
        raise BundleInvalid("Transcript failed its integrity check")
    if bundle.get("job_id") != job_id:
        raise BundleInvalid("Transcript belongs to a different job")
    if attempt is not None and bundle.get("attempt") != attempt:
        raise BundleInvalid("Transcript belongs to a different attempt")
    utterances, speakers, text = bundle.get("utterances"), bundle.get("speakers"), bundle.get("text")
    if not isinstance(utterances, list) or not isinstance(speakers, list):
        raise BundleInvalid("Transcript bundle is malformed")
    if bundle.get("utterance_count") != len(utterances):
        raise BundleInvalid("Transcript utterance count does not match its utterances")
    if not any(isinstance(u, dict) and isinstance(u.get("text"), str) and u["text"].strip() for u in utterances):
        raise BundleInvalid("The transcript has no spoken text")
    if not isinstance(text, str) or not text.strip():
        raise BundleInvalid("Transcript is empty")
    speaker_ids = set()
    for speaker in speakers:
        if not isinstance(speaker, dict) or not isinstance(speaker.get("id"), str):
            raise BundleInvalid("Transcript bundle is malformed")
        speaker_ids.add(speaker["id"])
    previous_index, previous_start = None, None
    for utterance in utterances:
        if not isinstance(utterance, dict):
            raise BundleInvalid("Transcript bundle is malformed")
        index = utterance.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            raise BundleInvalid("Transcript utterance index is invalid")
        if previous_index is not None and index <= previous_index:
            raise BundleInvalid("Transcript utterance indices are not unique and increasing")
        start, end = utterance.get("start"), utterance.get("end")
        if not (_finite_nonnegative(start) and _finite_nonnegative(end)) or start > end:
            raise BundleInvalid("Transcript utterance times are invalid")
        if previous_start is not None and start < previous_start:
            raise BundleInvalid("Transcript utterance times are out of order")
        speaker_id = utterance.get("speaker_id")
        if speaker_id is not None and (not isinstance(speaker_id, str) or speaker_id not in speaker_ids):
            raise BundleInvalid("Transcript refers to an unknown speaker")
        if not isinstance(utterance.get("text"), str):
            raise BundleInvalid("Transcript bundle is malformed")
        previous_index, previous_start = index, start
    if len(render_transcript(bundle)) > max_chars:
        raise BundleInvalid(f"Transcript is larger than the import limit ({max_chars} characters)")


def _find_existing(session: Session, proposal_id: UUID, service_id: str, job_id: str,
                   revision: str) -> ProposalSource | None:
    return session.exec(select(ProposalSource).where(
        ProposalSource.proposal_id == proposal_id, ProposalSource.service_id == service_id,
        ProposalSource.job_id == job_id, ProposalSource.revision == revision)).first()


def import_bundle(session: Session, *, proposal_id: UUID, service_id: str, bundle: dict) -> ProposalSource:
    """Store a validated bundle as an unselected, unreviewed source. Never commits; callers own the transaction.

    The owning proposal becomes source-backed (ruling R13): a transcript is a durable source even before review.
    """
    job_id, revision = bundle["job_id"], bundle["revision"]
    proposal = session.get(Proposal, proposal_id)
    if proposal is not None and not proposal.source_backed:
        proposal.source_backed = True
        session.add(proposal)
    existing = _find_existing(session, proposal_id, service_id, job_id, revision)
    if existing is not None:
        return existing
    top = session.exec(select(func.max(ProposalSource.position)).where(ProposalSource.proposal_id == proposal_id)).one()
    row = ProposalSource(
        proposal_id=proposal_id, kind="conch_transcript",
        title=bundle.get("title") or bundle.get("source_filename") or "Meeting recording",
        text=render_transcript(bundle), revision=revision, bundle_json=json.dumps(bundle), service_id=service_id,
        job_id=job_id, attempt=bundle.get("attempt"), duration_seconds=bundle.get("duration_seconds"),
        warnings_json=json.dumps(bundle.get("warnings") or []), selected=False, position=(top or 0) + 1)
    try:
        with session.begin_nested():
            session.add(row)
    except IntegrityError:
        existing = _find_existing(session, proposal_id, service_id, job_id, revision)
        if existing is None:
            raise
        return existing
    return row


def bundle_error_message(error: ConchError) -> tuple[str, bool]:
    """(safe message, retryable) for a failed bundle fetch."""
    if error.code == "TRANSCRIPT_NOT_READY":
        return "The transcript is not ready yet", True
    if error.code == "LEGACY_TRANSCRIPT_AMBIGUOUS":
        return "This transcript needs review in Conch before it can be imported", False
    if error.status == 422 and error.code == "EMPTY_TRANSCRIPT":
        return "The transcript is empty and not usable", False
    if error.status == 404:
        return "Pinned transcript revision no longer available in Conch", False
    return "Conch could not provide the transcript", bool(error.retryable)
