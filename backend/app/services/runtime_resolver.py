"""Which Hermes runtime a call goes to (staging plan 4, runtime-gateway mode).

With RUNTIME_GATEWAY_URL set every Hermes call goes to the proposal owner's runtime: the cluster's controller writes
each membership's `runtime_url` (spine revision 0019) and Proposer reads it through
`northstar_runtime.proposer_runtime_state`. Proposer never builds the URL; one that is not under
`<RUNTIME_GATEWAY_URL>/r/` is refused. Without the setting nothing here is used and callers keep the static
HERMES_API_BASE (the desktop).

A call is bound to a proposal (requests under /proposals/<id>/, background workers) or to a member (status probes).
The binding is a ContextVar: a thread pool does not inherit it, so code that hands work to pool threads captures
`current_binding()` and re-enters it with `bound(...)`. In gateway mode an unbound call is refused, never sent to some
default runtime.
"""
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import text
from sqlmodel import Session

from app.core import db
from app.core.config import get_settings

RUNNING_CACHE_SECONDS = 30
POLL_SECONDS = 5


@dataclass(frozen=True)
class Binding:
    proposal_id: UUID | None = None
    organization_id: UUID | None = None
    membership_id: UUID | None = None


@dataclass(frozen=True)
class HermesTarget:
    base: str
    runtime_id: UUID

    def bearer(self) -> str:
        from app.services import runtime_token

        return runtime_token.token_for(self.runtime_id)


class RuntimeUnbound(RuntimeError):
    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or "No Hermes runtime is bound to this call: in runtime-gateway mode every Hermes "
                                    "call needs a proposal or a member.")


class RuntimeNotRunning(RuntimeError):
    def __init__(self, state: str | None) -> None:
        super().__init__(f"Your Hermes runtime is not running yet (state: {state or 'unknown'}). It usually starts "
                         "within 3 minutes; try again shortly.")
        self.state = state


_binding: ContextVar[Binding | None] = ContextVar("runtime_binding", default=None)
_lock = threading.Lock()
_owners: dict[UUID, tuple[UUID, UUID]] = {}  # proposal -> (organization, owner membership)
_running: dict[UUID, tuple[float, str]] = {}  # membership -> (monotonic time seen running, runtime_url)


def gateway_enabled() -> bool:
    return bool(get_settings().runtime_gateway_url)


def current_binding() -> Binding | None:
    return _binding.get()


@contextmanager
def bound(binding: Binding | None) -> Iterator[None]:
    token = _binding.set(binding)
    try:
        yield
    finally:
        _binding.reset(token)


def bind_proposal(proposal_id: UUID):
    return bound(Binding(proposal_id=proposal_id))


def owner_membership(proposal_id: UUID) -> UUID:
    """The proposal owner's membership, whose runtime serves the proposal (RuntimeUnbound when it has none)."""
    return _owner_of(proposal_id)[1]


def bind_membership(organization_id: UUID, membership_id: UUID):
    return bound(Binding(organization_id=organization_id, membership_id=membership_id))


def bind_caller(request):
    """The signed-in caller's own runtime, for status probes that are not about a proposal. With no member (sign-in
    off, an organization key) nothing is bound and a gateway-mode call is refused as unbound."""
    principal = getattr(request.state, "principal", None)
    membership_id = getattr(request.state, "membership_id", None)
    if principal is None or membership_id is None:
        return bound(current_binding())
    return bind_membership(principal.organization_id, membership_id)


def _owner_of(proposal_id: UUID) -> tuple[UUID, UUID]:
    with _lock:
        cached = _owners.get(proposal_id)
    if cached is not None:
        return cached
    from app.models import Proposal

    with Session(db.engine) as session:  # unscoped: the owner is read after require_caller checked the caller
        row = session.get(Proposal, proposal_id)
        found = (row.organization_id, row.owner_membership_id) if row is not None else (None, None)
    if found[0] is None or found[1] is None:
        raise RuntimeUnbound(f"Proposal {proposal_id} has no owner membership, so no Hermes runtime to call.")
    with _lock:
        _owners[proposal_id] = found
    return found


