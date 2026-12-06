"""Runtime gateway tokens (staging plan 4): the JWT contract in the staging index."""
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.config import get_settings
from app.services import runtime_token
from tests.runtime_fixtures import signing  # noqa: F401  (fixture)

OWNER = uuid4()


class Clock:
    def __init__(self, now: float = 10_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    item = Clock()
    monkeypatch.setattr(runtime_token.time, "time", item)
    return item


def test_mint_matches_the_gateway_contract(signing):
    token = runtime_token.mint(OWNER, now=1_000)
    assert jwt.get_unverified_header(token) == {"alg": "EdDSA", "kid": "k1"}
    claims = jwt.decode(token, signing.public, algorithms=["EdDSA"], audience="northstar-runtime",
                        options={"verify_exp": False})
    assert claims == {"iss": "northstar-proposer", "aud": "northstar-runtime", "sub": str(OWNER),
                      "scope": "proposer", "iat": 1_000, "exp": 1_300}


def test_token_for_reuses_until_the_refresh_margin(signing, clock):
    first = runtime_token.token_for(OWNER)
    clock.advance(239)
    assert runtime_token.token_for(OWNER) == first
    clock.advance(2)
    assert runtime_token.token_for(OWNER) != first


def test_tokens_differ_per_runtime(signing):
    other = uuid4()
    subs = {jwt.decode(runtime_token.token_for(r), signing.public, algorithms=["EdDSA"],
                       audience="northstar-runtime")["sub"] for r in (OWNER, other)}
    assert subs == {str(OWNER), str(other)}


def test_rsa_key_is_refused(monkeypatch):
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    monkeypatch.setattr(get_settings(), "runtime_signing_key", pem)
    runtime_token.reset()
    with pytest.raises(RuntimeError, match="Ed25519"):
        runtime_token.load_signing_key()
    runtime_token.reset()


def test_check_configuration_is_a_no_op_without_gateway(monkeypatch):
    monkeypatch.setattr(get_settings(), "runtime_gateway_url", None)
    monkeypatch.setattr(get_settings(), "runtime_signing_key", "not a key")
    runtime_token.reset()
    runtime_token.check_configuration()


def test_check_configuration_loads_the_key_in_gateway_mode(monkeypatch):
    monkeypatch.setattr(get_settings(), "runtime_gateway_url", "https://hermes.test")
    monkeypatch.setattr(get_settings(), "runtime_signing_key", "not a key")
    runtime_token.reset()
    with pytest.raises(RuntimeError, match="Ed25519"):
        runtime_token.check_configuration()
    runtime_token.reset()
