"""create_proposal sends only what the caller gave, so the organization's document defaults apply to the rest."""

import asyncio

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import build_server


class FakeClient(ProposerClient):
    base_url = "http://test/api/v1"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, object]] = []

    def request(self, method, path, *, params=None, json=None, timeout=None):
        self.calls.append((method, path, params, json))
        return {"ok": True}


def test_create_proposal_leaves_the_document_defaults_to_the_organization():
    fake = FakeClient()
    asyncio.run(build_server(fake).call_tool("create_proposal", {"client_id": "c1", "title": "T"}))
    (_, path, _, body), = fake.calls
    assert path == "/proposals"
    assert not {"upwork_safe", "hide_scope_limitations", "proposal_template"} & set(body)


def test_create_proposal_sends_a_value_the_caller_gave():
    fake = FakeClient()
    asyncio.run(build_server(fake).call_tool(
        "create_proposal",
        {"client_id": "c1", "title": "T", "upwork_safe": False, "proposal_template": "gov"},
    ))
    body = fake.calls[0][3]
    assert body["upwork_safe"] is False and body["proposal_template"] == "gov"
