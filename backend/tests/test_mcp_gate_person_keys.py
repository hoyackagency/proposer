"""The MCP plan gate judges organization keys only (phase 8, plan 05: review M7, D-12, T-08-15, T-08-16).

``mcp_access`` is the plan feature a workspace's own (organization) API keys are sold under. A person-bound key is the
same ``via == "api_key"`` but is an integration key (Updraft, ``scripts/api_key.py --membership``): it acts as its
person and is not "MCP access", so the gate must not run for it, whatever the workspace plan. Sessions were never
gated, and the other plan features (``adversarial_reviews``, ``graphical_covers``) are untouched.

Same stand-in for the sign-in check as tests/test_api_key_routes.py, on SQLite.
"""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from northstar_auth import Person, Principal

from app.core import auth, plan_features
from app.core.config import get_settings
from app.main import app
from tests.settings_fixtures import ACME, CLIENT_ORG
from tests.test_plan_features import COVERS, FOUNDER, NONE, REVIEW, STARTER
from tests.test_review_default import plan_of  # noqa: F401  (fixture: puts every workspace on a plan)

READ = "/api/v1/clients"
BEARER = {"Authorization": "Bearer person-key-stand-in"}


class _Auth:
    def __init__(self, principal: Principal) -> None:
        self.principal = principal

    def get_principal(self, _request) -> Principal:
        return self.principal

    def check_app(self, principal: Principal, app_key: str, *_) -> None:
        pass


@pytest.fixture
def api():
    return TestClient(app)


@pytest.fixture
def sign_in_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    get_auth = auth.get_auth  # a test puts its own in its place; the cache is the real one's
    get_auth.cache_clear()
    yield
    get_auth.cache_clear()


@pytest.fixture
def caller(sign_in_on, monkeypatch):
    """``caller(via="api_key", person=True)`` signs the next requests in as a person-bound key, ``person=False`` as an
    organization key; a person-bound key resolves to a member membership of its workspace."""
    def put(role: str = "member", *, via: str = "api_key", person: bool = False, organization_id=CLIENT_ORG) -> Principal:
        who = Person(person_id=uuid4(), email=None, display_name="Integration", platform_role="user") if person else None
        principal = Principal(person=who, organization_id=organization_id, organization_slug="shop", role=role, via=via)
        monkeypatch.setattr(auth, "get_auth", lambda: _Auth(principal))
        monkeypatch.setattr(auth, "bound_membership", lambda *_: SimpleNamespace(id=uuid4(), role=role))
        return principal

    return put


def _mcp_refusal(response) -> bool:
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else None
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, dict) and detail.get("feature") == plan_features.MCP


# Test 1
@pytest.mark.parametrize("plan", [STARTER, NONE])
def test_an_organization_key_on_a_plan_without_mcp_is_refused(api, caller, plan_of, plan):
    plan_of(**plan)
    caller(person=False)
    refused = api.get(READ)
    assert refused.status_code in (402, 403), refused.text
    assert refused.json()["detail"]["feature"] == "mcp_access"


# Test 2
@pytest.mark.parametrize("status, http, code", [("past_due", 402, "payment_required"),
                                                ("canceled", 403, "feature_not_in_plan"),
                                                (None, 403, "feature_not_in_plan")])
def test_an_organization_key_on_none_or_past_due_is_refused_as_before(api, caller, plan_of, status, http, code):
    plan_of(**NONE, status=status)
    caller(person=False)
    refused = api.get(READ)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (http, code)


def test_an_organization_key_of_a_founder_workspace_is_still_admitted(api, caller, plan_of):
    plan_of(**FOUNDER)
    caller(person=False)
    assert api.get(READ).status_code == 200


# Test 3
@pytest.mark.parametrize("plan, status", [(NONE, None), (NONE, "past_due"), (NONE, "canceled"), (STARTER, None)])
def test_a_person_bound_key_is_not_subject_to_the_mcp_gate_on_any_plan(api, caller, plan_of, monkeypatch, plan, status):
    plan_of(**plan, status=status)
    caller(person=True)
    asked: list[str] = []
    real = plan_features.require
    monkeypatch.setattr(plan_features, "require",
                        lambda organization_id, feature: asked.append(feature) or real(organization_id, feature))
    response = api.get(READ, headers=BEARER)
    assert not _mcp_refusal(response), response.text
    assert response.status_code == 200, response.text  # past the gate, on to the route's own checks
    assert plan_features.MCP not in asked


# Test 4
def test_a_person_bound_key_of_an_internal_workspace_is_unchanged(api, caller, plan_of):
    plan_of(**NONE, status=None)
    caller(person=True, organization_id=ACME)  # ACME is the suite's internal workspace
    assert api.get(READ, headers=BEARER).status_code == 200


# Test 5
@pytest.mark.parametrize("plan", [STARTER, NONE])
def test_a_session_on_a_workspace_without_mcp_is_unchanged(api, caller, plan_of, plan):
    plan_of(**plan)
    caller(via="user")
    assert api.get(READ).status_code == 200


# Test 6
def test_the_other_plan_features_still_refuse_a_workspace_without_them(sign_in_on, plan_of):
    """The change is the one gate condition in require_caller: ``plan_features.require`` itself, and so the review and
    cover gates, are not touched, for the workspace a person-bound key belongs to as for any other."""
    plan_of(**STARTER)
    for feature in (REVIEW, COVERS, plan_features.MCP):
        with pytest.raises(plan_features.FeatureNotInPlan):
            plan_features.require(CLIENT_ORG, feature)
