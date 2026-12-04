"""Proposals and revisions against the organization's plan (NRST-121, NRST-122).

An organization's plan (read from the shared `core` schema through northstar-auth, app.core.auth.organization_plan) may
set three limits. A limit the plan does not set does not limit, and an installation without sign-in has no plan.

    proposals_per_month            new proposals a calendar month (UTC)
    revisions_per_proposal         generations of one proposal after its first
    proposal_generations_per_month the older limit: every proposal write of the month, first draft and rewrite alike

What counts
    Each generation is a row of `generation_usage`, written by ``record`` once the writer has returned a run that is
    not failed: kind 'write' for a proposal write (``write_proposal`` and ``write_from_input``, queued or synchronous),
    'section' for a section regeneration. A run that fails counts nothing; nor do planning documents, which a section
    regeneration also never acts on (it needs a proposal_writer run). Rows outlive their proposal: deleting a proposal
    gives nothing back.

    A proposal's first write is its earliest 'write' row; the proposal counts toward the month that row is in. Every
    other row of the proposal is a revision, a rewrite and a section regeneration one each. A proposal with only
    'section' rows (written before the ledger, then regenerated) has not started: those rows are its revisions so far,
    and its first full write is a new proposal. A revision of a proposal first written in an earlier
    month counts only against that proposal's revisions, never as a proposal this month. A section regeneration never
    starts a proposal. Only 'write' rows count toward ``proposal_generations_per_month``.

    The generation belongs to the proposal's organization, whoever asked for it: a member, a machine key, or a
    Sales-Funnel-Hub handoff. A member's private draft counts against the organization too.

The check
    ``check`` runs before the work starts and refuses it (``GenerationLimitReached``, HTTP 402). The caller has
    already found the proposal in its own scope. A full write on a proposal with no 'write' row is a new proposal:
    ``proposals_per_month`` applies, counting the queued and running background writes of the organization on
    proposals with no 'write' row. A full write on a proposal that has one is a revision: ``revisions_per_proposal``
    applies, counting its queued or running write. A section regeneration is a revision of a proposal with any row and
    applies neither limit to a proposal with none. ``proposal_generations_per_month`` applies to every write when the plan sets it. A
    queued write holds its place, so a burst cannot queue past a limit; if it then fails, the place is free again.

    On Postgres the check takes a transaction-level advisory lock on the organization, held until the caller's
    transaction ends, so two requests cannot both read "one left" and both queue. Synchronous writes and section
    regenerations are checked the same way but are not counted while they run: several started at the same moment can
    pass together. The front end queues its writes, so this is left as it is.

    A plan that allows no proposals (``proposals_per_month`` 0, as `none`, the plan of an organization that has not
    subscribed) refuses every generation, rewrites and section regenerations included, with the code
    ``plan_required`` and the limit kind ``proposals_per_month``, whatever it says of revisions.

Every count here is asked on the session's connection, past app.core.tenancy: the organization's whole usage is
counted, including drafts the caller cannot see.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func, select, text
from sqlmodel import Session

from app.models import AgentRun, Proposal
from app.models.generation_usage import GenerationUsage
from app.models.write_job import ACTIVE, WriteJob

LOG = logging.getLogger(__name__)

PROPOSALS = "proposals_per_month"  # the keys in a plan's limits (core.plans)
REVISIONS = "revisions_per_proposal"
LIMIT = "proposal_generations_per_month"
COUNTED_KINDS = ("write_proposal", "write_from_input")
SECTION_KIND = "regenerate_section"  # the kind ``check`` is given for a section regeneration
CODE = "generation_limit_reached"
PLAN_REQUIRED = "plan_required"  # the code when the plan in force is `none`
NO_PLAN = "none"
KIND_WRITE, KIND_SECTION = "write", "section"  # generation_usage.kind
UNCOUNTED_STATUSES = ("failed", "running")  # a run that left no draft

_usage, _job, _proposal = GenerationUsage.__table__, WriteJob.__table__, Proposal.__table__
_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")


@dataclass(frozen=True)
class Meter:
    """How much of one limit is used, and held by queued or running writes. ``limit`` is None when nothing limits."""

    used: int
    in_progress: int
    limit: int | None

    @property
    def reached(self) -> bool:
        return self.limit is not None and self.used + self.in_progress >= self.limit

    def as_dict(self) -> dict:
        return {"used": self.used, "in_progress": self.in_progress, "limit": self.limit, "reached": self.reached}


@dataclass(frozen=True)
class Usage:
    """An organization's usage this month. ``used``, ``in_progress`` and ``limit`` are its proposal generations
    (``proposal_generations_per_month``); ``proposals`` its new proposals; ``revisions_limit`` what its plan allows
    each proposal. A limit is None when nothing sets it."""

    used: int
    in_progress: int
    limit: int | None
    resets_at: datetime
    plan_key: str | None = None
    plan_name: str | None = None
    proposals: Meter = field(default_factory=lambda: Meter(0, 0, None))
    revisions_limit: int | None = None

    @property
    def plan_required(self) -> bool:
        """No generation at all until the organization chooses a plan: the plan `none`, or one that allows no
        proposals."""
        return self.plan_key == NO_PLAN or self.proposals.limit == 0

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
    """The organization or the proposal has reached a limit of its plan (HTTP 402). ``limit_kind`` is the limit's key
    and ``meter`` its numbers; ``usage`` is the organization's month."""

    def __init__(self, usage: Usage, limit_kind: str = LIMIT, meter: Meter | None = None) -> None:
        self.usage, self.limit_kind = usage, limit_kind
        self.meter = meter or Meter(usage.used, usage.in_progress, usage.limit)
        super().__init__(self._message())

    def _message(self) -> str:
        usage, meter = self.usage, self.meter
        plan = f"the {usage.plan_name} plan" if usage.plan_name else "its plan"
        waiting = f" ({meter.used} written and {meter.in_progress} in progress)" if meter.in_progress else ""
        again = f"The count starts again on {usage.resets_at.day} {usage.resets_at:%B %Y}."
        if self.limit_kind == REVISIONS:
            return f"This proposal has had all {meter.limit} revisions {plan} allows{waiting}."
        if self.limit_kind == PROPOSALS:
            if usage.plan_required:
                return "This organization has no plan that includes proposals. Choose a plan to write one."
            return f"This organization has started all {meter.limit} proposals {plan} allows this month{waiting}. {again}"
        return f"This organization has used all {meter.limit} proposal generations {plan} allows this month{waiting}. {again}"

    def detail(self) -> dict:
        """The body of the 402: a code a client can act on, which limit, the message, and the numbers."""
        return {
            "code": PLAN_REQUIRED if self.usage.plan_required else CODE,
            "message": str(self),
            "limit_kind": self.limit_kind,
            "used": self.meter.used,
            "in_progress": self.meter.in_progress,
            "limit": self.meter.limit,
            "resets_at": self.usage.resets_at.isoformat().replace("+00:00", "Z"),
            "plan": self.usage.plan_key,
            "plan_name": self.usage.plan_name,
        }


