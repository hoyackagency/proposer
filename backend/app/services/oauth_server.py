"""MCP OAuth server. The authenticated gateway supplies the public issuer, never the request Host."""
import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, timedelta
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit

from fastapi import HTTPException
from northstar_auth import ResolvedKey
from sqlalchemy import delete, func, update
from sqlmodel import Session, select

from app.core import db
from app.core.config import get_settings
from app.models.oauth import (
    OAuthAuthorizationRequest,
    OAuthClient,
    OAuthCode,
    OAuthGrant,
    OAuthToken,
    now,
)
from app.services import agent_credentials, client_metadata
from app.services.api_credentials import resolve_membership

ACCESS_PREFIX = "poa_"
SCOPES = ["proposals", "setup"]
METHODS = ["none", "client_secret_post", "client_secret_basic"]
GRANTS = ["authorization_code", "refresh_token"]


class Problem(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _expired(when):
    return (when if when.tzinfo else when.replace(tzinfo=UTC)) <= now()


def _valid_url(value, *, loopback=False, origin=False):
    """RFC 8252 permits HTTP only for literal loopback addresses. Never dereference client URLs."""
    if (not isinstance(value, str) or not value.isascii() or len(value) > 2048
            or any(c in value for c in ("#", "\\", "*")) or re.search(r"[\s\x00-\x1f\x7f]", value)):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
        if not host or url.username is not None or "%" in url.netloc or url.port == 0 or url.netloc.endswith(":"):
            return False
        if origin and (value != f"https://{url.netloc}" or url.hostname != url.hostname.lower()):
            return False
        if url.scheme == "http" and loopback:
            return ipaddress.ip_address(host).is_loopback
        if ":" in host:
            ipaddress.IPv6Address(host)
        elif not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")):
            return False
        return url.scheme == "https"
    except ValueError:
        return False


@dataclass(frozen=True)
class Server:
    issuer: str
    consent: str

    @property
    def resource(self):
        return self.issuer + "/mcp"

    def metadata(self):
        return {"issuer": self.issuer, "authorization_endpoint": self.issuer + "/authorize",
                    "token_endpoint": self.issuer + "/token", "registration_endpoint": self.issuer + "/register",
                    "revocation_endpoint": self.issuer + "/revoke", "response_types_supported": ["code"],
                    "grant_types_supported": GRANTS, "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": [*METHODS, "private_key_jwt"],
                    "revocation_endpoint_auth_methods_supported": [*METHODS, "private_key_jwt"],
                    "client_id_metadata_document_supported": True,
                    "token_endpoint_auth_signing_alg_values_supported": list(client_metadata.ALGS),
                    "scopes_supported": SCOPES, "authorization_response_iss_parameter_supported": True}

    def resource_matches(self, params):
        return params.get("resource") in (self.resource, self.issuer)


def server(headers):
    settings = get_settings()
    secret = settings.proposer_mcp_oauth_secret
    if not secret:
        raise HTTPException(404)
    presented = headers.get("x-proposer-oauth-secret")
    if not presented:
        raise HTTPException(401)
    if not hmac.compare_digest(secret.encode(), presented.encode()):
        raise HTTPException(403)
    issuer = headers.get("x-proposer-oauth-issuer")
    consent = settings.proposer_oauth_consent_url or headers.get("x-proposer-oauth-consent")
    if (not _valid_url(issuer, origin=True) or not _valid_url(consent) or "?" in consent
            or settings.proposer_oauth_issuer and issuer != settings.proposer_oauth_issuer):
        raise HTTPException(400, "Invalid OAuth configuration")
    return Server(issuer, consent)


def _strings(values, allowed):
    return (isinstance(values, list) and bool(values) and all(isinstance(x, str) and x in allowed for x in values)
            and len(set(values)) == len(values))


def register(session, server, params):
    """RFC 7591 registration of bounded public and secret-authenticated clients."""
    redirects = params.get("redirect_uris")
    if (not isinstance(redirects, list) or not 1 <= len(redirects) <= 5
            or any(not _valid_url(url, loopback=True) or any(
                name in {"code", "error", "state", "iss"} for name, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)
            ) for url in redirects) or len(set(redirects)) != len(redirects)):
        raise Problem("invalid_redirect_uri")
    name = params.get("client_name", urlsplit(redirects[0]).netloc)
    method = params.get("token_endpoint_auth_method", "client_secret_basic")
    uri = params.get("client_uri")
    grants = params.get("grant_types", GRANTS)
    if (not isinstance(name, str) or not name.strip() or len(name) > 100 or not name.isprintable()
            or method not in METHODS or uri is not None and not _valid_url(uri)
            or not _strings(grants, GRANTS) or "authorization_code" not in grants
            or params.get("response_types", ["code"]) != ["code"]):
        raise Problem("invalid_client_metadata")
    secret = None if method == "none" else secrets.token_urlsafe(32)
    client = OAuthClient(client_id=secrets.token_urlsafe(24), issuer=server.issuer, name=name.strip(), uri=uri,
                         redirect_uris=redirects, token_endpoint_auth_method=method, grant_types=grants,
                         client_secret_hash=_digest(secret) if secret else None)
    result = {"client_id": client.client_id, "client_id_issued_at": int(now().timestamp()), "client_name": client.name,
                  "token_endpoint_auth_method": method, "grant_types": grants, "response_types": ["code"], "redirect_uris": redirects}
    if secret:
        result.update(client_secret=secret, client_secret_expires_at=0)
    session.add(client)
    session.commit()
    return result


