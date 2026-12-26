"""Proposals and revisions against the organization's plan (NRST-121, NRST-122).

An organization's plan (read from the shared `core` schema through northstar-auth, app.core.auth.organization_entitlement)
may set four limits. A limit the plan does not set does not limit, and an installation without sign-in has no plan.

    proposals_per_month            new proposals a calendar month (UTC)
    revisions_per_proposal         generations of one proposal after the one that started it
    proposal_generations_per_month every proposal write of the billing period (Sales Rep), first draft and rewrite alike
    proposal_generations_per_day   every proposal write of the last 24 hours (Founder)

The window of the generation limits (``Window``, ``window_for``)
    Sales Rep: the workspace's Stripe billing period, ``[current_period_start, current_period_end)`` of its subscription
    (core.organization_entitlement): a generation stamped at the start counts in it, one stamped at the end belongs to
    the next period, and the count starts again at the end (``resets_at``). A workspace with no billing period (a plan
    without a subscription, a `core` older than migration 0024, or a stored period that does not contain now, as when
    the renewal's webhook is late) is counted in the UTC calendar month.

    Founder: any rolling 24 hours, ``created_at > now - 24 hours`` with no upper bound: a generation exactly 24 hours
    old no longer counts. ``resets_at`` is the oldest counted generation plus 24 hours, the first moment a place
    frees by time (a day from now when nothing is counted).

    The bounds are UTC timestamps compared at the precision of the database; nothing is rounded to a day or an hour. A
    plan that sets the daily key is counted in its rolling window (it wins over the monthly key); every other plan in
    the period or the month.

What counts
    Each generation is a row of `generation_usage`, written by ``record`` once the writer has returned a run that left
    a draft: kind 'write' for a proposal write (``write_proposal`` and ``write_from_input``, queued or synchronous),
    'section' for a section regeneration. A run that fails counts nothing, nor does the deterministic fallback draft
    written when the LLM is unavailable, nor do planning documents (a section regeneration never acts on them: it
    needs a proposal_writer run). Rows outlive their proposal: deleting a proposal gives nothing back.

    A proposal is started by its first counted generation of either kind, a full write or a section regeneration: its
    earliest row, and it counts toward the month that row is in. Every later row of the proposal, of either kind, is a
    revision. So a proposal imported, or written before the ledger, starts with its first regenerated section. A
    revision of a proposal started in an earlier month counts only against that proposal's revisions, never as a
    proposal this month. Only 'write' rows count toward ``proposal_generations_per_month``.

    The generation belongs to the proposal's organization, whoever asked for it: a member, a machine key, or a
    Sales-Funnel-Hub handoff. A member's private draft counts against the organization too.

The check
    ``check`` runs before the work starts and refuses it (``GenerationLimitReached``, HTTP 402). The caller has
    already found the proposal in its own scope. A generation of a proposal with no row (``is_written`` false) starts
    it: ``proposals_per_month`` applies, counting the organization's generations in progress on proposals with no
    row. A generation of a proposal with a row is a revision: ``revisions_per_proposal`` applies, counting the
    proposal's generations in progress. ``proposal_generations_per_month`` applies to every full write when the plan
    sets it.

    In progress are the queued and running background writes (write_job) and the running synchronous generations,
    each of which holds a reservation (write_jobs.reserve) from the check until it is recorded or fails. A place held
    this way is free again when the generation fails; a reservation left by a process that died stops counting after
    write_job.RESERVATION_TTL and is deleted at a later start.

    On Postgres the check takes a transaction-level advisory lock on the organization, held until the caller's
    transaction ends, and the caller queues the job or makes the reservation in that transaction, so two requests
    cannot both read "one left" and both start.

    A plan that allows no proposals (``proposals_per_month`` 0, or the plan `none`, the plan of an organization that
    has not subscribed, whatever limits it sets) refuses every generation, rewrites and section regenerations included,
    with the code ``plan_required`` and the limit kind ``proposals_per_month``, whatever it says of revisions. The
    same refusal, with the code ``payment_required``, is what a workspace gets whose subscription is ``past_due`` or
    ``unpaid`` (the entitlement resolves it to the plan `none` and says why in its subscription status): paid
    generation stops at once and starts again when the payment is confirmed. Reading, editing and exporting what is
    already written never go through this module.

Every count here is asked on the session's connection, past app.core.tenancy: the organization's whole usage is
counted, including drafts the caller cannot see.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, text
from sqlmodel import Session

from app.models import AgentRun, Proposal
from app.models.generation_usage import GenerationUsage
from app.models.write_job import ACTIVE, CLAIM_LOCK_KEY, RESERVATION_TTL, RESERVED, WriteJob, occupies_a_slot

LOG = logging.getLogger(__name__)

PROPOSALS = "proposals_per_month"  # the keys in a plan's limits (core.plans)
REVISIONS = "revisions_per_proposal"
LIMIT = "proposal_generations_per_month"  # Sales Rep, in the billing period
DAILY = "proposal_generations_per_day"  # Founder, in any rolling 24 hours
CONCURRENT = "concurrent_generations"  # generations of the workspace running at once; stamped on the job at enqueue
PRIORITY = "queue_priority"  # a rank, not an allowance: the write worker claims a higher one first (Founder 1)
BUSY = "generation_in_progress"  # the code of the 409 for a synchronous write while the workspace is at its concurrency limit
GENERATION_LIMITS = (PROPOSALS, REVISIONS, LIMIT, DAILY, CONCURRENT)  # a plan that sets none of them does not limit (Pitfall 3)
COUNTED_KINDS = ("write_proposal", "write_from_input")
SECTION_KIND = "regenerate_section"  # the kind ``check`` is given for a section regeneration
CODE = "generation_limit_reached"
PLAN_REQUIRED = "plan_required"  # the code when the plan in force is `none`
PAYMENT_REQUIRED = "payment_required"  # the code when it is `none` because the subscription's payment failed
PAYMENT_FAILED_STATUSES = ("past_due", "unpaid")  # Stripe statuses core.organization_entitlement does not entitle
NO_PLAN = "none"
KIND_WRITE, KIND_SECTION = "write", "section"  # generation_usage.kind
UNCOUNTED_STATUSES = ("failed", "running", "fallback")  # no draft, or the deterministic one written without the LLM
WINDOW_BILLING_PERIOD, WINDOW_CALENDAR_MONTH = "billing_period", "calendar_month"  # Usage.window
WINDOW_ROLLING_24H = "rolling_24h"
ROLLING = timedelta(hours=24)

_usage, _job, _proposal = GenerationUsage.__table__, WriteJob.__table__, Proposal.__table__
_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
_CLAIM_LOCK = text("SELECT pg_advisory_xact_lock(:key)")


@dataclass(frozen=True)
class Meter:
    """How much of one limit is used, and held by generations in progress (queued or running background writes and
    running synchronous generations). ``limit`` is None when nothing limits."""

    used: int
    in_progress: int
    limit: int | None

    @property
    def reached(self) -> bool:
        return self.limit is not None and self.used + self.in_progress >= self.limit

    def as_dict(self) -> dict:
        return {"used": self.used, "in_progress": self.in_progress, "limit": self.limit, "reached": self.reached}


@dataclass(frozen=True)
class Window:
    """The stretch of time a plan's generations are counted in, both bounds UTC. A billing period or a calendar month
    includes ``start`` and excludes ``end``: a generation stamped at ``start`` is in it, one stamped at ``end`` is in the
    next. The rolling 24 hours has no ``end`` and excludes its ``start`` (now less 24 hours): one exactly that old is
    out. ``kind`` says what bounds it (WINDOW_BILLING_PERIOD, WINDOW_ROLLING_24H or WINDOW_CALENDAR_MONTH)."""

    kind: str
    start: datetime
    end: datetime | None = None

    @property
    def rolling(self) -> bool:
        return self.kind == WINDOW_ROLLING_24H

    def contains(self, column) -> tuple:
        """The conditions that put a ``created_at`` column in the window."""
        if self.rolling:
            return (column > self.start,)
        return (column >= self.start, column < self.end)


@dataclass(frozen=True)
class Usage:
    """An organization's usage in its generation window. ``used``, ``in_progress`` and ``limit`` are its proposal
    generations (``limit_kind``: ``proposal_generations_per_day`` for Founder, else ``proposal_generations_per_month``);
    ``proposals`` its new proposals this calendar month; ``revisions_limit`` what its plan allows each proposal. A limit
    is None when nothing sets it. ``window`` is the kind of window the generations are counted in and ``resets_at``
    when the next place frees by time: the end of the period or the month, or the oldest counted generation plus 24
    hours. ``subscription_status`` is Stripe's, for a workspace that has subscribed."""

    used: int
    in_progress: int
    limit: int | None
    resets_at: datetime
    plan_key: str | None = None
    plan_name: str | None = None
    proposals: Meter = field(default_factory=lambda: Meter(0, 0, None))
    revisions_limit: int | None = None
    window: str = WINDOW_CALENDAR_MONTH
    limit_kind: str = LIMIT
    subscription_status: str | None = None

    @property
    def plan_required(self) -> bool:
        """No generation at all until the organization chooses a plan: the plan `none`, or one that allows no
        proposals."""
        return self.plan_key == NO_PLAN or self.proposals.limit == 0

    @property
    def payment_required(self) -> bool:
        """The plan is `none` because the subscription's payment failed: generation resumes when it is paid."""
        return self.plan_key == NO_PLAN and self.subscription_status in PAYMENT_FAILED_STATUSES

    @property
    def reached(self) -> bool:
        return self.limit is not None and self.used + self.in_progress >= self.limit

    def as_dict(self) -> dict:
        return {
            "used": self.used,
            "in_progress": self.in_progress,
            "limit": self.limit,
            "resets_at": _iso(self.resets_at),
            "plan": self.plan_key,
            "plan_name": self.plan_name,
            "window": self.window,
        }


