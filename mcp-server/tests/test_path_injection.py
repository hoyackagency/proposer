# mcp-server/tests/test_path_injection.py
"""A tool argument must never choose a different API route.

The cover pick is the guard against stray lettering or logos in the documents, so only the two cover tools may reach
POST /proposals/{id}/visuals/cover/pick and /retry, and only with UUID arguments. httpx reads a `?` or `#` in a path as the start of the query or
fragment, so an argument that carried one could cut off the rest of the path a tool built and land on that route.
"""

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from proposer_mcp.client import ProposerClient, ProposerError
from proposer_mcp.server import build_server

from .test_planning_tools import call

PROPOSAL = "11111111-1111-4111-8111-111111111111"
CANDIDATE = "22222222-2222-4222-8222-222222222222"
SLOTS = ["cover"]


def recording_client() -> tuple[ProposerClient, list[tuple[str, str, bytes]]]:
    """A real ProposerClient, so its path checks run, whose requests go to a recorder instead of the network."""
    sent: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.url.raw_path.decode(), request.content))
        return httpx.Response(200, json={"ok": True})

    client = ProposerClient(base_url="http://proposer.test", timeout=5)
    client._client = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(handler))
    return client, sent


# --- the client refuses a path that carries a query or fragment ---------------------------------------------------


@pytest.mark.parametrize("path", [
    "/proposals/p1/visuals/cover/pick?", "/proposals/p1?x=1", "/proposals/p1#frag", "/proposals/p1/a?b#c",
])
@pytest.mark.parametrize("verb", ["get", "post", "put", "patch", "delete"])
def test_client_refuses_a_path_with_a_query_or_fragment(verb, path) -> None:
    client, sent = recording_client()
    with pytest.raises(ProposerError, match="query or fragment"):
        getattr(client, verb)(path)
    assert sent == []


def test_client_request_refuses_a_query_or_fragment_too() -> None:
    client, sent = recording_client()
    for path in ("/proposals/p1/visuals/cover/pick?", "/proposals/p1/visuals/cover/pick#"):
        with pytest.raises(ProposerError, match="query or fragment"):
            client.request("POST", path, json={"candidate_id": CANDIDATE})
    assert sent == []


def test_queries_still_go_through_params() -> None:
    client, sent = recording_client()
    client.get("/proposals/p1/automatic-review", params={"run_id": "r1"})
    client.post("/proposals/p1/documents/pdf", params={"force": "true"})
    assert [(method, path) for method, path, _ in sent] == [
        ("GET", "/proposals/p1/automatic-review?run_id=r1"), ("POST", "/proposals/p1/documents/pdf?force=true")]


# --- the two payloads that reached the pick route ----------------------------------------------------------------


def test_regenerate_visual_cannot_reach_the_pick_route() -> None:
    """slot="cover/pick?" sent POST .../visuals/cover/pick with {} and cleared the owner's pick."""
    client, sent = recording_client()
    with pytest.raises(ToolError, match="slot"):
        call(build_server(client), "regenerate_visual", {"proposal_id": PROPOSAL, "slot": "cover/pick?"})
    assert sent == []


def test_run_engines_cannot_reach_the_pick_route() -> None:
    """proposal_id="<id>/visuals/cover/pick?" sent POST .../visuals/cover/pick with the inputs as its body."""
    client, sent = recording_client()
    with pytest.raises(ToolError, match="query or fragment"):
        call(build_server(client), "run_engines",
             {"proposal_id": f"{PROPOSAL}/visuals/cover/pick?", "inputs": {"candidate_id": CANDIDATE}})
    assert sent == []


# --- the visuals tools take a proposal UUID and the one slot key -------------------------------------------------

VISUAL_CALLS = {
    "get_visuals": {},
    "generate_visuals": {},
    "regenerate_visual": {"slot": "cover"},
    "update_visual_slot": {"slot": "cover", "skipped": True},
    "pick_cover": {"candidate_id": CANDIDATE},
    "retry_cover": {},
}


@pytest.mark.parametrize("tool", VISUAL_CALLS)
@pytest.mark.parametrize("proposal_id", [
    f"{PROPOSAL}/visuals/cover/pick?", f"{PROPOSAL}#", f"{PROPOSAL}/visuals", f"{PROPOSAL}/", "p1", "../x", "",
])
def test_visual_tools_take_only_a_proposal_uuid(tool, proposal_id) -> None:
    client, sent = recording_client()
    with pytest.raises(ToolError, match="proposal_id"):
        call(build_server(client), tool, {"proposal_id": proposal_id, **VISUAL_CALLS[tool]})
    assert sent == []


@pytest.mark.parametrize("candidate_id", [
    f"{CANDIDATE}/x?", f"{CANDIDATE}#", "c1", "../x", "", "cover/pick?",
])
def test_pick_cover_takes_only_a_candidate_uuid(candidate_id) -> None:
    client, sent = recording_client()
    with pytest.raises(ToolError, match="candidate_id"):
        call(build_server(client), "pick_cover", {"proposal_id": PROPOSAL, "candidate_id": candidate_id})
    assert sent == []


@pytest.mark.parametrize("tool", ["regenerate_visual", "update_visual_slot"])
@pytest.mark.parametrize("slot", [
    "cover/pick?", "cover/pick#", "cover/pick", "cover/", "pick", "../cover", "footer", "COVER", "",
    "banner_overview", "banner_issues", "banner_solutions", "concept_1", "concept_2",  # retired: stopped here, the backend's 409 is the second guard
])
def test_visual_tools_take_only_the_cover_slot_key(tool, slot) -> None:
    client, sent = recording_client()
    with pytest.raises(ToolError, match="slot"):
        call(build_server(client), tool, {"proposal_id": PROPOSAL, **{**VISUAL_CALLS[tool], "slot": slot}})
    assert sent == []


@pytest.mark.parametrize("slot", SLOTS)
def test_every_slot_key_reaches_its_own_route(slot) -> None:
    client, sent = recording_client()
    mcp = build_server(client)
    call(mcp, "regenerate_visual", {"proposal_id": PROPOSAL, "slot": slot})
    call(mcp, "update_visual_slot", {"proposal_id": PROPOSAL, "slot": slot, "skipped": True})
    assert [(method, path) for method, path, _ in sent] == [
        ("POST", f"/proposals/{PROPOSAL}/visuals/{slot}/regenerate"), ("PUT", f"/proposals/{PROPOSAL}/visuals/{slot}")]


def test_the_proposal_id_is_sent_in_its_canonical_form() -> None:
    client, sent = recording_client()
    mcp = build_server(client)
    for spelling in (PROPOSAL.upper(), "{" + PROPOSAL + "}", PROPOSAL.replace("-", "")):
        call(mcp, "get_visuals", {"proposal_id": spelling})
    assert [path for _, path, _ in sent] == [f"/proposals/{PROPOSAL}/visuals"] * 3


@pytest.mark.parametrize("client_id", [
    f"{PROPOSAL}/proposals?",
    f"{PROPOSAL}#", f"{PROPOSAL}/logo", f"{PROPOSAL}/", "c1", "../x", "",
])
def test_delete_client_takes_only_a_client_uuid(client_id) -> None:
    client, sent = recording_client()
    with pytest.raises(ToolError, match="client_id"):
        call(build_server(client), "delete_client", {"client_id": client_id})
    assert sent == []


def test_delete_client_sends_the_canonical_uuid() -> None:
    client, sent = recording_client()
    call(build_server(client), "delete_client", {"client_id": PROPOSAL.upper()})
    assert [(m, p) for m, p, _ in sent] == [("DELETE", f"/clients/{PROPOSAL}")]