def month_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """The calendar month ``now`` is in, in UTC: its first instant and the next month's."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, following


def _plan(organization_id: UUID):
    from app.core import auth

    return auth.organization_plan(organization_id)


def _active_writes(organization_id: UUID):
    """The organization's queued and running proposal writes whose run is not yet counted (a job whose run has a row
    is about to settle: it is in the rows, not here as well)."""
    return (select(func.count()).select_from(_job.join(_proposal, _proposal.c.id == _job.c.proposal_id))
            .where(_proposal.c.organization_id == organization_id, _job.c.status.in_(ACTIVE),
                   _job.c.kind.in_(COUNTED_KINDS),
                   ~select(_usage.c.id).where(_usage.c.agent_run_id == _job.c.agent_run_id).exists()))


def _has_row(proposal_id, kind: str | None = None):
    """Whether the proposal has a ledger row (of ``kind``, when given)."""
    condition = _usage.c.written_proposal_id == proposal_id
    return select(_usage.c.id).where(condition if kind is None else condition & (_usage.c.kind == kind)).exists()


def usage_for(session: Session, organization_id: UUID, *, now: datetime | None = None, plan=...) -> Usage:
    """The organization's generations and new proposals this month, its queued and running background writes, and its
    plan's limits."""
    start, following = month_bounds(now)
    connection = session.connection()
    in_month = (_usage.c.created_at >= start, _usage.c.created_at < following)
    used = connection.execute(
        select(func.count()).select_from(_usage)
        .where(_usage.c.organization_id == organization_id, _usage.c.kind == KIND_WRITE, *in_month)
    ).scalar_one()
    in_progress = connection.execute(_active_writes(organization_id)).scalar_one()
    first_writes = (
        select(_usage.c.written_proposal_id).where(_usage.c.organization_id == organization_id,
                                                   _usage.c.kind == KIND_WRITE)
        .group_by(_usage.c.written_proposal_id)
        .having(func.min(_usage.c.created_at) >= start).having(func.min(_usage.c.created_at) < following)
    ).subquery()
    proposals_used = connection.execute(select(func.count()).select_from(first_writes)).scalar_one()
    proposals_in_progress = connection.execute(
        _active_writes(organization_id).where(~_has_row(_job.c.proposal_id, KIND_WRITE))).scalar_one()
    plan = _plan(organization_id) if plan is ... else plan
    return Usage(used=used, in_progress=in_progress, limit=plan.limit(LIMIT) if plan else None, resets_at=following,
                 plan_key=plan.key if plan else None, plan_name=plan.name if plan else None,
                 proposals=Meter(proposals_used, proposals_in_progress, plan.limit(PROPOSALS) if plan else None),
                 revisions_limit=plan.limit(REVISIONS) if plan else None)


