"""Planning tools are thin proxies: assert the HTTP calls they make."""

import asyncio
import json

from proposer_mcp.client import ProposerClient, ProposerError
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
    # mcp 2.x returns a CallToolResult; keep the (content, structured) pair the assertions were written against.
    result = asyncio.run(mcp.call_tool(name, args))
    return result.content, result.structured_content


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


class RefusingClient(FakeClient):
    def request(self, method, path, *, params=None, json=None, timeout=None):
        if method == "PUT":
            raise ProposerError("PUT /company-profile -> 403: A machine key can read settings and cannot change them.")
        return super().request(method, path, params=params, json=json, timeout=timeout)


def test_update_company_profile_returns_the_refusal() -> None:
    content, _ = call(build_server(RefusingClient()), "update_company_profile", {"profile": {"policies": ["x"]}})
    structured = json.loads(content[0].text)  # a plain -> dict tool has no structured_content in mcp 2.x; the text is the JSON
    assert structured["changed"] is False
    assert structured["refusal"].endswith("A machine key can read settings and cannot change them.")
    assert "owner of the organization" in structured["who_can"]


def test_the_update_tool_says_who_may_change_settings() -> None:
    described = {t.name: " ".join(t.description.split()) for t in asyncio.run(build_server(FakeClient()).list_tools())}
    assert "Only an owner of the organization can change these settings; this server's machine key is refused" in described["update_company_profile"]


def test_company_profile_descriptions_name_the_prepared_by_field() -> None:
    """prepared_by is one of the fields a full replace must send back: both tools say what it is."""
    described = {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    assert "prepared_by" in described["get_company_profile"]
    assert 'prepared_by (the name printed as "Prepared by" on every cover and as the version history author)' in described["update_company_profile"]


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


PLANNING_TOOL_NAMES = {
    "get_planning_document_catalog",
    "list_planning_documents",
    "update_planning_document_settings",
    "generate_planning_documents",
    "get_planning_document",
    "edit_planning_document",
    "review_planning_document",
    "set_planning_document_selection",
    "download_planning_document",
    "get_write_job",
}


def test_planning_document_operations_are_registered() -> None:
    assert PLANNING_TOOL_NAMES <= tool_names(build_server(FakeClient()))


def test_planning_document_catalog_list_and_read_proxy_routes() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "get_planning_document_catalog", {"proposal_id": "p1"})
    call(mcp, "list_planning_documents", {"proposal_id": "p1"})
    call(mcp, "get_planning_document", {"proposal_id": "p1", "document_id": "d1"})
    assert fake.calls == [
        ("GET", "/proposals/p1/planning-documents/catalog", None, None),
        ("GET", "/proposals/p1/planning-documents", None, None),
        ("GET", "/proposals/p1/planning-documents/d1", None, None),
    ]


def test_profile_application_is_explicit_and_cap_can_be_cleared() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    call(mcp, "update_planning_document_settings", {"proposal_id": "p1", "profile": "software_development"})
    assert fake.calls[0] == (
        "PUT", "/proposals/p1/planning-documents/settings", None,
        {"profile": "software_development", "apply_profile": False},
    )
    call(mcp, "update_planning_document_settings", {"proposal_id": "p1", "apply_profile": True})
    assert fake.calls[1][3] == {"apply_profile": True}
    call(mcp, "update_planning_document_settings", {"proposal_id": "p1", "clear_max_block_hours": True})
    assert fake.calls[2][3] == {"apply_profile": False, "max_block_hours": None}


def test_generate_planning_documents_queues_job_and_reuses_write_job_polling() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    out = call(mcp, "generate_planning_documents", {
        "proposal_id": "p1", "definition_snapshot_id": "snap-1", "kinds": ["brd", "frd"],
    })
    assert fake.calls[0] == (
        "POST", "/proposals/p1/planning-documents/generate", {"background": "true"},
        {"definition_snapshot_id": "snap-1", "kinds": ["brd", "frd"]},
    )
    assert fake.timeouts == [None]
    assert "get_write_job" in str(out) and "draft" in str(out)
    call(mcp, "get_write_job", {"proposal_id": "p1", "job_id": "job-1"})
    assert fake.calls[1][:2] == ("GET", "/proposals/p1/agents/write-jobs/job-1")


def test_agent_edit_review_and_selection_have_visible_payloads() -> None:
    fake = FakeClient()
    mcp = build_server(fake)
    content = {"business_problem": "Updated"}
    call(mcp, "edit_planning_document", {
        "proposal_id": "p1", "document_id": "d1", "content": content, "expected_version": 2,
    })
    call(mcp, "review_planning_document", {"proposal_id": "p1", "document_id": "d1"})
    call(mcp, "set_planning_document_selection", {"proposal_id": "p1", "document_id": "d1", "selected": False})
    assert fake.calls == [
        ("PUT", "/proposals/p1/planning-documents/d1", None,
         {"content": content, "expected_version": 2, "channel": "agent"}),
        ("POST", "/proposals/p1/planning-documents/d1/review", None, {"channel": "agent"}),
        ("POST", "/proposals/p1/planning-documents/d1/selection", None, {"selected": False}),
    ]


def test_planning_document_download_passes_format_and_returns_url() -> None:
    fake = FakeClient()
    out = call(build_server(fake), "download_planning_document", {
        "proposal_id": "p1", "document_id": "d1", "format": "yaml",
    })
    path = "/proposals/p1/planning-documents/d1/download"
    assert fake.calls[0] == ("GET", path, {"format": "yaml"}, None)
    import json
    content = out[0] if isinstance(out, tuple) else out
    payload = json.loads(content[0].text)
    assert payload["url"] == f"http://test/api/v1{path}?format=yaml"


def test_planning_document_instructions_require_review_without_owner_approval_claim() -> None:
    from proposer_mcp.server import INSTRUCTIONS

    mcp = build_server(FakeClient())
    descriptions = {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(mcp.list_tools())}
    instructions = " ".join(INSTRUCTIONS.split())
    assert "Generated content needs review" in instructions
    assert "not owner approval" in instructions
    assert "not owner approval" in descriptions["review_planning_document"]
    assert '"channel": "agent"' not in descriptions["review_planning_document"]
    assert "apply_profile=true" in descriptions["update_planning_document_settings"]
    assert "get_write_job" in descriptions["generate_planning_documents"]


def test_company_profile_descriptions_list_facts_and_name_no_vendor() -> None:
    """OD-5 and FB-05: both tools describe the facts list as non-overriding and name no vendor."""
    described = {tool.name: " ".join(tool.description.split()) for tool in asyncio.run(build_server(FakeClient()).list_tools())}
    for name in ("get_company_profile", "update_company_profile"):
        assert "facts" in described[name] and "do not override" in described[name]
        assert "Hoyack" not in described[name] and "your workspace's company profile" in described[name].lower()


def test_planning_templates_and_document_catalog_help():
    fake = FakeClient()
    mcp = build_server(fake)
    content, _ = call(mcp, "list_planning_templates", {})
    assert fake.calls == [("GET", "/planning-templates", None, None)]
    assert json.loads(content[0].text) == {"ok": True}
    descriptions = {tool.name: tool.description for tool in asyncio.run(mcp.list_tools())}
    assert "planning template key" in descriptions["update_planning_document_settings"]
    assert "retired" in descriptions["get_planning_document_catalog"].lower()
