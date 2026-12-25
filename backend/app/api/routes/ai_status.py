"""Whether the AI service works, for customers. /llm/status names profiles and models and stays an internal workspace's."""

from fastapi import APIRouter, Request

from app.api.deps import SessionDep
from app.schemas.ai_status import AiStatus
from app.services import llm_status, runtime_resolver

router = APIRouter(prefix="/ai", tags=["ai"])


@router.get("/status", response_model=AiStatus)
def ai_status(session: SessionDep, request: Request) -> dict:
    """Whether the AI service can write and review now. Cached for a minute; no model is called. A service that is down
    can take 5 seconds to say so."""
    with runtime_resolver.bind_caller(request):
        return llm_status.for_people(session)
