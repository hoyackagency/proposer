"""Runtime-gateway mode for tests (staging plan 4): a key generated per test, never one kept in the repo."""
from dataclasses import dataclass
from uuid import UUID

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from app.core.config import get_settings

GATEWAY = "https://hermes.test"


@dataclass
class Signing:
    public: Ed25519PublicKey
    pem: str


def generated_key() -> Signing:
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return Signing(public=key.public_key(), pem=pem)


@pytest.fixture
def signing(monkeypatch) -> Signing:
    from app.services import runtime_token

    made = generated_key()
    settings = get_settings()
    monkeypatch.setattr(settings, "runtime_signing_key", made.pem)
    monkeypatch.setattr(settings, "runtime_signing_kid", "k1")
    runtime_token.reset()
    yield made
    runtime_token.reset()


@pytest.fixture
def gateway(signing, monkeypatch) -> Signing:
    """Settings in runtime-gateway mode (litellm), with the resolver's caches empty."""
    from app.services import runtime_resolver

    settings = get_settings()
    monkeypatch.setattr(settings, "northstar_llm_mode", "litellm")
    monkeypatch.setattr(settings, "runtime_gateway_url", GATEWAY)
    runtime_resolver.reset()
    yield signing
    runtime_resolver.reset()


def runtime_url(member: UUID) -> str:
    return f"{GATEWAY}/r/{member}"
