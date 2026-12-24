"""The visuals worker: art direction, then Comfy submission and polling.

Restart-safe: a request interrupted while writing, or an art-direction call that fails, is re-queued (at most twice).
A candidate that has a comfy_prompt_id is only ever polled, never resubmitted. A failed submit is retried (3 attempts, with backoff) only
when the job surely never reached Comfy; an unconfirmed one fails the candidate at once, and the owner can
regenerate it. An atomic claim reserves each submission. An expired claim without a receipt fails for inspection.
After that, a tick judges at most one newest settled cover batch (of one judge-eligible proposal; the next tick takes
the next), so a vision call never holds Comfy polling up for more than one call (design 2026-11-01-cover-judge §4): a
claim with an expiring lease, the Hermes call outside any session, then a save that re-reads the slot under a row lock,
re-checks everything that may have changed during the call and picks in that same transaction. A judge failure is
contained: it is recorded and never stops the tick.
A submit Comfy refuses for credits (HTTP 402) is not retried either: submitting stops, every queued candidate that has no
job yet fails with CREDITS_MESSAGE, and so does the latest request of each proposal that held one (design §5.9).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError
from sqlmodel import Session, func, select

from app.core.config import get_settings
from app.core.live_secrets import comfy_cloud_secret
from app.models import Client, Proposal
from app.models.visual import (ProposalVisualCandidate as Candidate, ProposalVisualJudgement as Judgement,
                               ProposalVisualRequest as Request, ProposalVisualSlot as Slot)
from app.services import llm_ledger
from app.services.hermes_client import HermesError
from app.services.offers import SENT_LOCK, is_draft
from app.services.settings_store import get_org_settings
from app.services.visuals import art_direction, automatic, guard, images, service, slots, storage
from app.services.visuals import judge as judge_module
from app.services.visuals.comfy import ComfyClient, ComfyCreditsExhausted, ComfyError, ComfySubmitFailed
from app.services.visuals.config import load_config

LOG = logging.getLogger(__name__)
TICK_SECONDS = 3
POLL_SECONDS = 10
MAX_IN_FLIGHT = 12
MAX_SUBMIT_ATTEMPTS = 3
SUBMIT_LEASE = timedelta(minutes=2)
MAX_REQUEST_ATTEMPTS = 2
NO_KEY = "Comfy Cloud needs COMFYUI_API_KEY or COMFY_CLOUD_API_KEY"
UNEXPECTED = "The visuals request failed unexpectedly"
NO_DRAFT = service.NO_DRAFT
CREDITS_MESSAGE = service.CREDITS_MESSAGE  # the literal lives in service.py: a service -> worker import would be circular
JUDGE_TIMEOUT_SECONDS = 900.0  # allow local vision calls to finish behind a batch of image and writer jobs
JUDGE_LEASE_SECONDS = 960  # longer than the call, so a live judge keeps its claim; a crashed one's expires
JUDGE_UNEXPECTED = "The cover judge call failed unexpectedly"
NO_READY = "no ready candidates"
OPEN_JUDGEMENT = ("pending", "running")
WORKER_ID = f"visuals-{socket.gethostname()}-{os.getpid()}"
CLIENT_FIELDS = ("company_name", "legal_name", "contact_name", "website", "industry", "location", "known_context")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def kind_of(error: BaseException) -> str:
    """What the log says of an error: its class, and an HTTP status or the class of what caused it. Never its words: they
    can quote a client's name, a scene or a service's answer. Those stay in the row."""
    detail = getattr(error, "status", None) or getattr(error, "outcome", None)
    if detail is None and error.__cause__ is not None:
        detail = type(error.__cause__).__name__
    return type(error).__name__ + (f" {detail}" if isinstance(detail, (int, str)) else "")


def _unexpected(message: str, *args) -> None:
    """LOG.exception without the error's own words (see kind_of): the traceback says where, the message says what kind."""
    kind, error, trace = sys.exc_info()
    LOG.error(message + " (%s)", *args, kind_of(error), exc_info=(kind, None, trace), stacklevel=2)


