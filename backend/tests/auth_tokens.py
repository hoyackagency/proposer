"""Stands in for the Supabase project in tests/test_auth_postgres.py: one ES256 key pair, the JWKS the project would
publish, `mint` for access tokens signed with it, and a TokenVerifier that reads that JWKS instead of the network."""

import json
import time
import uuid

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from northstar_auth import AuthSettings, TokenVerifier

SUPABASE_URL = "https://project.supabase.test"
ISSUER = f"{SUPABASE_URL}/auth/v1"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
KEY_ID = "test-key-1"

_PRIVATE_KEY = ec.generate_private_key(ec.SECP256R1())


def _answer(request: httpx.Request) -> httpx.Response:
    if str(request.url) != JWKS_URL:
        return httpx.Response(404)
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(_PRIVATE_KEY.public_key()))
    jwk.update(kid=KEY_ID, alg="ES256", use="sig")
    return httpx.Response(200, json={"keys": [jwk]})


def verifier() -> TokenVerifier:
    client = httpx.Client(transport=httpx.MockTransport(_answer))
    return TokenVerifier(AuthSettings(supabase_url=SUPABASE_URL), http_client=client)


def mint(sub: uuid.UUID | str, **overrides) -> str:
    """An access token for auth user `sub`, as Supabase would issue it. An override replaces a claim."""
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": "authenticated", "sub": str(sub), "role": "authenticated", "iat": now,
              "exp": now + 3600, "is_anonymous": False, **overrides}
    return jwt.encode(claims, _PRIVATE_KEY, algorithm="ES256", headers={"kid": KEY_ID})
