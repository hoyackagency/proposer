"""litellm mode (staging plan 4) replaces the private turn queue with the runtime; ollama-cloud keeps it."""
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.core.config import get_settings
from app.models import Client, Proposal
from app.services import hermes_client, private_runtime, runtime_resolver
from tests.runtime_fixtures import GATEWAY, gateway, runtime_url, signing  # noqa: F401  (fixtures)
from tests.settings_fixtures import ACME

MEMBER = uuid4()


class NoSql:
    """A bind that fails the test if anything connects."""

    def connect(self):
        raise AssertionError("no SQL in litellm mode")

    begin = connect


def _private(**extra):
    return SimpleNamespace(id=uuid4(), organization_id=ACME, membership_id=MEMBER, **extra)


def test_litellm_private_proposal_skips_the_turn_queue(monkeypatch):
    monkeypatch.setattr(get_settings(), "northstar_llm_mode", "litellm")
    session = SimpleNamespace(get_bind=lambda: NoSql())
    with private_runtime.scope(session, _private()):
        assert private_runtime.current.get() is None


def test_litellm_private_write_uses_the_owner_runtime(gateway, monkeypatch, db_session):
    monkeypatch.setattr(runtime_resolver, "runtime_state", lambda org, member: ("running", runtime_url(member)))
    client = Client(company_name="Co", organization_id=ACME, membership_id=MEMBER)
    db_session.add(client)
    db_session.commit()
    proposal = Proposal(client_id=client.id, title="Mine", organization_id=ACME, membership_id=MEMBER,
                        owner_membership_id=MEMBER)
    db_session.add(proposal)
    db_session.commit()
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    session = SimpleNamespace(get_bind=lambda: NoSql())
    with private_runtime.scope(session, proposal), runtime_resolver.bind_proposal(proposal.id):
        hermes_client.chat_text("proposal-writer", [{"role": "user", "content": "u"}], timeout=5,
                                transport=httpx.MockTransport(handler))
    assert str(calls[0].url) == f"{GATEWAY}/r/{MEMBER}/p/proposal-writer/v1/chat/completions"


@pytest.mark.parametrize("ready", [True, False])
def test_ollama_cloud_private_scope_is_unchanged(monkeypatch, ready):
    assert get_settings().northstar_llm_mode == "ollama-cloud"

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def scalar(self, statement, params):
            assert "proposer_ready" in str(statement)
            return ready

    session = SimpleNamespace(get_bind=lambda: SimpleNamespace(connect=Conn))
    if ready:
        with private_runtime.scope(session, _private()):
            assert private_runtime.current.get().member == MEMBER
    else:
        with pytest.raises(private_runtime.Unavailable):
            with private_runtime.scope(session, _private()):
                pass
    assert private_runtime.current.get() is None
