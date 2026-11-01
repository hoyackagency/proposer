"""Recording submissions to Conch: held uploads, lost-response reconciliation, approval, cancel and retry (guide §2, §3).

The submission row and its stable Idempotency-Key are committed before the upload is relayed, and the key is never
regenerated. A lost upload response leaves the row "unknown" with the spooled bytes kept; reconciliation looks the key
up (with bounded backoff) before it ever retransmits, and only retransmits the identical spooled file under the same
key. Upload, refresh and reconciliation never start anything: start_job is only reached from approve_and_start with
the observed attempt, and retry_job only from retry, serialized per submission and never repeated for one attempt.

Nothing here logs media, tokens or upstream bodies; stored errors are short safe strings.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.config import Settings, get_settings
from app.models import Proposal, ProposalSource
from app.models.conch import ConchEventInbox, ConchSubmission
from app.schemas.conch import RecordingRead
from app.services.conch_client import ConchClient, ConchError, Preflight, preflight, validate_job_id

LOG = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = {".mp4", ".mkv", ".webm", ".wav", ".mp3", ".m4a", ".flac", ".ogg"}
LANGUAGE_RE = re.compile(r"^[a-z]{2,3}$")
CHUNK_BYTES = 1024 * 1024
MAX_FILENAME_CHARS = 250
MAX_TITLE_CHARS = 500
LOOKUP_BACKOFF_SECONDS = (1, 2, 4)  # three lookups; the wait after each miss gives an in-flight upload time to land
TERMINAL_STATUSES = frozenset({"complete", "completed", "failed", "cancelled"})
RETRYABLE_STATUSES = frozenset({"failed", "cancelled"})
# Execution states that no longer own the job: Conch's retry_job accepts these (interrupted work is status "failed").
RETRYABLE_EXECUTION_STATES = ("terminal", "interrupted", None)
SETTLED_EXECUTION_STATES = frozenset({"terminal", "interrupted"})

UNKNOWN = "Submission outcome unknown; reconciliation pending"
REJECTED_PREFIX = "Conch rejected the upload: "
ALREADY_MAPPED = "Conch returned a job that is already mapped to another recording"
KEY_CONFLICT = "A different upload already used this key"
CREDENTIALS = "Conch rejected Proposer's credentials"
LOST = "The upload could not be confirmed and its file is gone; upload the recording again"
UPLOAD_HEARTBEAT_SECONDS = 30  # a live relay refreshes updated_at this often while httpx reads the spool
UPLOAD_HEARTBEAT_STALE_SECONDS = 120  # an "uploading" row quiet for longer has no live relay

# Injectable for tests: the heartbeat throttle reads this clock.
CLOCK = time.monotonic

# Injectable for tests: the reconcile backoff waits through this.
SLEEP = time.sleep


class RecordingError(Exception):
    """A refusal with an HTTP status and a short message that is safe to show."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _now() -> datetime:
    return datetime.now(timezone.utc)


def upload_limit_bytes(settings: Settings, preflight: Preflight) -> int:
    """The lower of Proposer's configured limit and Conch's advertised one."""
    own = settings.conch_max_upload_size_mb * 2**20
    advertised = preflight.max_upload_bytes
    return min(own, advertised) if advertised else own


# --- shared with the inbox worker -----------------------------------------------------------------------------------

def apply_job(submission: ConchSubmission, job: dict) -> None:
    """Copy the remote status onto the submission (not committed). The local attempt only ever moves forward."""
    status, state, attempt = job.get("status"), job.get("execution_state"), job.get("attempt")
    if isinstance(status, str):
        submission.remote_status = status[:32]
    if state is None or isinstance(state, str):
        submission.execution_state = state[:32] if state else None
    if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= submission.attempt:
        submission.attempt = attempt
    submission.updated_at = _now()


def adopt_job(session: Session, submission: ConchSubmission, job: dict) -> bool:
    """Map a found or returned job onto the submission and commit. False when the job id is invalid or already mapped."""
    job_id = job.get("id")
    try:
        validate_job_id(job_id)
    except ValueError:
        return False
    submission.job_id, submission.outcome, submission.error = job_id, "submitted", None
    apply_job(submission, job)
    session.add(submission)
    try:
        session.commit()
    except IntegrityError:  # another submission already maps this job; leave this one for the owner
        session.rollback()
        LOG.warning("conch submission resolved to a job that is already mapped")
        return False
    return True


