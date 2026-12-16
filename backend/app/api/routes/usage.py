"""What the caller's organization has used of its plan (NRST-122): GET /usage for the organization's month and GET
/proposals/{id}/usage for one proposal's revisions. The UI shows them as meters and disables Generate or Regenerate
when one is ``reached``."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from northstar_auth import Principal

from app.api.deps import SessionDep
from app.core.auth import Caller
from app.models import Proposal
from app.schemas.usage import ProposalUsageRead, UsageRead
from app.services import generation_usage

router = APIRouter(tags=["usage"])


@router.get("/usage", response_model=UsageRead)
def read_usage(session: SessionDep, principal: Principal | None = Caller) -> dict:
    """``plan`` is the plan in force and ``plan_required`` true when it is `none` (no proposals until the organization
    chooses a plan); ``payment_required`` is true when it is `none` because the subscription's payment failed. ``proposals``
    are the new proposals of the month (a proposal counts in the month of its first counted generation, a full write or
    a section regeneration); ``revisions_per_proposal`` what the plan allows each proposal after that.
    ``proposal_generations`` is the plan's limit on every full write, with its ``window`` (billing_period, rolling_24h
    or calendar_month) and ``resets_at``. A ``limit`` is null when nothing sets it: the plan has no such limit, or
    sign-in is off (then there is no organization and nothing is used). ``in_progress`` are the generations running or
    queued, background and synchronous, which hold a place until they finish. Every member of the organization reads
    the same numbers: they are the organization's."""
    if principal is None:
        _, following = generation_usage.month_bounds()
        usage = generation_usage.Usage(used=0, in_progress=0, limit=None, resets_at=following)
    else:
        usage = generation_usage.usage_for(session, principal.organization_id)
    resets_at = usage.as_dict()["resets_at"]
    return {
        "plan": usage.plan_key,
        "plan_name": usage.plan_name,
        "plan_required": usage.plan_required,
        "payment_required": usage.payment_required,
        "resets_at": resets_at,
        "proposals": usage.proposals.as_dict(),
        "revisions_per_proposal": usage.revisions_limit,
        "proposal_generations": {**usage.as_dict(), "reached": usage.reached},
    }


@router.get("/proposals/{proposal_id}/usage", response_model=ProposalUsageRead)
def read_proposal_usage(proposal_id: UUID, session: SessionDep) -> dict:
    """The proposal's revisions: every generation after the one that started it, a full write and a section
    regeneration one each. ``in_progress`` is its generation running or queued once it has started; ``limit`` is null
    when nothing sets it. ``written`` is true when the proposal has started, so its next generation of either kind is
    a revision, false when that generation starts a new proposal of the month."""
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {"revisions": generation_usage.proposal_revisions(session, proposal_id).as_dict(),
            "written": generation_usage.is_written(session, proposal_id)}
