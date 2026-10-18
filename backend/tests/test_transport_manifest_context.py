"""A manifest record with a null context_tokens is an unsafe profile, never a crash in the preflight (review fix 10).

The host attestation records context_tokens as null for a writer profile on a model the figure was not verified for;
a reviewer record is never expected to carry null, but a null must still be refused as unsafe, not raise TypeError."""

import json
import time
from types import SimpleNamespace

import pytest

from app.schemas.adversarial import PanelConfig
from app.services.adversarial import transport as t


def test_null_context_tokens_is_refused_as_unsafe_not_a_type_error(tmp_path, monkeypatch):
    cfg = PanelConfig()
    reviewer = cfg.reviewers[0]
    manifest = tmp_path / "profiles.json"
    manifest.write_text(json.dumps({
        "verified_at": time.time(),
        "profiles": {
            reviewer.profile: dict(
                model=reviewer.expected_model,
                context_tokens=None,
                tools_enabled=False,
                memory_enabled=False,
                fallback_enabled=False,
                config_sha256="config-hash",
                persona_sha256="persona-hash",
            )
        },
    }))
    monkeypatch.setattr(
        t,
        "get_settings",
        lambda: SimpleNamespace(
            hermes_api_base="http://gateway",
            hermes_model_alias="hermes-agent",
            hermes_review_manifest_file=str(manifest),
        ),
    )
    monkeypatch.setattr(t, "get_hermes_api_key", lambda: "test-bearer-do-not-store")
    transport = t.HermesTransport(cfg)

    def call(url, body=None, headers=None):
        if url.endswith("/models"):
            return {"data": [{"id": "hermes-agent"}]}, {}
        if url.endswith("/toolsets"):
            return {"data": []}, {}
        raise AssertionError(f"unexpected request {url}")

    monkeypatch.setattr(transport, "_request", call)
    with pytest.raises(t.TransportError, match="attestation"):
        transport.preflight(reviewer)