def discard_spool(session: Session, submission: ConchSubmission) -> None:
    """Delete the retained upload and forget its path. A file that cannot be deleted keeps its path for a later pass."""
    spool = submission.spool_path
    if not spool:
        return
    try:
        Path(spool).unlink(missing_ok=True)
    except OSError as exc:
        LOG.warning("conch spool file could not be deleted (%s)", type(exc).__name__)
        return
    submission.spool_path = None
    session.add(submission)
    session.commit()


# --- upload ---------------------------------------------------------------------------------------------------------

def _clean_filename(raw: str | None) -> str:
    name = Path((raw or "").replace("\\", "/")).name.strip()
    if not name or len(name) > MAX_FILENAME_CHARS:
        raise RecordingError(422, "The recording needs a file name of at most 250 characters")
    return name


def _validate_inputs(filename: str, title: str | None, language_hint: str | None,
                     speaker_count_hint: int | None) -> str | None:
    if Path(filename).suffix.lower() not in ALLOWED_EXTENSIONS:
        raise RecordingError(422, "Unsupported recording type; use " + ", ".join(sorted(ALLOWED_EXTENSIONS)))
    title = (title or "").strip() or None
    if title is not None and len(title) > MAX_TITLE_CHARS:
        raise RecordingError(422, "The title is longer than 500 characters")
    if language_hint is not None and not LANGUAGE_RE.fullmatch(language_hint):
        raise RecordingError(422, "The language hint must be 2 or 3 lowercase letters")
    if speaker_count_hint is not None and (isinstance(speaker_count_hint, bool) or not 1 <= speaker_count_hint <= 30):
        raise RecordingError(422, "The speaker count hint must be between 1 and 30")
    return title


def _spool(source, path: Path, limit: int) -> tuple[int, str]:
    """Copy in 1 MiB chunks, hashing as it goes; abort at the limit. The file is removed on any failure."""
    digest, size = hashlib.sha256(), 0
    try:
        with open(path, "xb") as out:
            while chunk := source.read(CHUNK_BYTES):
                size += len(chunk)
                if size > limit:
                    raise RecordingError(413, f"The recording is larger than the {limit} byte limit")
                digest.update(chunk)
                out.write(chunk)
        if size == 0:
            raise RecordingError(422, "The recording is empty")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return size, digest.hexdigest()


def create_submission(session: Session, client: ConchClient, proposal_id: UUID, upload, *, title: str | None,
                      language_hint: str | None, speaker_count_hint: int | None, spool_dir: Path,
                      limit_bytes: int | None = None) -> ConchSubmission:
    """Validate, spool, persist (committed) and relay a held upload. limit_bytes defaults to a fresh preflight."""
    settings = get_settings()
    if session.get(Proposal, proposal_id) is None:
        raise RecordingError(404, "Proposal not found")
    filename = _clean_filename(upload.filename)
    title = _validate_inputs(filename, title, language_hint, speaker_count_hint)
    if limit_bytes is None:
        checked = preflight(client, settings)
        if not checked.ok:
            raise RecordingError(503, checked.error or "Conch is not available")
        limit_bytes = upload_limit_bytes(settings, checked)
    declared = getattr(upload, "size", None)
    if isinstance(declared, int) and declared > limit_bytes:
        raise RecordingError(413, f"The recording is larger than the {limit_bytes} byte limit")

    spool_dir.mkdir(parents=True, exist_ok=True)
    spool_path = spool_dir / str(uuid4())
    size, sha256 = _spool(upload.file, spool_path, limit_bytes)
    submission = ConchSubmission(
        proposal_id=proposal_id, proposal_ref=proposal_id, service_id=settings.conch_service_id,
        submission_key=str(uuid4()), filename=filename,
        content_type=(getattr(upload, "content_type", None) or "application/octet-stream")[:100],
        size_bytes=size, sha256=sha256, title=title, language_hint=language_hint,
        speaker_count_hint=speaker_count_hint, spool_path=str(spool_path), outcome="uploading",
    )
    session.add(submission)
    try:
        session.commit()  # the key is durable before a single byte leaves Proposer
    except BaseException:
        session.rollback()
        spool_path.unlink(missing_ok=True)
        raise
    session.refresh(submission)
    return _transmit(session, client, submission, first=True)


