"""Proposal generations against the organization's plan (NRST-121, NRST-122).

An organization's plan allows so many proposal generations in a calendar month (UTC): the plan's
``proposal_generations_per_month``, read from the shared `core` schema through northstar-auth
(app.core.auth.organization_plan). A plan without that limit, and an installation without sign-in, allow any number.

What counts
    One generation is one proposal write that produced a draft: ``write_proposal`` and ``write_from_input``, queued or
    synchronous, a first draft and a rewrite alike. ``record`` writes its row once the writer has returned a run that is
    not failed. A write that fails counts nothing. Planning documents and section regeneration do not count.

    The generation belongs to the proposal's organization, whoever asked for it: a member, a machine key, or a
    Sales-Funnel-Hub handoff. A member's private draft counts against the organization too.

The check
    ``check`` refuses a new write (``GenerationLimitReached``) when the month's generations plus the queued and running
    background writes of the organization have reached the limit. A queued write holds its place, so a burst of
    requests cannot queue past the limit; if it then fails, the place is free again.

    On Postgres the check takes a transaction-level advisory lock on the organization, held until the caller's
    transaction ends, so two requests cannot both read "one left" and both queue. Synchronous writes are checked the same
    way but are not counted while they run: several started at the same moment on different proposals can pass
    together. The front end queues its writes, so this is left as it is.

Every count here is asked on the session's connection, past app.core.tenancy: the organization's whole usage is
counted, including drafts the caller cannot see.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func, select, text
from sqlmodel import Session

from app.models import AgentRun, Proposal
from app.models.generation_usage import GenerationUsage
from app.models.write_job import ACTIVE, WriteJob

LOG = logging.getLogger(__name__)

LIMIT = "proposal_generations_per_month"  # the key in a plan's limits (core.plans)
COUNTED_KINDS = ("write_proposal", "write_from_input")
CODE = "generation_limit_reached"
KIND_WRITE, KIND_SECTION = "write", "section"  # generation_usage.kind
UNCOUNTED_STATUSES = ("failed", "running")  # a run that left no draft

_usage, _job, _proposal = GenerationUsage.__table__, WriteJob.__table__, Proposal.__table__
_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")


@dataclass(frozen=True)
class Usage:
    """An organization's proposal generations this month. ``limit`` is None when nothing limits them."""

    used: int
    in_progress: int
    limit: int | None
    resets_at: datetime
    plan_key: str | None = None
    plan_name: str | None = None

    @property
    def reached(self) -> bool:
        return self.limit is not None and self.used + self.in_progress >= self.limit

    def as_dict(self) -> dict:
        return {
            "used": self.used,
            "in_progress": self.in_progress,
            "limit": self.limit,
            "resets_at": self.resets_at.isoformat().replace("+00:00", "Z"),
            "plan": self.plan_key,
            "plan_name": self.plan_name,
        }


class GenerationLimitReached(Exception):
    """The organization has no proposal generation left this month (HTTP 402)."""

    def __init__(self, usage: Usage) -> None:
        self.usage = usage
        plan = f"the {usage.plan_name} plan" if usage.plan_name else "its plan"
        waiting = (f" ({usage.used} written and {usage.in_progress} in progress)" if usage.in_progress else "")
        super().__init__(
            f"This organization has used all {usage.limit} proposal generations {plan} allows this month{waiting}. "
            f"The count starts again on {usage.resets_at.day} {usage.resets_at:%B %Y}."
        )

    def detail(self) -> dict:
        """The body of the 402: a code a client can act on, the message, and the numbers."""
        return {"code": CODE, "message": str(self), **self.usage.as_dict()}