def _revisions(session: Session, proposal_id: UUID, limit: int | None) -> Meter:
    connection = session.connection()
    rows = connection.execute(
        select(func.count()).select_from(_usage).where(_usage.c.written_proposal_id == proposal_id)).scalar_one()
    has_write = is_written(session, proposal_id)
    in_progress = 0
    if has_write:  # a queued first write holds a proposal, not a revision
        in_progress = connection.execute(
            select(func.count()).select_from(_job)
            .where(_job.c.proposal_id == proposal_id, _job.c.status.in_(ACTIVE), _job.c.kind.in_(COUNTED_KINDS),
                   ~select(_usage.c.id).where(_usage.c.agent_run_id == _job.c.agent_run_id).exists())
        ).scalar_one()
    return Meter(used=rows - 1 if has_write else rows, in_progress=in_progress, limit=limit)


def is_written(session: Session, proposal_id: UUID) -> bool:
    """Whether the proposal has been written: it has a 'write' row, so its next full write is a revision. False means
    its next full write starts a new proposal, checked against ``proposals_per_month``. The check asks this, and the
    API answers it (GET /proposals/{id}/usage ``written``)."""
    return session.connection().execute(select(_has_row(proposal_id, KIND_WRITE))).scalar_one()


def proposal_revisions(session: Session, proposal_id: UUID) -> Meter:
    """The proposal's revisions, its queued or running write once it has been written, and what its organization's
    plan allows a proposal. Counted past what the caller can see; the caller looks the proposal up first."""
    organization_id = organization_of_proposal(session, proposal_id)
    plan = _plan(organization_id) if organization_id is not None else None
    return _revisions(session, proposal_id, plan.limit(REVISIONS) if plan else None)


def organization_of_proposal(session: Session, proposal_id: UUID) -> UUID | None:
    """The proposal's organization, also for a proposal the session's caller cannot see or has not committed."""
    session.flush()
    return session.connection().execute(
        select(_proposal.c.organization_id).where(_proposal.c.id == proposal_id)
    ).scalar_one_or_none()


def _lock(session: Session, organization_id: UUID) -> None:
    if session.get_bind().dialect.name == "postgresql":
        # Held to the end of the caller's transaction: the job it queues is counted before the next check reads.
        session.connection().execute(_LOCK, {"key": f"generation_usage:{organization_id}"})


def _refuse(organization_id: UUID, usage: Usage, limit_kind: str, meter: Meter) -> None:
    if meter.reached:
        LOG.info("generation_usage.refused organization=%s limit_kind=%s used=%d in_progress=%d limit=%d",
                 organization_id, limit_kind, meter.used, meter.in_progress, meter.limit)
        raise GenerationLimitReached(usage, limit_kind, meter)


def _check(session: Session, organization_id: UUID | None, proposal_id: UUID | None, kind: str) -> None:
    if organization_id is None:  # sign-in off, or a proposal from before it: never limited
        return
    plan = _plan(organization_id)
    if plan is None or all(plan.limit(name) is None for name in (PROPOSALS, REVISIONS, LIMIT)):
        return
    _lock(session, organization_id)
    usage = usage_for(session, organization_id, plan=plan)
    if usage.plan_required:  # nothing at all until a plan is chosen, revisions included
        _refuse(organization_id, usage, PROPOSALS, Meter(usage.proposals.used, usage.proposals.in_progress, 0))
    section = kind == SECTION_KIND
    if proposal_id is None:
        revision = False
    elif section:  # a section is a revision of a proposal with any row, and never a proposal
        revision = session.connection().execute(select(_has_row(proposal_id))).scalar_one()
    else:
        revision = is_written(session, proposal_id)
    if revision:
        _refuse(organization_id, usage, REVISIONS, _revisions(session, proposal_id, usage.revisions_limit))
    elif not section:
        _refuse(organization_id, usage, PROPOSALS, usage.proposals)
    if not section:
        _refuse(organization_id, usage, LIMIT, Meter(usage.used, usage.in_progress, usage.limit))


def check_organization(session: Session, organization_id: UUID | None) -> None:
    """Raise GenerationLimitReached when the organization may not start a new proposal (a Sales-Funnel-Hub handoff).
    An organization of None (sign-in off, or a proposal from before it) is never limited."""
    _check(session, organization_id, None, COUNTED_KINDS[0])


def check(session: Session, proposal_id: UUID, kind: str) -> None:
    """Raise GenerationLimitReached when a generation of ``kind`` (a COUNTED_KINDS value or SECTION_KIND) for the
    proposal would go past a limit of its organization's plan. Any other kind is never refused."""
    if kind in COUNTED_KINDS or kind == SECTION_KIND:
        _check(session, organization_of_proposal(session, proposal_id), proposal_id, kind)


def record(bind, run: AgentRun, kind: str = KIND_WRITE) -> bool:
    """Record the generation a proposal write (``kind`` 'write') or a section regeneration ('section') just made, in a
    session of its own. True when a row was written. Both kinds are revisions after a proposal's first write; only
    'write' rows count toward ``proposal_generations_per_month``.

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