class _HeartbeatReader:
    """Wraps the recording handed to httpx: while bytes are read, bump the row's updated_at at most every 30 s."""

    def __init__(self, handle, beat) -> None:
        self._handle = handle
        self._beat = beat

    def read(self, *args):
        self._beat()
        return self._handle.read(*args)

    def __iter__(self):
        while chunk := self.read(CHUNK_BYTES):
            yield chunk

    def __getattr__(self, name):
        return getattr(self._handle, name)


def _touch(engine, submission_id: UUID) -> None:
    """Refresh updated_at in its own short session. A missed heartbeat must never break the upload."""
    try:
        with Session(engine) as session:
            row = session.get(ConchSubmission, submission_id)
            if row is not None:
                row.updated_at = _now()
                session.add(row)
                session.commit()
    except Exception as exc:
        LOG.warning("conch upload heartbeat failed (%s)", type(exc).__name__)


def heartbeat(engine, submission_id: UUID):
    """A callable that refreshes updated_at in its own short session, at most once per UPLOAD_HEARTBEAT_SECONDS."""
    last = CLOCK()

    def beat() -> None:
        nonlocal last
        now = CLOCK()
        if now - last < UPLOAD_HEARTBEAT_SECONDS:
            return
        last = now
        _touch(engine, submission_id)

    return beat


class UploadPulse:
    """Beats every UPLOAD_HEARTBEAT_SECONDS on a daemon thread for as long as the relay call runs.

    The per-read beat only fires while httpx reads the spool; after the last chunk Conch may spend minutes copying and
    hashing a large body, and the row must not look abandoned meanwhile. stop() ends the thread before returning."""

    def __init__(self, engine, submission_id: UUID, interval: float | None = None) -> None:
        self._engine, self._submission_id = engine, submission_id
        self._interval = UPLOAD_HEARTBEAT_SECONDS if interval is None else interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="conch-upload-heartbeat", daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            _touch(self._engine, self._submission_id)

    def start(self) -> "UploadPulse":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()


def heartbeat_reader(engine, submission_id: UUID, handle) -> _HeartbeatReader:
    return _HeartbeatReader(handle, heartbeat(engine, submission_id))


def _engine_of(session: Session):
    bind = session.get_bind()
    return getattr(bind, "engine", bind)


def _keep_unknown(session: Session, submission: ConchSubmission, error: str) -> None:
    submission = session.get(ConchSubmission, submission.id)
    submission.outcome, submission.error = "unknown", error[:500]
    session.add(submission)
    session.commit()


def _transmit(session: Session, client: ConchClient, submission: ConchSubmission, *, first: bool,
              may_be_live: bool = False) -> ConchSubmission:
    """Send the spooled bytes under the submission's own key. A lost or ambiguous response leaves it unknown.

    may_be_live marks a retransmission of a row that was still "uploading": its original relay could still be
    running, so no 4xx answer to this copy is taken as final.
    """
    engine, submission_id = _engine_of(session), submission.id
    try:
        pulse = UploadPulse(engine, submission_id).start()  # also covers the wait after the last byte is sent
        try:
            job = client.submit_job(
                key=submission.submission_key, path=Path(submission.spool_path), filename=submission.filename,
                content_type=submission.content_type, external_id=str(submission.proposal_ref),
                title=submission.title, language_hint=submission.language_hint,
                speaker_count_hint=submission.speaker_count_hint,
                wrap_file=lambda handle: heartbeat_reader(engine, submission_id, handle),
            )
        finally:
            pulse.stop()
    except ConchError as exc:
        if exc.status is None or exc.status >= 500:  # Conch may have committed it: keep the spool, reconcile later
            _keep_unknown(session, submission, UNKNOWN)
            return session.get(ConchSubmission, submission_id)
        if exc.status in (401, 403):  # Proposer's own credentials, not the recording: keep it recoverable
            _keep_unknown(session, submission, CREDENTIALS)
            raise RecordingError(502, CREDENTIALS) from None
        if not first and exc.status == 409 and exc.code == "IDEMPOTENCY_CONFLICT":
            return _resolve_conflict(session, client, submission, may_be_live=may_be_live)
        message = (REJECTED_PREFIX + exc.message)[:500]
        if may_be_live:
            _keep_unknown(session, submission, message)
            raise RecordingError(exc.status, message) from None
        submission.outcome, submission.error = "rejected", message  # definitive: never looked up again
        session.add(submission)
        session.commit()
        discard_spool(session, submission)
        raise RecordingError(exc.status, message) from None
    except Exception as exc:  # e.g. the spool could not be read: keep the row recoverable rather than "uploading"
        LOG.warning("conch upload failed unexpectedly (%s)", type(exc).__name__)
        _keep_unknown(session, submission, UNKNOWN)
        return session.get(ConchSubmission, submission_id)
    return _adopt_found(session, submission, job)


