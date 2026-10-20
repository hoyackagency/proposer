"""Owner answers per claim and the answer pass that applies them (WS11).

An answer is stored on every member finding of a claim. Starting a pass only queues it; the
review worker runs it. A pass sends the pending answers: those no finished pass has sent with
the same text."""

import hashlib
import json
import logging
import queue
import threading
from uuid import UUID, uuid4
from sqlmodel import Session, select
from app.models import AgentRun
from app.models.adversarial import ReviewAnswerPass, ReviewFinding, ReviewPanel, now
from app.schemas.adversarial import PanelConfig
from app.services import llm_ledger
from app.services.adversarial import revision, service, store
from app.services.adversarial.packet import canonical
from app.services.adversarial.revision import call_answers_writer, call_auditor
from app.services.proposal_writer_service import (
    _latest_writer_run,
    _loads_dict,
    _without_review_markers,
    lock_proposal_drafts,
)

LOG = logging.getLogger(__name__)

PANEL_NOT_TERMINAL = "The review is still running; answer passes start once it is finished."
NO_PENDING = "No new owner answers to apply."
PASS_ACTIVE = "An answer pass is already running for this proposal."
DRAFT_CHANGED = (
    "The draft changed after the review (an edit or a new draft). Owner answers apply only to "
    "the reviewed draft: start a new review, or revert the edit."
)
NOT_FINISHED = "Answers can be recorded once the review is finished."
PASS_RUNNING_EDIT = "An owner-answer pass is running; edit the draft once it finishes."
INTERRUPTED = "Answer pass interrupted; apply the answers again."
PASS_FAILED = "Answer pass failed: "
RECORD_KIND = "owner_answers"
# The worker's per-proposal claim while it runs a pass (renewed by a heartbeat, as for panels).
LEASE_SECONDS = 60

ACTIVE_PASS = ("queued", "running")
# A pass that finished: its answers were sent and decided, whether or not a draft was saved.
FINISHED_PASS = ("completed", "no_changes")