def _client(session, server, client_id, redirect_uri=None):
    if isinstance(client_id, str) and client_id.startswith("https://"):
        try:
            return client_metadata.resolve_client(session, server.issuer, client_id, redirect_uri)
        except ValueError:
            raise Problem("invalid_client") from None
    client = session.get(OAuthClient, client_id) if client_id else None
    if not client or client.issuer != server.issuer:
        raise Problem("invalid_client")
    return client


def _redirect(uri, issuer, state, **result):
    # RFC 9207 requires the exact issuer on both success and error.
    result["iss"] = issuer
    if state is not None:
        result["state"] = state
    return uri + ("&" if "?" in uri else "?") + urlencode(result)


def _scopes(raw, allowed):
    requested = raw.split() if raw else allowed
    if not _strings(requested, allowed) or "proposals" not in requested:
        raise Problem("invalid_scope")
    return [scope for scope in allowed if scope in requested]


def authorize(session, server, params):
    client = _client(session, server, params.get("client_id"), params.get("redirect_uri"))
    redirect = params.get("redirect_uri")
    # Exact registration match, before redirecting any error (RFC 9700 section 2.1).
    if redirect not in client.redirect_uris:
        raise Problem("invalid_request")
    state = params.get("state")
    challenge = params.get("code_challenge", "")
    try:
        if params.get("response_type") != "code":
            raise Problem("unsupported_response_type")
        if params.get("code_challenge_method") != "S256" or not re.fullmatch("[a-zA-Z0-9_-]{43}", challenge):
            raise Problem("invalid_request")
        if not server.resource_matches(params):
            raise Problem("invalid_target")
        scopes = _scopes(params.get("scope"), SCOPES)
    except Problem as error:
        return _redirect(redirect, server.issuer, state, error=error.code)
    req = OAuthAuthorizationRequest(client_id=client.client_id, redirect_uri=redirect, state=state, scopes=scopes,
                                    code_challenge=challenge, issuer=server.issuer, resource=server.resource,
                                    expires_at=now() + timedelta(minutes=10))
    session.add(req)
    client.last_used_at = now()
    location = server.consent + "?request=" + str(req.id)
    session.commit()
    return location