def _adopt_found(session: Session, submission: ConchSubmission, job: dict) -> ConchSubmission:
    if not adopt_job(session, submission, job):
        _keep_unknown(session, submission, ALREADY_MAPPED)
        raise RecordingError(409, ALREADY_MAPPED)
    discard_spool(session, submission)
    return submission


def _resolve_conflict(session: Session, client: ConchClient, submission: ConchSubmission, *,
                      may_be_live: bool) -> ConchSubmission:
    """A retransmission hit IDEMPOTENCY_CONFLICT: one final lookup adopts the key's job, else the row is rejected."""
    try:
        job = client.lookup_submission(submission.submission_key)
    except ConchError:
        _keep_unknown(session, submission, UNKNOWN)
        raise RecordingError(503, "Conch could not be reached to resolve the key conflict") from None
    if job is not None:
        return _adopt_found(session, submission, job)
    if may_be_live:
        _keep_unknown(session, submission, KEY_CONFLICT)
        raise RecordingError(409, KEY_CONFLICT)
    submission.outcome, submission.error = "rejected", KEY_CONFLICT
    session.add(submission)
    session.commit()
    discard_spool(session, submission)
    raise RecordingError(409, KEY_CONFLICT)


def needs_reconcile(submission: ConchSubmission, now: datetime | None = None) -> bool:
    """Unknown outcomes, and uploads whose relay stopped heartbeating, are resolved lookup-first."""
    if submission.outcome == "unknown":
        return True
    if submission.outcome != "uploading":
        return False
    touched = submission.updated_at
    if touched.tzinfo is None:  # SQLite hands datetimes back naive; they were written in UTC
        touched = touched.replace(tzinfo=timezone.utc)
    return touched < (now or _now()) - timedelta(seconds=UPLOAD_HEARTBEAT_STALE_SECONDS)


def spool_missing(submission: ConchSubmission) -> bool:
    return not (submission.spool_path and Path(submission.spool_path).is_file())


def mark_lost(session: Session, submission: ConchSubmission) -> ConchSubmission:
    """Terminal outcome "lost": the key resolves to no job and the spooled file is gone, so nothing can recover it."""
    submission.outcome, submission.error = "lost", LOST
    submission.spool_path = None
    submission.updated_at = _now()
    session.add(submission)
    session.commit()
    return submission


def reconcile_unknown(session: Session, client: ConchClient, submission: ConchSubmission, *,
                      sleep=None) -> ConchSubmission:
    """Resolve an unknown (or abandoned uploading) outcome: lookup first, retransmit the same spool once, never re-key."""
    if not needs_reconcile(submission):
        return submission
    may_be_live = submission.outcome == "uploading"
    sleep = sleep or SLEEP
    job = None
    for delay in LOOKUP_BACKOFF_SECONDS:
        try:
            job = client.lookup_submission(submission.submission_key)
        except ConchError as exc:
            raise RecordingError(503, f"Conch could not be reached ({exc.status or 'no response'})") from None
        if job is not None:
            break
        sleep(delay)
    if job is not None:
        return _adopt_found(session, submission, job)
    if submission.spool_path and Path(submission.spool_path).is_file():
        return _transmit(session, client, submission, first=False, may_be_live=may_be_live)
    if not may_be_live:  # Conch has no job under the key and nothing is left to resend: terminal, never looked up again
        return mark_lost(session, submission)
    submission.outcome, submission.error = "unknown", UNKNOWN
    submission.spool_path = None
    submission.updated_at = _now()
    session.add(submission)
    session.commit()
    return submission


# --- remote state ---------------------------------------------------------------------------------------------------

def _require_job(submission: ConchSubmission) -> str:
    if submission.outcome != "submitted" or not submission.job_id:
        raise RecordingError(409, "The recording has no Conch job yet; reconcile it first")
    return submission.job_id