def _comfy() -> ComfyClient | None:
    settings = get_settings()
    key = ""
    if settings.comfyui_cloud:
        key = comfy_cloud_secret().value()
        if not key:
            return None
    return ComfyClient(settings.comfyui_url, key, text_encoder=settings.comfyui_text_encoder, vae=settings.comfyui_vae)


@dataclass
class Deps:
    comfy: Callable[[], ComfyClient | None] = _comfy
    write_scenes: Callable[..., dict] = art_direction.write_scenes
    now: Callable[[], datetime] = _now
    judge: Callable[..., judge_module.Verdict] = judge_module.judge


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
            _unexpected("visuals.images timing line unavailable for request %s", request_id)
        with _BATCHES_LOCK:
            _BATCHES.pop(request_id, None)


def tick(engine, deps: Deps) -> None:
    _tick(engine, deps)
    _log_settled_batches(engine)
    _judge_settled(engine, deps)


def _tick(engine, deps: Deps) -> None:
    automatic.queue_one(engine)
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
        _unexpected("visuals worker recovery failed")
    while not stop.is_set():
        try:
            tick(engine, deps)
        except Exception:
            _unexpected("visuals worker tick failed")
        stop.wait(TICK_SECONDS)


# --- art direction ---------------------------------------------------------------------------------------------

def _finish_request(engine, request_id, error: str | None, now: datetime, *, kind: str = "", retry: bool = False) -> None:
    if error:  # the state payload shows a plain sentence and the row keeps the cause; the log says its kind
        LOG.warning("visuals request %s failed: %s", request_id, kind)
    with Session(engine) as session:
        request = session.get(Request, request_id)
        if request is None:
            return
        if retry and error and request.attempts < MAX_REQUEST_ATTEMPTS:
            request.status, request.error, request.started_at, request.finished_at = "queued", None, None, None
        else:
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
    from app.services import runtime_resolver

    try:
        with runtime_resolver.bind_proposal(proposal_id):  # its owner's Hermes runtime (staging 04)
            _write_scenes(engine, deps, request_id, proposal_id, requested)
    except Exception:
        # The request is claimed ("writing"). Left that way it blocks Generate, Regenerate and scene edits for its slots
        # with a 409, and only recover() at startup would release it. _apply_scenes is one transaction, so a failure
        # in it leaves no partial candidates.
        _unexpected("visuals request %s failed unexpectedly", request_id)
        _finish_request(engine, request_id, UNEXPECTED, deps.now(), kind="unexpected")


def _write_scenes(engine, deps: Deps, request_id, proposal_id, requested) -> None:
    with Session(engine) as session:
        proposal = session.get(Proposal, proposal_id)
        draft = service.standard_draft(session, proposal) if proposal is not None else None
        error, kind, cfg = None, "", None
        if draft is None:
            error, kind = NO_DRAFT, "no draft"
        elif not is_draft(proposal):
            error, kind = SENT_LOCK, "the proposal was sent"
        else:
            try:
                cfg = load_config(session, proposal.organization_id)
            except (ValueError, RuntimeError) as exc:  # RuntimeError: the art profile is not attested
                error, kind = str(exc), "visuals settings refused"
        if error is None:
            scene_direction = get_org_settings(session, proposal).visuals.scene_direction
            client = session.get(Client, proposal.client_id)
            client_view = SimpleNamespace(**{name: getattr(client, name, None) for name in CLIENT_FIELDS})
            rows = service.slot_rows(session, proposal_id)
            approved = {key: rows[key].scene for key, status in service.statuses(session, proposal_id).items()
                        if status == "approved" and rows[key].scene}
    if error is not None:
        _finish_request(engine, request_id, error, deps.now(), kind=kind)
        return
    scenes_started = time.perf_counter()
    try:
        with llm_ledger.attribution("visuals.scenes", proposal_id=proposal_id, visual_request_id=request_id):
            scenes = deps.write_scenes(client_view, draft, requested, approved, cfg, scene_direction=scene_direction,
                                       timeout=get_settings().visuals_art_direction_timeout_seconds)
    except (HermesError, art_direction.ArtDirectionError) as exc:
        _finish_request(engine, request_id, str(exc), deps.now(), kind=kind_of(exc), retry=True)
        return
    except Exception:
        _unexpected("art direction failed for visual request %s", request_id)
        _finish_request(engine, request_id, "The art director call failed unexpectedly", deps.now(), kind="unexpected")
        return
    LOG.info("visuals.scenes request=%s ms=%d", request_id, int((time.perf_counter() - scenes_started) * 1000))
    _apply_scenes(engine, request_id, proposal_id, requested, scenes, cfg, deps.now())


