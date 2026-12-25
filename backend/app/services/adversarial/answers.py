"""Owner answers per claim and the answer pass that applies them (WS11).

An answer is stored on every member finding of a claim. Starting a pass only queues it; the
review worker runs it. A pass sends the pending answers: those no finished pass has sent with
the same text."""

import hashlib
import json
import logging
import threading
import time
from datetime import timezone
from types import SimpleNamespace
from uuid import uuid4
from sqlmodel import Session, select
from app.models import AgentRun
from app.models.adversarial import ReviewAnswerPass, ReviewFinding, ReviewPanel, ReviewRound, now
from app.core.config import get_settings
from app.schemas.adversarial import PanelConfig
from app.services import llm_ledger
from app.services.adversarial import revision, service, store
from app.services.adversarial.packet import canonical
from app.services.adversarial.revision import call_answers_writer, call_auditor
from app.services.last_change import touch
from app.services.proposal_writer_service import _latest_writer_run, lock_proposal_drafts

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
EXPIRED = "Answer pass expired before it started; apply the answers again."
WORKER_OFF = "Automatic review processing is off; answer passes cannot run."
PASS_FAILED = "Answer pass failed: "
BUDGET_REASON = "the pass is larger than the review's token budget."
INTERNAL_ERROR = "an internal error"
NOTHING_SENT = "No answered claim of this review is left to send."
RECORD_KIND = "owner_answers"
# The worker's per-proposal claim while it runs a pass (renewed by a heartbeat, as for panels).
LEASE_SECONDS = 60
# A pass still queued this long after it was created is settled as failed (its answers stay pending),
# so a pass queued while no worker runs cannot hold edits and exports forever.
QUEUED_PASS_EXPIRY_SECONDS = 1800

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
    touch(session, panel.proposal_id)  # an answer is work on the proposal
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


def pass_base(session, panel):
    """The draft an answer pass starts from: the finalized one, or the newest one where only Pricing was written since. A
    pass may not touch Pricing, so the new prices stay. None when anything else changed: then the answers do not apply."""
    finalized = finalized_run_id(session, panel)
    latest = _latest_writer_run(session, panel.proposal_id)
    if latest is None or latest.status in ("running", "failed"):
        return None
    if latest.id == finalized or any(draft.id == finalized for draft in service.drafts_before_prices(session, latest)):
        return latest
    return None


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
    if pass_base(session, panel) is None:
        return DRAFT_CHANGED
    if not get_settings().adversarial_worker_enabled:
        # The review worker runs passes; without it a queued pass would never start.
        return WORKER_OFF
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
            base_run_id=pass_base(session, panel).id,
            answers_json=canonical(
                {k: {"answer": v, "sha": answer_sha(v)} for k, v in sent.items()}
            ),
        )
        session.add(item)
        touch(session, proposal_id)  # the person applied the answers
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


def pass_authored(item, record=None) -> list[dict]:
    """The new wording a pass put in a saved draft (completed passes only; others save nothing)."""
    if item.status != "completed":
        return []
    record = _loads(item.record_json) if record is None else record
    return [a for a in record.get("authored_sentences") or [] if isinstance(a, dict)]


def authored_in_passes(session, panel) -> list[dict]:
    """The new wording of every completed pass, oldest first, without repeats: each pass revises
    the one before, so its wording can still stand in the finalized draft."""
    found = []
    for item in reversed(_passes(session, panel, ("completed",))):
        for entry in pass_authored(item):
            if entry not in found:
                found.append(entry)
    return found


def pass_details(session, panel) -> list[dict]:
    """Every pass of the panel, oldest first, for the report: its status, decisions per claim,
    edits, new wording, commitment audit and error."""
    out = []
    for item in reversed(_passes(session, panel)):
        record = _loads(item.record_json)
        out.append(
            {
                "id": str(item.id),
                "status": item.status,
                "run_id": str(item.run_id) if item.run_id else None,
                "base_run_id": str(item.base_run_id),
                "summary": record.get("summary"),
                "counts": record.get("counts"),
                "decisions": [d for d in record.get("decisions") or [] if isinstance(d, dict)],
                "edits_applied": record.get("edits_applied") or [],
                "edits_dropped": record.get("edits_dropped") or [],
                "authored_sentences": pass_authored(item, record),
                "commitment_audit": record.get("commitment_audit"),
                "error": item.error,
            }
        )
    return out


