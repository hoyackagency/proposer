"""OAuth client metadata and assertion verification, fetched through the pinned setup reader."""
import hashlib
import json
from datetime import UTC, timedelta
from time import monotonic
from urllib.parse import urlsplit

import jwt
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from app.models.oauth import OAuthAssertionJti, OAuthClient, now
from app.services.setup_fill import fetch

ASSERTION = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
ALGS = ("RS256", "ES256")


def _url(url):
    if not isinstance(url, str) or not url.startswith("https://") or "#" in url or not url.isascii():
        raise ValueError
    parsed = fetch.normalize_url(url)
    if parsed.port not in (443, None) or urlsplit(url).port not in (443, None) or str(parsed) != url:
        raise ValueError
    return url


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def fetch_document(url):
    deadline = monotonic() + 5
    checked = fetch.check_url(_url(url), deadline)
    asset = fetch.fetch_page(checked, deadline, resource="metadata")
    try:
        data = json.loads(asset.content.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(data, dict) or "\\u0000" in json.dumps(data, allow_nan=False):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError from None
    return data


def validate_document(url, doc):
    from app.services.oauth_server import _valid_url

    if not isinstance(doc, dict) or doc.get("client_id") != _url(url):
        raise ValueError
    name = doc.get("client_name")
    uris = doc.get("redirect_uris")
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 100 or not name.isprintable()
            or not isinstance(uris, list) or not 1 <= len(uris) <= 10
            or not all(_valid_url(uri, loopback=True) for uri in uris)):
        raise ValueError
    if doc.get("client_uri") and not _valid_url(doc["client_uri"]):
        raise ValueError
    auth = doc.get("token_endpoint_auth_method", "none")
    supported = doc.get("token_endpoint_auth_methods_supported", [auth])
    if (not isinstance(supported, list) or auth not in supported
            or not all(method in ("none", "private_key_jwt") for method in supported)):
        raise ValueError
    if "private_key_jwt" in supported:
        _url(doc.get("jwks_uri"))
        if doc.get("token_endpoint_auth_signing_alg", "RS256") not in ALGS:
            raise ValueError
    grants = doc.get("grant_types", ["authorization_code"])
    if not isinstance(grants, list) or "authorization_code" not in grants:
        raise ValueError
    return {"name": name, "uri": doc.get("client_uri") or None, "redirect_uris": uris,
            "token_endpoint_auth_method": auth, "jwks_uri": doc.get("jwks_uri") if "private_key_jwt" in supported else None,
            "grant_types": [kind for kind in ("authorization_code", "refresh_token") if kind in grants],
            "cached_metadata": {"methods": supported, "alg": doc.get("token_endpoint_auth_signing_alg")}}


def resolve_client(session, issuer, client_id, redirect_uri=None):
    _url(client_id)
    row = session.get(OAuthClient, client_id)
    if row and (row.kind != "cimd" or row.issuer != issuer):
        raise ValueError
    if not row and not redirect_uri:
        raise ValueError
    age = (now() - row.fetched_at.replace(tzinfo=UTC)) if row and row.fetched_at else timedelta.max
    if age >= timedelta(days=1) or (redirect_uri and redirect_uri not in row.redirect_uris and age >= timedelta(minutes=1)):
        fields = validate_document(client_id, fetch_document(client_id))
        if not row:
            row = OAuthClient(client_id=client_id, issuer=issuer, kind="cimd")
        for key, value in fields.items():
            setattr(row, key, value)
        row.fetched_at = now()
        session.add(row)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            raise ValueError from None
    if redirect_uri and redirect_uri not in row.redirect_uris:
        raise ValueError
    return row


def _cached_keys(client, algorithm):
    cache = client.cached_metadata
    if ("private_key_jwt" not in cache["methods"] or not client.jwks_uri
            or (cache.get("alg") and cache["alg"] != algorithm)):
        raise ValueError
    return cache.get("keys", []) if now().timestamp() - cache.get("checked_at", 0) < 86400 else []


