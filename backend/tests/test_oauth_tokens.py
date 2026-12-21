# ruff: noqa: F401,F811
import base64
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlmodel import select

from app.core import auth
from app.models.oauth import (
    OAuthAuthorizationRequest,
    OAuthClient,
    OAuthCode,
    OAuthToken,
    now,
)
from app.services import oauth_server as service
from tests.settings_fixtures import http
from tests.test_oauth_routes import (
    AS,
    BASE,
    HEADERS,
    ISSUER,
    REDIRECT,
    RESOURCE,
    exchange,
    register,
    request_id,
    user,
)


def issue(http, **scopes):
    params = exchange(http, register(http), **scopes)
    result = http.post(AS+"/token", data=params, headers=HEADERS)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    body = result.json()
    assert body["expires_in"] == 3600 and body["token_type"] == "Bearer"
    assert body["access_token"].startswith("poa_") and len(body["access_token"]) == 44
    assert body["refresh_token"].startswith("por_")
    return params["client_id"], body


def bearer(tokens):
    return {"Authorization": "Bearer " + tokens["access_token"]}


def refresh(client, tokens):
    return {"grant_type": "refresh_token", "resource": RESOURCE,
            "client_id": client, "refresh_token": tokens["refresh_token"]}


@pytest.mark.parametrize("method", ["none", "client_secret_basic", "client_secret_post"])
def test_dcr_authentication_and_single_use(http, user, db_session, method):
    client = register(http, method)
    params = exchange(http, client)
    headers = dict(HEADERS)
    bad = {**params, "client_secret": "incorrect"}
    assert http.post(AS+"/token", data=bad, headers=headers).json()["error"] == "invalid_client"
    if method != "none":
        stored = db_session.get(OAuthClient, client["client_id"])
        assert stored.client_secret_hash != client["client_secret"]
        assert http.post(AS+"/token", data=params, headers=headers).json()["error"] == "invalid_client"
        if method == "client_secret_post":
            params["client_secret"] = client["client_secret"]
        else:
            raw = (params.pop("client_id")+":"+client["client_secret"]).encode()
            headers["Authorization"] = "Basic "+base64.b64encode(raw).decode()
    for change in ({"code_verifier": "wrong"*10}, {"redirect_uri": REDIRECT+"&foo=other"}):
        result = http.post(AS+"/token", data={**params, **change}, headers=headers)
        assert result.json()["error"] == "invalid_grant"
    response = http.post(AS+"/token", data=params, headers=headers)
    assert response.status_code == 200, response.text
    assert http.get("/api/v1/session", headers=bearer(response.json())).status_code == 200
    for row in db_session.exec(select(OAuthToken)):
        assert row.secret_hash not in response.json().values() and len(row.secret_hash) == 64
    assert http.post(AS+"/token", data=params, headers=headers).json()["error"] == "invalid_grant"
    assert http.get("/api/v1/session", headers=bearer(response.json())).status_code == 401


def test_refresh_rotation_and_replay(http, user):
    client, first = issue(http)
    params = refresh(client, first)
    for changes, error in (({"resource": "https://other.example.org/mcp"}, "invalid_target"),
                           ({"scope": "proposals extra"}, "invalid_scope")):
        assert http.post(AS+"/token", data={**params, **changes}, headers=HEADERS).json()["error"] == error
    second = http.post(AS+"/token", data={**params, "scope": "proposals"}, headers=HEADERS).json()
    assert second["scope"] == "proposals" and second["refresh_token"] != first["refresh_token"]
    wider = {**refresh(client, second), "scope": "proposals setup"}
    assert http.post(AS+"/token", data=wider, headers=HEADERS).json()["error"] == "invalid_scope"
    assert http.get("/api/v1/session", headers=bearer(second)).status_code == 200
    assert http.post(AS+"/token", data=params, headers=HEADERS).json()["error"] == "invalid_grant"
    assert http.post(AS+"/token", data=refresh(client, second), headers=HEADERS).json()["error"] == "invalid_grant"
    for pair in (first, second):
        assert http.get("/api/v1/session", headers=bearer(pair)).status_code == 401