def month_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """The calendar month ``now`` is in, in UTC: its first instant and the next month's."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, following


def _plan(organization_id: UUID):
    from app.core import auth

    return auth.organization_plan(organization_id)


def usage_for(session: Session, organization_id: UUID, *, now: datetime | None = None) -> Usage:
    """The organization's generations this month, its queued and running background writes, and its plan's limit."""
    start, following = month_bounds(now)
    connection = session.connection()
    used = connection.execute(
        select(func.count()).select_from(_usage)
        .where(_usage.c.organization_id == organization_id, _usage.c.kind == KIND_WRITE,
               _usage.c.created_at >= start, _usage.c.created_at < following)
    ).scalar_one()
    in_progress = connection.execute(
        select(func.count()).select_from(_job.join(_proposal, _proposal.c.id == _job.c.proposal_id))
        .where(_proposal.c.organization_id == organization_id, _job.c.status.in_(ACTIVE),
               _job.c.kind.in_(COUNTED_KINDS),
               # A job whose run is already counted is about to settle: it is in `used`, not here as well.
               ~select(_usage.c.id).where(_usage.c.agent_run_id == _job.c.agent_run_id).exists())
    ).scalar_one()
    plan = _plan(organization_id)
    return Usage(used=used, in_progress=in_progress, limit=plan.limit(LIMIT) if plan else None, resets_at=following,
                 plan_key=plan.key if plan else None, plan_name=plan.name if plan else None)


def organization_of_proposal(session: Session, proposal_id: UUID) -> UUID | None:
    """The proposal's organization, also for a proposal the session's caller cannot see or has not committed."""
    session.flush()
    return session.connection().execute(
        select(_proposal.c.organization_id).where(_proposal.c.id == proposal_id)
    ).scalar_one_or_none()


def check_organization(session: Session, organization_id: UUID | None) -> None:
    """Raise GenerationLimitReached when the organization may not start another generation. An organization of None
    (sign-in off, or a proposal from before it) is never limited."""
    if organization_id is None:
        return
    plan = _plan(organization_id)
    if plan is None or plan.limit(LIMIT) is None:
        return
    if session.get_bind().dialect.name == "postgresql":
        # Held to the end of the caller's transaction: the job it queues is counted before the next check reads.
        session.connection().execute(_LOCK, {"key": f"generation_usage:{organization_id}"})
    usage = usage_for(session, organization_id)
    if usage.reached:
        LOG.info("generation_usage.refused organization=%s used=%d in_progress=%d limit=%d", organization_id,
                 usage.used, usage.in_progress, usage.limit)
        raise GenerationLimitReached(usage)


def check(session: Session, proposal_id: UUID, kind: str) -> None:
    """Raise GenerationLimitReached when a write of ``kind`` for the proposal would go past its organization's limit.
    A kind that does not count is never refused."""
    if kind in COUNTED_KINDS:
        check_organization(session, organization_of_proposal(session, proposal_id))


def record(bind, run: AgentRun, kind: str = KIND_WRITE) -> bool:
    """Record the generation a proposal write (``kind`` 'write') or a section regeneration ('section') just made, in a
    session of its own. True when a row was written. Only 'write' rows are counted against the monthly limit.

    Nothing is counted for a run that left no draft, for a proposal of no organization, or twice for one run. It never
    raises: a draft the customer has is not failed over its bookkeeping, and the miss is logged."""
    if run.status in UNCOUNTED_STATUSES:
        return False
    try:
        with Session(bind) as session:
            connection = session.connection()
            row = connection.execute(
                select(_proposal.c.organization_id, _proposal.c.membership_id).where(_proposal.c.id == run.proposal_id)
            ).first()
            if row is None or row.organization_id is None:
                return False
            if connection.execute(select(_usage.c.id).where(_usage.c.agent_run_id == run.id)).first() is not None:
                return False
            session.add(GenerationUsage(organization_id=row.organization_id, membership_id=row.membership_id,
                                        written_proposal_id=run.proposal_id, agent_run_id=run.id, kind=kind))
            session.commit()
        LOG.info("generation_usage.recorded organization=%s proposal_id=%s agent_run_id=%s kind=%s", row.organization_id,
                 run.proposal_id, run.id, kind)
        return True
    except Exception:
        LOG.exception("generation_usage.not_recorded proposal_id=%s agent_run_id=%s", run.proposal_id, run.id)
        return False
