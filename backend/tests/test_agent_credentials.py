# ruff: noqa: F401,F811
import time
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from northstar_auth import Principal
from northstar_auth.keys import resolve_key_principal

from app.core import auth
from app.services import agent_credentials as credentials
from tests.settings_fixtures import CLIENT_ORG, http, person


@pytest.fixture
def identity(monkeypatch):
    caller = person("owner", CLIENT_ORG)
    private = Ed25519PrivateKey.generate()
    public = private.public_key()
    config = "test:" + public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    monkeypatch.setattr(auth.get_settings(), "northstar_delegation_verify_keys", config)
    now = int(time.time())
    membership = SimpleNamespace(id=uuid4(), person_id=caller.person.person_id, role="owner")
    claims = {"sub": str(membership.person_id), "org": str(CLIENT_ORG), "mem": str(membership.id), "turn": str(uuid4()),
                  "iat": now, "exp": now+120, "iss": "northstar-tools-bridge", "aud": "northstar-proposer", "scope": ["proposals"]}

    def mint(**values):
        return "nsd_" + jwt.encode({**claims, **values}, private, algorithm="EdDSA", headers={"kid": "test"})

    def active(session, org, **filters):
        return membership if org == CLIENT_ORG else None

    monkeypatch.setattr(auth, "resolve_membership", active)
    monkeypatch.setattr(credentials, "resolve_membership", active)
    return caller, membership, mint, public, now


def test_claims_and_time_limits(identity):
    _, _, mint, public, now = identity
    keys = {"test": public}
    assert credentials.verify_delegated(mint(), keys, now)
    for change in ({"exp": now+121}, {"exp": now}, {"iat": now+12}, {"aud": "different"}, {"iss": "different"},
                   {"scope": ["setup"]}, {"scope": ["proposals", "extra"]}, {"scope": "proposals"},
                   {"scope": [["proposals"]]}, {"mem": "none"}, {"turn": None}, {"iat": True}):
        assert credentials.verify_delegated(mint(**change), keys, now) is None
    assert credentials.verify_delegated(mint(), keys, now+131) is None
    assert credentials.verify_delegated(mint(), {}, now) is None
    assert credentials.verify_delegated(mint(), {"test": Ed25519PrivateKey.generate().public_key()}, now) is None


def test_role_cap_and_binding(identity):
    _, membership, mint, _, _ = identity
    assert credentials.resolve_delegated(mint()).role == "member"
    assert credentials.resolve_delegated(mint(scope=["proposals", "setup"])).role == "owner"
    assert credentials.resolve_delegated(mint(mem=str(uuid4()))) is None
    assert credentials.resolve_delegated(mint(sub=str(uuid4()))) is None
    assert credentials.resolve_delegated(mint(org=str(uuid4()))) is None
    membership.role = "viewer"
    assert credentials.resolve_delegated(mint(scope=["proposals", "setup"])).role == "viewer"


def test_scoped_session_and_settings(http, identity, monkeypatch):
    caller, membership, mint, _, _ = identity

    class Delegation:
        def get_principal(self, request):
            token = request.headers["Authorization"].split()[1]
            checked = credentials.resolve_delegated(token)
            if request.headers.get("x-organization-id"):
                return resolve_key_principal(None, checked, request.headers["x-organization-id"])
            return Principal(person=caller.person, organization_id=checked.organization_id, role=checked.role,
                             organization_slug="client", via="api_key")

        def check_app(self, principal, app):
            assert app == "proposer"

    monkeypatch.setattr(auth, "enabled", lambda: True)
    monkeypatch.setattr(auth, "get_auth", Delegation)
    base = "/api/v1"
    headers = {"Authorization": "Bearer " + mint()}
    details = http.get(base + "/session", headers=headers).json()
    assert details["credential"] == "delegated" and details["scopes"] == ["proposals"]
    assert details["via"] == "api_key" and details["role"] == "member"
    assert http.get(base + "/session", headers={**headers, "X-Organization-Id": str(uuid4())}).status_code == 403
    settings = http.get(base + "/settings", headers=headers).json()
    assert settings["settings"]["internal_pricing"] is None
    assert http.get(base + "/setup/autofill/" + str(uuid4()), headers=headers).status_code == 403
    assert http.get(base + "/setup/prompts", headers=headers).status_code == 200
    data = {**settings["settings"]["identity"], "legal_name": "Test"}
    path = base + "/settings/identity"
    headers["If-Match"] = str(settings["version"])
    assert http.patch(path, headers=headers, json=data).status_code == 403
    headers["Authorization"] = "Bearer " + mint(scope=["proposals", "setup"])
    assert http.patch(path, headers=headers, json=data).status_code == 200
    assert http.get(base + "/api-keys", headers=headers).status_code == 403
    membership.role = "member"
    assert http.patch(path, headers=headers, json=data).status_code == 403
