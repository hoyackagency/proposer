# mcp-server/tests/test_writer_tools_hermes.py
"""The writer tools speak hermes_profile; there is no direct model provider to choose."""

import asyncio

from proposer_mcp.server import build_server
from proposer_mcp.tools import authoring

from .test_planning_tools import FakeClient


def test_writer_tools_take_a_profile_and_no_provider() -> None:
    tools = {tool.name: tool for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    for name in ("write_proposal_from_input", "write_proposal"):
        params = tools[name].input_schema["properties"]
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


def test_write_from_input_forwards_the_rc3_fields() -> None:
    from .test_planning_tools import call
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "write_proposal_from_input", {"proposal_id": "p", "input_text": "n", "target_monthly_budget": 25000,
                                            "start_date": "2027-01-04", "target_date": "2027-04-01", "target_milestone": "Gate 2",
                                            "blackouts": [{"start": "2026-12-20", "end": "2027-01-02", "label": "Freeze"}],
                                            "weekly_hours": 20, "engagement_term": {"initial_months": 6, "then": "month_to_month"},
                                            "short_bid": False})
    body = fake.calls[-1][3]
    assert body["target_monthly_budget"] == 25000 and body["short_bid"] is False and body["blackouts"][0]["label"] == "Freeze"
    assert body["engagement_term"] == {"initial_months": 6, "then": "month_to_month"} and body["target_milestone"] == "Gate 2"
    call(mcp, "write_proposal_from_input", {"proposal_id": "p", "input_text": "n"})
    assert not set(fake.calls[-1][3]) & {"target_monthly_budget", "start_date", "blackouts", "short_bid"}
