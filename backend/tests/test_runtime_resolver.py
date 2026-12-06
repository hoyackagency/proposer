"""The runtime resolver (staging plan 4): binding, the owner's runtime, readiness and the bounded wait."""
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.models import Client, Proposal
from app.services import runtime_resolver
from app.services.runtime_resolver import RuntimeNotRunning, RuntimeUnbound
from tests.runtime_fixtures import GATEWAY, gateway, runtime_url, signing  # noqa: F401  (fixtures)
from tests.settings_fixtures import ACME

OWNER = uuid4()


class States:
    """runtime_state answers from a script; time.sleep and time.monotonic are a fake clock."""

    def __init__(self, monkeypatch) -> None:
        self.script: list[tuple[str | None, str | None]] = []
        self.calls = 0
        self.sleeps: list[float] = []
        self.now = 1_000.0
        monkeypatch.setattr(runtime_resolver, "runtime_state", self._state)
        monkeypatch.setattr(runtime_resolver.time, "sleep", self._sleep)
        monkeypatch.setattr(runtime_resolver.time, "monotonic", lambda: self.now)

    def _state(self, organization_id, membership_id):
        self.calls += 1
        if len(self.script) > 1:
            return self.script.pop(0)
        return self.script[0]

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def states(monkeypatch) -> States:
    item = States(monkeypatch)
    item.script = [("running", runtime_url(OWNER))]
    return item


def _proposal(db_session, owner=OWNER, membership_id=None) -> Proposal:
    client = Client(company_name="Co", organization_id=ACME, membership_id=membership_id)
    db_session.add(client)
    db_session.commit()
    proposal = Proposal(client_id=client.id, title="P", organization_id=ACME, membership_id=membership_id,
                        owner_membership_id=owner)
    db_session.add(proposal)
    db_session.commit()
    return proposal


def test_gateway_off_target_is_none():
    assert get_settings().runtime_gateway_url is None
    assert runtime_resolver.current_target() is None
    with runtime_resolver.bind_proposal(uuid4()):
        assert runtime_resolver.current_target() is None


def test_bound_proposal_targets_its_owner_runtime(gateway, states, db_session):
    proposal = _proposal(db_session)
    with runtime_resolver.bind_proposal(proposal.id):
        target = runtime_resolver.current_target()
    assert (target.base, target.runtime_id) == (f"{GATEWAY}/r/{OWNER}", OWNER)


def test_owner_not_caller_decides(gateway, states, db_session):
    proposal = _proposal(db_session)
    caller = uuid4()
    with runtime_resolver.bind_membership(ACME, caller), runtime_resolver.bind_proposal(proposal.id):
        assert runtime_resolver.current_target().runtime_id == OWNER


def test_proposal_without_owner_is_unbound(gateway, states, db_session):
    client = Client(company_name="Co")
    db_session.add(client)
    db_session.commit()
    proposal = Proposal(client_id=client.id, title="Off")
    db_session.add(proposal)
    db_session.commit()
    with runtime_resolver.bind_proposal(proposal.id), pytest.raises(RuntimeUnbound):
        runtime_resolver.current_target()


def test_running_without_runtime_url_keeps_waiting(gateway, states, monkeypatch):
    monkeypatch.setattr(get_settings(), "runtime_wait_seconds", 12)
    states.script = [("running", None)]
    with pytest.raises(RuntimeNotRunning):
        runtime_resolver.wait_until_running(ACME, OWNER)


def test_runtime_url_on_another_host_is_refused(gateway, states):
    states.script = [("running", f"https://evil.test/r/{OWNER}")]
    with pytest.raises(RuntimeUnbound):
        runtime_resolver.wait_until_running(ACME, OWNER)


def test_gateway_without_binding_raises_unbound(gateway):
    with pytest.raises(RuntimeUnbound):
        runtime_resolver.current_target()


def test_waits_until_running(gateway, states):
    states.script = [("starting", None), ("starting", None), ("running", runtime_url(OWNER) + "/")]
    assert runtime_resolver.wait_until_running(ACME, OWNER) == runtime_url(OWNER)
    assert states.sleeps == [5, 5]


