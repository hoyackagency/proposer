from .test_planning_tools import FakeClient, call, tool_names
from proposer_mcp.server import build_server


def test_gov_selection_context_and_edits_pass_through():
    fake = FakeClient()
    mcp = build_server(fake)
    assert "update_gov_draft" in tool_names(mcp)
    call(mcp, "create_proposal", {"client_id": "c1", "title": "Synthetic Acme", "proposal_template": "gov", "bid_context": {"buyer_type": "private"}})
    assert fake.calls[-1][3]["proposal_template"] == "gov"
    assert fake.calls[-1][3]["bid_context"] == {"buyer_type": "private"}
    call(mcp, "update_proposal", {"proposal_id": "p1", "gov_attach_msa": True})
    assert fake.calls[-1][3] == {"gov_attach_msa": True}
    call(mcp, "update_gov_draft", {"proposal_id": "p1", "review_items": []})
    assert fake.calls[-1][3] == {"template_key": "gov", "review_items": []}
    call(mcp, "regenerate_section", {"proposal_id": "p1", "section_key": "technical_approach"})
    assert fake.calls[-1][3]["section_key"] == "technical_approach"
