"""Proposal tools are thin proxies: assert the HTTP calls they make."""

from proposer_mcp.server import build_server

from .test_planning_tools import FakeClient, call


def test_create_proposal_omits_unset_pricing_and_msa() -> None:
    fake = FakeClient()
    call(build_server(fake), "create_proposal", {"client_id": "c1", "title": "T"})
    method, path, _params, body = fake.calls[-1]
    assert (method, path) == ("POST", "/proposals")
    assert "pricing_method" not in body and "msa_template" not in body


def test_create_proposal_sends_explicit_msa_none() -> None:
    fake = FakeClient()
    call(build_server(fake), "create_proposal", {"client_id": "c1", "title": "T", "msa_template": "none"})
    assert fake.calls[-1][3]["msa_template"] == "none"
