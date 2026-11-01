"""Planning tools are thin proxies: assert the HTTP calls they make."""

import asyncio

from proposer_mcp.client import ProposerClient
from proposer_mcp.server import build_server


class FakeClient(ProposerClient):
    base_url = "http://test/api/v1"

    def __init__(self) -> None:  # no httpx client, no network
        self.calls: list[tuple[str, str, dict | None, object]] = []
        self.timeouts: list[float | None] = []  # each call's own timeout; None means the client default

    def request(self, method, path, *, params=None, json=None, timeout=None):
        self.calls.append((method, path, params, json))
        self.timeouts.append(timeout)
        return {"ok": True}


SCOPE = {"engagement_kind": "greenfield", "functional_areas": 8, "ux_views": 12, "prototype": True}


def call(mcp, name, args):
    return asyncio.run(mcp.call_tool(name, args))


def tool_names(mcp) -> set[str]:
    return {tool.name for tool in asyncio.run(mcp.list_tools())}


def test_planning_tools_are_registered() -> None:
    mcp = build_server(FakeClient())
    assert {"get_planning_catalog", "quote_planning_scope", "write_proposal_from_input"} <= tool_names(mcp)


def test_catalog_and_quote_proxy_the_stateless_endpoints() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "get_planning_catalog", {})
    call(mcp, "quote_planning_scope", {"scope": SCOPE, "billing_rate": 150})
    assert fake.calls[0][:2] == ("GET", "/pricing/planning/catalog")
    assert fake.calls[1] == ("POST", "/pricing/planning/quote", None, {"scope": SCOPE, "billing_rate": 150})


def test_write_from_input_passes_planning_fields_through() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "write_proposal_from_input", {
        "proposal_id": "p1", "input_text": "notes", "engagement_kind": "audit", "planning_tier": "sprint",
        "planning_scope_override": SCOPE, "billing_rate_override": 150, "force_llm": True,
    })
    method, path, _, body = fake.calls[0]
    assert (method, path) == ("POST", "/proposals/p1/agents/write-from-input")
    assert body["engagement_kind"] == "audit" and body["planning_tier"] == "sprint"
    assert body["planning_scope_override"] == SCOPE and body["billing_rate_override"] == 150
    call(mcp, "write_proposal_from_input", {"proposal_id": "p2", "input_text": "notes"})
    assert "engagement_kind" not in fake.calls[1][3]
def test_update_draft_and_writers_pass_exhibits_through() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    table = {"title": "T", "columns": ["A", "B"], "rows": [["1", "2"]]}
    call(mcp, "update_draft", {"proposal_id": "p1", "exhibits": [table]})
    assert fake.calls[0] == ("PATCH", "/proposals/p1/agents/draft", None, {"exhibits": [table]})
    call(mcp, "write_proposal_from_input", {"proposal_id": "p1", "input_text": "n", "include_exhibits": True})
    assert fake.calls[1][3]["include_exhibits"] is True
    call(mcp, "write_proposal_from_input", {"proposal_id": "p1", "input_text": "n"})
    assert "include_exhibits" not in fake.calls[2][3]


def test_update_proposal_passes_msa_fields_and_get_msa_fields_proxies() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "update_proposal", {"proposal_id": "p1", "msa_fields": {"sow_warranty_days": 30}})
    assert fake.calls[0][0] == "PATCH" and fake.calls[0][3]["msa_fields"] == {"sow_warranty_days": 30}
    call(mcp, "get_msa_fields", {"proposal_id": "p1"})
    assert fake.calls[1][:2] == ("GET", "/proposals/p1/msa-fields")


def test_update_proposal_passes_support_annual_percent() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "update_proposal", {"proposal_id": "p1", "support_annual_percent": 15})
    assert fake.calls[0][3]["support_annual_percent"] == 15


def test_company_profile_tools_proxy() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "get_company_profile", {})
    call(mcp, "update_company_profile", {"profile": {"policies": ["x"], "past_performance": []}})
    assert fake.calls[0][:2] == ("GET", "/company-profile")
    assert fake.calls[1][:2] == ("PUT", "/company-profile") and fake.calls[1][3]["policies"] == ["x"]


def test_client_tools_pass_legal_details() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "update_client", {"client_id": "c1", "legal_name": "LMI, Inc.", "entity_type": "corporation", "formation_jurisdiction": "Ohio"})
    assert fake.calls[0][3] == {"legal_name": "LMI, Inc.", "entity_type": "corporation", "formation_jurisdiction": "Ohio"}


def test_update_proposal_passes_payment_terms() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "update_proposal", {"proposal_id": "p1", "payment_terms": {"type": "upwork_escrow", "review_days": 5}})
    assert fake.calls[0][3]["payment_terms"] == {"type": "upwork_escrow", "review_days": 5}


def test_update_proposal_passes_experience_selection() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "update_proposal", {"proposal_id": "p1", "experience": {"pinned": ["sage-expertise"]}})
    assert fake.calls[0][3]["experience"] == {"pinned": ["sage-expertise"]}


def test_update_proposal_passes_include_charts() -> None:
    fake = FakeClient()
    call(build_server(fake), "update_proposal", {"proposal_id": "p1", "include_charts": False})
    assert fake.calls[-1][3] == {"include_charts": False}


def test_update_proposal_passes_include_glance() -> None:
    fake = FakeClient()
    call(build_server(fake), "update_proposal", {"proposal_id": "p1", "include_glance": False})
    assert fake.calls[-1][3] == {"include_glance": False}


def test_max_charts_copy_says_five() -> None:
    from proposer_mcp.server import INSTRUCTIONS

    descriptions = {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    assert "carry up to five charts" in INSTRUCTIONS and "four charts" not in INSTRUCTIONS
    assert "draw up to five charts" in descriptions["update_proposal"] and "four charts" not in descriptions["update_proposal"]


def test_write_from_input_takes_exactly_one_of_input_text_or_snapshot() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "write_proposal_from_input", {"proposal_id": "p1", "definition_snapshot_id": "snap-1"})
    assert fake.calls[0][3]["definition_snapshot_id"] == "snap-1" and "input_text" not in fake.calls[0][3]
    for args in ({"proposal_id": "p1"}, {"proposal_id": "p1", "input_text": "n", "definition_snapshot_id": "s"}):
        try:
            call(mcp, "write_proposal_from_input", args)
        except Exception:
            pass
        else:
            raise AssertionError("expected an error")
    assert len(fake.calls) == 1