def _unavailable(exc: ConchError) -> RecordingError:
    if exc.status is None or exc.status >= 500:
        return RecordingError(503, "Conch could not be reached")
    return RecordingError(502, f"Conch refused the request (HTTP {exc.status})")


def _refresh(session: Session, client: ConchClient, submission: ConchSubmission) -> ConchSubmission:
    try:
        job = client.get_job(_require_job(submission))
    except ConchError as exc:
        raise _unavailable(exc) from None
    apply_job(submission, job)
    session.add(submission)
    session.commit()
    return submission


def _try_refresh(session: Session, client: ConchClient, submission: ConchSubmission) -> None:
    try:
        _refresh(session, client, submission)
    except RecordingError:
        pass


def _describe(submission: ConchSubmission) -> str:
    return f"attempt {submission.attempt} is {submission.execution_state or submission.remote_status or 'unknown'}"


def approve_and_start(session: Session, client: ConchClient, submission: ConchSubmission,
                      attempt: int) -> ConchSubmission:
    """Start exactly the observed held attempt after explicit approval; the only caller of start_job."""
    job_id = _require_job(submission)
    _refresh(session, client, submission)
    if attempt != submission.attempt:
        raise RecordingError(409, f"Attempt {attempt} is not current; Conch has {_describe(submission)}")
    if submission.execution_state in ("queued", "running"):
        return submission  # a same-attempt replay: already started
    if submission.execution_state != "held":
        raise RecordingError(409, f"Only a held attempt can be started; {_describe(submission)}")
    submission.approved_attempt, submission.approved_at = attempt, _now()
    session.add(submission)
    session.commit()
    try:
        job = client.start_job(job_id, attempt)
    except ConchError as exc:
        _try_refresh(session, client, submission)
        if exc.status == 409:
            raise RecordingError(409, f"Conch refused the start; {_describe(submission)}") from None
        if exc.status is None and submission.attempt == attempt and submission.execution_state in ("queued", "running"):
            return submission  # the response was lost but the start landed
        raise _unavailable(exc) from None
    apply_job(submission, job)
    session.add(submission)
    session.commit()
    return submission


def cancel(session: Session, client: ConchClient, submission: ConchSubmission) -> ConchSubmission:
    """Forward a cancel. Running work reports cancel_requested, which stays distinct from terminal/cancelled."""
    job_id = _require_job(submission)
    try:
        job = client.cancel_job(job_id)
    except ConchError as exc:
        _try_refresh(session, client, submission)
        if exc.status == 409:
            raise RecordingError(409, f"Nothing to cancel; {_describe(submission)}") from None
        raise _unavailable(exc) from None
    submission.cancel_requested_at = _now()
    apply_job(submission, job)
    session.add(submission)
    session.commit()
    return submission


_RETRY_LOCKS: dict[UUID, threading.Lock] = {}
_RETRY_LOCKS_GUARD = threading.Lock()


def _retry_lock(submission_id: UUID) -> threading.Lock:
    with _RETRY_LOCKS_GUARD:
        return _RETRY_LOCKS.setdefault(submission_id, threading.Lock())