class GenerationLimitReached(Exception):
    """The organization or the proposal has reached a limit of its plan (HTTP 402). ``limit_kind`` is the limit's key
    and ``meter`` its numbers; ``usage`` is the organization's window."""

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
            if usage.payment_required:
                return ("Payment for this organization's subscription has failed, so proposal generation is paused. "
                        "Update the payment method in Billing and it resumes once the payment is confirmed. Proposals "
                        "already written can still be read, edited and exported.")
            if usage.plan_required:
                return "This organization has no plan that includes proposals. Choose a plan to write one."
            return f"This organization has started all {meter.limit} proposals {plan} allows this month{waiting}. {again}"
        if usage.window == WINDOW_ROLLING_24H:
            opens = (f"The next one opens at {usage.resets_at:%H:%M} UTC on {usage.resets_at.day} "
                     f"{usage.resets_at:%B %Y}." if usage.used else "One opens as soon as a generation in progress ends.")
            return (f"This organization has used all {meter.limit} proposal generations {plan} allows in any 24 "
                    f"hours{waiting}. {opens}")
        if usage.window == WINDOW_BILLING_PERIOD:
            return (f"This organization has used all {meter.limit} proposal generations {plan} allows in a billing "
                    f"period{waiting}. {again}")
        return f"This organization has used all {meter.limit} proposal generations {plan} allows this month{waiting}. {again}"

    def detail(self) -> dict:
        """The body of the 402: a code a client can act on, which limit, the message, and the numbers."""
        return {
            "code": PAYMENT_REQUIRED if self.usage.payment_required else PLAN_REQUIRED if self.usage.plan_required else CODE,
            "message": str(self),
            "limit_kind": self.limit_kind,
            "used": self.meter.used,
            "in_progress": self.meter.in_progress,
            "limit": self.meter.limit,
            "resets_at": _iso(self.usage.resets_at),
            "plan": self.usage.plan_key,
            "plan_name": self.usage.plan_name,
        }


