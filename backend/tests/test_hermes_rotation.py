"""hermes/rotation.py: the request queue under hermes/state/ and the one code path that applies a rotation.

Everything runs against a temporary repo copy of hermes/profiles.yaml, a temporary state folder and a temporary
Hermes root. Nothing here touches ~/.hermes, systemd or the gateway; `apply` is always a fake.
"""

import ast
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

# hermes/ sits at the repo root on the host and at /app/hermes in the image: walk up until it is found.
REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
sys.path.insert(0, str(REPO))

from hermes import rotate_request, rotation  # noqa: E402

GROK = {"model": "grok-4.6", "provider": "xai-oauth", "base_url": "https://api.x.ai/v1", "reasoning_effort": "high"}


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "hermes").mkdir(parents=True)
    shutil.copy(REPO / "hermes" / "profiles.yaml", repo / "hermes" / "profiles.yaml")
    return repo


@pytest.fixture
def state(repo):
    return repo / "hermes" / "state"


@pytest.fixture
def root(tmp_path):
    """A Hermes root with a saved xai-oauth token (a fake value) and nothing else."""
    root = tmp_path / "hermes-home"
    (root / "secrets").mkdir(parents=True)
    (root / "secrets" / "hermes-profiles.env").write_text("")
    (root / "auth.json").write_text(json.dumps({"credential_pool": {"xai-oauth": [{"access_token": "fake-token"}]}}))
    return root


def _payload(*profiles, **fields):
    return {"profiles": list(profiles), **GROK, **fields}


def _nothing():
    return []


class Recorder:
    def __init__(self, result="Rotated.", error=None):
        self.calls = []
        self.result = result
        self.error = error

    def __call__(self, names, hermes_root, repo):
        self.calls.append((list(names), Path(hermes_root), Path(repo)))
        if self.error:
            raise self.error
        return self.result


def _process(state, root, repo, apply=None, in_flight=_nothing):
    return rotation.process_next(state, root, repo, apply=apply or Recorder(), in_flight=in_flight)


def _requests(state):
    return sorted(p.name for p in (state / "requests").iterdir()) if (state / "requests").is_dir() else []


# --- submit ---------------------------------------------------------------------------------------------------------

def test_submit_writes_one_request_and_returns_its_id(state):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    assert _requests(state) == [f"{request_id}.json"]
    body = json.loads((state / "requests" / f"{request_id}.json").read_text())
    assert body["profiles"] == ["proposal-writer"] and body["provider"] == "xai-oauth"
    assert rotation.status(state, request_id) == {"state": "queued"}


def test_submit_never_shows_a_partial_request(state, monkeypatch):
    seen = []
    real_replace = os.replace

    def watching_replace(source, target):
        # Just before the rename, a reader listing requests/ must find no request file at all.
        seen.append([p.name for p in Path(target).parent.iterdir() if rotation.is_request_name(p.name)])
        assert Path(source).parent == Path(target).parent
        return real_replace(source, target)

    monkeypatch.setattr(rotation.os, "replace", watching_replace)
    request_id = rotation.submit(state, _payload("proposal-writer"))
    assert seen == [[]]
    assert json.loads((state / "requests" / f"{request_id}.json").read_text())["model"] == "grok-4.6"
    assert _requests(state) == [f"{request_id}.json"]


def test_a_second_submit_while_one_is_pending_is_busy(state):
    first = rotation.submit(state, _payload("proposal-writer"))
    with pytest.raises(rotation.RotationBusy, match="a rotation is already pending"):
        rotation.submit(state, _payload("layout-editor"))
    assert _requests(state) == [f"{first}.json"]


def test_concurrent_submits_admit_exactly_one(state):
    outcomes = []
    barrier = threading.Barrier(8)

    def attempt():
        barrier.wait()
        try:
            outcomes.append(rotation.submit(state, _payload("proposal-writer")))
        except rotation.RotationBusy:
            outcomes.append("busy")

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    admitted = [item for item in outcomes if item != "busy"]
    assert len(admitted) == 1 and outcomes.count("busy") == 7
    assert _requests(state) == [f"{admitted[0]}.json"]


def test_the_request_folder_is_writable_by_the_host_user(state):
    rotation.submit(state, _payload("proposal-writer"))
    assert (state / "requests").stat().st_mode & 0o777 == 0o777


# --- status ---------------------------------------------------------------------------------------------------------

def test_status_of_an_unknown_or_malformed_id_is_unknown(state):
    with pytest.raises(rotation.UnknownRequest):
        rotation.status(state, "00000000-0000-4000-8000-000000000000")
    with pytest.raises(rotation.UnknownRequest):
        rotation.status(state, "../profile-overrides")


# --- process_next ---------------------------------------------------------------------------------------------------

def test_nothing_queued_is_nothing_to_do(state, root, repo):
    assert _process(state, root, repo) is None