def retry(session: Session, client: ConchClient, submission: ConchSubmission) -> ConchSubmission:
    """Create a new held attempt, serialized per submission; retry_job is never called twice for one attempt."""
    _require_job(submission)
    with _retry_lock(submission.id):  # one retry per submission in this process
        # Across processes on Postgres: the row lock serializes the check and the marker below (a no-op on SQLite).
        submission = session.exec(
            select(ConchSubmission).where(ConchSubmission.id == submission.id).with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        job_id = _require_job(submission)
        try:
            job = client.get_job(job_id)
        except ConchError as exc:
            session.rollback()
            raise _unavailable(exc) from None
        remote_attempt = job.get("attempt")
        local_attempt = submission.attempt
        apply_job(submission, job)
        if isinstance(remote_attempt, int) and remote_attempt > local_attempt:  # a lost response or another click
            session.add(submission)
            session.commit()
            return submission
        if submission.remote_status not in RETRYABLE_STATUSES or submission.execution_state not in RETRYABLE_EXECUTION_STATES:
            session.add(submission)
            session.commit()
            raise RecordingError(409, f"Only failed or cancelled recordings can be retried; {_describe(submission)}")
        if submission.retry_from_attempt == submission.attempt:
            # A retry of this attempt was already sent and has not shown up yet (another process may be mid-call).
            # Refuse rather than send it twice; clearing the marker lets a later, deliberate click try again.
            submission.retry_from_attempt = None
            session.add(submission)
            session.commit()
            raise RecordingError(409, f"A retry of attempt {submission.attempt} was already sent; refresh and try again")
        submission.retry_from_attempt = submission.attempt
        session.add(submission)
        session.commit()
        try:
            job = client.retry_job(job_id)
        except ConchError as exc:
            if exc.status is not None and exc.status < 500:  # a definitive refusal: no attempt was created
                submission.retry_from_attempt = None
                session.add(submission)
                session.commit()
                _try_refresh(session, client, submission)
                status = 409 if exc.status == 409 else 502
                raise RecordingError(status, f"Conch refused the retry; {_describe(submission)}") from None
            # Lost or ambiguous: read the job instead of repeating the command.
            try:
                job = client.get_job(job_id)
            except ConchError:
                raise RecordingError(503, "The retry outcome is unknown; refresh to see the new attempt") from None
            apply_job(submission, job)
            if submission.attempt > submission.retry_from_attempt:
                session.add(submission)
                session.commit()
                return submission
            submission.retry_from_attempt = None
            session.add(submission)
            session.commit()
            raise RecordingError(503, "Conch did not confirm the retry and shows no new attempt") from None
        apply_job(submission, job)
        submission.error = None
        session.add(submission)
        session.commit()
        return submission


# --- listing --------------------------------------------------------------------------------------------------------

def is_active(submission: ConchSubmission) -> bool:
    if not submission.job_id or submission.outcome != "submitted":
        return False
    if submission.execution_state is None:
        return submission.remote_status not in TERMINAL_STATUSES
    return submission.execution_state not in SETTLED_EXECUTION_STATES


def list_recordings(session: Session, client: ConchClient | None, proposal_id: UUID) -> list[RecordingRead]:
    """Every submission of the proposal, active ones refreshed from Conch; a failed refresh keeps state, stale=True."""
    if session.get(Proposal, proposal_id) is None:
        raise RecordingError(404, "Proposal not found")
    submissions = session.exec(select(ConchSubmission).where(ConchSubmission.proposal_id == proposal_id)
                               .order_by(ConchSubmission.created_at)).all()
    views = []
    for submission in submissions:
        stale = False
        if is_active(submission):
            if client is None:
                stale = True
            else:
                try:
                    _refresh(session, client, submission)
                except RecordingError:
                    stale = True
        views.append(recording_view(session, submission, stale=stale))
    return views


def recording_view(session: Session, submission: ConchSubmission, *, stale: bool = False) -> RecordingRead:
    sources = []
    if submission.job_id and submission.proposal_id:
        sources = session.exec(select(ProposalSource).where(
            ProposalSource.proposal_id == submission.proposal_id, ProposalSource.service_id == submission.service_id,
            ProposalSource.job_id == submission.job_id).order_by(ProposalSource.attempt, ProposalSource.created_at)).all()
    events = session.exec(select(ConchEventInbox).where(
        ConchEventInbox.submission_id == submission.id, ConchEventInbox.event_type == "transcript.ready")
        .order_by(ConchEventInbox.received_at)).all()
    import_state, import_error = "none", None
    failed = [event for event in events if event.state == "failed"]
    pending = [event for event in events if event.state == "pending"]
    if pending:  # still importing; a transient failure keeps it pending and shows its latest error meanwhile
        import_state, import_error = "pending", pending[-1].error
    elif failed and not any((source.attempt or 0) >= failed[-1].attempt for source in sources):
        import_state, import_error = "failed", failed[-1].error
    elif sources:
        import_state = "imported"
    return RecordingRead(
        id=submission.id, filename=submission.filename, title=submission.title, size_bytes=submission.size_bytes,
        outcome=submission.outcome, job_id=submission.job_id, attempt=submission.attempt,
        remote_status=submission.remote_status, execution_state=submission.execution_state,
        approved_attempt=submission.approved_attempt, approved_at=submission.approved_at,
        cancel_requested_at=submission.cancel_requested_at, error=submission.error, stale=stale,
        transcript_source_ids=[source.id for source in sources], import_state=import_state, import_error=import_error,
    )
