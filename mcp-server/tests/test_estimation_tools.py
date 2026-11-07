# mcp-server/tests/test_estimation_tools.py
import asyncio

import httpx

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import build_server

from .test_planning_tools import FakeClient, call, tool_names

NEW = {"create_estimate_baseline", "list_estimate_baselines", "get_estimate_baseline", "review_estimate_baseline",
       "freeze_estimate_baseline", "supersede_estimate_baseline", "explain_engine_calculation", "verify_engine_run",
       "replay_engine_run", "list_estimate_audit", "get_engine_run_findings", "record_independent_check",
       "list_independent_checks", "reconcile_independent_check"}


def test_estimation_tools_registered() -> None:
    assert NEW <= tool_names(build_server(FakeClient()))


def test_estimation_tools_proxy_the_api() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    body = {"purpose": "budget"}
    call(mcp, "create_estimate_baseline", {"proposal_id": "p1", "baseline": body})
    call(mcp, "list_estimate_baselines", {"proposal_id": "p1"})
    call(mcp, "get_estimate_baseline", {"proposal_id": "p1", "baseline_id": "b1"})
    call(mcp, "review_estimate_baseline", {"proposal_id": "p1", "baseline_id": "b1", "expected_version": 3})
    call(mcp, "freeze_estimate_baseline", {"proposal_id": "p1", "baseline_id": "b1", "expected_sha256": "abc"})
    call(mcp, "supersede_estimate_baseline", {"proposal_id": "p1", "baseline_id": "b1", "baseline": body})
    call(mcp, "explain_engine_calculation", {"proposal_id": "p1", "run_id": "r1"})
    call(mcp, "explain_engine_calculation", {"proposal_id": "p1", "run_id": "r1", "node_id": "n.1", "offset": 5, "limit": 10})
    call(mcp, "verify_engine_run", {"proposal_id": "p1", "run_id": "r1"})
    call(mcp, "replay_engine_run", {"proposal_id": "p1", "run_id": "r1"})
    call(mcp, "list_estimate_audit", {"proposal_id": "p1"})
    call(mcp, "list_estimate_audit", {"proposal_id": "p1", "entity": "baseline", "limit": 5})
    check = {"method": "bottom_up", "author": "A", "authored_independently": True, "package": {}}
    call(mcp, "get_engine_run_findings", {"proposal_id": "p1", "run_id": "r1"})
    call(mcp, "record_independent_check", {"proposal_id": "p1", "run_id": "r1", "check": check})
    call(mcp, "list_independent_checks", {"proposal_id": "p1", "run_id": "r1"})
    call(mcp, "reconcile_independent_check", {"proposal_id": "p1", "check_id": "c1", "explanation": "Left out testing.",
                                              "action": "revise_primary"})
    assert fake.calls == [
        ("POST", "/proposals/p1/estimate-baselines", None, body),
        ("GET", "/proposals/p1/estimate-baselines", None, None),
        ("GET", "/proposals/p1/estimate-baselines/b1", None, None),
        ("POST", "/proposals/p1/estimate-baselines/b1/review", None, {"expected_version": 3}),
        ("POST", "/proposals/p1/estimate-baselines/b1/freeze", None, {"expected_sha256": "abc"}),
        ("POST", "/proposals/p1/estimate-baselines/b1/supersede", None, body),
        ("GET", "/proposals/p1/engine-runs/r1/calculations", {"offset": 0, "limit": 200}, None),
        ("GET", "/proposals/p1/engine-runs/r1/calculations", {"offset": 5, "limit": 10, "node_id": "n.1"}, None),
        ("GET", "/proposals/p1/engine-runs/r1/verify", None, None),
        ("POST", "/proposals/p1/engine-runs/r1/replay", None, None),
        ("GET", "/proposals/p1/estimate-audit", {"limit": 100}, None),
        ("GET", "/proposals/p1/estimate-audit", {"limit": 5, "entity": "baseline"}, None),
        ("GET", "/proposals/p1/engine-runs/r1/findings", None, None),
        ("POST", "/proposals/p1/engine-runs/r1/checks", None, check),
        ("GET", "/proposals/p1/engine-runs/r1/checks", None, None),
        ("POST", "/proposals/p1/estimate-checks/c1/reconcile", None,
         {"explanation": "Left out testing.", "action": "revise_primary"}),
    ]


def test_every_request_sends_the_channel_header() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-proposer-channel"))
        return httpx.Response(200, json={"ok": True})

    client = ProposerClient(base_url="http://test/api/v1")
    client._client = httpx.Client(base_url="http://test/api/v1", transport=httpx.MockTransport(handler),
                                  headers=client._client.headers)
    client.get("/proposals/p1/estimate-baselines")
    client.post("/proposals/p1/engine-runs", json={})
    assert seen == ["mcp", "mcp"]


def test_run_engines_documents_baseline_id() -> None:
    tools = asyncio.run(build_server(FakeClient()).list_tools())
    assert "baseline_id" in next(t for t in tools if t.name == "run_engines").description


def test_run_engines_documents_packages_and_labor_cost_rule() -> None:
    tools = asyncio.run(build_server(FakeClient()).list_tools())
    text = next(t for t in tools if t.name == "run_engines").description
    for word in ("packages", "sfp_parametric", "alternatives_rejected", "exclusions", "costs", "role_availability",
                 "Never send labor_cost"):
        assert word in text