def _apply_scenes(engine, request_id, proposal_id, requested, scenes, cfg, now: datetime) -> None:
    with Session(engine) as session:
        request = session.get(Request, request_id)
        if request is None or request.status != "writing":
            return  # the proposal was deleted, or the request was settled elsewhere
        proposal = _proposal_now(session, proposal_id)
        if proposal is None or not is_draft(proposal):  # sent while the scenes were written: nothing is ordered for it
            request.status, request.error, request.finished_at = "failed", SENT_LOCK, now
            session.add(request)
            session.commit()
            return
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

def _fail(candidate: Candidate, message: str, now: datetime, *, kind: str) -> None:
    LOG.warning("visual candidate %s failed: %s", candidate.id, kind)
    candidate.status, candidate.error, candidate.completed_at = "failed", message, now


def _submit_queued(engine, deps: Deps, comfy) -> None:
    now = deps.now()
    with Session(engine) as session:
        session.execute(update(Candidate).where(
            Candidate.status == "submitting", Candidate.next_poll_at <= now,
        ).values(status="failed", error="Interrupted before Comfy submission could be confirmed", completed_at=now))
        session.commit()
        in_flight = session.exec(select(func.count()).select_from(Candidate).where(
            Candidate.status.in_(("submitting", "submitted")),
        )).one()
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
            _fail(candidate, CREDITS_MESSAGE, now, kind="no credits")
            session.add(candidate)
        for proposal_id in proposals:
            request = service.latest_request(session, proposal_id)
            if request is not None:  # done in practice; a queued one is spared its art-director call
                request.status, request.error, request.finished_at = "failed", CREDITS_MESSAGE, now
                session.add(request)
        session.commit()
    service.mark_credits_exhausted()


def _record_failed_submit(engine, deps: Deps, candidate_id, exc: Exception | str, *, retry: bool) -> None:
    """Count a failed submit on a candidate that is still queued. With retry, back off until the attempts run out;
    without it, fail the candidate now."""
    with Session(engine) as session:
        candidate = session.get(Candidate, candidate_id)
        if candidate is None or candidate.status != "submitting":
            return
        now = deps.now()
        candidate.attempts += 1
        if retry and candidate.attempts < MAX_SUBMIT_ATTEMPTS:
            candidate.status = "queued"
            candidate.next_poll_at = now + timedelta(seconds=POLL_SECONDS * candidate.attempts)
        else:
            words, kind = (exc, "no credits") if isinstance(exc, str) else (f"Submission failed: {exc}", kind_of(exc))
            _fail(candidate, words, now, kind=kind)
        session.add(candidate)
        session.commit()