def test_a_rotation_writes_only_the_selected_profiles_and_applies_them(state, root, repo):
    request_id = rotation.submit(state, _payload("proposal-writer", "adversary-cto-deepseek"))
    apply = Recorder("Rotated proposal-writer, adversary-cto-deepseek. The gateway restarted.")

    result = _process(state, root, repo, apply=apply)

    assert result == {"state": "done", "ok": True, "status": 200,
                      "message": "Rotated proposal-writer, adversary-cto-deepseek. The gateway restarted."}
    assert apply.calls == [(["proposal-writer", "adversary-cto-deepseek"], root, repo)]
    written = yaml.safe_load((state / "profile-overrides.yaml").read_text())
    assert written == {"proposal-writer": GROK, "adversary-cto-deepseek": GROK}
    merged = rotation.load_spec(repo)
    assert merged.profiles["proposal-writer"].model == "grok-4.6"
    assert merged.profiles["proposal-estimator"].model == "gpt-6-astra"
    assert rotation.status(state, request_id) == result
    assert _requests(state) == []


def test_rotating_back_to_the_declaration_drops_that_override(state, root, repo):
    rotation.submit(state, _payload("proposal-writer"))
    _process(state, root, repo)
    root_auth = json.loads((root / "auth.json").read_text())
    root_auth["credential_pool"]["openai-codex"] = [{"access_token": "fake-token"}]
    (root / "auth.json").write_text(json.dumps(root_auth))
    rotation.submit(state, {"profiles": ["proposal-writer"], "model": "gpt-6-astra", "provider": "openai-codex",
                            "base_url": "https://chatgpt.com/backend-api/codex", "reasoning_effort": "max"})
    assert _process(state, root, repo)["ok"] is True
    assert not (state / "profile-overrides.yaml").exists()


def test_the_running_result_is_written_before_apply(state, root, repo):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    seen = {}

    def apply(names, hermes_root, repo_path):
        seen["status"] = rotation.status(state, request_id)
        seen["file"] = json.loads((state / "results" / f"{request_id}.json").read_text())
        return "Rotated."

    _process(state, root, repo, apply=apply)
    assert seen == {"status": {"state": "running"}, "file": {"state": "running"}}


@pytest.mark.parametrize("text", ['{"profiles": ["proposal-wri', "not json", "[]", '"a string"', ""])
def test_a_half_written_or_invalid_request_is_a_400_result(state, root, repo, text):
    (state / "requests").mkdir(parents=True)
    request_id = "11111111-2222-4333-8444-555555555555"
    (state / "requests" / f"{request_id}.json").write_text(text)
    apply = Recorder()

    result = _process(state, root, repo, apply=apply)

    assert result["state"] == "done" and result["ok"] is False and result["status"] == 400
    assert apply.calls == []
    assert rotation.status(state, request_id) == result
    assert _requests(state) == []
    assert not (state / "profile-overrides.yaml").exists()


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"profiles": []}, "profiles"),
        ({"profiles": "proposal-writer"}, "profiles"),
        ({"model": ""}, "model"),
        ({"base_url": 7}, "base_url"),
        ({"reasoning_effort": "x" * 51}, "reasoning_effort"),
        ({"soul": "souls/other.md"}, "unknown fields"),
    ],
)
def test_a_request_with_bad_fields_is_a_400_result(state, root, repo, change, match):
    (state / "requests").mkdir(parents=True)
    (state / "requests" / "11111111-2222-4333-8444-555555555555.json").write_text(
        json.dumps({**_payload("proposal-writer"), **change}))
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 400)
    assert match in result["message"]
    assert apply.calls == [] and _requests(state) == []


def test_an_unknown_profile_is_refused_before_anything_changes(state, root, repo):
    rotation.submit(state, _payload("not-a-profile"))
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 422)
    assert "Unknown profile: not-a-profile" in result["message"]
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()


def test_missing_credentials_change_nothing(state, root, repo):
    (root / "auth.json").write_text(json.dumps({}))
    rotation.submit(state, _payload("proposal-writer"))
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 422)
    assert result["message"] == "Credentials are not saved for xai-oauth."
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()
    assert _requests(state) == []


def test_work_in_flight_is_refused_with_the_job_named(state, root, repo):
    rotation.submit(state, _payload("proposal-writer"))
    apply = Recorder()
    result = _process(state, root, repo, apply=apply, in_flight=lambda: ["review panel 7 is revising"])
    assert (result["ok"], result["status"]) == (False, 409)
    assert "review panel 7 is revising" in result["message"]
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()


def test_a_failed_apply_restores_the_override_file_and_reports_502(state, root, repo):
    state.mkdir(parents=True)
    before = b"# the owner's file\nlayout-editor:\n  model: grok-4.6\n"
    (state / "profile-overrides.yaml").write_bytes(before)
    rotation.submit(state, _payload("proposal-writer"))

    result = _process(state, root, repo, apply=Recorder(error=rotation.RotationError("The gateway was not updated.", 502)))

    assert result == {"state": "done", "ok": False, "status": 502, "message": "The gateway was not updated."}
    assert (state / "profile-overrides.yaml").read_bytes() == before
    assert _requests(state) == []