def test_api_role_plan_and_membership_rechecked(http, user, monkeypatch):
    client, full = issue(http)
    _, limited = issue(http, scope="proposals")
    headers = bearer(full)
    session = http.get("/api/v1/session", headers=headers).json()
    assert session["credential"] == "oauth" and session["via"] == "api_key"
    assert session["role"] == "owner" and session["scopes"] == ["proposals", "setup"]
    assert http.get(BASE+"/grants", headers=headers).status_code == 403
    assert http.get("/api/v1/api-keys", headers=headers).status_code == 403
    settings = http.get("/api/v1/settings", headers=headers).json()
    data = {**settings["settings"]["identity"], "legal_name": "Test LLC"}
    path = "/api/v1/settings/identity"
    match = {"If-Match": str(settings["version"])}
    assert http.patch(path, headers={**match, **bearer(limited)}, json=data).status_code == 403
    assert http.patch(path, headers={**match, **headers}, json=data).status_code == 200
    user.role = "member"
    assert http.patch(path, headers={**match, **headers}, json=data).status_code == 403
    monkeypatch.setattr(auth, "organization_entitlement", lambda org: SimpleNamespace(key="none", name="", status=None))
    assert http.get("/api/v1/session", headers=headers).status_code == 403
    monkeypatch.setattr(auth, "organization_entitlement", lambda org: SimpleNamespace(key="starter", limit=lambda key: None))
    assert http.get("/api/v1/session", headers=headers).status_code == 200
    user.role = None
    assert http.get("/api/v1/session", headers=headers).status_code == 401
    assert http.post(AS+"/token", data=refresh(client, full), headers=HEADERS).json()["error"] == "invalid_grant"


def test_owner_disconnect_and_rfc7009(http, user):
    for action in ("disconnect", "revoke"):
        client, tokens = issue(http)
        grants = http.get(BASE+"/grants").json()
        assert len(grants) == 1 and grants[0]["client_name"] == "Demo"
        path = BASE+"/grants/"+grants[0]["id"]
        assert http.delete(path, headers={"actor": "other"}).status_code == 404
        assert http.delete(path, headers=bearer(tokens)).status_code == 403
        if action == "disconnect":
            assert http.delete(path).status_code == 204
        else:
            for value in ("unknown", tokens["refresh_token"]):
                assert http.post(AS+"/revoke", headers=HEADERS, data={"client_id": client, "token": value}).status_code == 200
        assert not http.get(BASE+"/grants").json()
        assert http.get("/api/v1/session", headers=bearer(tokens)).status_code == 401
        assert http.post(AS+"/token", data=refresh(client, tokens), headers=HEADERS).json()["error"] == "invalid_grant"


def test_expired_request_expired_code_and_purge(http, user, db_session):
    client = register(http)
    req = request_id(http, client)
    pending = db_session.get(OAuthAuthorizationRequest, UUID(req))
    pending.expires_at = now()-timedelta(seconds=1)
    db_session.commit()
    assert http.get(f"{BASE}/requests/{req}").status_code == 410
    params = exchange(http, client)
    code = db_session.exec(select(OAuthCode)).one()
    code.expires_at = now()-timedelta(seconds=1)
    db_session.commit()
    assert http.post(AS+"/token", headers=HEADERS, data=params).json()["error"] == "invalid_grant"
    unused = db_session.get(OAuthClient, register(http)["client_id"])
    unused.created_at = now()-timedelta(days=31)
    db_session.commit()
    assert service.purge_unused_clients(db_session) == 1


def test_access_revocation_is_limited_to_that_token(http, user):
    client, tokens = issue(http)
    data = {"client_id": client, "token": tokens["access_token"]}
    for _ in range(2):
        assert http.post(AS + "/revoke", headers=HEADERS, data=data).status_code == 200
    assert http.get("/api/v1/session", headers=bearer(tokens)).status_code == 401
    assert http.post(AS + "/token", headers=HEADERS, data=refresh(client, tokens)).status_code == 200


def test_unredeemed_consent_is_not_connected_and_expired_code_allows_cleanup(http, user, db_session):
    client = register(http)
    exchange(http, client)
    assert http.get(BASE + "/grants").json() == []
    row = db_session.get(OAuthClient, client["client_id"])
    row.last_used_at = now() - timedelta(days=31)
    db_session.commit()
    assert service.purge_unused_clients(db_session) == 0
    code = db_session.exec(select(OAuthCode)).one()
    code.expires_at = now() - timedelta(seconds=1)
    db_session.commit()
    assert http.get(BASE + "/grants").json() == []
    assert service.purge_unused_clients(db_session) == 1


def test_connection_remains_until_last_token_expires(http, user, db_session):
    client, _ = issue(http)
    row = db_session.get(OAuthClient, client)
    row.last_used_at = now() - timedelta(days=31)
    for kind in ("access", "refresh"):
        token = db_session.exec(select(OAuthToken).where(OAuthToken.kind == kind)).one()
        token.expires_at = now() - timedelta(seconds=1)
        db_session.commit()
        assert len(http.get(BASE + "/grants").json()) == int(kind == "access")
        assert service.purge_unused_clients(db_session) == int(kind == "refresh")
