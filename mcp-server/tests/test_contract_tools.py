"""Contract library tools (phase 13, OD-3) are read-only proxies: assert the HTTP calls they make."""

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from proposer_mcp.server import build_server

from .test_planning_tools import FakeClient, call, tool_names

CONTRACT = "33333333-3333-4333-8333-333333333333"
CLIENT = "44444444-4444-4444-8444-444444444444"
CASES = [  # (tool, arguments, the one call it makes)
    ("list_contracts", {}, ("GET", "/contracts", None, None)),
    ("get_contract", {"contract_id": CONTRACT}, ("GET", f"/contracts/{CONTRACT}", None, None)),
    ("preview_contract", {"contract_id": CONTRACT}, ("GET", f"/contracts/{CONTRACT}/preview", None, None)),
    ("preview_contract", {"contract_id": CONTRACT, "client_id": CLIENT},
     ("GET", f"/contracts/{CONTRACT}/preview", {"client_id": CLIENT}, None)),
    # The older MSA template tools keep their routes.
    ("list_msa_templates", {}, ("GET", "/msa-templates", None, None)),
    ("get_msa_template", {"filename": "MSA-2026.md"}, ("GET", "/msa-templates/MSA-2026.md", None, None)),
    ("preview_msa_template", {"filename": "MSA-2026.md", "client_id": CLIENT},
     ("GET", "/msa-templates/MSA-2026.md/preview", {"client_id": CLIENT}, None)),
]


def test_contract_tools_proxy_their_routes():
    fake = FakeClient()
    mcp = build_server(fake)
    for name, args, _sent in CASES:
        call(mcp, name, args)
    assert fake.calls == [sent for _name, _args, sent in CASES]


def test_the_contract_tools_only_read():
    names = tool_names(build_server(FakeClient()))
    assert {"list_contracts", "get_contract", "preview_contract"} <= names
    assert not {n for n in names if "contract" in n and n.startswith(("create_", "update_", "delete_", "rename_"))}


@pytest.mark.parametrize("bad", ["../a", "a/b", "x?y=1", ""])
@pytest.mark.parametrize("name", ["get_contract", "preview_contract"])
def test_a_contract_id_is_a_uuid(name, bad):
    fake = FakeClient()
    with pytest.raises(ToolError):
        call(build_server(fake), name, {"contract_id": bad})
    assert fake.calls == []
