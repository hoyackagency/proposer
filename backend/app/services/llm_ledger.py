"""WS14: the ledger of every Hermes gateway model call.

Recording never raises into a model call and never changes its result. Rows are written in their own short session
on ``app.core.db.engine`` (resolved at call time), never in the caller's session.
"""

import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from uuid import UUID

from sqlmodel import Session, select

from app.core import db
from app.models.llm_call import LlmCall
from app.services import hermes_client

logger = logging.getLogger(__name__)

CALLERS = (
    "writer.draft", "writer.pricing", "writer.section", "planning.sizing", "planning.narrative",
    "planning.documents",
    "gov.narrative", "gov.outline", "gov.cost", "engine.milestones",
    "review.attempt", "review.revision", "review.audit", "review.answers", "layout.kit", "visuals.scenes",
    "visuals.judge", "setup.extract", "pricing.suggest",
    "proposal.intake",
)
UNATTRIBUTED = "unattributed"
ERROR_LIMIT = 500


@dataclass(frozen=True)
class Attribution:
    caller: str = UNATTRIBUTED
    proposal_id: UUID | None = None
    agent_run_id: UUID | None = None
    panel_id: UUID | None = None
    attempt_id: UUID | None = None
    visual_request_id: UUID | None = None


@dataclass
class CallHandle:
    profile: str
    requested_model: str
    request_chars: int
    started: float = field(default_factory=time.monotonic)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    http_status: int | None = None
    usage: dict | None = None
    effective_model: str | None = None
    # The gateway session the call ran in: the id the client sent (known before the POST, so a call that got no answer
    # can still be found in the gateway's own records), or the one the gateway answered with.
    session_id: str | None = None
    response_chars: int = 0
    reasoning_effort: str | None = None  # the effort requested for this call; None = the profile's own applied


_attribution: ContextVar[Attribution] = ContextVar("llm_ledger_attribution", default=Attribution())
_handles: ContextVar[tuple[CallHandle, ...]] = ContextVar("llm_ledger_handles", default=())


@contextmanager
def attribution(caller: str, **ids):
    if caller not in CALLERS:
        raise ValueError(f"unknown ledger caller {caller!r}")
    token = _attribution.set(Attribution(caller=caller, **ids))
    try:
        yield
    finally:
        _attribution.reset(token)


@contextmanager
def scope(caller: str | None = None, **ids):
    """Narrow the current attribution: set the caller and/or ids, keeping the rest.

    A run owner sets its ids (``scope(proposal_id=..., agent_run_id=...)``) and each call site below it names its
    caller (``scope(caller="gov.cost")``) without having to know those ids."""
    if caller is not None and caller not in CALLERS:
        raise ValueError(f"unknown ledger caller {caller!r}")
    known = {f.name for f in fields(Attribution)} - {"caller"}
    unknown = set(ids) - known
    if unknown:
        raise TypeError(f"unknown attribution ids {sorted(unknown)!r}")
    base = _attribution.get()
    token = _attribution.set(replace(base, **ids, **({"caller": caller} if caller is not None else {})))
    try:
        yield
    finally:
        _attribution.reset(token)


def current() -> Attribution:
    return _attribution.get()


def open_call(*, profile: str, requested_model: str, request_chars: int,
              reasoning_effort: str | None = None, session_id: str | None = None) -> CallHandle:
    handle = CallHandle(profile=profile, requested_model=requested_model, request_chars=request_chars,
                        reasoning_effort=reasoning_effort, session_id=session_id)
    _handles.set(_handles.get() + (handle,))
    return handle


def current_handle() -> CallHandle | None:
    stack = _handles.get()
    return stack[-1] if stack else None


def usage_fields(usage: dict | None) -> dict:
    if not isinstance(usage, dict):
        return {"usage_source": "none"}
    details = usage.get("completion_tokens_details")
    fields = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "total_tokens": usage.get("total_tokens"),
        "reasoning_tokens": details.get("reasoning_tokens") if isinstance(details, dict) else None,
    }
    fields = {k: v for k, v in fields.items() if isinstance(v, int) and not isinstance(v, bool)}
    return {**fields, "usage_source": "gateway"} if fields else {"usage_source": "none"}


def close_call(handle: CallHandle, *, outcome: str, error: str | None = None,
               idempotency_key: str | None = None, **response_overrides) -> UUID | None:
    """Write the row and return its id, or None when the insert failed (logged once at WARNING, never raised)."""
    try:
        _handles.set(tuple(h for h in _handles.get() if h is not handle))
        for name, value in response_overrides.items():
            if not hasattr(handle, name):
                raise TypeError(f"unknown response field {name!r}")
            setattr(handle, name, value)
        attr = current()
        manifest = hermes_client.manifest_profile(handle.profile)
        # The effort asked for in this request when there was one, else the profile's attested effort.
        effort = handle.reasoning_effort or (manifest.get("reasoning_effort") if manifest else None)
        row = LlmCall(
            started_at=handle.started_at,
            completed_at=datetime.now(timezone.utc),
            latency_ms=max(0, int((time.monotonic() - handle.started) * 1000)),
            caller=attr.caller,
            profile=handle.profile,
            requested_model=handle.requested_model,
            effective_model=handle.effective_model,
            reasoning_effort=effort if isinstance(effort, str) else None,
            outcome=outcome,
            http_status=handle.http_status,
            error=hermes_client.redact(error)[:ERROR_LIMIT] if error else None,
            request_chars=handle.request_chars,
            response_chars=handle.response_chars,
            session_id=handle.session_id,
            idempotency_key=idempotency_key,
            proposal_id=attr.proposal_id,
            agent_run_id=attr.agent_run_id,
            panel_id=attr.panel_id,
            attempt_id=attr.attempt_id,
            visual_request_id=attr.visual_request_id,
            **usage_fields(handle.usage),
        )
        with Session(db.engine) as session:
            session.add(row)
            session.commit()
            return row.id
    except Exception as exc:  # the ledger must never disturb a model call
        logger.warning("llm ledger write failed: %s", hermes_client.redact(f"{type(exc).__name__}: {exc}"))
        return None


def total_tokens(*, agent_run_id: UUID | None = None, panel_id: UUID | None = None,
                 callers: tuple[str, ...] = (), since: datetime | None = None) -> tuple[int, bool]:
    """(sum of total_tokens over the matching rows with gateway usage, every matching row measured).
    `since` keeps only the rows created at or after it (one owner-answer pass of a panel).

    The flag is False when no row matches: "no rows" is not "measured". Never raises; a failed read logs one WARNING
    and returns (0, False)."""
    try:
        query = select(LlmCall.total_tokens, LlmCall.usage_source)
        if agent_run_id is not None:
            query = query.where(LlmCall.agent_run_id == agent_run_id)
        if panel_id is not None:
            query = query.where(LlmCall.panel_id == panel_id)
        if callers:
            query = query.where(LlmCall.caller.in_(callers))
        if since is not None:
            query = query.where(LlmCall.created_at >= since)
        with Session(db.engine) as session:
            rows = session.exec(query).all()
    except Exception as exc:  # a roll-up read must never fail the run it describes
        logger.warning("llm ledger read failed: %s", hermes_client.redact(f"{type(exc).__name__}: {exc}"))
        return 0, False
    measured = [tokens for tokens, source in rows if source == "gateway" and isinstance(tokens, int)]
    return sum(measured), bool(rows) and len(measured) == len(rows)
