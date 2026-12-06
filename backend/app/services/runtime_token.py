"""Short Ed25519 tokens for the runtime gateway (staging plan 4; the contract is in the staging index).

Every Hermes call in runtime-gateway mode carries `Authorization: Bearer <jwt>` to `<RUNTIME_GATEWAY_URL>/r/<id>/...`.
Header {"alg": "EdDSA", "kid": RUNTIME_SIGNING_KID}; claims iss, aud, sub (the runtime's membership id), scope, iat and
exp, five minutes apart. The gateway answers 401 for a bad token, 403 when `sub` is not the path's id.
"""
import threading
import time
from functools import lru_cache
from uuid import UUID

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.config import get_settings

ISSUER = "northstar-proposer"
AUDIENCE = "northstar-runtime"
SCOPE = "proposer"
TTL_SECONDS = 300
REFRESH_MARGIN_SECONDS = 60

_lock = threading.Lock()
_tokens: dict[UUID, tuple[str, int]] = {}


@lru_cache(maxsize=1)
def load_signing_key() -> Ed25519PrivateKey:
    pem = get_settings().runtime_signing_key
    try:
        key = serialization.load_pem_private_key((pem or "").encode(), password=None)
    except (ValueError, TypeError):
        key = None
    if not isinstance(key, Ed25519PrivateKey):
        raise RuntimeError("RUNTIME_SIGNING_KEY must be an Ed25519 private key (PEM)")
    return key


def check_configuration() -> None:
    """At start-up: a gateway deployment with a key that does not load stops here, not on its first Hermes call."""
    if get_settings().runtime_gateway_url:
        load_signing_key()


def mint(runtime_id: UUID, *, now: int | None = None) -> str:
    issued = int(time.time()) if now is None else now
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": str(runtime_id), "scope": SCOPE,
              "iat": issued, "exp": issued + TTL_SECONDS}
    return jwt.encode(claims, load_signing_key(), algorithm="EdDSA",
                      headers={"kid": get_settings().runtime_signing_kid, "typ": None})


def token_for(runtime_id: UUID) -> str:
    """A token for the runtime, reused while it has more than REFRESH_MARGIN_SECONDS left."""
    now = int(time.time())
    with _lock:
        cached = _tokens.get(runtime_id)
        if cached is not None and cached[1] - now > REFRESH_MARGIN_SECONDS:
            return cached[0]
        token = mint(runtime_id, now=now)
        _tokens[runtime_id] = (token, now + TTL_SECONDS)
        return token


def reset() -> None:
    """Forget the key and every cached token (tests; a key rotation restarts the service)."""
    with _lock:
        _tokens.clear()
    load_signing_key.cache_clear()
