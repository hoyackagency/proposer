"""A model rotation writes only the selected profiles, and only when that provider's credentials are saved."""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from app.schemas.model_bindings import SaveBindings
from app.services.hermes_credentials import refusal
from app.services.model_bindings import BindingsError
from app.services.model_rotation import queue_and_wait, rotate

REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())


@pytest.fixture
def declaration(tmp_path):
    shutil.copy(REPO / "hermes" / "profiles.yaml", tmp_path / "profiles.yaml")
    (tmp_path / "bootstrap.py").write_text("# not run\n")
    return tmp_path


def _root(tmp_path, provider_state=None, pool=None, secrets="", profile_env=None):
    root = tmp_path / "hermes-home"
    (root / "secrets").mkdir(parents=True)
    (root / "secrets" / "hermes-profiles.env").write_text(secrets)
    store = {"providers": provider_state or {}, "credential_pool": pool or {}}
    (root / "auth.json").write_text(json.dumps(store))
    for name, text in (profile_env or {}).items():
        dest = root / "profiles" / name
        dest.mkdir(parents=True)
        (dest / ".env").write_text(text)
    return root


def _payload(*profiles, provider="xai-oauth"):
    return SaveBindings(
        profiles=list(profiles),
        model="grok-4.6",
        provider=provider,
        base_url="https://api.x.ai/v1",
        reasoning_effort="high",
    )


def test_a_saved_pool_credential_rotates_only_the_selected_profiles(declaration, tmp_path):
    root = _root(tmp_path, pool={"xai-oauth": [{"access_token": "present", "refresh_token": "present"}]})
    applied = []

    body = rotate(_payload("proposal-writer", "adversary-cto-deepseek"), directory=declaration, root=root,
                  apply=lambda names, root, directory: applied.append(list(names)) or "Rotated.")

    written = yaml.safe_load((declaration / "profile-overrides.yaml").read_text())
    assert set(written) == {"proposal-writer", "adversary-cto-deepseek"}
    assert applied == [["proposal-writer", "adversary-cto-deepseek"]]
    assert body["rotation"]["applied"] is True
    estimator = next(row for row in body["profiles"] if row["name"] == "proposal-estimator")
    assert estimator["effective"]["model"] == "gpt-6-astra"


def test_a_provider_state_token_counts_as_saved(tmp_path):
    root = _root(tmp_path, provider_state={"openai-codex": {"tokens": {"access_token": "present"}}})
    assert refusal("openai-codex", ["proposal-writer"], root) is None


def test_missing_credentials_do_not_write_an_override(declaration, tmp_path):
    root = _root(tmp_path)
    with pytest.raises(BindingsError, match="Credentials are not saved for xai-oauth"):
        rotate(_payload("proposal-writer"), directory=declaration, root=root, apply=lambda *args: "no")
    assert not (declaration / "profile-overrides.yaml").exists()


def test_an_ollama_key_on_the_profile_allows_that_profile_only(declaration, tmp_path):
    root = _root(tmp_path, profile_env={"adversary-cto-deepseek": "OLLAMA_API_KEY=present\n"})
    applied = []
    rotate(
        _payload("adversary-cto-deepseek", provider="ollama-cloud"),
        directory=declaration, root=root,
        apply=lambda names, root, directory: applied.append(names) or "Rotated.",
    )
    assert applied == [["adversary-cto-deepseek"]]
    with pytest.raises(BindingsError, match="proposal-writer"):
        rotate(_payload("proposal-writer", provider="ollama-cloud"), directory=declaration, root=root,
               apply=lambda *args: "no")


def test_a_secrets_file_key_covers_every_selected_profile(tmp_path):
    root = _root(tmp_path, secrets="OLLAMA_API_KEY=present\n")
    assert refusal("ollama-cloud", ["proposal-writer", "adversary-cto-deepseek"], root) is None


def test_the_queue_waits_for_the_host_and_does_not_write_the_override_itself(declaration):
    def answer(_seconds):
        inbox = declaration / "rotation-inbox"
        request = json.loads((inbox / "request.json").read_text())
        assert request["profiles"] == ["proposal-writer"]
        assert request["provider"] == "xai-oauth"
        assert "access_token" not in json.dumps(request)
        (inbox / "result.json").write_text(json.dumps({
            "id": request["id"], "ok": False, "status": 422,
            "message": "Credentials are not saved for xai-oauth.",
        }))

    with pytest.raises(BindingsError, match="Credentials are not saved for xai-oauth") as raised:
        queue_and_wait(_payload("proposal-writer"), directory=declaration, timeout=2, sleep=answer)
    assert raised.value.status == 422
    assert not (declaration / "profile-overrides.yaml").exists()


def test_an_unknown_profile_is_rejected_before_a_credential_check(declaration, tmp_path):
    root = _root(tmp_path, pool={"xai-oauth": [{"access_token": "present"}]})
    with pytest.raises(BindingsError, match="Unknown profile"):
        rotate(_payload("not-a-profile"), directory=declaration, root=root, apply=lambda *args: "no")
    assert not (declaration / "profile-overrides.yaml").exists()