def _submit_one(engine, deps: Deps, comfy, candidate_id) -> bool:
    """Submit one queued candidate. False when Comfy refused it for credits: the caller stops submitting."""
    with Session(engine) as session:
        now = deps.now()
        claim = session.execute(update(Candidate).where(
            Candidate.id == candidate_id, Candidate.status == "queued", Candidate.comfy_prompt_id.is_(None),
        ).values(status="submitting", next_poll_at=now + SUBMIT_LEASE))
        if claim.rowcount != 1:
            return True
        candidate = session.get(Candidate, candidate_id)
        if comfy is None:
            _fail(candidate, NO_KEY, now, kind="no key")
            session.commit()
            return True
        prompt = candidate.prompt
        job = {"model": candidate.model, "seed": candidate.seed, "aspect_ratio": candidate.aspect_ratio,
               "resolution": candidate.resolution}
        session.commit()
    try:
        prompt_id = comfy.submit(prompt, **job)
    except ComfyCreditsExhausted as exc:
        # No job was queued, and every other submit would be refused the same way: stop, rather than retry or go on.
        LOG.warning("Comfy Cloud refused visual candidate %s (%s); submissions stop", candidate_id, kind_of(exc))
        _record_failed_submit(engine, deps, candidate_id, CREDITS_MESSAGE, retry=False)
        _stop_for_credits(engine, deps)
        return False
    except ComfySubmitFailed as exc:
        # Comfy may have queued (and charged) the job, so a retry could charge a second one. Fail it now.
        LOG.warning("submit for visual candidate %s failed and is not retried: %s", candidate_id, kind_of(exc))
        _record_failed_submit(engine, deps, candidate_id, exc, retry=False)
        return True
    except ComfyError as exc:  # the job surely never reached Comfy, so trying again is safe
        _record_failed_submit(engine, deps, candidate_id, exc, retry=True)
        return True
    except Exception as exc:
        # Unexpected, so it is not retried either: Comfy may already have accepted the job, and a second submission
        # would be charged twice. Failing this one candidate also keeps the error from escaping tick, which would
        # leave the candidate queued and due and stall submission and polling for every proposal.
        _unexpected("unexpected error submitting visual candidate %s", candidate_id)
        _record_failed_submit(engine, deps, candidate_id, exc, retry=False)
        return True
    with Session(engine) as session:
        candidate = session.get(Candidate, candidate_id)
        if candidate is None or candidate.status != "submitting":
            return True
        now = deps.now()
        candidate.comfy_prompt_id, candidate.status, candidate.error = prompt_id, "submitted", None
        candidate.submitted_at, candidate.next_poll_at = now, now + timedelta(seconds=POLL_SECONDS)
        session.add(candidate)
        session.commit()
    return True


def _update(engine, candidate_id, *, kind: str = "timed out", **changes) -> bool:
    """Apply changes to a still-submitted candidate; False when it is gone or settled. `kind` is what the log says of a
    failure; the row keeps the words."""
    try:
        with Session(engine) as session:
            candidate = session.get(Candidate, candidate_id)
            if candidate is None or candidate.status != "submitted":
                return False
            for name, value in changes.items():
                setattr(candidate, name, value)
            session.add(candidate)
            session.commit()
            if changes.get("status") == "failed":
                LOG.warning("visual candidate %s failed: %s", candidate_id, kind)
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
        _update(engine, candidate_id, kind="no key", status="failed", error=NO_KEY, completed_at=now)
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
            _unexpected("unexpected error collecting the image for visual candidate %s", candidate_id)
        _update(engine, candidate_id, kind=kind_of(exc), status="failed", error=f"Could not collect the image: {exc}", completed_at=now)
        return
    if outcome == "running":
        _update(engine, candidate_id, **(timed_out if expired else {"next_poll_at": later}))
        return
    if outcome == "failed":
        _update(engine, candidate_id, kind="the picture service reported a failure", status="failed",
                error=f"Comfy reported {raw or 'a failure'}", completed_at=now)
        return
    with Session(engine) as session:
        owner = session.get(Proposal, proposal_id)
    if owner is None:
        return
    try:
        processed = images.process(data, slots.get(slot_key).final_ratio)
        names = storage.write_candidate(proposal_id, candidate_id, processed, owner=owner)
    except Exception as exc:
        # An unreadable image or a full disk is expected. Anything else (say, Pillow's DecompressionBombError) is not,
        # but it must settle the candidate too. The partly written files go after that, so a cleanup error cannot
        # leave the candidate submitted and due.
        if not isinstance(exc, (ValueError, OSError)):
            _unexpected("unexpected error processing the image for visual candidate %s", candidate_id)
        _update(engine, candidate_id, kind=kind_of(exc), status="failed", error=f"Could not process the image: {exc}", completed_at=now)
        storage.delete_candidate_files(proposal_id, candidate_id, owner=owner)
        return
    if not _update(engine, candidate_id, status="ready", completed_at=now, width=processed.width, height=processed.height, **names):
        storage.delete_candidate_files(proposal_id, candidate_id, owner=owner)
        storage.remove_empty_proposal_dir(proposal_id, owner=owner)


