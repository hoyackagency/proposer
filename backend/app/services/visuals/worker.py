"""The visuals worker: art direction, then Comfy submission and polling.

Restart-safe: a request interrupted while writing is re-queued (at most twice), and a candidate that has a
comfy_prompt_id is only ever polled, never resubmitted. A failed submit is retried (3 attempts, with backoff) only
when the job surely never reached Comfy; an unconfirmed one fails the candidate at once, and the owner can
regenerate it. Known limitation: if the process dies in the milliseconds between Comfy accepting a job and the
prompt id commit, that one job is submitted again; apart from that crash window an unconfirmed submit is never retried.
A submit Comfy refuses for credits (HTTP 402) is not retried either: submitting stops, every queued candidate that has no
job yet fails with CREDITS_MESSAGE, and so does the latest request of each proposal that held one (design §5.9).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import or_, update
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError
from sqlmodel import Session, func, select

from app.core.config import get_settings
from app.models import Client, Proposal
from app.models.visual import ProposalVisualCandidate as Candidate, ProposalVisualRequest as Request
from app.services import llm_ledger
from app.services.hermes_client import HermesError
from app.services.visuals import art_direction, images, service, slots, storage
from app.services.visuals.comfy import ComfyClient, ComfyCreditsExhausted, ComfyError, ComfySubmitFailed
from app.services.visuals.config import load_config

LOG = logging.getLogger(__name__)
TICK_SECONDS = 3
POLL_SECONDS = 10
MAX_IN_FLIGHT = 12
MAX_SUBMIT_ATTEMPTS = 3
MAX_REQUEST_ATTEMPTS = 2
NO_KEY = "COMFY_CLOUD_API_KEY is not configured"
UNEXPECTED = "The visuals request failed unexpectedly"
CREDITS_MESSAGE = service.CREDITS_MESSAGE  # the literal lives in service.py: a service -> worker import would be circular
CLIENT_FIELDS = ("company_name", "legal_name", "contact_name", "website", "industry", "location", "known_context")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _comfy() -> ComfyClient | None:
    settings = get_settings()
    if not settings.comfy_cloud_api_key:
        return None
    return ComfyClient(settings.comfy_cloud_base_url, settings.comfy_cloud_api_key)


@dataclass
class Deps:
    comfy: Callable[[], ComfyClient | None] = _comfy
    write_scenes: Callable[..., dict] = art_direction.write_scenes
    now: Callable[[], datetime] = _now


def recover(engine) -> None:
    """At startup: re-queue art direction a crash interrupted (at most twice). Submitted jobs keep polling."""
    now = _now()
    with Session(engine) as session:
        for request in session.exec(select(Request).where(Request.status == "writing")).all():
            if request.attempts < MAX_REQUEST_ATTEMPTS:
                request.status = "queued"
            else:
                request.status, request.error, request.finished_at = "failed", "Interrupted twice while writing scenes", now
            session.add(request)
        session.commit()


# Candidate ids queued by each visual request, kept in memory so the request's one visuals.images line can be logged
# when its batch settles. A restart loses the batches: those requests simply get no timing line.
_BATCHES: dict = {}
_BATCHES_LOCK = threading.Lock()


def _log_settled_batches(engine) -> None:
    """One visuals.images line per visual request whose candidates have all settled (ready or failed)."""
    with _BATCHES_LOCK:
        batches = dict(_BATCHES)
    for request_id, ids in batches.items():
        try:
            with Session(engine) as session:
                rows = session.exec(select(Candidate).where(Candidate.id.in_(ids))).all()
                if any(c.status in service.IN_FLIGHT for c in rows):
                    continue
                stored = [c for c in rows if c.status == "ready"]
                starts = [c.submitted_at for c in rows if c.submitted_at]
                ends = [c.completed_at for c in stored if c.completed_at]
            ms = int((max(ends) - min(starts)).total_seconds() * 1000) if starts and ends else 0
            LOG.info("visuals.images request=%s count=%d ms=%d", request_id, len(stored), ms)
        except Exception:
            LOG.warning("visuals.images timing line unavailable for request %s", request_id, exc_info=True)
        with _BATCHES_LOCK:
            _BATCHES.pop(request_id, None)


def tick(engine, deps: Deps) -> None:
    _tick(engine, deps)
    _log_settled_batches(engine)


def _tick(engine, deps: Deps) -> None:
    _process_request(engine, deps)
    with Session(engine) as session:
        busy = session.exec(select(Candidate.id).where(Candidate.status.in_(service.IN_FLIGHT)).limit(1)).first()
    if busy is None:
        return
    comfy = deps.comfy()
    try:
        _submit_queued(engine, deps, comfy)
        _poll_submitted(engine, deps, comfy)
    finally:
        if comfy is not None:
            comfy.close()


def run_worker(engine, stop: threading.Event, deps: Deps | None = None) -> None:
    deps = deps or Deps()
    try:
        recover(engine)
    except Exception:
        LOG.exception("visuals worker recovery failed")
    while not stop.is_set():
        try:
            tick(engine, deps)
        except Exception:
            LOG.exception("visuals worker tick failed")
        stop.wait(TICK_SECONDS)


# --- art direction ---------------------------------------------------------------------------------------------

def _finish_request(engine, request_id, error: str | None, now: datetime) -> None:
    with Session(engine) as session:
        request = session.get(Request, request_id)
        if request is None:
            return
        request.status, request.error, request.finished_at = ("failed" if error else "done"), error, now
        session.add(request)
        session.commit()


def _process_request(engine, deps: Deps) -> None:
    now = deps.now()
    with Session(engine) as session:
        request = session.exec(select(Request).where(Request.status == "queued").order_by(Request.created_at)).first()
        if request is None:
            return
        # A request the six-slot build left queued may still name retired keys; they are dropped, never written or paid for.
        request_id, proposal_id = request.id, request.proposal_id
        requested = [key for key in request.slots if key in slots.ACTIVE_KEYS]
        claimed = session.execute(update(Request).where(Request.id == request_id, Request.status == "queued")
                                  .values(status="writing", attempts=Request.attempts + 1, started_at=now))
        session.commit()
        if claimed.rowcount != 1:
            return
    if not requested:  # only retired keys: nothing to write
        _finish_request(engine, request_id, None, deps.now())
        return
    try:
        _write_scenes(engine, deps, request_id, proposal_id, requested)
    except Exception:
        # The request is claimed ("writing"). Left that way it blocks Generate, Regenerate and scene edits for its slots
        # with a 409, and only recover() at startup would release it. _apply_scenes is one transaction, so a failure
        # in it leaves no partial candidates. The log names the request only (the traceback carries the cause).
        LOG.exception("visuals request %s failed unexpectedly", request_id)
        _finish_request(engine, request_id, UNEXPECTED, deps.now())


def _write_scenes(engine, deps: Deps, request_id, proposal_id, requested) -> None:
    with Session(engine) as session:
        proposal = session.get(Proposal, proposal_id)
        draft = service.standard_draft(session, proposal) if proposal is not None else None
        error, cfg = None, None
        if draft is None:
            error = "There is no standard draft to illustrate"
        else:
            try:
                cfg = load_config(session)
            except (ValueError, RuntimeError) as exc:  # RuntimeError: the art profile is not attested
                error = str(exc)
        if error is None:
            client = session.get(Client, proposal.client_id)
            client_view = SimpleNamespace(**{name: getattr(client, name, None) for name in CLIENT_FIELDS})
            rows = service.slot_rows(session, proposal_id)
            approved = {key: rows[key].scene for key, status in service.statuses(session, proposal_id).items()
                        if status == "approved" and rows[key].scene}
    if error is not None:
        _finish_request(engine, request_id, error, deps.now())
        return
    scenes_started = time.perf_counter()
    try:
        with llm_ledger.attribution("visuals.scenes", proposal_id=proposal_id, visual_request_id=request_id):
            scenes = deps.write_scenes(client_view, draft, requested, approved, cfg,
                                       timeout=get_settings().visuals_art_direction_timeout_seconds)
    except (HermesError, art_direction.ArtDirectionError) as exc:
        _finish_request(engine, request_id, str(exc), deps.now())
        return
    except Exception:
        LOG.exception("art direction failed for visual request %s", request_id)
        _finish_request(engine, request_id, "The art director call failed unexpectedly", deps.now())
        return
    LOG.info("visuals.scenes request=%s ms=%d", request_id, int((time.perf_counter() - scenes_started) * 1000))
    _apply_scenes(engine, request_id, proposal_id, requested, scenes, cfg, deps.now())


def _apply_scenes(engine, request_id, proposal_id, requested, scenes, cfg, now: datetime) -> None:
    with Session(engine) as session:
        request = session.get(Request, request_id)
        if request is None or request.status != "writing":
            return  # the proposal was deleted, or the request was settled elsewhere
        queued = []
        for key in requested:
            scene, caption = scenes[key]
            row = service.slot_row(session, proposal_id, key)
            row.scene = scene
            if slots.get(key).kind == "concept":
                row.caption = caption
            row.updated_at = now
            queued.extend(c.id for c in service.queue_candidates(session, proposal_id, key, scene, cfg))
        request.status, request.error, request.finished_at = "done", None, now
        session.add(request)
        session.commit()
    if queued:
        with _BATCHES_LOCK:
            _BATCHES[request_id] = queued


# --- Comfy submission and polling ------------------------------------------------------------------------------

def _fail(candidate: Candidate, message: str, now: datetime) -> None:
    candidate.status, candidate.error, candidate.completed_at = "failed", message, now


def _submit_queued(engine, deps: Deps, comfy) -> None:
    now = deps.now()
    with Session(engine) as session:
        in_flight = session.exec(select(func.count()).select_from(Candidate).where(Candidate.status == "submitted")).one()
        room = MAX_IN_FLIGHT - in_flight
        if room <= 0:
            return
        due = session.exec(select(Candidate.id).where(Candidate.status == "queued",
                                                      or_(Candidate.next_poll_at.is_(None), Candidate.next_poll_at <= now))
                           .order_by(Candidate.created_at).limit(room)).all()
    for candidate_id in due:
        if not _submit_one(engine, deps, comfy, candidate_id):
            break  # Comfy refused for credits and the queued candidates have failed: nothing more is offered to it


def _stop_for_credits(engine, deps: Deps) -> None:
    """Comfy refused a submit for credits (design §5.9): fail every queued candidate that has no job yet, flip each affected
    proposal's latest request, and hold Generate and Regenerate for CREDITS_HOLD.

    The account is shared, so the sweep covers every proposal. It touches only candidates that hold no paid job: a
    submitted one keeps polling, and nothing with a comfy_prompt_id is ever submitted again. The stored error is the
    fixed message, so no Comfy text reaches a row."""
    now = deps.now()
    with Session(engine) as session:
        queued = session.exec(select(Candidate).where(Candidate.status == "queued", Candidate.comfy_prompt_id.is_(None))).all()
        proposals = {candidate.proposal_id for candidate in queued}
        for candidate in queued:
            _fail(candidate, CREDITS_MESSAGE, now)
            session.add(candidate)
        for proposal_id in proposals:
            request = service.latest_request(session, proposal_id)
            if request is not None:  # done in practice; a queued one is spared its art-director call
                request.status, request.error, request.finished_at = "failed", CREDITS_MESSAGE, now
                session.add(request)
        session.commit()
    service.mark_credits_exhausted()


def _record_failed_submit(engine, deps: Deps, candidate_id, exc: Exception, *, retry: bool) -> None:
    """Count a failed submit on a candidate that is still queued. With retry, back off until the attempts run out;
    without it, fail the candidate now."""
    with Session(engine) as session:
        candidate = session.get(Candidate, candidate_id)
        if candidate is None or candidate.status != "queued":
            return
        now = deps.now()
        candidate.attempts += 1
        if retry and candidate.attempts < MAX_SUBMIT_ATTEMPTS:
            candidate.next_poll_at = now + timedelta(seconds=POLL_SECONDS * candidate.attempts)
        else:
            _fail(candidate, f"Submission failed: {exc}", now)
        session.add(candidate)
        session.commit()


def _submit_one(engine, deps: Deps, comfy, candidate_id) -> bool:
    """Submit one queued candidate. False when Comfy refused it for credits: the caller stops submitting."""
    with Session(engine) as session:
        candidate = session.get(Candidate, candidate_id)
        if candidate is None or candidate.status != "queued" or candidate.comfy_prompt_id:
            return True
        if comfy is None:
            _fail(candidate, NO_KEY, deps.now())
            session.add(candidate)
            session.commit()
            return True
        prompt = candidate.prompt
        job = {"model": candidate.model, "seed": candidate.seed, "aspect_ratio": candidate.aspect_ratio,
               "resolution": candidate.resolution}
    try:
        prompt_id = comfy.submit(prompt, **job)
    except ComfyCreditsExhausted as exc:
        # No job was queued, and every other submit would be refused the same way: stop, rather than retry or go on.
        LOG.warning("Comfy Cloud refused visual candidate %s (%s); submissions stop", candidate_id, exc)
        _stop_for_credits(engine, deps)
        return False
    except ComfySubmitFailed as exc:
        # Comfy may have queued (and charged) the job, so a retry could charge a second one. Fail it now.
        LOG.warning("submit for visual candidate %s failed and is not retried: %s", candidate_id, exc)
        _record_failed_submit(engine, deps, candidate_id, exc, retry=False)
        return True
    except ComfyError as exc:  # the job surely never reached Comfy, so trying again is safe
        _record_failed_submit(engine, deps, candidate_id, exc, retry=True)
        return True
    except Exception as exc:
        # Unexpected, so it is not retried either: Comfy may already have accepted the job, and a second submission
        # would be charged twice. Failing this one candidate also keeps the error from escaping tick, which would
        # leave the candidate queued and due and stall submission and polling for every proposal.
        LOG.exception("unexpected error submitting visual candidate %s", candidate_id)
        _record_failed_submit(engine, deps, candidate_id, exc, retry=False)
        return True
    with Session(engine) as session:
        candidate = session.get(Candidate, candidate_id)
        if candidate is None:
            return True  # the proposal was deleted; the paid job finishes unclaimed
        now = deps.now()
        candidate.comfy_prompt_id, candidate.status, candidate.error = prompt_id, "submitted", None
        candidate.submitted_at, candidate.next_poll_at = now, now + timedelta(seconds=POLL_SECONDS)
        session.add(candidate)
        session.commit()
    return True


def _update(engine, candidate_id, **changes) -> bool:
    """Apply changes to a still-submitted candidate; False when it is gone or settled."""
    try:
        with Session(engine) as session:
            candidate = session.get(Candidate, candidate_id)
            if candidate is None or candidate.status != "submitted":
                return False
            for name, value in changes.items():
                setattr(candidate, name, value)
            session.add(candidate)
            session.commit()
            return True
    except (StaleDataError, ObjectDeletedError):
        return False  # the proposal was deleted between the read and the write; the caller removes any files


def _poll_submitted(engine, deps: Deps, comfy) -> None:
    now = deps.now()
    with Session(engine) as session:
        due = session.exec(select(Candidate).where(Candidate.status == "submitted",
                                                   or_(Candidate.next_poll_at.is_(None), Candidate.next_poll_at <= now))
                           .order_by(Candidate.submitted_at)).all()
        jobs = [(c.id, c.proposal_id, c.slot, c.comfy_prompt_id, c.submitted_at) for c in due]
    for job in jobs:
        _poll_one(engine, deps, comfy, *job)


def _poll_one(engine, deps: Deps, comfy, candidate_id, proposal_id, slot_key, prompt_id, submitted_at) -> None:
    now = deps.now()
    minutes = get_settings().visuals_job_timeout_minutes
    expired = submitted_at is not None and now - submitted_at > timedelta(minutes=minutes)
    later = now + timedelta(seconds=POLL_SECONDS)
    timed_out = {"status": "failed", "error": f"Timed out after {minutes} minutes", "completed_at": now}
    if comfy is None:
        _update(engine, candidate_id, status="failed", error=NO_KEY, completed_at=now)
        return
    data = None
    try:
        outcome, raw = comfy.status(prompt_id)
        if outcome == "success":
            data = comfy.fetch_image(prompt_id)
    except ComfyError:
        _update(engine, candidate_id, **(timed_out if expired else {"next_poll_at": later}))
        return
    except Exception as exc:
        # A ValueError is a content problem (no usable image). Anything else is unexpected, but it must still settle
        # the candidate: one left submitted and due would be fetched again on every tick.
        if not isinstance(exc, ValueError):
            LOG.exception("unexpected error collecting the image for visual candidate %s", candidate_id)
        _update(engine, candidate_id, status="failed", error=f"Could not collect the image: {exc}", completed_at=now)
        return
    if outcome == "running":
        _update(engine, candidate_id, **(timed_out if expired else {"next_poll_at": later}))
        return
    if outcome == "failed":
        _update(engine, candidate_id, status="failed", error=f"Comfy Cloud reported {raw or 'a failure'}", completed_at=now)
        return
    try:
        processed = images.process(data, slots.get(slot_key).final_ratio)
        names = storage.write_candidate(proposal_id, candidate_id, processed)
    except Exception as exc:
        # An unreadable image or a full disk is expected. Anything else (say, Pillow's DecompressionBombError) is not,
        # but it must settle the candidate too. The partly written files go after that, so a cleanup error cannot
        # leave the candidate submitted and due.
        if not isinstance(exc, (ValueError, OSError)):
            LOG.exception("unexpected error processing the image for visual candidate %s", candidate_id)
        _update(engine, candidate_id, status="failed", error=f"Could not process the image: {exc}", completed_at=now)
        storage.delete_candidate_files(proposal_id, candidate_id)
        return
    if not _update(engine, candidate_id, status="ready", completed_at=now, width=processed.width, height=processed.height, **names):
        storage.delete_candidate_files(proposal_id, candidate_id)
        storage.remove_empty_proposal_dir(proposal_id)