def pending(session, request_id):
    row = session.get(OAuthAuthorizationRequest, request_id)
    if row is None:
        raise HTTPException(404, "Connection request not found.")
    if row.decided_at:
        raise HTTPException(409, "This connection request was already answered.")
    if _expired(row.expires_at):
        raise HTTPException(410, "This connection request expired.")
    return row


def decide(session, req, principal, membership, role, allow):
    # One browser tab can decide the request, even under concurrent clicks.
    decided = session.execute(update(OAuthAuthorizationRequest).where(
        OAuthAuthorizationRequest.id == req.id, OAuthAuthorizationRequest.decided_at.is_(None),
        OAuthAuthorizationRequest.expires_at > now()).values(decided_at=now()).execution_options(synchronize_session=False))
    if not decided.rowcount:
        raise HTTPException(409, "This connection request was already answered.")
    if allow:
        scopes = req.scopes if role == "owner" and principal.role == "owner" else ["proposals"]
        grant = OAuthGrant(organization_id=principal.organization_id, membership_id=membership,
                           person_id=principal.person.person_id, person_name=principal.person.display_name or "",
                           client_id=req.client_id, resource=req.resource, scopes=scopes)
        session.add(grant)
        session.flush()
        code = secrets.token_urlsafe(32)
        session.add(OAuthCode(code_hash=_digest(code), organization_id=grant.organization_id, grant_id=grant.id,
                              request_id=req.id, redirect_uri=req.redirect_uri, code_challenge=req.code_challenge,
                              expires_at=now() + timedelta(seconds=60)))
        result = {"code": code}
    else:
        result = {"error": "access_denied"}
    location = _redirect(req.redirect_uri, req.issuer, req.state, **result)
    session.commit()
    return location


def _authenticate(session, server, params, authorization):
    """RFC 6749 section 2.3.1. Reject mixed authentication methods."""
    client_id = params.get("client_id")
    secret = params.get("client_secret")
    method = "client_secret_post" if secret is not None else "none"
    if "client_assertion" in params or "client_assertion_type" in params:
        if authorization is not None or secret is not None:
            raise Problem("invalid_client")
        client = _client(session, server, client_id)
        if client.kind != "cimd":
            raise Problem("invalid_client")
        try:
            client_metadata.verify_assertion(session, client, params)
        except ValueError:
            raise Problem("invalid_client") from None
        return client
    if authorization is not None:
        scheme, _, encoded = authorization.partition(" ")
        if scheme.lower() != "basic" or secret is not None:
            raise Problem("invalid_client", 401)
        try:
            raw = base64.b64decode(encoded, validate=True).decode("ascii")
            identity, secret = map(unquote_plus, raw.split(":", 1))
        except ValueError:
            raise Problem("invalid_client", 401) from None
        if client_id is not None and client_id != identity:
            raise Problem("invalid_client", 401)
        client_id, method = identity, "client_secret_basic"
    try:
        client = _client(session, server, client_id)
    except Problem:
        raise Problem("invalid_client", 401 if authorization else 400) from None
    if client.kind == "cimd":
        if method == "none" and "none" in client.cached_metadata["methods"]:
            return client
        raise Problem("invalid_client")
    if (method != client.token_endpoint_auth_method or secret is not None
            and not hmac.compare_digest(_digest(secret), client.client_secret_hash or "")):
        raise Problem("invalid_client", 401 if authorization else 400)
    return client


def _revoke(session, grant):
    grant.revoked_at = now()
    session.execute(update(OAuthToken).where(
        OAuthToken.organization_id == grant.organization_id, OAuthToken.grant_id == grant.id,
        OAuthToken.revoked_at.is_(None)).values(revoked_at=grant.revoked_at))


def _grant(session, org, grant_id):
    return session.exec(select(OAuthGrant).where(
        OAuthGrant.organization_id == org, OAuthGrant.id == grant_id).with_for_update()).first()


