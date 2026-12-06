"""Use the owning membership's Hermes harness for private Proposer generation."""

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError


class Unavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Owner:
    engine: Engine
    proposal: UUID
    org: UUID
    member: UUID

    def parameters(self) -> dict:
        return {"proposal": self.proposal, "org": self.org, "member": self.member}


current: ContextVar[Owner | None] = ContextVar("private_proposer_runtime", default=None)
OWNER = ":proposal,:org,:member"
TURN = OWNER + ",:id"
UNAVAILABLE = "Connect and verify Ollama for this membership and check that its private Hermes harness is allocated."


@contextmanager
def scope(session, proposal):
    """Private drafts go through the membership's turn queue (ollama-cloud). In litellm mode (staging plan 4) there is
    no turn queue: a private proposal takes the normal Hermes path, the owner's runtime through the resolver in
    gateway mode or HERMES_API_BASE otherwise, and nothing here runs SQL."""
    from app.core.config import get_settings

    if proposal.membership_id is None or get_settings().northstar_llm_mode == "litellm":
        yield
        return
    if proposal.organization_id is None:
        raise Unavailable(UNAVAILABLE)
    owner = Owner(session.get_bind(), proposal.id, proposal.organization_id, proposal.membership_id)
    token = current.set(owner)
    try:
        preflight()
        yield
    finally:
        current.reset(token)


def preflight() -> None:
    owner = current.get()
    if owner is None:
        return
    try:
        with owner.engine.connect() as conn:
            if not conn.scalar(text(f"SELECT northstar_runtime.proposer_ready({OWNER})"), owner.parameters()):
                raise Unavailable(UNAVAILABLE)
    except SQLAlchemyError:
        raise Unavailable("The private Proposer runtime is unavailable. Check the Spine runtime SQL and worker.") from None


def complete(owner: Owner, messages: list[dict], *, timeout: float) -> str:
    if any(not isinstance(m.get("content"), str) for m in messages):
        raise Unavailable("The private Hermes writer supports text inputs.")
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    dialogue = [m for m in messages if m["role"] != "system"]
    prompt = (dialogue[0]["content"] if len(dialogue) == 1 else
              "\n\n".join(f"{m['role'].title()}: {m['content']}" for m in dialogue))
    if not prompt.strip() or len(prompt) > 48000 or len(system) > 12000:
        raise Unavailable("The private Hermes input is empty or exceeds its size limit.")
    args = {**owner.parameters(), "id": uuid4(), "system": system, "prompt": prompt}
    queued = False
    delivered = False
    try:
        with owner.engine.begin() as conn:
            state = conn.scalar(text(f"SELECT northstar_runtime.request_proposer_turn({TURN},:system,:prompt)"), args)
        if state == "busy":
            raise Unavailable("This membership already has an active Hermes turn. Wait for it to finish and retry.")
        if state != "queued":
            raise Unavailable(UNAVAILABLE)
        queued = True
        until = time.monotonic() + min(timeout, 145)
        while time.monotonic() < until:
            with owner.engine.connect() as conn:
                result = conn.execute(text(f"SELECT * FROM northstar_runtime.proposer_turn({TURN})"), args).one_or_none()
            if result is None or result.state == "failed":
                raise Unavailable("The private Hermes turn failed or access changed. Check the connection and worker status.")
            if result.state == "completed" and result.reply:
                delivered = True
                return result.reply
            time.sleep(0.45)
        raise Unavailable("The private Hermes turn timed out. Check the worker status before retrying.")
    except SQLAlchemyError:
        raise Unavailable("The private Proposer runtime is unavailable. Check the Spine database and worker.") from None
    finally:
        if queued and not delivered:
            try:
                with owner.engine.begin() as conn:
                    conn.execute(text(f"SELECT northstar_runtime.cancel_proposer_turn({TURN})"), args)
            except SQLAlchemyError:
                # The worker expires abandoned turns independently of the caller.
                pass
