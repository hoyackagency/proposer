# mcp-server/tests/test_writer_tools_hermes.py
"""The writer tools speak hermes_profile; there is no direct model provider to choose."""

import asyncio

from proposer_mcp.server import build_server
from proposer_mcp.tools import authoring

from .test_planning_tools import FakeClient


def test_writer_tools_take_a_profile_and_no_provider() -> None:
    tools = {tool.name: tool for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    for name in ("write_proposal_from_input", "write_proposal"):
        params = tools[name].inputSchema["properties"]
        assert "hermes_profile" in params and params["hermes_profile"]["default"] is None
        for gone in ("llm_provider", "llm_model", "reasoning_effort", "thinking_mode"):
            assert gone not in params
        description = " ".join(tools[name].description.split())
        assert "hermes_profile" in description and "direct model provider" in description


def test_writer_options_forward_the_profile_only() -> None:
    body = authoring._writer_options(
        target_budget=None, adversarial_constraints=None, pricing_method=None, billing_rate_override=None, force_llm=True,
        allow_research_plan=True, research_mode=None, hermes_profile="proposal-writer", engagement_kind=None,
        planning_tier=None, planning_scope_override=None, include_exhibits=False,
    )
    assert body == {"force_llm": True, "allow_research_plan": True, "hermes_profile": "proposal-writer"}