class GenerationInProgress(Exception):
    """The workspace already has as many generations running as its plan allows at once, and a synchronous write was
    asked for (HTTP 409, code ``generation_in_progress``). A background write is never refused for this: it is queued
    and the worker starts it when the workspace is free."""

    def __init__(self, usage: Usage, running: int, limit: int) -> None:
        self.usage, self.running, self.limit = usage, running, limit
        plan = f"the {usage.plan_name} plan" if usage.plan_name else "its plan"
        at_a_time = "One generation runs" if limit == 1 else f"{limit} generations run"
        super().__init__(f"{at_a_time} at a time per workspace on {plan}, and this workspace has {running} running. "
                         "Try again when it finishes, or queue the write to run next.")

    def detail(self) -> dict:
        """The body of the 409: a code a client can act on, the message, and the numbers."""
        return {"code": BUSY, "message": str(self), "limit_kind": CONCURRENT, "in_progress": self.running,
                "limit": self.limit, "plan": self.usage.plan_key, "plan_name": self.usage.plan_name}


def _clock() -> datetime:
    """Now, in UTC. Every window is read from here, so a test sets the instant (a monkeypatch of this name) instead of
    sleeping."""
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    """A UTC instant as the API writes it (ISO 8601, ending in Z), with the microseconds it has."""
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc(moment: datetime | None) -> datetime | None:
    """``moment`` as an aware UTC datetime; a naive one (a driver that drops the zone) is read as UTC."""
    if moment is None:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def month_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """The calendar month ``now`` is in, in UTC: its first instant and the next month's."""
    now = (now or _clock()).astimezone(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, following


def window_for(plan, now: datetime | None = None) -> Window:
    """Where the plan's generations are counted. A plan that sets ``proposal_generations_per_day`` is counted in the
    rolling 24 hours before ``now``. Otherwise, when it sets ``proposal_generations_per_month`` and the workspace has a
    billing period that contains ``now``, in that period. Otherwise in the UTC calendar month (a plan without a
    subscription, or a period that is stale or not known). The bounds are used exactly, never rounded."""
    now = (now or _clock()).astimezone(timezone.utc)
    if plan is not None and plan.limit(DAILY) is not None:
        return Window(WINDOW_ROLLING_24H, now - ROLLING)
    start, end = _utc(getattr(plan, "current_period_start", None)), _utc(getattr(plan, "current_period_end", None))
    if plan is not None and plan.limit(LIMIT) is not None and start is not None and end is not None:
        if start <= now < end:
            return Window(WINDOW_BILLING_PERIOD, start, end)
        LOG.warning("generation_usage.billing_period_stale plan=%s period_start=%s period_end=%s; counting in the "
                    "calendar month until the subscription's period is renewed", plan.key, start, end)
    return Window(WINDOW_CALENDAR_MONTH, *month_bounds(now))


def _subscription_status(plan) -> str | None:
    """Stripe's status of the subscription behind the plan: the entitlement's ``subscription_status``, else the plan's
    own ``status`` (the same column, and all a plan read without the entitlement function has)."""
    return getattr(plan, "subscription_status", None) or getattr(plan, "status", None)


def _plan(organization_id: UUID):
    """The plan in force and its subscription's billing period (app.core.auth.organization_entitlement), or None when
    nothing sets a plan."""
    from app.core import auth

    return auth.organization_entitlement(organization_id)


def _holding(*, sections: bool):
    """The write_job rows that hold a place: queued and running background writes, and the reservations of running
    synchronous generations (write_jobs.reserve) made within RESERVATION_TTL, a section regeneration's only with
    ``sections``. A job whose run already has a row is about to settle: it is in the rows, not here as well."""
    reserved_kinds = COUNTED_KINDS + ((SECTION_KIND,) if sections else ())
    fresh = datetime.now(timezone.utc) - RESERVATION_TTL
    return and_(
        or_(and_(_job.c.status.in_(ACTIVE), _job.c.kind.in_(COUNTED_KINDS)),
            and_(_job.c.status == RESERVED, _job.c.kind.in_(reserved_kinds), _job.c.created_at >= fresh)),
        ~select(_usage.c.id).where(_usage.c.agent_run_id == _job.c.agent_run_id).exists())


def _active_writes(organization_id: UUID, *, sections: bool = False):
    """How many generations of the organization hold a place (``_holding``)."""
    return (select(func.count()).select_from(_job.join(_proposal, _proposal.c.id == _job.c.proposal_id))
            .where(_proposal.c.organization_id == organization_id, _holding(sections=sections)))


def running_generations(session: Session, organization_id: UUID) -> int:
    """How many full generations are running for the workspace now: its running background writes and the reservations of
    its synchronous full writes (models.write_job.occupies_a_slot). Queued jobs wait and are not counted. The write
    worker's claim counts the same rows."""
    return session.connection().execute(
        select(func.count()).select_from(_job.join(_proposal, _proposal.c.id == _job.c.proposal_id))
        .where(_proposal.c.organization_id == organization_id, occupies_a_slot(_job, datetime.now(timezone.utc)))
    ).scalar_one()


def _has_row(proposal_id):
    """Whether the proposal has a ledger row of either kind: it has started."""
    return select(_usage.c.id).where(_usage.c.written_proposal_id == proposal_id).exists()


def usage_for(session: Session, organization_id: UUID, *, now: datetime | None = None, plan=...) -> Usage:
    """The organization's full writes in the plan's generation window (the rolling 24 hours, the billing period, else
    the calendar month), its new proposals this calendar month, its generations in progress, and its plan's limits."""
    plan = _plan(organization_id) if plan is ... else plan
    now = (now or _clock()).astimezone(timezone.utc)
    window = window_for(plan, now)
    start, following = month_bounds(now)
    connection = session.connection()
    in_month = (_usage.c.created_at >= start, _usage.c.created_at < following)
    counted = (_usage.c.organization_id == organization_id, _usage.c.kind == KIND_WRITE,
               *window.contains(_usage.c.created_at))
    # In progress first, then used: ``record`` commits a row and frees its job or reservation without the lock, so a
    # generation finishing between the reads is then counted twice, never zero times (read the other way, it is in
    # neither read).
    in_progress = connection.execute(_active_writes(organization_id)).scalar_one()
    proposals_in_progress = connection.execute(
        _active_writes(organization_id, sections=True).where(~_has_row(_job.c.proposal_id))).scalar_one()
    used = connection.execute(select(func.count()).select_from(_usage).where(*counted)).scalar_one()
    if window.rolling:  # the first place that frees by time: the oldest counted generation, a day on
        oldest = connection.execute(select(func.min(_usage.c.created_at)).where(*counted)).scalar_one()
        resets_at = _utc(oldest) + ROLLING if oldest is not None else now + ROLLING
    else:
        resets_at = window.end
    # A proposal is started by its earliest row of either kind: a row this month with none of the proposal before it.
    earlier = _usage.alias("earlier")
    proposals_used = connection.execute(
        select(func.count(func.distinct(_usage.c.written_proposal_id)))
        .where(_usage.c.organization_id == organization_id, *in_month,
               ~select(earlier.c.id).where(earlier.c.written_proposal_id == _usage.c.written_proposal_id,
                                           earlier.c.organization_id == organization_id,
                                           earlier.c.created_at < start).exists())
    ).scalar_one()
    return Usage(used=used, in_progress=in_progress, limit=plan.limit(generations_key(plan)) if plan else None,
                 resets_at=resets_at, plan_key=plan.key if plan else None, plan_name=plan.name if plan else None,
                 proposals=Meter(proposals_used, proposals_in_progress, plan.limit(PROPOSALS) if plan else None),
                 revisions_limit=plan.limit(REVISIONS) if plan else None, window=window.kind,
                 limit_kind=generations_key(plan), subscription_status=_subscription_status(plan) if plan else None)


def generations_key(plan) -> str:
    """The limit that counts the plan's full generations: the daily key when the plan sets it, else the monthly one."""
    return DAILY if plan is not None and plan.limit(DAILY) is not None else LIMIT


def _revisions(session: Session, proposal_id: UUID, limit: int | None) -> Meter:
    connection = session.connection()
    # In progress first, then the rows, as in usage_for: a generation recorded between the reads is counted twice,
    # never zero times.
    in_progress = connection.execute(
        select(func.count()).select_from(_job).where(_job.c.proposal_id == proposal_id, _holding(sections=True))
    ).scalar_one()
    rows = connection.execute(
        select(func.count()).select_from(_usage).where(_usage.c.written_proposal_id == proposal_id)).scalar_one()
    if not rows:  # a generation of a proposal not started yet holds a proposal, not a revision
        in_progress = 0
    return Meter(used=max(rows - 1, 0), in_progress=in_progress, limit=limit)


def is_written(session: Session, proposal_id: UUID) -> bool:
    """Whether the proposal has started: it has a ledger row of either kind, so its next generation, a full write or a
    section regeneration, is a revision. False means its next generation starts a new proposal, checked against
    ``proposals_per_month``. The check asks this, and the API answers it (GET /proposals/{id}/usage ``written``)."""
    return session.connection().execute(select(_has_row(proposal_id))).scalar_one()


def proposal_revisions(session: Session, proposal_id: UUID) -> Meter:
    """The proposal's revisions (its rows less the one that started it), its generations in progress once it has
    started, and what its organization's plan allows a proposal. Counted past what the caller can see; the caller looks
    the proposal up first."""
    organization_id = organization_of_proposal(session, proposal_id)
    plan = _plan(organization_id) if organization_id is not None else None
    return _revisions(session, proposal_id, plan.limit(REVISIONS) if plan else None)


def organization_of_proposal(session: Session, proposal_id: UUID) -> UUID | None:
    """The proposal's organization, also for a proposal the session's caller cannot see or has not committed."""
    session.flush()
    return session.connection().execute(
        select(_proposal.c.organization_id).where(_proposal.c.id == proposal_id)
    ).scalar_one_or_none()


def queue_terms(session: Session, proposal_id: UUID) -> tuple[int, int | None]:
    """The queue terms of the plan the proposal's workspace is on, as the job row stores them (alembic 0037):
    (``queue_priority``, ``concurrent_generations``). A plan that sets no ``queue_priority`` has 0, today's order; one
    that sets no ``concurrent_generations``, a workspace with no plan and a proposal with no workspace have None, no
    per-workspace limit. Read from the plan on every call (the same reader as ``check``), never from a request."""
    organization_id = organization_of_proposal(session, proposal_id)
    plan = _plan(organization_id) if organization_id is not None else None
    if plan is None:
        return 0, None
    return plan.limit(PRIORITY) or 0, plan.limit(CONCURRENT)


def _lock(session: Session, organization_id: UUID) -> None:
    if session.get_bind().dialect.name == "postgresql":
        # Held to the end of the caller's transaction: the job it queues is counted before the next check reads.
        session.connection().execute(_LOCK, {"key": f"generation_usage:{organization_id}"})


def _lock_claims(session: Session) -> None:
    """Take the write queue's claim lock (write_jobs.claim_next's), held to the end of the caller's transaction, which
    commits the reservation (write_jobs.reserve) or rolls back. A background claim counts the workspace's running
    generations under that lock, so it cannot start a job between this check's count and the reservation, nor can
    this count miss a claim that has not committed. Taken after the workspace's lock and just before the count, so
    it is held for the count and the reservation insert only; the claim takes no other lock, so there is no cycle."""
    if session.get_bind().dialect.name == "postgresql":
        session.connection().execute(_CLAIM_LOCK, {"key": CLAIM_LOCK_KEY})


def _refuse(organization_id: UUID, usage: Usage, limit_kind: str, meter: Meter) -> None:
    if meter.reached:
        LOG.info("generation_usage.refused organization=%s limit_kind=%s used=%d in_progress=%d limit=%d",
                 organization_id, limit_kind, meter.used, meter.in_progress, meter.limit)
        raise GenerationLimitReached(usage, limit_kind, meter)


def _check(session: Session, organization_id: UUID | None, proposal_id: UUID | None, kind: str, *,
           refuse_busy: bool = False) -> bool:
    if organization_id is None:  # sign-in off, or a proposal from before it: never limited
        return False
    plan = _plan(organization_id)
    if plan is None:
        return False
    plan_required = plan.key == NO_PLAN or plan.limit(PROPOSALS) == 0
    if not plan_required and all(plan.limit(name) is None for name in GENERATION_LIMITS):
        return False
    _lock(session, organization_id)
    usage = usage_for(session, organization_id, plan=plan)
    if plan_required:  # nothing at all until a plan is chosen, revisions included
        _refuse(organization_id, usage, PROPOSALS, Meter(usage.proposals.used, usage.proposals.in_progress, 0))
    # The proposal's first counted generation of either kind starts it; every later one is a revision.
    if proposal_id is not None and is_written(session, proposal_id):
        _refuse(organization_id, usage, REVISIONS, _revisions(session, proposal_id, usage.revisions_limit))
    else:
        _refuse(organization_id, usage, PROPOSALS, usage.proposals)
    if kind != SECTION_KIND:  # the generation limit counts full writes only
        _refuse(organization_id, usage, usage.limit_kind, Meter(usage.used, usage.in_progress, usage.limit))
        concurrent = plan.limit(CONCURRENT)
        if refuse_busy and concurrent is not None:  # under the lock: two requests cannot both find the workspace idle
            _lock_claims(session)
            running = running_generations(session, organization_id)
            if running >= concurrent:
                LOG.info("generation_usage.busy organization=%s running=%d limit=%d", organization_id, running,
                         concurrent)
                raise GenerationInProgress(usage, running, concurrent)
    return True


def check_plan(session: Session, proposal_id: UUID) -> None:
    """Raise GenerationLimitReached (plan_required, or payment_required) when the workspace of the proposal has no plan in
    force. For a small use of the assistant that is no generation and takes no place, such as lines suggested for the
    Prices table: a plan's other limits do not stop it."""
    check_plan_of(session, organization_of_proposal(session, proposal_id))


def check_plan_of(session: Session, organization_id: UUID | None) -> None:
    """`check_plan` for a workspace, where there is no proposal yet."""
    plan = _plan(organization_id) if organization_id is not None else None
    if plan is not None and (plan.key == NO_PLAN or plan.limit(PROPOSALS) == 0):
        usage = usage_for(session, organization_id, plan=plan)
        _refuse(organization_id, usage, PROPOSALS, Meter(usage.proposals.used, usage.proposals.in_progress, 0))


def check_organization(session: Session, organization_id: UUID | None) -> None:
    """Raise GenerationLimitReached when the organization may not start a new proposal (a Sales-Funnel-Hub handoff).
    An organization of None (sign-in off, or a proposal from before it) is never limited."""
    _check(session, organization_id, None, COUNTED_KINDS[0])


def check(session: Session, proposal_id: UUID, kind: str, *, refuse_busy: bool = False) -> bool:
    """Raise GenerationLimitReached when a generation of ``kind`` (a COUNTED_KINDS value or SECTION_KIND) for the
    proposal would go past a limit of its organization's plan. Any other kind is never refused.

    ``refuse_busy`` is the synchronous write's: a full write (never a section regeneration) is also refused with
    GenerationInProgress while the workspace has as many generations running as ``concurrent_generations`` allows, after
    the limits above, under the same lock. A queued write passes no ``refuse_busy``: it waits its turn in the queue.

    True when the plan limits it: then the organization's lock is held (Postgres) to the end of the caller's
    transaction, and the caller makes the generation count before that ends, by queueing it (write_jobs.enqueue) or
    reserving its place (write_jobs.reserve). False when nothing limits it."""
    if kind in COUNTED_KINDS or kind == SECTION_KIND:
        return _check(session, organization_of_proposal(session, proposal_id), proposal_id, kind,
                      refuse_busy=refuse_busy)
    return False


def record(bind, run: AgentRun, kind: str = KIND_WRITE, *, reservation: UUID | None = None) -> bool:
    """Record the generation a proposal write (``kind`` 'write') or a section regeneration ('section') just made, in a
    session of its own. True when a row was written. The proposal's first row starts it; every later row, of either
    kind, is a revision. Only 'write' rows count toward ``proposal_generations_per_month``.

    ``reservation`` is the place a synchronous generation held (write_jobs.reserve): it is deleted in the same
    transaction as the row is written, so the generation is never counted twice nor not at all. When nothing is
    recorded the caller releases it (write_jobs.release).

    Nothing is counted for a run that left no draft (UNCOUNTED_STATUSES), for a proposal of no organization, or twice
    for one run. It never raises: a draft the customer has is not failed over its bookkeeping, and the miss is logged."""
    if run.status in UNCOUNTED_STATUSES:
        return False
    try:
        with Session(bind) as session:
            added = add_row(session, run, kind)
            if reservation is not None:
                session.connection().execute(
                    delete(_job).where(_job.c.id == reservation, _job.c.status == RESERVED))
            session.commit()
        return added
    except Exception:
        LOG.exception("generation_usage.not_recorded proposal_id=%s agent_run_id=%s", run.proposal_id, run.id)
        return False


def add_row(session: Session, run: AgentRun, kind: str = KIND_WRITE) -> bool:
    """``record``'s row, added to the caller's session (the caller commits); for write_jobs' recovery, which settles a
    job whose writer run completed before its row was written. False, and nothing added, when ``record`` would write
    nothing."""
    if run.status in UNCOUNTED_STATUSES:
        return False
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
    LOG.info("generation_usage.recorded organization=%s proposal_id=%s agent_run_id=%s kind=%s", row.organization_id,
             run.proposal_id, run.id, kind)
    return True