def summary(session, panel, owner_needed, read=None, last=None):
    """The status API's answers block. owner_needed_answered counts the owner-needed claims that
    carry an answer (answered counts every answered claim of the round).

    `last` is the latest pass, read before `read` (Postgres READ COMMITTED gives each statement its own snapshot):
    in that order a pass shown finished is also counted in the claim statuses, never "completed" next to a stale
    "pending". Without them both are read here, in that order."""
    if read is None:
        last = latest_pass(session, panel)
        read = state(session, panel)
    elif last is None:
        last = latest_pass(session, panel)
    statuses = read["statuses"]
    record = _loads(last.record_json) if last else {}
    authored = pass_authored(last, record) if last else []
    return {
        "answered": sum(1 for s in statuses.values() if s != "unanswered"),
        "pending": sum(1 for s in statuses.values() if s == "pending"),
        "owner_needed": len(owner_needed),
        "owner_needed_answered": sum(1 for o in owner_needed if o.get("answer") is not None),
        "can_apply": blocker(session, panel, read) is None,
        "last_pass": {
            "id": str(last.id),
            "status": last.status,
            "run_id": str(last.run_id) if last.run_id else None,
            "counts": record.get("counts"),
            "error": last.error,
            # The pass's new wording in the finalized draft: the owner reads it before sending.
            "authored_sentences": authored,
            "authored_count": len(authored),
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


def settle_expired(engine, max_age=None):
    """A pass still queued QUEUED_PASS_EXPIRY_SECONDS after it was created fails as expired; its
    answers stay pending. Each is settled under its proposal's lease, so a worker that has just
    taken it to run is left alone."""
    max_age = QUEUED_PASS_EXPIRY_SECONDS if max_age is None else max_age
    cutoff = time.time() - max_age
    with Session(engine) as s:
        queued = list(
            s.exec(select(ReviewAnswerPass).where(ReviewAnswerPass.status == "queued")).all()
        )
        found = [
            (item.id, item.proposal_id)
            for item in queued
            if item.created_at.replace(tzinfo=timezone.utc).timestamp() <= cutoff
        ]
    for pass_id, proposal_id in found:
        owner, key = str(uuid4()), lease_key(proposal_id)
        if not store.acquire(engine, key, owner, 30):
            continue
        try:
            with Session(engine) as s:
                if s.get(ReviewAnswerPass, pass_id).status != "queued":
                    continue
            _settle(engine, pass_id, "failed", EXPIRED)
        finally:
            store.release(engine, key, owner)


def _of_new_prices(session, item, record) -> dict:
    """What the pass's draft keeps of its base where the prices were written after the review: the run that wrote them, and
    the request they were written with. Without it the next change of the prices would start from the older ones."""
    from app.services.proposal_writer_service import REVIEW_MARKER_KEYS, WRITER_LINEAGE_KEYS

    base = session.get(AgentRun, item.base_run_id)
    if next(service.drafts_before_prices(session, base), None) is None:
        return {}
    not_kept = {"section_key", "instruction", "edit_fields", "new_plan_because", "new_plan_due", "status",
                *(record.get("resting_fields") or {}), *REVIEW_MARKER_KEYS, *WRITER_LINEAGE_KEYS}
    kept = {key: value for key, value in _loads(base.input_json).items() if key not in not_kept}
    return {**kept, "regenerated_from_run_id": str(base.id)}


def _draft_is_base(session, item) -> bool:
    latest = _latest_writer_run(session, item.proposal_id)
    return bool(latest) and latest.id == item.base_run_id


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


def _empty_record(prepared) -> dict:
    """The record of a pass that sent nothing to the writer."""
    return {
        "schema_version": revision.RECORD_SCHEMA,
        "kind": RECORD_KIND,
        "summary": NOTHING_SENT,
        "base_run_id": prepared.base_run_id,
        "changed": False,
        "counts": revision.empty_counts(),
        "decisions": [],
        "edits_applied": [],
        "edits_dropped": [],
        "authored_sentences": [],
        "commitment_audit": None,
    }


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
    from app.services.layout import editor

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
        sent = _loads(item.answers_json)
        if set(prepared.owner_answers) != set(sent):
            # Claims left out under the prompt cap are not sent, so not consumed: still pending.
            item.answers_json = canonical({k: sent[k] for k in prepared.owner_answers})
            s.add(item)
            s.commit()
        panel_id, since = panel.id, item.started_at
        ids = {"proposal_id": item.proposal_id, "panel_id": panel_id}
    if not prepared.owner_answers:
        # No answered claim is left to send (the round's claims no longer hold them): nothing to
        # ask the writer, and nothing is consumed.
        return _settle(engine, pass_id, "no_changes", record=_empty_record(prepared), tokens=0)
    # Ruling N: each pass is bounded by the review's token budget on its own; the review's
    # reservations are never touched.
    if prepared.reserve_tokens > cfg.token_budget:
        return _settle(engine, pass_id, "failed", PASS_FAILED + BUDGET_REASON)
    # The pass's own clock: its time limits count from its start, as a panel's do from its.
    clock = SimpleNamespace(started_at=since)
    timeout = worker.revision_timeout(cfg, clock, prepared)

    def never():
        return False  # A pass has no Cancel; it is bounded by its timeouts.

    def call(name, fn, caller, wait):
        return worker._call_waiting(
            engine, panel_id, fn, wait, lease_lost, name,
            attribute={"caller": caller, **ids}, cancelled=never,
        )

    failure, result = None, None
    waited = call("review-answer-pass", lambda: writer(prepared), "review.answers", timeout)
    if waited == "lease_lost" or lease_lost.is_set():
        return None  # settle_interrupted fails it once the lease has expired.
    if waited == "timeout":
        seconds = f"{timeout:.1f}".removesuffix(".0")
        return _settle(
            engine, pass_id, "failed",
            PASS_FAILED + f"the writer did not answer within {seconds} seconds.",
        )
    ok, value = waited
    if not ok:
        return _settle(engine, pass_id, "failed", PASS_FAILED + f"the writer call failed ({value}).")
    try:
        screened = revision.screen(prepared, value)
    except revision.ProtectedChange:
        failure = "the revision attempted a protected change"
    except Exception as exc:
        LOG.exception("Answer pass %s: invalid writer output", pass_id)
        failure = f"the writer output was invalid ({type(exc).__name__})"
    if failure:
        return _settle(engine, pass_id, "failed", PASS_FAILED + failure + ".")
    try:
        request = revision.audit_request(prepared, screened)
        audit = None
        if request is not None:
            wait = worker.audit_timeout(cfg, clock, prepared)
            if wait <= 0:
                raise revision.AuditUnavailable("pass time limit reached")
            if request.reserve_tokens > cfg.token_budget:
                raise revision.AuditUnavailable("token budget exhausted")
            audited = call(
                "review-answer-audit", lambda: auditor(prepared, request), "review.audit", wait
            )
            if audited == "lease_lost" or lease_lost.is_set():
                return None
            if audited == "timeout" or not audited[0]:
                raise revision.AuditUnavailable(str(audited))
            audit = audited[1]
        result = revision.conclude(prepared, screened, request, audit)
        result.record["kind"] = RECORD_KIND
        _measure_usage(panel_id, since, result, audited=request is not None)
    except revision.AuditUnavailable:
        failure = revision.AUDIT_UNAVAILABLE
    except revision.ProtectedChange:
        failure = "the revision attempted a protected change"
    except Exception:
        LOG.exception("Answer pass %s failed after the writer answered", pass_id)
        failure = INTERNAL_ERROR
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
            round = s.get(ReviewRound, item.round_id)
            run = worker.finalized_run(
                s,
                s.get(ReviewPanel, item.panel_id),
                result.record,
                canonical(result.candidate),
                item.base_run_id,
                {**_of_new_prices(s, item, result.record), "answers_pass_of": str(item.id), "review_round": round.number},
            )
            s.add(run)
            s.flush()
            item.run_id = run.id
            editor.try_enqueue(s, item.proposal_id, reason="answers_pass")
            touch(s, item.proposal_id)  # the answers are in the draft now
            status = "completed"
        item.status = status
        item.record_json = canonical(result.record)
        item.tokens_used = result.tokens_used
        item.completed_at = now()
        s.add(item)
        s.commit()
    return status
