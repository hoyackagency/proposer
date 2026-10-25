"""WS14: one row per Hermes gateway model call. No foreign keys: the ledger outlives the rows it describes."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class LlmCall(SQLModel, table=True):
    __tablename__ = "llm_call"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    started_at: datetime = Field(default_factory=_now)
    completed_at: datetime | None = None
    latency_ms: int = 0
    caller: str = Field(index=True)
    profile: str = Field(index=True)
    requested_model: str
    effective_model: str | None = None
    reasoning_effort: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    usage_source: str = "none"
    outcome: str = Field(index=True)
    http_status: int | None = None
    error: str | None = None
    request_chars: int = 0
    response_chars: int = 0
    session_id: str | None = None  # the gateway session the call ran in: the id sent, or the one the gateway answered with
    idempotency_key: str | None = None
    proposal_id: UUID | None = Field(default=None, index=True)
    agent_run_id: UUID | None = Field(default=None, index=True)
    panel_id: UUID | None = None
    attempt_id: UUID | None = None
    visual_request_id: UUID | None = None
    created_at: datetime = Field(default_factory=_now)