def answer_sha(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _claims(round, report=None):
    from app.services.adversarial.dispatch import round_claims

    return round_claims(round, report)


def answer_cluster(session, panel, cluster_key, text):
    """Set (or, for empty text, clear) the owner's answer on every member finding of a claim.
    Only a finished review takes answers (ValueError otherwise). The caller commits."""
    if panel.status not in service.TERMINAL:
        raise ValueError(NOT_FINISHED)
    round = service.first_round(session, panel.id)
    claim = next((c for c in _claims(round) if c.get("cluster_key") == cluster_key), None)
    if not claim:
        raise LookupError("Claim not found")
    text = (text or "").strip() or None
    stamp = now() if text else None
    found = session.exec(
        select(ReviewFinding).where(
            ReviewFinding.round_id == round.id,
            ReviewFinding.stable_key.in_(list(claim.get("members") or [])),
        )
    ).all()
    for row in found:
        row.answer = text
        row.answered_at = stamp
        session.add(row)
    session.flush()
    return {"cluster_key": cluster_key, "members": len(found), "answer": text}


def cluster_answers(session, round, claims=None):
    """The shared answer per answered claim. If members disagree, the latest answer wins."""
    if not round:
        return {}
    answered = {
        r.stable_key: r
        for r in session.exec(
            select(ReviewFinding).where(
                ReviewFinding.round_id == round.id,
                ReviewFinding.answer != None,  # noqa: E711
            )
        ).all()
        if r.answer
    }
    out = {}
    for claim in _claims(round) if claims is None else claims:
        rows = [answered[m] for m in claim.get("members") or [] if m in answered]
        if rows:
            latest = max(rows, key=lambda r: r.answered_at.timestamp() if r.answered_at else 0)
            out[claim["cluster_key"]] = latest.answer
    return out


def _passes(session, panel, statuses=None):
    query = select(ReviewAnswerPass).where(ReviewAnswerPass.panel_id == panel.id)
    if statuses:
        query = query.where(ReviewAnswerPass.status.in_(statuses))
    return list(session.exec(query.order_by(ReviewAnswerPass.created_at.desc())).all())


def _loads(text):
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def state(session, panel, report=None):
    """One read of the panel's answers, shared by every helper in one call (a status poll reads
    the claims once): the round, its claims, the answer and the status per claim. `report` is the
    round's parsed report when the caller already has it.

    An answer's status comes from the latest finished pass that sent that claim: the same text
    (sha) gives that pass's decision (apply: applied, anything else: still_needed); different
    text is pending. Failed, queued and running passes do not count."""
    round = service.first_round(session, panel.id)
    claims = _claims(round, report)
    current = cluster_answers(session, round, claims)
    finished = _passes(session, panel, FINISHED_PASS)
    statuses = {}
    for claim in claims:
        key = claim["cluster_key"]
        if key not in current:
            statuses[key] = "unanswered"
            continue
        statuses[key] = "pending"
        for item in finished:
            sent = _loads(item.answers_json).get(key)
            if sent is None:
                continue
            if isinstance(sent, dict) and sent.get("sha") == answer_sha(current[key]):
                decision = next(
                    (
                        d.get("decision")
                        for d in _loads(item.record_json).get("decisions") or []
                        if isinstance(d, dict) and d.get("cluster_key") == key
                    ),
                    None,
                )
                statuses[key] = "applied" if decision == "apply" else "still_needed"
            break
    return {"round": round, "claims": claims, "answers": current, "statuses": statuses}


def answer_statuses(session, panel):
    """unanswered | pending | applied | still_needed for every claim of the panel's round."""
    return state(session, panel)["statuses"]


def pending(session, panel, read=None):
    """{cluster_key: answer text} for each answer no finished pass has sent as it now reads."""
    read = read or state(session, panel)
    return {k: v for k, v in read["answers"].items() if read["statuses"].get(k) == "pending"}


def latest_pass(session, panel):
    passes = _passes(session, panel)
    return passes[0] if passes else None


def finalized_run_id(session, panel):
    """The panel's finalized draft: the latest completed pass's run, else the applied master
    revision, else the reviewed draft."""
    for item in _passes(session, panel, ("completed",)):
        if item.run_id:
            return item.run_id
    if panel.revision_status == "applied" and panel.selected_run_id:
        return panel.selected_run_id
    return panel.base_run_id


def _active_pass(session, proposal_id):
    return session.exec(
        select(ReviewAnswerPass).where(
            ReviewAnswerPass.proposal_id == proposal_id,
            ReviewAnswerPass.status.in_(ACTIVE_PASS),
        )
    ).first()


def blocker(session, panel, read=None):
    """Why an answer pass cannot start for this panel now, or None."""
    if panel.status not in service.TERMINAL:
        return PANEL_NOT_TERMINAL
    if not pending(session, panel, read):
        return NO_PENDING
    if _active_pass(session, panel.proposal_id):
        return PASS_ACTIVE
    latest = _latest_writer_run(session, panel.proposal_id)
    if not latest or latest.id != finalized_run_id(session, panel):
        return DRAFT_CHANGED
    return None


def start_pass(session, proposal_id, panel_id):
    """Queue one answer pass for the panel's pending answers and commit it. Raises LookupError
    for an unknown panel and ValueError (one of the messages above) when it cannot start."""
    panel = service.get_panel(session, proposal_id, panel_id)
    owner = str(uuid4())
    key = "start:" + str(proposal_id)
    if not store.acquire(session.get_bind(), key, owner, 30):
        raise ValueError("Another review is starting for this proposal")
    try:
        session.expire_all()
        read = state(session, panel)
        reason = blocker(session, panel, read)
        if reason:
            raise ValueError(reason)
        sent = pending(session, panel, read)
        item = ReviewAnswerPass(
            panel_id=panel.id,
            round_id=read["round"].id,
            proposal_id=proposal_id,
            base_run_id=finalized_run_id(session, panel),
            answers_json=canonical(
                {k: {"answer": v, "sha": answer_sha(v)} for k, v in sent.items()}
            ),
        )
        session.add(item)
        session.commit()
        session.refresh(item)
        return item
    finally:
        store.release(session.get_bind(), key, owner)


def refuse_edit_while_pass_runs(session, proposal_id):
    """Draft edits wait while an owner-answer pass is queued or running (its draft would be
    built on a stale base). Edits during a normal review stay allowed."""
    from app.services.engine_pricing import ConflictError

    if _active_pass(session, proposal_id):
        raise ConflictError(PASS_RUNNING_EDIT)


def summary(session, panel, owner_needed, read=None):
    """The status API's answers block."""
    read = read or state(session, panel)
    statuses = read["statuses"]
    last = latest_pass(session, panel)
    record = _loads(last.record_json) if last else {}
    return {
        "answered": sum(1 for s in statuses.values() if s != "unanswered"),
        "pending": sum(1 for s in statuses.values() if s == "pending"),
        "owner_needed": len(owner_needed),
        "can_apply": blocker(session, panel, read) is None,
        "last_pass": {
            "id": str(last.id),
            "status": last.status,
            "run_id": str(last.run_id) if last.run_id else None,
            "counts": record.get("counts"),
            "error": last.error,
        }
        if last
        else None,
    }



# ---------------------------------------------------------------- the pass (review worker)


def lease_key(proposal_id):
    return "answers:" + str(proposal_id)


def _settle(engine, pass_id, status, error=None, record=None, tokens=None):
    with Session(engine, expire_on_commit=False) as s:
        item = s.get(ReviewAnswerPass, pass_id)
        item.status = status
        item.error = error
        if record is not None:
            item.record_json = canonical(record)
        if tokens is not None:
            item.tokens_used = tokens
        item.completed_at = now()
        s.add(item)
        s.commit()
    return status


def settle_interrupted(engine):
    """Ruling L: a pass left running by a dead worker (its lease expired) fails as interrupted;
    its answers stay pending. A pass whose worker still holds the lease is left alone."""
    with Session(engine) as s:
        running = list(
            s.exec(select(ReviewAnswerPass).where(ReviewAnswerPass.status == "running")).all()
        )
        found = [(item.id, item.proposal_id) for item in running]
    for pass_id, proposal_id in found:
        owner, key = str(uuid4()), lease_key(proposal_id)
        if not store.acquire(engine, key, owner, 30):
            continue
        try:
            with Session(engine) as s:
                if s.get(ReviewAnswerPass, pass_id).status != "running":
                    continue
            _settle(engine, pass_id, "failed", INTERRUPTED)
        finally:
            store.release(engine, key, owner)


def _draft_is_base(session, item) -> bool:
    latest = _latest_writer_run(session, item.proposal_id)
    return bool(latest) and latest.id == item.base_run_id


def _answer_run(session, panel, item, result):
    """The pass's finalized draft as an unsaved writer AgentRun (the master revision run pattern):
    the origin's input without review markers, plus the pass and panel lineage."""
    record = result.record
    base = session.get(AgentRun, item.base_run_id)
    origin = None
    if record.get("origin_run_id"):
        try:
            origin = session.get(AgentRun, UUID(record["origin_run_id"]))
        except (TypeError, ValueError):
            origin = None
    payload = _without_review_markers(_loads_dict((origin or base).input_json))
    if "status" in payload:
        payload["status"] = record.get("resting_status", "completed")
    payload.update(record.get("resting_fields") or {})
    payload.update(
        {
            "adversarial_panel_id": str(panel.id),
            "master_revision_of": str(panel.base_run_id),
            "answers_pass_of": str(item.id),
            "revision": record.get("counts") or revision.empty_counts(),
        }
    )
    return AgentRun(
        proposal_id=item.proposal_id,
        agent_name="proposal_writer",
        output_json=canonical(result.candidate),
        input_json=canonical(payload),
        model_used=record.get("model_used") or base.model_used,
        status=record.get("resting_status") or "completed",
        error_message=record.get("resting_error"),
    )


def _measure_usage(panel_id, since, result, audited):
    """Ruling E: the pass's gateway usage, its review.answers rows plus the review.audit rows it
    created (the panel's rows from the pass's start on). Unmeasured: the estimate stays, noted."""
    tokens, measured = llm_ledger.total_tokens(
        panel_id=panel_id, callers=("review.answers",), since=since
    )
    audit_tokens, audit_measured = (
        llm_ledger.total_tokens(panel_id=panel_id, callers=("review.audit",), since=since)
        if audited
        else (0, True)
    )
    if measured and audit_measured:
        result.record["usage"] = {
            "tokens": tokens + audit_tokens, "estimated": False, "method": "gateway_usage"
        }
        result.tokens_used = tokens + audit_tokens
    else:
        result.record["usage"]["note"] = "gateway usage not measured for every call of this pass"


def run_pass(engine, pass_id, writer=call_answers_writer, auditor=call_auditor, lease_lost=None):
    """Run one queued pass: one writer call and at most one commitment-auditor call, then save
    the new finalized draft (completed), nothing (no_changes) or record the error (failed). The
    caller holds the pass's lease. Returns the pass status, or None when the lease was lost."""
    lease_lost = lease_lost or threading.Event()
    with Session(engine, expire_on_commit=False) as s:
        item = s.get(ReviewAnswerPass, pass_id)
        if not item or item.status != "queued":
            return None
        item.status = "running"
        item.started_at = now()
        s.add(item)
        s.commit()
    try:
        return _run(engine, pass_id, writer, auditor, lease_lost)
    except Exception:
        LOG.exception("Answer pass %s stopped unexpectedly", pass_id)
        return _settle(engine, pass_id, "failed", PASS_FAILED + "the pass stopped unexpectedly.")


def _run(engine, pass_id, writer, auditor, lease_lost):
    from app.services.adversarial import worker

    with Session(engine, expire_on_commit=False) as s:
        item = s.get(ReviewAnswerPass, pass_id)
        # Ruling I(b): the answers apply only to the draft they were given for.
        if not _draft_is_base(s, item):
            return _settle(engine, pass_id, "failed", DRAFT_CHANGED)
        panel = s.get(ReviewPanel, item.panel_id)
        cfg = PanelConfig.model_validate_json(panel.config_json)
        try:
            prepared = revision.prepare_answers(s, item)
        except Exception:
            LOG.exception("Answer pass preparation failed")
            return _settle(
                engine, pass_id, "failed",
                PASS_FAILED + "it could not be prepared (writer configuration or context).",
            )
        panel_id, since = panel.id, item.started_at
        ids = {"proposal_id": item.proposal_id, "panel_id": panel_id}
    if not worker.reserve(engine, panel_id, prepared.reserve_tokens, cfg, cancellable=False):
        return _settle(
            engine, pass_id, "failed", PASS_FAILED + "the review's token budget is exhausted."
        )
    timeout = float(cfg.revision_timeout_seconds)
    if prepared.transport_timeout:
        timeout = min(timeout, float(prepared.transport_timeout))

    def never():
        return False  # A pass has no Cancel; it is bounded by its timeouts.

    def call(name, fn, caller):
        return worker._call_waiting(
            engine, panel_id, fn, timeout, lease_lost, name,
            attribute={"caller": caller, **ids}, cancelled=never,
        )

    failure, result = None, None
    waited = call("review-answer-pass", lambda: writer(prepared), "review.answers")
    if waited == "lease_lost" or lease_lost.is_set():
        return None  # settle_interrupted fails it once the lease has expired.
    try:
        if waited == "timeout":
            raise queue.Empty
        ok, value = waited
        if not ok:
            failure = f"the writer call failed ({value})"
        else:
            screened = revision.screen(prepared, value)
            request = revision.audit_request(prepared, screened)
            audit = None
            if request is not None:
                if not worker.reserve(engine, panel_id, request.reserve_tokens, cfg, cancellable=False):
                    raise revision.AuditUnavailable("token budget exhausted")
                audited = call(
                    "review-answer-audit", lambda: auditor(prepared, request), "review.audit"
                )
                if audited == "lease_lost" or lease_lost.is_set():
                    return None
                if audited == "timeout" or not audited[0]:
                    raise revision.AuditUnavailable(str(audited))
                audit = audited[1]
            result = revision.conclude(prepared, screened, request, audit)
            result.record["kind"] = RECORD_KIND
            _measure_usage(panel_id, since, result, audited=request is not None)
    except queue.Empty:
        seconds = f"{timeout:.1f}".removesuffix(".0")
        failure = f"the writer did not answer within {seconds} seconds"
    except revision.AuditUnavailable:
        failure = revision.AUDIT_UNAVAILABLE
    except revision.ProtectedChange:
        failure = "the revision attempted a protected change"
    except Exception as exc:
        failure = f"the writer output was invalid ({type(exc).__name__})"
    if failure:
        return _settle(engine, pass_id, "failed", PASS_FAILED + failure + ".")
    with Session(engine, expire_on_commit=False) as s:
        item = s.get(ReviewAnswerPass, pass_id)
        status = "no_changes"
        if result.changed:
            # Ruling I(b)/K: saved only while the base is still the latest draft (an owner edit or
            # a full rewrite during the pass wins; nothing is saved).
            lock_proposal_drafts(s, item.proposal_id)
            if not _draft_is_base(s, item):
                s.rollback()
                return _settle(engine, pass_id, "failed", DRAFT_CHANGED, tokens=result.tokens_used)
            run = _answer_run(s, s.get(ReviewPanel, item.panel_id), item, result)
            s.add(run)
            s.flush()
            item.run_id = run.id
            status = "completed"
        item.status = status
        item.record_json = canonical(result.record)
        item.tokens_used = result.tokens_used
        item.completed_at = now()
        s.add(item)
        s.commit()
    return status