def _lookup(session, value, kind):
    # Opaque credentials carry no trustable tenant claim. Resolve the digest to its owning
    # workspace first, then use that explicit workspace on all reads, locks and writes.
    if kind == "code":
        return session.exec(select(OAuthCode.organization_id, OAuthCode.grant_id).where(
            OAuthCode.code_hash == _digest(value))).first()
    return session.exec(select(OAuthToken.organization_id, OAuthToken.grant_id).where(
        OAuthToken.kind == kind, OAuthToken.lookup_prefix == value[:20], OAuthToken.secret_hash == _digest(value))).first()


def _token(session, value, grant):
    return session.exec(select(OAuthToken).where(OAuthToken.organization_id == grant.organization_id,
        OAuthToken.grant_id == grant.id, OAuthToken.secret_hash == _digest(value))).first()


def _active(session, grant):
    member = resolve_membership(session, grant.organization_id, membership_id=grant.membership_id)
    if member and member.id == grant.membership_id and member.person_id == grant.person_id and member.role in (
        "viewer", "member", "owner"
    ):
        return member
    return None


def _issue(session, grant, client, old=None):
    access = ACCESS_PREFIX + secrets.token_urlsafe(30)
    result = {"access_token": access, "token_type": "Bearer", "expires_in": 3600, "scope": " ".join(grant.scopes)}
    session.add(OAuthToken(organization_id=grant.organization_id, grant_id=grant.id, kind="access",
                           lookup_prefix=access[:20], secret_hash=_digest(access), expires_at=now()+timedelta(hours=1)))
    if "refresh_token" in client.grant_types:
        refresh = "por_" + secrets.token_urlsafe(30)
        token = OAuthToken(organization_id=grant.organization_id, grant_id=grant.id, kind="refresh",
                           lookup_prefix=refresh[:20], secret_hash=_digest(refresh), expires_at=now()+timedelta(days=30))
        session.add(token)
        if old:
            old.replaced_by = token.id
        result["refresh_token"] = refresh
    client.last_used_at = grant.last_used_at = now()
    session.commit()
    return result


def token(session, server, params, authorization):
    client = _authenticate(session, server, params, authorization)
    flow = params.get("grant_type")
    if flow not in client.grant_types:
        raise Problem("unsupported_grant_type")
    if not server.resource_matches(params):
        raise Problem("invalid_target")
    is_code = flow == "authorization_code"
    value = params.get("code" if is_code else "refresh_token", "")
    owner = _lookup(session, value, "code" if is_code else "refresh")
    grant = _grant(session, *owner) if owner else None
    if (not grant or grant.revoked_at or grant.client_id != client.client_id
            or grant.resource != server.resource or not _active(session, grant)):
        raise Problem("invalid_grant")
    if is_code:
        code = session.exec(select(OAuthCode).where(
            OAuthCode.organization_id == grant.organization_id, OAuthCode.code_hash == _digest(value))).one()
        verifier = params.get("code_verifier", "")
        if (code.redirect_uri != params.get("redirect_uri") or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
                or _expired(code.expires_at)):
            raise Problem("invalid_grant")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        if not hmac.compare_digest(challenge, code.code_challenge):
            raise Problem("invalid_grant")
        changed = session.execute(update(OAuthCode).where(
            OAuthCode.organization_id == grant.organization_id, OAuthCode.code_hash == code.code_hash,
            OAuthCode.used_at.is_(None)).values(used_at=now()))
        old = None
    else:
        old = _token(session, value, grant)
        if not old or _expired(old.expires_at):
            raise Problem("invalid_grant")
        changed = session.execute(update(OAuthToken).where(
            OAuthToken.organization_id == grant.organization_id, OAuthToken.id == old.id,
            OAuthToken.revoked_at.is_(None)).values(revoked_at=now()))
    if not changed.rowcount:
        # RFC 9700 section 4.14. A replay invalidates the entire family, including the replacement.
        _revoke(session, grant)
        session.commit()
        raise Problem("invalid_grant")
    if not is_code:
        grant.scopes = _scopes(params.get("scope"), grant.scopes)
    return _issue(session, grant, client, old)


