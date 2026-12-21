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


def test_create_proposal_sends_scope_unchanged() -> None:
    fake = FakeClient()
    scope = "  Build a client portal.\nSingle sign-on, status page.  "
    call(build_server(fake), "create_proposal", {"client_id": "c1", "title": "T", "scope": scope})
    assert fake.calls[-1][3]["scope"] == scope


def test_create_proposal_without_scope_sends_no_scope_key() -> None:
    fake = FakeClient()
    call(build_server(fake), "create_proposal", {"client_id": "c1", "title": "T"})
    assert "scope" not in fake.calls[-1][3]