def _refresh_keys(session, client, kid, algorithm):
    # Recheck under the row lock. Reserve one fetch per client across processes, even if
    # the network or validation fails. Release the database lock before making the request.
    session.refresh(client, with_for_update=True)
    current = _cached_keys(client, algorithm)
    if any(key.get("kid") == kid for key in current):
        return current
    cache = client.cached_metadata
    started = now().timestamp()
    if started < cache.get("jwks_retry_after", 0):
        raise ValueError
    uri = client.jwks_uri
    reservation = {**cache, "jwks_retry_after": started + 60}
    client.cached_metadata = reservation
    session.commit()

    keys = fetch_document(uri).get("keys")
    if (not isinstance(keys, list) or not 1 <= len(keys) <= 32 or not all(isinstance(k, dict) for k in keys)
            or any(any(part in key for part in ("d", "p", "q", "k")) for key in keys)):
        raise ValueError
    session.refresh(client, with_for_update=True)
    if client.jwks_uri != uri or client.cached_metadata != reservation:
        # A new client document or a later fetch superseded this request.
        raise ValueError
    updated = {**reservation, "keys": keys, "checked_at": now().timestamp()}
    if not current and any(key.get("kid") == kid for key in keys):
        # A normal initial load or TTL renewal does not use up the first rotation refresh.
        del updated["jwks_retry_after"]
    client.cached_metadata = updated
    session.commit()
    return keys


def _key(session, client, kid, algorithm):
    keys = _cached_keys(client, algorithm)
    if not any(key.get("kid") == kid for key in keys):
        keys = _refresh_keys(session, client, kid, algorithm)
    matches = [key for key in keys if key.get("kid") == kid]
    if len(matches) != 1:
        raise ValueError
    record = matches[0]
    if (record.get("use", "sig") != "sig" or record.get("alg", algorithm) != algorithm
            or record.get("key_ops", ["verify"]) != ["verify"]):
        raise ValueError
    if algorithm == "ES256":
        if record.get("kty") != "EC" or record.get("crv") != "P-256":
            raise ValueError
    elif record.get("kty") != "RSA":
        raise ValueError
    key = jwt.PyJWK.from_dict(record, algorithm=algorithm).key
    if algorithm == "RS256" and not 2048 <= key.key_size <= 8192:
        raise ValueError
    return key


def verify_assertion(session, client, params):
    """RFC 7523. Consume a successful assertion before processing the token grant."""
    if params.get("client_assertion_type") != ASSERTION:
        raise ValueError
    token = params.get("client_assertion")
    if not token or len(token) > 8192:
        raise ValueError
    try:
        header = jwt.get_unverified_header(token)
        kid, alg = header["kid"], header["alg"]
        if not isinstance(kid, str) or not kid or alg not in ALGS or header.get("crit"):
            raise ValueError
        claims = jwt.decode(token, _key(session, client, kid, alg), algorithms=[alg],
                            audience=client.issuer + "/token", issuer=client.client_id, leeway=30,
                            options={"require": ["iss", "sub", "aud", "jti", "exp"], "strict_aud": True})
        jti = claims["jti"]
        if (claims["sub"] != client.client_id or not isinstance(jti, str) or not 1 <= len(jti) <= 256
                or type(claims["exp"]) is not int or claims["exp"] > now().timestamp() + 300):
            raise ValueError
        session.execute(delete(OAuthAssertionJti).where(OAuthAssertionJti.expires_at < now()))
        # Retain through the clock-skew window as well.
        session.add(OAuthAssertionJti(client_id=client.client_id, jti_hash=hashlib.sha256(jti.encode()).hexdigest(),
                                      expires_at=now() + timedelta(seconds=331)))
        session.commit()
    except (jwt.PyJWTError, KeyError, TypeError, IntegrityError, OverflowError, RecursionError):
        session.rollback()
        raise ValueError from None