def test_an_unexpected_error_still_writes_a_result_and_deletes_the_request(state, root, repo):
    rotation.submit(state, _payload("proposal-writer"))
    result = _process(state, root, repo, apply=Recorder(error=RuntimeError("boom")))
    assert (result["ok"], result["status"]) == (False, 502)
    assert "boom" in result["message"]
    assert not (state / "profile-overrides.yaml").exists()
    assert _requests(state) == []


def test_the_oldest_request_is_processed_first(state, root, repo):
    requests = state / "requests"
    requests.mkdir(parents=True)
    older, newer = "aaaaaaaa-0000-4000-8000-000000000002", "aaaaaaaa-0000-4000-8000-000000000001"
    (requests / f"{older}.json").write_text(json.dumps(_payload("layout-editor")))
    (requests / f"{newer}.json").write_text(json.dumps(_payload("proposal-writer")))
    now = time.time()
    os.utime(requests / f"{older}.json", (now - 60, now - 60))
    apply = Recorder()

    _process(state, root, repo, apply=apply)

    assert apply.calls[0][0] == ["layout-editor"]
    assert _requests(state) == [f"{newer}.json"]


def test_a_request_another_process_is_running_is_left_alone(state, root, repo):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    (state / "results").mkdir(parents=True)
    (state / "results" / f"{request_id}.json").write_text(json.dumps({"state": "running"}))
    apply = Recorder()
    assert _process(state, root, repo, apply=apply) is None
    assert apply.calls == [] and _requests(state) == [f"{request_id}.json"]


def test_an_interrupted_rotation_is_finalised_so_the_queue_drains(state, root, repo):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    (state / "results").mkdir(parents=True)
    stale = state / "results" / f"{request_id}.json"
    stale.write_text(json.dumps({"state": "running"}))
    old = time.time() - rotation.STALE_RUNNING_SECONDS - 5
    os.utime(stale, (old, old))
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 500)
    assert "interrupted" in result["message"]
    assert apply.calls == [] and _requests(state) == []


def test_a_stale_temporary_file_is_swept(state, root, repo):
    requests = state / "requests"
    requests.mkdir(parents=True)
    leftover = requests / ".abandoned.json.tmp"
    leftover.write_text("{")
    old = time.time() - 600
    os.utime(leftover, (old, old))
    assert _process(state, root, repo) is None
    assert _requests(state) == []


# --- the host watcher -----------------------------------------------------------------------------------------------

def test_the_watcher_processes_the_oldest_request(state, root, repo, capsys):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    apply = Recorder("Rotated proposal-writer.")
    code = rotate_request.main(["--repo", str(repo), "--hermes-root", str(root)], apply=apply)
    assert code == 0
    assert apply.calls == [(["proposal-writer"], root, repo)]
    result = json.loads((state / "results" / f"{request_id}.json").read_text())
    assert result == {"state": "done", "ok": True, "status": 200, "message": "Rotated proposal-writer."}
    assert "fake-token" not in capsys.readouterr().out


def test_the_watcher_imports_with_only_the_standard_library_and_yaml(tmp_path):
    """No backend package, no site-packages: only hermes/ and a folder holding just the yaml package."""
    yaml_only = tmp_path / "yaml-only"
    yaml_only.mkdir()
    (yaml_only / "yaml").symlink_to(Path(yaml.__file__).resolve().parent, target_is_directory=True)
    script = (
        "import sys\n"
        f"sys.path[:0] = [{str(REPO / 'hermes')!r}, {str(yaml_only)!r}]\n"
        "import rotate_request\n"
        "rotation = rotate_request.rotation\n"
        "rotation.credentials(); rotation.harness()\n"
        "for name in ('app', 'sqlmodel', 'fastapi', 'pydantic'):\n"
        "    assert name not in sys.modules, name\n"
        "    try:\n"
        "        __import__(name)\n"
        "    except ImportError:\n"
        "        continue\n"
        "    raise SystemExit(f'{name} was importable')\n"
        "print('ok')\n"
    )
    done = subprocess.run([sys.executable, "-I", "-S", "-c", script], capture_output=True, text=True,
                          env={"PYTHONPATH": str(REPO / "hermes"), "PATH": os.environ.get("PATH", "")}, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


def test_the_watcher_source_imports_only_the_standard_library_yaml_and_its_siblings():
    allowed = set(sys.stdlib_module_names) | {"yaml", "rotation", "__future__"}
    for name in ("rotate_request.py", "rotation.py", "credentials.py"):
        tree = ast.parse((REPO / "hermes" / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                found = [(node.module or "").split(".")[0]]
            else:
                continue
            assert set(found) <= allowed, (name, found)