def test_gives_up_after_bounded_wait(gateway, states, monkeypatch):
    monkeypatch.setattr(get_settings(), "runtime_wait_seconds", 12)
    states.script = [("starting", None)]
    with pytest.raises(RuntimeNotRunning) as refused:
        runtime_resolver.wait_until_running(ACME, OWNER)
    assert refused.value.state == "starting" and "starting" in str(refused.value)
    assert sum(states.sleeps) <= 12


def test_no_runtime_row_is_not_running(gateway, states, monkeypatch):
    monkeypatch.setattr(get_settings(), "runtime_wait_seconds", 1)
    states.script = [(None, None)]
    with pytest.raises(RuntimeNotRunning, match="unknown"):
        runtime_resolver.wait_until_running(ACME, OWNER)


def test_running_is_cached_for_30_seconds(gateway, states):
    runtime_resolver.wait_until_running(ACME, OWNER)
    states.now += 29
    runtime_resolver.wait_until_running(ACME, OWNER)
    assert states.calls == 1
    states.now += 2
    runtime_resolver.wait_until_running(ACME, OWNER)
    assert states.calls == 2


def test_mark_not_running_forces_a_new_check(gateway, states):
    runtime_resolver.wait_until_running(ACME, OWNER)
    runtime_resolver.mark_not_running(OWNER)
    runtime_resolver.wait_until_running(ACME, OWNER)
    assert states.calls == 2


def test_binding_is_restored_after_the_block():
    proposal = uuid4()
    with runtime_resolver.bind_proposal(proposal):
        captured = runtime_resolver.current_binding()
    assert runtime_resolver.current_binding() is None
    with runtime_resolver.bound(captured):
        assert runtime_resolver.current_binding().proposal_id == proposal


def test_middleware_binds_the_proposal_path():
    app = FastAPI()
    app.add_middleware(runtime_resolver.ProposalBindingMiddleware, prefix="/api/v1")

    def seen():
        binding = runtime_resolver.current_binding()
        return {"proposal": str(binding.proposal_id) if binding else None}

    @app.get("/api/v1/proposals/{proposal_id}/x")
    def sync_route(proposal_id: str):
        return seen()

    @app.get("/api/v1/proposals/{proposal_id}")
    async def async_route(proposal_id: str):
        return seen()

    @app.get("/api/v1/campaigns")
    def campaigns():
        return seen()

    proposal = uuid4()
    with TestClient(app) as http:
        assert http.get(f"/api/v1/proposals/{proposal}/x").json() == {"proposal": str(proposal)}
        assert http.get(f"/api/v1/proposals/{proposal}").json() == {"proposal": str(proposal)}
        assert http.get("/api/v1/campaigns").json() == {"proposal": None}


@pytest.mark.parametrize("url", [
    "https://hermes.test/r/../admin", "https://hermes.test/r/{other}", "https://hermes.test/r/{member}?x=1",
    "https://evil@hermes.test/r/{member}", "http://hermes.test/r/{member}", "https://hermes.test/r/{member}/extra",
])
def test_runtime_url_must_be_exactly_this_members_runtime(gateway, url):
    from uuid import uuid4

    with pytest.raises(runtime_resolver.RuntimeUnbound):
        runtime_resolver._checked_base(url.format(member=OWNER, other=uuid4()), OWNER)
    assert runtime_resolver._checked_base(f"https://hermes.test/r/{OWNER}/", OWNER) == f"https://hermes.test/r/{OWNER}"


def test_no_runtime_row_fails_without_waiting(gateway, states):
    states.script = [(None, None)]
    with pytest.raises(RuntimeNotRunning):
        runtime_resolver.wait_until_running(ACME, OWNER)
    assert sum(states.sleeps) == 0


def test_optional_reads_do_not_wait(gateway, states):
    states.script = [("starting", None)]
    with pytest.raises(RuntimeNotRunning):
        runtime_resolver.wait_until_running(ACME, OWNER, wait=False)
    assert sum(states.sleeps) == 0