# --- the cover judge -------------------------------------------------------------------------------------------

def _aware(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _lease_free(judgement: Judgement, now: datetime) -> bool:
    return judgement.lease_owner is None or judgement.lease_expires_at is None or _aware(judgement.lease_expires_at) < now


def _proposal_now(session, proposal_id) -> Proposal | None:
    """The proposal as it is stored now, its row locked until the commit (a no-op on SQLite), so a status change waits for
    this write or is seen by it. NO KEY UPDATE: rows that only refer to the proposal are not held up."""
    return session.exec(select(Proposal).where(Proposal.id == proposal_id).with_for_update(key_share=True)
                        .execution_options(populate_existing=True)).first()


def _judge_settled(engine, deps: Deps) -> None:
    """Judge one eligible proposal's newest settled cover batch: the first due batch that takes a vision call ends the
    tick's judging, so the worker returns to Comfy polling after at most one call. Never raises: the art direction and
    Comfy work of the tick must not depend on the judge."""
    try:
        due = _judge_candidates(engine, deps.now())
    except Exception:
        _unexpected("cover judge: looking for settled batches failed")
        return
    for proposal_id, batch_id in due:
        try:
            if _judge_batch(engine, deps, proposal_id, batch_id):
                return
        except Exception:
            _unexpected("cover judge: batch %s of proposal %s failed unexpectedly", batch_id, proposal_id)


def _judge_candidates(engine, now: datetime) -> list[tuple]:
    """(proposal id, batch id) of each proposal created since the cut-off whose newest cover batch has no settled
    judgement and no live claim. Whether the batch is settled and the slot open is checked per batch."""
    with Session(engine) as session:
        since = service.judge_since(session)
        if since is None:
            return []
        rows = session.exec(
            select(Candidate.proposal_id, Candidate.batch_id, func.max(Candidate.created_at))
            .join(Proposal, Proposal.id == Candidate.proposal_id)
            .where(Candidate.slot == service.JUDGE_SLOT, Candidate.batch_id.is_not(None), Proposal.created_at >= since)
            .group_by(Candidate.proposal_id, Candidate.batch_id)).all()
        newest: dict = {}
        for proposal_id, batch_id, created in rows:
            if proposal_id not in newest or _aware(created) > newest[proposal_id][0]:
                newest[proposal_id] = (_aware(created), batch_id)
        if not newest:
            return []
        batch_ids = [batch_id for _, batch_id in newest.values()]
        judged = {j.batch_id: j for j in session.exec(select(Judgement).where(Judgement.batch_id.in_(batch_ids))).all()}
    due = []
    for proposal_id, (_, batch_id) in newest.items():
        existing = judged.get(batch_id)
        if existing is None or (existing.status in OPEN_JUDGEMENT and _lease_free(existing, now)):
            due.append((proposal_id, batch_id))
    return due


def _claim(session, proposal_id, batch_id, ready_ids: list, profile: str, now: datetime) -> tuple | None:
    """Lease the batch's judgement (created when missing) to a fresh owner: (judgement id, owner), or None when another
    worker holds it or it is settled."""
    owner = f"{WORKER_ID}-{uuid4().hex[:8]}"
    lease_until = now + timedelta(seconds=JUDGE_LEASE_SECONDS)
    sent = json.dumps([str(candidate_id) for candidate_id in ready_ids])
    existing = session.exec(select(Judgement).where(Judgement.batch_id == batch_id)).first()
    if existing is None:
        # batches counted before this one (the budget already counts this batch, which is newer than any it counts)
        retry_number = max(service.budget(session, proposal_id, service.JUDGE_SLOT)["used"] - 1, 0)
        judgement = Judgement(proposal_id=proposal_id, slot=service.JUDGE_SLOT, batch_id=batch_id, status="running",
                              retry_number=retry_number, candidate_ids_json=sent, profile=profile, lease_owner=owner, lease_expires_at=lease_until,
                              created_at=now)
        session.add(judgement)
        try:
            session.commit()
        except IntegrityError:  # another worker created it first
            session.rollback()
            return None
        return judgement.id, owner
    if existing.status not in OPEN_JUDGEMENT or not _lease_free(existing, now):
        return None
    free = or_(Judgement.lease_owner.is_(None), Judgement.lease_expires_at.is_(None), Judgement.lease_expires_at < now)
    claimed = session.execute(
        update(Judgement).where(Judgement.id == existing.id, Judgement.status.in_(OPEN_JUDGEMENT), free)
        .values(status="running", candidate_ids_json=sent, profile=profile, lease_owner=owner, lease_expires_at=lease_until))
    session.commit()
    return (existing.id, owner) if claimed.rowcount == 1 else None


def _settle(session, judgement: Judgement, now: datetime, **fields) -> None:
    for name, value in fields.items():
        setattr(judgement, name, value)
    judgement.lease_owner = judgement.lease_expires_at = None
    judgement.finished_at = now
    session.add(judgement)


def _finish_judgement(engine, judgement_id, owner: str, now: datetime, *, kind: str = "", **fields) -> None:
    """Settle a judgement this owner still holds; a proposal deleted meanwhile took the row with it. `kind` is what the
    log says of a failure."""
    try:
        with Session(engine) as session:
            judgement = session.get(Judgement, judgement_id)
            if judgement is None or judgement.lease_owner != owner:
                return
            _settle(session, judgement, now, **fields)
            session.commit()
            if fields.get("error"):
                LOG.warning("cover judgement %s failed: %s", judgement_id, kind)
    except (StaleDataError, ObjectDeletedError, IntegrityError):
        return  # the proposal was deleted between the read and the write


def _judge_batch(engine, deps: Deps, proposal_id, batch_id) -> bool:
    """Judge one batch when it is still due. True when a vision call was made (or tried), else False."""
    from app.services.adversarial import service as adversarial

    now = deps.now()
    with Session(engine) as session:
        proposal = session.get(Proposal, proposal_id)
        if proposal is None or not is_draft(proposal):
            return False  # a sent proposal keeps its cover; the batch is judged if it goes back to Draft
        row = service.slot_rows(session, proposal_id).get(service.JUDGE_SLOT)
        if row is not None and (row.skipped or service.protected_pick(row)):
            return False  # an owner or agent pick is never replaced; a skipped slot takes no cover
        batch = session.exec(select(Candidate).where(Candidate.batch_id == batch_id)
                             .order_by(Candidate.created_at, Candidate.id)).all()
        if not batch or any(c.status in service.IN_FLIGHT for c in batch):
            return False  # not settled yet
        if row is not None and row.owner_reset_at is not None and _aware(batch[0].created_at) <= _aware(row.owner_reset_at):
            return False  # the owner acted after this batch was made (a clear, say); only newer batches are judged
        if adversarial.review_in_progress(session, proposal_id) or not service.judge_eligible(session, proposal):
            return False
        cfg = load_config(session, proposal.organization_id)  # judge_eligible loaded it already, so this does not raise
        ready = [c for c in batch if c.status == "ready"]
        ready_ids = [c.id for c in ready]
        claim = _claim(session, proposal_id, batch_id, ready_ids, cfg.judge_profile, now)
        if claim is None:
            return False
        judgement_id, owner = claim
        if not ready:
            _finish_judgement(engine, judgement_id, owner, deps.now(), status="skipped", reason=NO_READY)
            return False
        context = judge_module.proposal_context(session, proposal, prompt=ready[0].prompt)
        scene = ready[0].scene
        paths = [storage.file_path(proposal_id, c.preview_file, owner=proposal) if c.preview_file else None for c in ready]
    try:
        if any(path is None for path in paths):
            raise judge_module.JudgeError("A cover candidate has no preview image")
        previews = [judge_module.load_preview(path) for path in paths]
    except (OSError, judge_module.JudgeError) as exc:
        _finish_judgement(engine, judgement_id, owner, deps.now(), kind=kind_of(exc), status="failed", error=str(exc))
        return False
    started = time.perf_counter()
    try:
        from app.services import runtime_resolver

        with llm_ledger.attribution("visuals.judge", proposal_id=proposal_id), \
                runtime_resolver.bind_proposal(proposal_id):
            verdict = deps.judge(context, scene, previews, cfg, timeout=JUDGE_TIMEOUT_SECONDS)
    except (HermesError, judge_module.JudgeError) as exc:
        _finish_judgement(engine, judgement_id, owner, deps.now(), kind=kind_of(exc), status="failed", error=str(exc))
        return True
    except Exception:
        _unexpected("cover judge call failed for batch %s of proposal %s", batch_id, proposal_id)
        _finish_judgement(engine, judgement_id, owner, deps.now(), kind="unexpected", status="failed", error=JUDGE_UNEXPECTED)
        return True
    LOG.info("visuals.judge batch=%s decision=%s ms=%d", batch_id, verdict.decision,
             int((time.perf_counter() - started) * 1000))
    _apply_verdict(engine, deps, judgement_id, owner, proposal_id, batch_id, ready_ids, verdict)
    return True


def _changed_during_call(session, proposal, row: Slot | None, batch_id) -> str | None:
    """Why the batch may no longer be judged, re-checked on the locked slot row after the call; None when it still may."""
    from app.services.adversarial import service as adversarial

    if not is_draft(proposal):
        return "The proposal was sent while the judge ran; its verdict was not applied"
    if service.protected_pick(row):
        return f"The cover was picked by the {row.picked_by or 'owner'} while the judge ran; its pick was not applied"
    if row is not None and row.skipped:
        return "The cover was skipped while the judge ran"
    if row is not None and row.owner_reset_at is not None:
        start = session.exec(select(func.min(Candidate.created_at)).where(Candidate.batch_id == batch_id)).first()
        if start is None or _aware(row.owner_reset_at) >= _aware(start):
            return "The owner changed the cover while the judge ran; this batch is no longer judged"
    if adversarial.review_in_progress(session, proposal.id):
        return "A review started while the judge ran; its verdict was not applied"
    if not service.judge_eligible(session, proposal):
        return "The cover judge no longer applies to this proposal (turned off, or visuals no longer apply); its verdict was not applied"
    return None


def _ensure_slot(engine, proposal_id) -> None:
    """Create the cover's (empty) slot row when it is missing, in its own short transaction, so the judge's pick is
    always a compare-and-set of an existing row. Losing the insert to someone else, or to a deleted proposal, is fine."""
    try:
        with Session(engine) as session:
            if session.exec(select(Slot.id).where(Slot.proposal_id == proposal_id,
                                                  Slot.slot == service.JUDGE_SLOT)).first() is None:
                session.add(Slot(proposal_id=proposal_id, slot=service.JUDGE_SLOT))
                session.commit()
    except IntegrityError:
        return


def _apply_verdict(engine, deps: Deps, judgement_id, owner: str, proposal_id, batch_id, ready_ids: list, verdict) -> None:
    """Record the verdict. In one transaction: re-read the cover's slot row under a row lock (a no-op on SQLite), settle
    the judgement as skipped when anything the judge relied on changed during the call (an owner or agent pick, a
    skip, an owner action after the batch was made, a review, the judge switched off), else record the verdict. A pick
    is written by a compare-and-set update of that row (it applies only while the row still has no owner or agent pick,
    is not skipped and has the same owner_reset_at), so a pick that lands between the read and the write survives. A
    reject's revised scene must pass the scene guard."""
    now = deps.now()
    if verdict.decision != "reject":
        _ensure_slot(engine, proposal_id)
    try:
        with Session(engine) as session:
            judgement = session.get(Judgement, judgement_id)
            proposal = _proposal_now(session, proposal_id)
            if judgement is None or proposal is None or judgement.lease_owner != owner:
                return  # the proposal was deleted, or a later claim took the batch over
            row = session.exec(select(Slot).where(Slot.proposal_id == proposal_id, Slot.slot == service.JUDGE_SLOT)
                               .with_for_update().execution_options(populate_existing=True)).first()
            changed = _changed_during_call(session, proposal, row, batch_id)
            if changed is not None:
                _settle(session, judgement, now, status="skipped", reason=changed)
                session.commit()
                return
            if verdict.decision == "reject":
                problems = guard.check_scene(verdict.revised_scene, session.get(Client, proposal.client_id))
                if problems:
                    _settle(session, judgement, now, status="failed", reason=verdict.reason,
                            error="The judge's revised scene was refused: " + "; ".join(problems))
                else:
                    scene = " ".join(verdict.revised_scene.split())
                    _settle(session, judgement, now, status="rejected", reason=verdict.reason, revised_scene=scene)
                    if row is not None and automatic.enabled(proposal):
                        try:
                            cfg = load_config(session, proposal.organization_id)
                            service._require_budget(session, proposal_id, service.JUDGE_SLOT)
                        except (ValueError, RuntimeError):
                            pass
                        else:
                            row.scene, row.updated_at = scene, now
                            service.queue_candidates(session, proposal_id, service.JUDGE_SLOT, scene, cfg)
                session.commit()
                return
            index = verdict.index
            if index is None or not 0 <= index < len(ready_ids):
                _settle(session, judgement, now, status="failed", error=f"The judge picked candidate {index}, which does not exist")
                session.commit()
                return
            candidate = session.get(Candidate, ready_ids[index])
            if (candidate is None or candidate.proposal_id != proposal_id or candidate.slot != service.JUDGE_SLOT
                    or candidate.status != "ready"):
                _settle(session, judgement, now, status="failed",
                        error=f"The judge picked candidate {index}, which is no longer ready")
                session.commit()
                return
            if row is None:
                return  # _ensure_slot made the row unless the proposal went; the lease expires and the batch is re-judged
            same_reset = (Slot.owner_reset_at.is_(None) if row.owner_reset_at is None
                          else Slot.owner_reset_at == row.owner_reset_at)
            applied = session.execute(update(Slot).where(
                Slot.id == row.id, Slot.skipped.is_(False), same_reset,
                or_(Slot.approved_candidate_id.is_(None), Slot.picked_by == "judge"))
                .values(approved_candidate_id=candidate.id, picked_by="judge", skipped=False, updated_at=now))
            if applied.rowcount != 1:
                _settle(session, judgement, now, status="skipped",
                        reason="The cover changed while the judge saved its pick; its pick was not applied")
                session.commit()
                return
            _settle(session, judgement, now, status="picked", index=index, candidate_id=candidate.id, reason=verdict.reason)
            session.commit()
    except (StaleDataError, ObjectDeletedError, IntegrityError):
        return  # the proposal was deleted between the read and the write
