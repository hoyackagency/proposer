"""The planning-scope calculator prices with Hoyack's calibrated planning hours, so only the internal organization may
use it: its API routes, and a planning engagement on the writer, refuse a client organization (403). A client
organization's evidence notice does not name Hoyack."""

from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from northstar_auth import Principal

from app.api.routes.agents import _refuse_planning_for_client
from app.core import auth
from app.core.config import get_settings
from app.main import app
from app.models import Proposal
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services.proposal_definition import EVIDENCE_PREAMBLE, NEUTRAL_EVIDENCE_PREAMBLE, evidence_preamble
from tests.settings_fixtures import ACME, CLIENT_ORG

PLANNING_ROUTES = [
    ("GET", "/api/v1/pricing/planning/catalog", None),
    ("POST", "/api/v1/pricing/planning/quote", {"scope": {}, "billing_rate": 200}),
    ("POST", f"/api/v1/proposals/{uuid4()}/pricing/planning", {"scope": {}}),
]


class _Key:
    """A machine key of the given organization: no person, so no membership lookup."""

    def __init__(self, organization_id) -> None:
        self.principal = Principal(person=None, organization_id=organization_id, organization_slug="org", role="member",
                                   via="api_key")

    def get_principal(self, _request) -> Principal:
        return self.principal

    def check_app(self, principal: Principal, app_key: str) -> None:
        pass


@pytest.fixture
def signed_in_as(monkeypatch):
    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")

    def sign_in(organization_id) -> TestClient:
        key = _Key(organization_id)
        monkeypatch.setattr(auth, "get_auth", lambda: key)
        return TestClient(app)

    return sign_in


@pytest.mark.parametrize(("method", "path", "body"), PLANNING_ROUTES)
def test_a_client_organization_is_refused_the_planning_calculator(signed_in_as, method, path, body):
    refused = signed_in_as(CLIENT_ORG).request(method, path, json=body)
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "insufficient_role"
    assert refused.json()["detail"] == auth.PLANNING_CALCULATOR_REFUSAL


@pytest.mark.parametrize(("method", "path", "body"), PLANNING_ROUTES)
def test_the_internal_organization_reaches_the_planning_calculator(signed_in_as, method, path, body):
    # Past the gate: the catalog answers, the empty scope fails validation, the unknown proposal is not found.
    assert signed_in_as(ACME).request(method, path, json=body).status_code != 403


def test_a_client_organization_keeps_its_other_pricing_routes(signed_in_as):
    assert signed_in_as(CLIENT_ORG).get(f"/api/v1/proposals/{uuid4()}/pricing").status_code == 200


def test_the_writer_refuses_a_planning_engagement_for_a_client_organization(monkeypatch):
    monkeypatch.setattr(auth, "enabled", lambda: True)
    planning = ProposalWriterRequest(engagement_kind="greenfield")
    with pytest.raises(HTTPException) as refused:
        _refuse_planning_for_client(Proposal(title="C", organization_id=CLIENT_ORG), planning)
    assert refused.value.status_code == 403 and refused.value.detail == auth.PLANNING_CALCULATOR_REFUSAL
    # A client organization's ordinary write, and the internal organization's planning write, go ahead.
    _refuse_planning_for_client(Proposal(title="C", organization_id=CLIENT_ORG), ProposalWriterRequest())
    _refuse_planning_for_client(Proposal(title="C", organization_id=CLIENT_ORG), None)
    _refuse_planning_for_client(Proposal(title="H", organization_id=ACME), planning)


def test_with_sign_in_off_the_writer_allows_a_planning_engagement():
    _refuse_planning_for_client(Proposal(title="P", organization_id=CLIENT_ORG), ProposalWriterRequest(engagement_kind="audit"))


def test_a_client_organizations_evidence_notice_does_not_name_hoyack(monkeypatch):
    monkeypatch.setattr(auth, "enabled", lambda: True)
    assert evidence_preamble(Proposal(title="C", organization_id=CLIENT_ORG)) == NEUTRAL_EVIDENCE_PREAMBLE
    assert "Hoyack" not in NEUTRAL_EVIDENCE_PREAMBLE
    assert evidence_preamble(Proposal(title="H", organization_id=ACME)) == EVIDENCE_PREAMBLE
    assert evidence_preamble(Proposal(title="P")) == EVIDENCE_PREAMBLE  # sign-in off: no organization