def revoke_token(session, server, params, authorization):
    client = _authenticate(session, server, params, authorization)
    value = params.get("token", "")
    if not value:
        raise Problem("invalid_request")
    owner = _lookup(session, value, "access" if value.startswith(ACCESS_PREFIX) else "refresh")
    grant = _grant(session, *owner) if owner else None
    if grant and grant.resource == server.resource and grant.client_id == client.client_id and not grant.revoked_at:
        if value.startswith(ACCESS_PREFIX):
            # Revoking this access token leaves the client's independent refresh capability intact.
            entry = _token(session, value, grant)
            if entry is not None and not entry.revoked_at:
                entry.revoked_at = now()
        else:
            _revoke(session, grant)
        session.commit()


def resolve_access(bearer):
    settings = get_settings()
    if not settings.proposer_mcp_oauth_secret or not re.fullmatch(r"poa_[a-zA-Z0-9_-]{40}", bearer):
        return None
    with Session(db.engine) as session:
        owner = _lookup(session, bearer, "access")
        grant = _grant(session, *owner) if owner else None
        if not grant or grant.revoked_at:
            return None
        client = session.get(OAuthClient, grant.client_id)
        if (not client or grant.resource != client.issuer + "/mcp"
                or settings.proposer_oauth_issuer and client.issuer != settings.proposer_oauth_issuer):
            return None
        token_row = _token(session, bearer, grant)
        if not token_row or token_row.revoked_at or _expired(token_row.expires_at):
            return None
        member = _active(session, grant)
        if not member:
            return None
        role = "member" if member.role == "owner" and "setup" not in grant.scopes else member.role
        claims = agent_credentials.Claims(grant.person_id, grant.organization_id, grant.membership_id,
                                          grant.id, tuple(grant.scopes), kind="oauth")
        grant.last_used_at = now()
        session.commit()
    agent_credentials.record_claims(claims)
    return ResolvedKey(organization_id=claims.organization, person_id=claims.person, role=role)


def _has_live_token(at):
    # A refresh token keeps a connection usable after the access token expires.
    return select(OAuthToken.id).where(
        OAuthToken.organization_id == OAuthGrant.organization_id, OAuthToken.grant_id == OAuthGrant.id,
        OAuthToken.expires_at > at, OAuthToken.revoked_at.is_(None), OAuthToken.replaced_by.is_(None),
    ).exists()


def list_grants(session, org, person, owner):
    query = select(OAuthGrant, OAuthClient.name).join(OAuthClient).where(
        OAuthGrant.organization_id == org, OAuthGrant.revoked_at.is_(None), _has_live_token(now()))
    if not owner:
        query = query.where(OAuthGrant.person_id == person)
    return session.exec(query.order_by(OAuthGrant.created_at.desc())).all()


def revoke_grant(session, org, person, owner, grant_id):
    grant = _grant(session, org, grant_id)
    if not grant or not owner and person != grant.person_id:
        raise HTTPException(404, "Connection not found.")
    _revoke(session, grant)
    session.commit()


def purge_unused_clients(session):
    at = now()
    cutoff = at - timedelta(days=30)
    # Pending approvals are not connected apps. Preserve the client while its
    # code can still be exchanged, even before the first token is issued.
    pending = select(OAuthCode.code_hash).where(
        OAuthCode.organization_id == OAuthGrant.organization_id, OAuthCode.grant_id == OAuthGrant.id,
        OAuthCode.used_at.is_(None), OAuthCode.expires_at > at,
    ).exists()
    active = select(OAuthGrant.client_id).where(
        OAuthGrant.revoked_at.is_(None), _has_live_token(at) | pending)
    return session.execute(delete(OAuthClient).where(
        OAuthClient.kind == "dcr", func.coalesce(OAuthClient.last_used_at, OAuthClient.created_at) < cutoff,
        OAuthClient.client_id.not_in(active)).execution_options(synchronize_session=False)).rowcount
