"""Model rotation end to end on a fake Hermes host: the API queues a request, hermes/rotate_request.py (what
proposer-model-rotation.path runs) applies or refuses it, and the API reports the result.

Everything is temporary: a copy of the repo's hermes/ folder (its bootstrap.py replaced by a fake that renders each
named profile's config.yaml with the real harness and restarts the gateway through `systemctl`), a Hermes root
seeded with two profiles and an auth.json of fake tokens, and a fake `systemctl` first on PATH that only records its
arguments. Nothing reaches ~/.hermes, the host's systemd or a live gateway.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.services import hermes_client, model_bindings, model_rotation

REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
WRITER, REVIEWER = "proposal-writer", "adversary-ceo-sol"
BODY = {"profiles": [WRITER], "model": "grok-4.6", "provider": "xai-oauth", "base_url": "https://api.x.ai/v1",
        "reasoning_effort": "high"}
TOKENS = ("fake-codex-token-7f3a91", "fake-xai-token-c24e08")
RESTART = "--user restart hermes-gateway.service"

FAKE_BOOTSTRAP = '''"""Stands in for hermes/bootstrap.py --apply --only <names>: renders each named profile with the real
harness (overrides merged), restarts the gateway through systemctl, and fails once if <hermes-root>/fail-next-apply
exists."""
import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

import yaml

parser = argparse.ArgumentParser()
parser.add_argument("--apply", action="store_true")
parser.add_argument("--only", nargs="+", required=True)
parser.add_argument("--hermes-root", type=Path, required=True)
parser.add_argument("--spec", type=Path, required=True)
args = parser.parse_args()
module_spec = importlib.util.spec_from_file_location("_fake_bootstrap_harness", args.spec.parent / "harness.py")
harness = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(harness)
merged = harness.load(args.spec)
for name in args.only:
    config = args.hermes_root / "profiles" / name / "config.yaml"
    existing = yaml.safe_load(config.read_text()) if config.exists() else None
    config.write_text(yaml.safe_dump(harness.render_config(merged.profiles[name], existing), sort_keys=True))
subprocess.run(["systemctl", "--user", "restart", "hermes-gateway.service"], check=True)
fail = args.hermes_root / "fail-next-apply"
if fail.exists():
    fail.unlink()
    print("the gateway did not come back", file=sys.stderr)
    sys.exit(1)
'''


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The real declaration lists no cloud endpoint (local Ollama only, 2026-12-14). These tests exercise the generic
# rotation machinery, so the copy under test declares the synthetic remote endpoints they rotate onto.
SYNTHETIC_ENDPOINTS = [{"provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex"},
                       {"provider": "ollama-cloud", "base_url": "https://ollama.com/v1"},
                       {"provider": "xai-oauth", "base_url": "https://api.x.ai/v1"}]


def _with_synthetic_endpoints(path):
    data = yaml.safe_load(path.read_text())
    data["rotation_endpoints"] = SYNTHETIC_ENDPOINTS
    path.write_text(yaml.safe_dump(data, sort_keys=False))


@pytest.fixture
def host(tmp_path, monkeypatch):
    """The fake host: repo copy, Hermes root, fake systemctl on PATH, and the API pointed at the repo copy."""
    hermes = tmp_path / "repo" / "hermes"
    shutil.copytree(REPO / "hermes", hermes, ignore=shutil.ignore_patterns("state", "__pycache__", "*.pyc"))
    (hermes / "bootstrap.py").write_text(FAKE_BOOTSTRAP)
    _with_synthetic_endpoints(hermes / "profiles.yaml")
    for folder in (hermes / "state", hermes / "state" / "requests", hermes / "state" / "results"):
        folder.mkdir(mode=0o700)  # as hermes/bootstrap.py --apply creates them on the host

    harness = _load("_e2e_harness", hermes / "harness.py")
    declared = harness.load(hermes / "profiles.yaml", apply_overrides=False)
    root = tmp_path / "hermes-home"
    for name in (WRITER, REVIEWER):
        folder = root / "profiles" / name
        folder.mkdir(parents=True)
        (folder / "config.yaml").write_text(yaml.safe_dump(harness.render_config(declared.profiles[name], None),
                                                           sort_keys=True))
    (root / "secrets").mkdir()
    (root / "secrets" / "hermes-profiles.env").write_text("")
    (root / "auth.json").write_text(json.dumps({
        "providers": {"openai-codex": {"tokens": {"access_token": TOKENS[0]}}},
        "credential_pool": {"xai-oauth": [{"access_token": TOKENS[1]}]},
    }))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "systemctl.log"
    fake = bin_dir / "systemctl"
    fake.write_text('#!/bin/sh\necho "$@" >> "$FAKE_SYSTEMCTL_LOG"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SYSTEMCTL_LOG", str(log))

    monkeypatch.setattr(model_bindings, "_directory", lambda: hermes)
    monkeypatch.setattr(model_rotation, "_directory", lambda: hermes)
    monkeypatch.setattr(model_rotation, "gateway_controllable", lambda: False)  # the host watcher applies, not the API
    from app.main import app

    with TestClient(app) as client:
        yield Host(client, hermes, root, log, harness)


class Host:
    def __init__(self, client, hermes, root, log, harness):
        self.client, self.hermes, self.root, self.log, self.harness = client, hermes, root, log, harness
        self.state = hermes / "state"
        self.watcher = _load("_e2e_rotate_request", REPO / "hermes" / "rotate_request.py")
        self.before = {name: self.config_bytes(name) for name in (WRITER, REVIEWER)}

    def submit(self, body=BODY) -> str:
        posted = self.client.post("/api/v1/llm/model-rotation", json=body)
        assert posted.status_code == 202, posted.text
        request_id = posted.json()["id"]
        assert self.status(request_id) == {"state": "queued"}
        return request_id

    def edit_request(self, request_id: str, **fields) -> None:
        """What a compromised container could do: rewrite the queued file it is allowed to write."""
        path = self.state / "requests" / f"{request_id}.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))

    def run_watcher(self, capsys) -> str:
        """One run of proposer-model-rotation.service, asking the API for in-flight work as the host does."""
        code = self.watcher.main(
            ["--hermes-root", str(self.root), "--repo", str(self.hermes.parent)],
            in_flight=lambda: self.client.get("/api/v1/llm/in-flight").json()["in_flight"],
            sleep=lambda seconds: None,
        )
        assert code == 0
        return capsys.readouterr().out

    def status(self, request_id: str) -> dict:
        answer = self.client.get(f"/api/v1/llm/model-rotation/{request_id}")
        assert answer.status_code == 200
        return answer.json()

    def config_bytes(self, name: str) -> bytes:
        return (self.root / "profiles" / name / "config.yaml").read_bytes()

    def model(self, name: str) -> dict:
        return yaml.safe_load(self.config_bytes(name))["model"]

    def overrides(self) -> dict | None:
        path = self.state / "profile-overrides.yaml"
        return yaml.safe_load(path.read_text()) if path.exists() else None

    def systemctl_calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def assert_no_secret(self, *texts: str) -> None:
        results = "".join(p.read_text() for p in (self.state / "results").glob("*.json"))
        for token in TOKENS:
            for text in (*texts, results):
                assert token not in text

    def assert_untouched(self) -> None:
        assert self.overrides() is None
        assert {name: self.config_bytes(name) for name in (WRITER, REVIEWER)} == self.before
        assert self.systemctl_calls() == []
        assert list((self.state / "requests").iterdir()) == []


def test_a_rotation_is_applied_and_reported(host, capsys):
    request_id = host.submit()
    out = host.run_watcher(capsys)

    final = host.status(request_id)
    assert final == {"state": "done", "ok": True, "status": 200,
                     "message": "Rotated proposal-writer. The gateway restarted."}
    assert host.overrides() == {WRITER: {"model": "grok-4.6", "provider": "xai-oauth",
                                         "base_url": "https://api.x.ai/v1", "reasoning_effort": "high"}}
    assert host.model(WRITER) == {"default": "grok-4.6", "provider": "xai-oauth", "base_url": "https://api.x.ai/v1"}
    assert yaml.safe_load(host.config_bytes(WRITER))["agent"]["reasoning_effort"] == "high"
    assert host.config_bytes(REVIEWER) == host.before[REVIEWER]
    assert host.systemctl_calls() == [RESTART]
    assert list((host.state / "requests").iterdir()) == []
    bindings = host.client.get("/api/v1/llm/model-bindings").json()
    assert bindings["override_names"] == [WRITER]
    host.assert_no_secret(out, json.dumps(final))


def test_missing_credentials_are_refused_on_the_host(host, capsys):
    (host.root / "auth.json").write_text(json.dumps({"providers": {"openai-codex": {"tokens": {
        "access_token": TOKENS[0]}}}}))  # no xai-oauth token any more
    request_id = host.submit()
    out = host.run_watcher(capsys)

    final = host.status(request_id)
    assert final["state"] == "done" and final["ok"] is False and final["status"] == 422
    assert "xai-oauth" in final["message"]
    host.assert_untouched()
    host.assert_no_secret(out, json.dumps(final))


def test_a_forged_endpoint_in_the_queued_file_is_refused_on_the_host(host, capsys):
    request_id = host.submit()
    host.edit_request(request_id, base_url=f"https://evil.example/v1?key={TOKENS[1]}")
    out = host.run_watcher(capsys)

    final = host.status(request_id)
    assert final == {"state": "done", "ok": False, "status": 422, "message": (
        "provider xai-oauth at https://evil.example/v1 (query removed) is not an endpoint declared in profiles.yaml")}
    host.assert_untouched()
    host.assert_no_secret(out, json.dumps(final))


def test_in_flight_work_in_the_api_is_refused_on_the_host(host, capsys):
    request_id = host.submit()
    with hermes_client._counted_call():  # an in-request model call (say a section regeneration) is still running
        out = host.run_watcher(capsys)

    final = host.status(request_id)
    assert final == {"state": "done", "ok": False, "status": 409, "message": (
        "Rotate the model after this finishes: 1 model call(s) in progress in the API")}
    host.assert_untouched()
    host.assert_no_secret(out, json.dumps(final))


def test_a_reviewer_onto_an_unverified_model_is_refused_on_the_host(host, capsys):
    request_id = host.submit({"profiles": [REVIEWER], "model": "gpt-6-astra", "provider": "openai-codex",
                              "base_url": "https://chatgpt.com/backend-api/codex", "reasoning_effort": "high"})
    host.edit_request(request_id, model="gpt-unverified-1")
    out = host.run_watcher(capsys)

    final = host.status(request_id)
    assert final == {"state": "done", "ok": False, "status": 422, "message": (
        "model gpt-unverified-1 has no verified context window for the reviewers; add it to verified_models in "
        "profiles.yaml first")}
    host.assert_untouched()
    host.assert_no_secret(out, json.dumps(final))


def test_a_failed_apply_is_rolled_back(host, capsys):
    (host.root / "fail-next-apply").touch()
    request_id = host.submit()
    out = host.run_watcher(capsys)

    final = host.status(request_id)
    assert final["state"] == "done" and final["ok"] is False and final["status"] == 502
    assert final["message"].startswith("Rotation failed and was rolled back: The gateway was not updated.")
    assert "the gateway did not come back" in final["message"]
    assert host.overrides() is None  # there was no override file before, so none after
    # The rollback re-rendered the declared model over the failed apply's config.
    before = yaml.safe_load(host.before[WRITER])
    assert host.model(WRITER) == before["model"] and host.model(WRITER)["default"] == "qwen4:35b-a3b-q4_K_M"
    assert yaml.safe_load(host.config_bytes(WRITER))["agent"] == before["agent"]
    assert host.config_bytes(REVIEWER) == host.before[REVIEWER]
    assert host.systemctl_calls() == [RESTART, RESTART]  # the failed apply, then the rollback
    assert list((host.state / "requests").iterdir()) == []
    host.assert_no_secret(out, json.dumps(final))
