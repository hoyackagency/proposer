"""The Conch inbox worker: leased claims, pinned transcript imports, backoff, and read-only reconciliation (guide §5).

The callback receiver only commits verified events. This worker claims one pending event at a time with an expiring
database lease (so two threads or two processes never import the same event), fetches the pinned bundle outside any
transaction, validates it, and commits the immutable source together with the inbox state. Transient failures back off
and stay pending (with the latest safe error visible) until they succeed; only a failure that can never succeed (an
invalid bundle, a missing revision) marks the event failed.

Everything here is read-only towards Conch: nothing calls start or retry. Nothing logs payloads, transcript text or
tokens; failures are logged by exception type only. Imported sources are never selected and never deleted.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import or_, update
from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import ProposalSource
from app.models.conch import ConchEventInbox, ConchSubmission
from app.services.conch_client import ConchClient, ConchError, get_conch_client, validate_job_id, validate_revision
from app.services.conch_events import resolve_binding
from app.services.conch_import_service import BundleInvalid, bundle_error_message, import_bundle, validate_bundle
from app.services.conch_signature import CallbackRejected
from app.services.conch_submissions import UNKNOWN as UNKNOWN_OUTCOME
from app.services.conch_submissions import (SETTLED_EXECUTION_STATES, UPLOAD_HEARTBEAT_STALE_SECONDS, adopt_job, apply_job, discard_spool,
                                            mark_lost, needs_reconcile, spool_missing)

LOG = logging.getLogger(__name__)

TICK_SECONDS = 5
LEASE_SECONDS = 120
# Events that failed after this many transient attempts (before retryable failures stayed pending) are re-armed by the
# per-recording reconcile route; new transient failures never mark an event failed.
MAX_ATTEMPTS = 10
MAX_BACKOFF_SECONDS = 3600
RECONCILE_EVERY_TICKS = 12
CLAIM_BATCH = 5

TERMINAL_EVENTS = frozenset({"job.completed", "job.failed", "job.cancelled", "job.interrupted"})
# A remote job in one of these statuses has (or may have) a published transcript worth recovering.
PUBLISHED_STATUSES = frozenset({"complete", "completed"})
PUBLISHING_STATUSES = frozenset({"transcribing", "enriching"})

UNEXPECTED_IMPORT = "Transcript import failed unexpectedly; it will be retried"
UNVALIDATABLE = "Transcript bundle could not be validated"
UNREACHABLE = "Conch could not be reached"
BOUND_ELSEWHERE = "Event is bound to another proposal"
UNREADABLE_EVENT = "Event payload could not be read"
RECOVERY_PREFIX = "Transcript recovery failed: "


def _now() -> datetime:
    return datetime.now(timezone.utc)


def backoff_seconds(attempts: int) -> int:
    return min(5 * 2 ** min(attempts, 20), MAX_BACKOFF_SECONDS)


class _Retry(Exception):
    """A transient failure: back off and try again. The message is safe to store."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _Fail(Exception):
    """A permanent failure for this event. The message is safe to store."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# --- claiming -------------------------------------------------------------------------------------------------------

def _lease_free(now: datetime):
    return or_(ConchEventInbox.lease_owner.is_(None), ConchEventInbox.lease_expires_at.is_(None),
               ConchEventInbox.lease_expires_at < now)


def claim_next(engine, owner: str, now: datetime) -> UUID | None:
    """Lease one due pending event to `owner`; None when nothing is due or another worker won every race."""
    lease_until = now + timedelta(seconds=LEASE_SECONDS)
    with Session(engine) as session:
        due = session.exec(
            select(ConchEventInbox.id)
            .where(ConchEventInbox.state == "pending",
                   or_(ConchEventInbox.next_attempt_at.is_(None), ConchEventInbox.next_attempt_at <= now),
                   _lease_free(now))
            .order_by(ConchEventInbox.received_at)
            .limit(CLAIM_BATCH)
        ).all()
        for event_id in due:
            result = session.execute(
                update(ConchEventInbox)
                .where(ConchEventInbox.id == event_id, ConchEventInbox.state == "pending", _lease_free(now))
                .values(lease_owner=owner, lease_expires_at=lease_until)
            )
            session.commit()
            if result.rowcount == 1:
                return event_id
    return None


# --- inbox state ----------------------------------------------------------------------------------------------------

def _finish(engine, event_id: UUID, state: str, error: str | None, now: datetime) -> None:
    with Session(engine) as session:
        event = session.get(ConchEventInbox, event_id)
        if event is None or event.state != "pending":
            return
        event.state, event.error = state, error
        event.lease_owner = event.lease_expires_at = None
        if state in ("processed", "ignored"):
            event.processed_at = now
        session.add(event)
        session.commit()


def _retry_later(engine, event_id: UUID, message: str, now: datetime) -> None:
    with Session(engine) as session:
        event = session.get(ConchEventInbox, event_id)
        if event is None or event.state != "pending":
            return
        event.attempts += 1
        event.error = message  # stays pending: the latest safe error is what the recording list shows meanwhile
        event.lease_owner = event.lease_expires_at = None
        event.next_attempt_at = now + timedelta(seconds=backoff_seconds(event.attempts))
        session.add(event)
        session.commit()


# --- Conch reads ----------------------------------------------------------------------------------------------------

def _apply_job(engine, submission_id: UUID, job: dict) -> None:
    """Copy the remote status onto the submission. The local attempt only ever moves forward."""
    with Session(engine) as session:
        submission = session.get(ConchSubmission, submission_id)
        if submission is None:
            return
        apply_job(submission, job)
        session.add(submission)
        session.commit()


def _refresh(engine, client: ConchClient, submission_id: UUID, job_id: str) -> None:
    try:
        job = client.get_job(job_id)
    except ConchError as exc:
        if exc.status is None:
            raise _Retry(UNREACHABLE) from None
        message = f"Conch status check failed (HTTP {exc.status})"
        raise (_Retry if exc.retryable else _Fail)(message) from None
    except Exception as exc:  # any transport problem is transient
        LOG.warning("conch status refresh failed (%s)", type(exc).__name__)
        raise _Retry(UNREACHABLE) from None
    _apply_job(engine, submission_id, job)


def _fetch(client: ConchClient, job_id: str, revision: str | None) -> dict:
    try:
        return client.get_bundle(job_id, revision)
    except ConchError as exc:
        message, retryable = bundle_error_message(exc)
        raise (_Retry if retryable else _Fail)(message) from None
    except Exception as exc:
        LOG.warning("conch bundle fetch failed (%s)", type(exc).__name__)
        raise _Retry("Conch could not provide the transcript") from None


def _validate(bundle: dict, *, job_id: str, attempt: int | None, revision: str | None) -> None:
    try:
        validate_bundle(bundle, job_id=job_id, attempt=attempt, revision=revision,
                        max_chars=get_settings().conch_max_transcript_chars)
    except BundleInvalid as exc:
        raise _Fail(str(exc)) from None
    except Exception as exc:  # an odd bundle (TypeError, OverflowError, ...) can never import: fail, do not retry
        LOG.warning("conch bundle validation raised (%s)", type(exc).__name__)
        raise _Fail(UNVALIDATABLE) from None


# --- processing -----------------------------------------------------------------------------------------------------

def _payload_field(payload: str, name: str):
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    return data.get(name) if isinstance(data, dict) else None


def process_event(engine, event_id: UUID, client: ConchClient, now: datetime) -> None:
    """Handle one leased event. Never raises for a Conch or bundle problem; the inbox row records it instead."""
    try:
        _process(engine, event_id, client, now)
    except _Fail as exc:
        _finish(engine, event_id, "failed", exc.message, now)
    except _Retry as exc:
        _retry_later(engine, event_id, exc.message, now)
    except Exception as exc:  # e.g. the import transaction died: the source and inbox state roll back together
        LOG.warning("conch inbox event failed (%s)", type(exc).__name__)
        _retry_later(engine, event_id, UNEXPECTED_IMPORT, now)


def _process(engine, event_id: UUID, client: ConchClient, now: datetime) -> None:
    with Session(engine) as session:
        event = session.get(ConchEventInbox, event_id)
        if event is None or event.state != "pending":
            return
        event_type, job_id, attempt, service_id = event.event_type, event.job_id, event.attempt, event.service_id
        payload = event.payload
        submission = session.get(ConchSubmission, event.submission_id) if event.submission_id else None
        if submission is None or submission.proposal_id is None:
            proposal_id = None
        else:
            proposal_id, submission_id, local_attempt = submission.proposal_id, submission.id, submission.attempt
    if proposal_id is None:  # the proposal (or its whole binding) was deleted: acknowledge, keep nothing new
        _finish(engine, event_id, "ignored", None, now)
        return
    try:
        validate_job_id(job_id)
    except ValueError:
        raise _Fail("Event carries an invalid job id") from None

    if event_type in TERMINAL_EVENTS:
        _refresh(engine, client, submission_id, job_id)
        _finish(engine, event_id, "processed", None, now)
        return
    if event_type != "transcript.ready":
        raise _Fail("Unsupported event type")

    revision = _payload_field(payload, "transcript_revision")
    try:
        validate_revision(revision)
    except ValueError:
        raise _Fail("Event carries an invalid transcript revision") from None
    if attempt > local_attempt:  # a callback can beat the retry response: learn the new attempt first
        try:  # best effort: a status failure never blocks the pinned import
            _refresh(engine, client, submission_id, job_id)
        except Exception as exc:
            LOG.info("conch status refresh before import skipped (%s)", type(exc).__name__)
    bundle = _fetch(client, job_id, revision)  # pinned: never falls back to the current revision
    _validate(bundle, job_id=job_id, attempt=attempt, revision=revision)
    with Session(engine) as session:  # one short transaction: the source and the inbox state commit together
        event = session.get(ConchEventInbox, event_id)
        if event is None or event.state != "pending":
            return
        import_bundle(session, proposal_id=proposal_id, service_id=service_id, bundle=bundle)
        event.state, event.error, event.processed_at = "processed", None, now
        event.lease_owner = event.lease_expires_at = None
        session.add(event)
        session.commit()
    try:  # best effort: the import is done, and reconciliation refreshes status again later
        _refresh(engine, client, submission_id, job_id)
    except Exception as exc:
        LOG.info("conch status refresh after import skipped (%s)", type(exc).__name__)


def rearm_exhausted_readiness(session: Session, submission_id: UUID, now: datetime) -> int:
    """Put this submission's readiness events that failed only by exhausting transient retries back to pending, due now.

    Those were marked failed by the old attempt cap; a permanent failure (_Fail) never reaches MAX_ATTEMPTS. Commits."""
    events = session.exec(select(ConchEventInbox).where(
        ConchEventInbox.submission_id == submission_id, ConchEventInbox.event_type == "transcript.ready",
        ConchEventInbox.state == "failed", ConchEventInbox.attempts >= MAX_ATTEMPTS)).all()
    for event in events:
        event.state, event.next_attempt_at = "pending", now
        event.lease_owner = event.lease_expires_at = None
        session.add(event)
    if events:
        session.commit()
    return len(events)


# --- reconciliation -------------------------------------------------------------------------------------------------

def reconcile(engine, client: ConchClient, now: datetime) -> None:
    """Bounded, read-only recovery: unknown upload outcomes, active statuses, unbound events, missed readiness."""
    service_id = get_settings().conch_service_id
    for step in (_recover_unknown_outcomes, _refresh_active):
        try:
            step(engine, client, service_id, now)
        except Exception as exc:
            LOG.warning("conch reconcile step %s failed (%s)", step.__name__, type(exc).__name__)
    try:
        _bind_unbound(engine, service_id, now)
    except Exception as exc:
        LOG.warning("conch reconcile binding failed (%s)", type(exc).__name__)
    try:
        _recover_published(engine, client, service_id)
    except Exception as exc:
        LOG.warning("conch reconcile recovery failed (%s)", type(exc).__name__)


def _quiet_for(submission: ConchSubmission, now: datetime, seconds: int) -> bool:
    touched = submission.updated_at
    if touched.tzinfo is None:  # SQLite hands datetimes back naive; they were written in UTC
        touched = touched.replace(tzinfo=timezone.utc)
    return touched < now - timedelta(seconds=seconds)


def _recover_unknown_outcomes(engine, client: ConchClient, service_id: str, now: datetime) -> None:
    """Lookup-only: unknown outcomes, and "uploading" rows whose relay can no longer be running (crash or restart)."""
    with Session(engine) as session:
        rows = session.exec(select(ConchSubmission).where(
            ConchSubmission.service_id == service_id, ConchSubmission.outcome.in_(("unknown", "uploading")))).all()
        pending = [(row.id, row.submission_key) for row in rows if needs_reconcile(row)]
    for submission_id, key in pending:
        try:
            job = client.lookup_submission(key)
        except Exception as exc:  # ConchError or transport: try again on the next pass
            LOG.info("conch submission lookup failed (%s)", type(exc).__name__)
            continue
        with Session(engine) as session:
            submission = session.get(ConchSubmission, submission_id)
            if submission is None or not needs_reconcile(submission):
                continue
            if not isinstance(job, dict):  # 404: still in flight, or never committed; the route may retransmit
                if submission.outcome == "uploading":
                    submission.outcome, submission.error = "unknown", UNKNOWN_OUTCOME
                    session.add(submission)
                    session.commit()
                elif spool_missing(submission) and _quiet_for(submission, now, UPLOAD_HEARTBEAT_STALE_SECONDS):
                    mark_lost(session, submission)  # not live, nothing to resend, and long enough for any upload to land
                continue
            if adopt_job(session, submission, job):
                discard_spool(session, submission)


def _refresh_active(engine, client: ConchClient, service_id: str, now: datetime) -> None:
    with Session(engine) as session:
        active = session.exec(select(ConchSubmission.id, ConchSubmission.job_id).where(
            ConchSubmission.service_id == service_id, ConchSubmission.job_id.is_not(None),
            ConchSubmission.execution_state.is_not(None),
            ConchSubmission.execution_state.not_in(sorted(SETTLED_EXECUTION_STATES)))).all()
    for submission_id, job_id in active:
        try:
            _refresh(engine, client, submission_id, job_id)
        except Exception as exc:
            LOG.info("conch reconcile refresh failed (%s)", type(exc).__name__)


def _bind_unbound(engine, service_id: str, now: datetime) -> None:
    with Session(engine) as session:
        unbound = session.exec(select(ConchEventInbox).where(
            ConchEventInbox.service_id == service_id, ConchEventInbox.state == "unbound")).all()
        for event in unbound:
            mapped = session.exec(select(ConchSubmission.id).where(
                ConchSubmission.service_id == service_id, ConchSubmission.job_id == event.job_id)).first()
            if mapped is None:
                continue  # still no persisted job mapping: never attach by external_id alone
            try:
                external_id = UUID(str(_payload_field(event.payload, "external_id")))
            except ValueError:
                event.state, event.error = "failed", UNREADABLE_EVENT
            else:
                try:
                    state, submission_id = resolve_binding(session, service_id, event.job_id, external_id)
                except CallbackRejected:
                    event.state, event.error = "failed", BOUND_ELSEWHERE
                else:
                    event.state, event.submission_id = state, submission_id
                    if state == "ignored":
                        event.processed_at = now
            session.add(event)
        session.commit()


def _recover_published(engine, client: ConchClient, service_id: str) -> None:
    """Import the current published transcript of a job whose readiness callback never arrived.

    A source from an older attempt does not count: after a retry, the newer attempt is still recovered (as a new,
    unselected source; the older one is left as it is).

    Skipped when a readiness event for the current attempt was received at all (even one that failed): the pinned
    path owns that import, and recovery must never become a fallback from a pinned revision to the current one.
    """
    with Session(engine) as session:
        candidates = session.exec(select(ConchSubmission).where(
            ConchSubmission.service_id == service_id, ConchSubmission.proposal_id.is_not(None),
            ConchSubmission.job_id.is_not(None),
            ConchSubmission.remote_status.in_(sorted(PUBLISHED_STATUSES | PUBLISHING_STATUSES)))).all()
        work = []
        for submission in candidates:
            if (submission.error or "").startswith(RECOVERY_PREFIX):
                continue
            has_source = session.exec(select(ProposalSource.id).where(
                ProposalSource.proposal_id == submission.proposal_id, ProposalSource.service_id == service_id,
                ProposalSource.job_id == submission.job_id,
                ProposalSource.attempt >= submission.attempt)).first()
            if has_source is not None:
                continue
            heard = session.exec(select(ConchEventInbox.id).where(
                ConchEventInbox.service_id == service_id, ConchEventInbox.job_id == submission.job_id,
                ConchEventInbox.event_type == "transcript.ready",
                ConchEventInbox.attempt >= submission.attempt)).first()
            if heard is not None:
                continue
            work.append((submission.id, submission.proposal_id, submission.job_id))
    for submission_id, proposal_id, job_id in work:
        try:
            bundle = _fetch(client, job_id, None)
            _validate(bundle, job_id=job_id, attempt=None, revision=None)
        except _Retry:
            continue  # not ready yet, or Conch is down: the next pass tries again
        except _Fail as exc:
            _record_recovery_error(engine, submission_id, exc.message)
            continue
        with Session(engine) as session:
            import_bundle(session, proposal_id=proposal_id, service_id=service_id, bundle=bundle)
            session.commit()


def _record_recovery_error(engine, submission_id: UUID, message: str) -> None:
    with Session(engine) as session:
        submission = session.get(ConchSubmission, submission_id)
        if submission is not None:
            submission.error = (RECOVERY_PREFIX + message)[:500]
            session.add(submission)
            session.commit()


# --- the loop -------------------------------------------------------------------------------------------------------

def run_worker(engine, stop: threading.Event, client_factory=get_conch_client) -> None:
    owner = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:12]}"
    ticks = 0
    while not stop.is_set():
        try:
            client = client_factory()
            while not stop.is_set():
                now = _now()
                event_id = claim_next(engine, owner, now)
                if event_id is None:
                    break
                process_event(engine, event_id, client, now)
            if ticks % RECONCILE_EVERY_TICKS == 0 and not stop.is_set():
                reconcile(engine, client, _now())
        except Exception as exc:
            LOG.warning("conch inbox worker tick failed (%s)", type(exc).__name__)
        ticks += 1
        stop.wait(TICK_SECONDS)