def runtime_state(organization_id: UUID, membership_id: UUID) -> tuple[str | None, str | None]:
    """(observed_state, runtime_url) of the membership's runtime; (None, None) when it has none."""
    with db.engine.connect() as connection:
        row = connection.execute(
            text("SELECT * FROM northstar_runtime.proposer_runtime_state(:org, :member)"),
            {"org": organization_id, "member": membership_id},
        ).first()
    return (row[0], row[1]) if row is not None else (None, None)


def _checked_base(url: str, membership_id: UUID) -> str:
    """The runtime URL the controller wrote, accepted only as exactly <RUNTIME_GATEWAY_URL>/r/<this membership id>:
    same scheme and host, no user info, query, fragment or other path. Anything else would send the member's token
    somewhere else."""
    gateway = urlsplit(get_settings().runtime_gateway_url)
    parts = urlsplit(url.rstrip("/"))
    expected = f"{gateway.path.rstrip('/')}/r/{membership_id}"
    if (parts.scheme, parts.netloc) != (gateway.scheme, gateway.netloc) or "@" in parts.netloc \
            or parts.query or parts.fragment or parts.path.lower() != expected.lower():
        raise RuntimeUnbound("The runtime's address is not this member's runtime under RUNTIME_GATEWAY_URL; "
                             "refusing to call it.")
    return f"{get_settings().runtime_gateway_url}/r/{membership_id}"


def wait_until_running(organization_id: UUID, membership_id: UUID, wait: bool = True) -> str:
    """The runtime's base URL once it is running; waits up to RUNTIME_WAIT_SECONDS, then RuntimeNotRunning. With
    wait=False (optional reads: the manifest, the ledger) one look only. A membership with no runtime row (no
    harness, or no Proposer entitlement) fails at once: waiting does not make one."""
    with _lock:
        cached = _running.get(membership_id)
    if cached is not None and time.monotonic() - cached[0] < RUNNING_CACHE_SECONDS:
        return cached[1]
    deadline = time.monotonic() + get_settings().runtime_wait_seconds
    while True:
        state, url = runtime_state(organization_id, membership_id)
        if state == "running" and url:
            base = _checked_base(url, membership_id)
            with _lock:
                _running[membership_id] = (time.monotonic(), base)
            return base
        if state is None or not wait or time.monotonic() + POLL_SECONDS > deadline:
            raise RuntimeNotRunning(state)
        time.sleep(POLL_SECONDS)


def mark_not_running(membership_id: UUID) -> None:
    with _lock:
        _running.pop(membership_id, None)


def target_for(binding: Binding | None, wait: bool = True) -> HermesTarget | None:
    """Where a call bound so goes: None with the gateway off (the static HERMES_API_BASE path)."""
    if not gateway_enabled():
        return None
    if binding is None:
        raise RuntimeUnbound()
    if binding.proposal_id is not None:
        organization_id, member = _owner_of(binding.proposal_id)
    elif binding.organization_id is not None and binding.membership_id is not None:
        organization_id, member = binding.organization_id, binding.membership_id
    else:
        raise RuntimeUnbound()
    return HermesTarget(base=wait_until_running(organization_id, member, wait), runtime_id=member)


def current_target(wait: bool = True) -> HermesTarget | None:
    return target_for(current_binding(), wait)


def reset() -> None:
    """Forget cached owners and running states (tests)."""
    with _lock:
        _owners.clear()
        _running.clear()


_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


class ProposalBindingMiddleware:
    """Runs each request under <prefix>/proposals/<id>/ bound to that proposal. Reads nothing: the owner is looked up
    only when a Hermes call happens, after require_caller refused other organizations' proposals."""

    def __init__(self, app, prefix: str) -> None:
        self.app = app
        self.pattern = re.compile(rf"^{re.escape(prefix)}/proposals/({_UUID})(?:/|$)")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            match = self.pattern.match(scope.get("path", ""))
            if match:
                with bind_proposal(UUID(match.group(1))):
                    await self.app(scope, receive, send)
                return
        await self.app(scope, receive, send)
