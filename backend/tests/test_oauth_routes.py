# ruff: noqa: F401,F811
from base64 import urlsafe_b64encode
from hashlib import sha256
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from northstar_auth import Principal
from northstar_auth.errors import InvalidApiKey

from app.core import auth
from app.services import oauth_server as service
from tests.settings_fixtures import CLIENT_ORG, GLOBEX, http, key, person

BASE = "/api/v1/oauth"
AS = BASE + "/as"
ISSUER = "https://mcp.example.org"
RESOURCE = ISSUER + "/mcp"
REDIRECT = "http://127.0.0.1:8765/cb?existing=1"
CONSENT = "https://app.example.org/proposer/connect"
VERIFIER = "a"*48
CHALLENGE = urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
HEADERS = {"X-Proposer-OAuth-Secret": "test-only", "X-Proposer-OAuth-Issuer": ISSUER, "X-Proposer-OAuth-Consent": CONSENT}


@pytest.fixture
def user(http, monkeypatch):
    principal = person("owner", CLIENT_ORG)
    membership = SimpleNamespace(id=uuid4(), role="owner", person_id=principal.person.person_id)
    actors = {"person": principal, "key": key(organization_id=CLIENT_ORG), "other": person("owner", GLOBEX)}

    class Auth:
        def get_principal(self, request):
            bearer = request.headers.get("authorization", "")
            if not bearer:
                return actors[request.headers.get("actor", "person")]
            resolved = service.resolve_access(bearer.split()[1])
            if not resolved:
                raise InvalidApiKey()
            return Principal(person=principal.person, organization_id=resolved.organization_id,
                             organization_slug="workspace", role=resolved.role, via="api_key")

        def check_app(self, principal, app):
            pass

    def active(session, org, **filters):
        if org == GLOBEX:
            return SimpleNamespace(id=uuid4(), role="owner")
        return membership if membership.role else None

    monkeypatch.setattr(auth, "enabled", lambda: True)
    monkeypatch.setattr(auth, "get_auth", Auth)
    monkeypatch.setattr(auth, "resolve_membership", active)
    monkeypatch.setattr(service, "resolve_membership", active)
    monkeypatch.setattr(auth.get_settings(), "proposer_mcp_oauth_secret", "test-only")
    return membership


def register(http, method="none"):
    response = http.post(AS+"/register", headers=HEADERS, json={"client_name": "Demo", "redirect_uris": [REDIRECT],
                                                               "token_endpoint_auth_method": method})
    assert response.status_code == 201, response.text
    return response.json()


def authorize(http, client, **extra):
    params = {"client_id": client["client_id"], "redirect_uri": REDIRECT, "response_type": "code", "state": "abc",
              "resource": RESOURCE, "scope": "proposals setup", "code_challenge_method": "S256",
              "code_challenge": CHALLENGE, **extra}
    return http.get(AS+"/authorize", headers=HEADERS, params=params, follow_redirects=False)


def request_id(http, client, **extra):
    result = authorize(http, client, **extra)
    assert result.status_code == 302 and result.headers["location"].startswith(CONSENT + "?request=")
    return parse_qs(urlsplit(result.headers["location"]).query)["request"][0]


def decision(http, req, allow=True):
    response = http.post(f"{BASE}/requests/{req}/decision", json={"allow": allow})
    assert response.status_code == 200, response.text
    url = urlsplit(response.json()["redirect_to"])
    query = parse_qs(url.query)
    assert query["state"] == ["abc"] and query["iss"] == [ISSUER] and query["existing"] == ["1"]
    return query


def exchange(http, client, **extra):
    req = request_id(http, client, **extra)
    code = decision(http, req)["code"][0]
    return {"client_id": client["client_id"], "code": code, "grant_type": "authorization_code",
            "resource": RESOURCE, "code_verifier": VERIFIER, "redirect_uri": REDIRECT}


def test_off_by_default(http, monkeypatch):
    monkeypatch.setattr(auth.get_settings(), "proposer_mcp_oauth_secret", "")
    assert http.get(AS+"/metadata", headers=HEADERS).status_code == 404


def test_service_only_and_metadata(http, user):
    assert http.get(AS+"/metadata").status_code == 401
    bad = {**HEADERS, "X-Proposer-OAuth-Secret": "wrong"}
    assert http.get(AS+"/metadata", headers=bad).status_code == 403
    for invalid in ("http://mcp.example.org", "https://user@host", ISSUER+"/mcp", ISSUER+"?x=y"):
        assert http.get(AS+"/metadata", headers={**HEADERS, "X-Proposer-OAuth-Issuer": invalid}).status_code == 400
    body = http.get(AS+"/metadata", headers=HEADERS).json()
    assert body["issuer"] == ISSUER and body["authorization_response_iss_parameter_supported"]
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["token_endpoint_auth_methods_supported"] == ["none", "client_secret_post", "client_secret_basic", "private_key_jwt"]
    assert body["client_id_metadata_document_supported"] is True
    assert body["token_endpoint_auth_signing_alg_values_supported"] == ["RS256", "ES256"]


def test_consent_and_errors(http, user):
    client = register(http)
    assert authorize(http, client, redirect_uri=REDIRECT+"other").status_code == 400
    for change in ({"code_challenge": ""}, {"code_challenge_method": "plain"}, {"resource": CONSENT}, {"scope": "all"}):
        result = authorize(http, client, **change)
        query = parse_qs(urlsplit(result.headers["location"]).query)
        assert query["error"] and query["iss"] == [ISSUER] and query["state"] == ["abc"]
    req = request_id(http, client)
    url = f"{BASE}/requests/{req}"
    info = http.get(url).json()
    assert info["redirect_host"] == "127.0.0.1:8765" and info["client_name"] == "Demo"
    assert info["scopes"] == ["proposals", "setup"] and info["setup_requires_owner"]
    assert http.get(url, headers={"actor": "key"}).status_code == 403
    assert http.post(url+"/decision", headers={"actor": "key"}, json={"allow": True}).status_code == 403
    assert decision(http, req, False)["error"] == ["access_denied"]
    assert http.post(url+"/decision", json={"allow": True}).status_code == 409


@pytest.mark.parametrize("invalid", [
    {"redirect_uris": [REDIRECT]*6}, {"redirect_uris": ["http://other.example"]},
    {"redirect_uris": ["https://example.org/#abc"]}, {"redirect_uris": ["https://valid.example@other.example"]},
    {"redirect_uris": ["http://127.0.0.1\\@evil.test/"]}, {"redirect_uris": [REDIRECT+"&code=bad"]},
    {"client_name": "x"*101}, {"metadata": "x"*16384}, {"token_endpoint_auth_method": "private_key_jwt"},
])
def test_registration_bounds(http, user, invalid):
    response = http.post(AS+"/register", headers=HEADERS, json={"redirect_uris": [REDIRECT], **invalid})
    assert response.status_code == 400 and response.json()["error"] in ("invalid_redirect_uri", "invalid_client_metadata")
