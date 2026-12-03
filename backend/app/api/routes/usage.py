"""GET /usage: how many proposal generations the caller's organization has used this month, and its plan's limit
(NRST-122). The UI shows it as a meter and disables Generate when ``reached`` is true."""

from fastapi import APIRouter
from northstar_auth import Principal

from app.api.deps import SessionDep
from app.core.auth import Caller
from app.services import generation_usage

router = APIRouter(tags=["usage"])


@router.get("/usage")
def read_usage(session: SessionDep, principal: Principal | None = Caller) -> dict:
    """``proposal_generations.limit`` is null when nothing limits them: the plan sets no limit, or sign-in is off (then
    there is no organization and ``used`` is 0). ``in_progress`` are the queued and running background writes, which
    hold a place against the limit until they finish. ``resets_at`` is the first instant of next month, UTC."""
    if principal is None:
        _, following = generation_usage.month_bounds()
        usage = generation_usage.Usage(used=0, in_progress=0, limit=None, resets_at=following)
    else:
        usage = generation_usage.usage_for(session, principal.organization_id)
    return {"proposal_generations": {**usage.as_dict(), "reached": usage.reached}}
