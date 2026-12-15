"""hermes/rotation.py: the request queue under hermes/state/ and the one code path that applies a rotation.

Everything runs against a temporary repo copy of hermes/profiles.yaml, a temporary state folder and a temporary
Hermes root. Nothing here touches ~/.hermes, systemd or the gateway; `apply` is always a fake.
"""

import ast
import http.server
import json
import os
import shutil
import socket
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

# The real declaration lists no cloud endpoint (local Ollama only, 2026-12-14). These tests exercise the generic
# rotation machinery, so the copy under test declares the synthetic remote endpoints they rotate onto.
SYNTHETIC_ENDPOINTS = [{"provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex"},
                       {"provider": "ollama-cloud", "base_url": "https://ollama.com/v1"},
                       {"provider": "xai-oauth", "base_url": "https://api.x.ai/v1"}]


def _with_synthetic_endpoints(path):
    data = yaml.safe_load(path.read_text())
    data["rotation_endpoints"] = SYNTHETIC_ENDPOINTS
    path.write_text(yaml.safe_dump(data, sort_keys=False))


GROK = {"model": "grok-4.6", "provider": "xai-oauth", "base_url": "https://api.x.ai/v1", "reasoning_effort": "high"}


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "hermes").mkdir(parents=True)
    shutil.copy(REPO / "hermes" / "profiles.yaml", repo / "hermes" / "profiles.yaml")
    shutil.copy(REPO / "hermes" / "presets.yaml", repo / "hermes" / "presets.yaml")
    _with_synthetic_endpoints(repo / "hermes" / "profiles.yaml")
    return repo


@pytest.fixture
def state(repo):
    """The state folder as the host bootstrap leaves it: state/, requests/, results/, owned by this user, 0700."""
    state = repo / "hermes" / "state"
    for folder in (state, state / "requests", state / "results"):
        folder.mkdir(mode=0o700)
        folder.chmod(0o700)
    return state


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


def test_submit_never_creates_or_opens_up_a_folder(tmp_path, state):
    with pytest.raises(rotation.StateMissing, match="The Hermes state folder is missing; run python "
                                                    "hermes/bootstrap.py --apply on the host"):
        rotation.submit(tmp_path / "no-state", _payload("proposal-writer"))
    assert not (tmp_path / "no-state").exists()
    rotation.submit(state, _payload("proposal-writer"))
    assert (state / "requests").stat().st_mode & 0o777 == 0o700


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
    assert merged.profiles["proposal-estimator"].model == "qwen4:35b-a3b-q4_K_M"
    assert rotation.status(state, request_id) == result
    assert _requests(state) == []


def test_rotating_back_to_the_declaration_drops_that_override(state, root, repo):
    rotation.submit(state, _payload("proposal-writer"))
    _process(state, root, repo)
    root_auth = json.loads((root / "auth.json").read_text())
    root_auth["credential_pool"]["openai-codex"] = [{"access_token": "fake-token"}]
    (root / "auth.json").write_text(json.dumps(root_auth))
    rotation.submit(state, {"profiles": ["proposal-writer"], "model": "qwen4:35b-a3b-q4_K_M", "provider": "ollama",
                            "base_url": queue_url("proposal-writer"), "reasoning_effort": "max"})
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
        ({"soul": "souls/other.md"}, "fields that are not allowed"),
        ({"profiles": ["../../etc"]}, "profile names"),
        ({"provider": "evil provider <x>"}, "provider name"),
    ],
)
def test_a_request_with_bad_fields_is_a_400_result(state, root, repo, change, match):
    (state / "requests" / "11111111-2222-4333-8444-555555555555.json").write_text(
        json.dumps({**_payload("proposal-writer"), **change}))
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 400)
    assert match in result["message"]
    for value in ("souls/other.md", "../../etc", "evil provider"):
        assert value not in result["message"]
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
    before = b"# the owner's file\nlayout-editor:\n  model: grok-4.6\n"
    (state / "profile-overrides.yaml").write_bytes(before)
    rotation.submit(state, _payload("proposal-writer"))

    runs = Bootstraps(state, rotation.RotationError("The gateway was not updated.", 502), "Rotated.")
    result = _process(state, root, repo, apply=runs)

    assert result == {"state": "done", "ok": False, "status": 502,
                      "message": "Rotation failed and was rolled back: The gateway was not updated."}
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
    (state / "results" / f"{request_id}.json").write_text(json.dumps({"state": "running"}))
    apply = Recorder()
    assert _process(state, root, repo, apply=apply) is None
    assert apply.calls == [] and _requests(state) == [f"{request_id}.json"]


def test_an_interrupted_rotation_is_finalised_so_the_queue_drains(state, root, repo):
    request_id = rotation.submit(state, _payload("proposal-writer"))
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
    leftover = requests / ".abandoned.json.tmp"
    leftover.write_text("{")
    old = time.time() - 600
    os.utime(leftover, (old, old))
    assert _process(state, root, repo) is None
    assert _requests(state) == []


# --- the host watcher -----------------------------------------------------------------------------------------------

class FakeApi:
    """The live API's GET /api/v1/llm/in-flight on a local port: answers `status` with `body`."""

    def __init__(self):
        self.status, self.body, self.paths, self.auth = 200, {"in_flight": []}, [], []
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                api.paths.append(self.path)
                api.auth.append(self.headers.get("Authorization"))
                data = (api.body if isinstance(api.body, bytes) else json.dumps(api.body).encode())
                self.send_response(api.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake_api():
    api = FakeApi()
    yield api
    api.server.shutdown()
    api.server.server_close()


def _closed_port() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def _watch(state, root, repo, api_base, apply):
    return rotate_request.main(["--repo", str(repo), "--hermes-root", str(root), "--api-base", api_base],
                               apply=apply, sleep=lambda s: None)


def test_the_host_refuses_when_the_api_says_work_is_in_flight(state, root, repo, fake_api):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    fake_api.body = {"in_flight": ["review panel 7 (proposal Acme) is revising, cancel requested"]}
    apply = Recorder()
    assert _watch(state, root, repo, fake_api.base, apply) == 0
    result = json.loads((state / "results" / f"{request_id}.json").read_text())
    assert (result["ok"], result["status"]) == (False, 409)
    assert result["message"] == ("Rotate the model after this finishes: "
                                 "review panel 7 (proposal Acme) is revising, cancel requested")
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()


@pytest.mark.parametrize("status, body", [
    (500, {"detail": "boom"}),
    (404, {"detail": "Not Found"}),
    (200, b"not json"),
    (200, {"in_flight": "review"}),
    (200, {"something": []}),
    (200, {"in_flight": [7]}),
])
def test_the_host_refuses_when_the_api_answer_is_not_a_clean_list(state, root, repo, fake_api, status, body):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    fake_api.status, fake_api.body = status, body
    apply = Recorder()
    _watch(state, root, repo, fake_api.base, apply)
    result = json.loads((state / "results" / f"{request_id}.json").read_text())
    assert (result["ok"], result["status"]) == (False, 409)
    assert "could not confirm nothing is running" in result["message"]
    assert apply.calls == []


def test_the_host_refuses_when_the_api_is_unreachable(state, root, repo):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    apply = Recorder()
    _watch(state, root, repo, _closed_port(), apply)
    result = json.loads((state / "results" / f"{request_id}.json").read_text())
    assert (result["ok"], result["status"]) == (False, 409)
    assert "could not confirm nothing is running" in result["message"]
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()


def test_an_empty_answer_lets_the_rotation_proceed(state, root, repo, fake_api):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    apply = Recorder("Rotated proposal-writer.")
    _watch(state, root, repo, fake_api.base, apply)
    result = json.loads((state / "results" / f"{request_id}.json").read_text())
    assert (result["ok"], result["status"]) == (True, 200)
    assert apply.calls == [(["proposal-writer"], root, repo)]


def test_the_default_api_base_is_the_local_api():
    assert rotate_request.DEFAULT_API_BASE == "http://127.0.0.1:8000"


def test_the_watcher_processes_the_oldest_request(state, root, repo, capsys, fake_api):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    apply = Recorder("Rotated proposal-writer.")
    code = rotate_request.main(["--repo", str(repo), "--hermes-root", str(root), "--api-base", fake_api.base],
                               apply=apply, sleep=lambda s: None)
    assert code == 0
    assert fake_api.paths == ["/api/v1/llm/in-flight"]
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
    allowed = set(sys.stdlib_module_names) | {"yaml", "__future__"}
    for name in ("rotate_request.py", "rotation.py", "credentials.py", "harness.py"):
        tree = ast.parse((REPO / "hermes" / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                found = [(node.module or "").split(".")[0]]
            else:
                continue
            assert set(found) <= allowed, (name, found)


# --- a hostile state folder: the container may plant anything in requests/ -----------------------------------------

REQUEST_ID = "22222222-3333-4444-8555-666666666666"


@pytest.fixture
def outside(tmp_path):
    """A folder outside state/ standing in for ~/.hermes: a fake auth.json and a valid-looking request."""
    folder = tmp_path / "outside"
    folder.mkdir()
    (folder / "auth.json").write_text('{"providers": {"xai-oauth": {"access_token": "fake-outside"}}}')
    (folder / f"{REQUEST_ID}.json").write_text(json.dumps(_payload("proposal-writer")))
    return folder


def _snapshot(folder):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(folder.iterdir())}


def test_a_symlinked_requests_folder_is_refused_before_any_work(state, root, repo, outside):
    (state / "requests").rmdir()
    (state / "requests").symlink_to(outside, target_is_directory=True)
    before = _snapshot(outside)
    apply = Recorder()
    with pytest.raises(rotation.UnsafeState, match="not a directory"):
        _process(state, root, repo, apply=apply)
    assert _snapshot(outside) == before and apply.calls == []
    assert list((state / "results").iterdir()) == []


def test_a_symlinked_results_folder_is_refused_before_any_work(state, root, repo, outside):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    (state / "results").rmdir()
    (state / "results").symlink_to(outside, target_is_directory=True)
    before = _snapshot(outside)
    apply = Recorder()
    with pytest.raises(rotation.UnsafeState):
        _process(state, root, repo, apply=apply)
    assert _snapshot(outside) == before and apply.calls == []
    assert _requests(state) == [f"{request_id}.json"]


def test_a_symlinked_state_folder_is_refused(tmp_path, root, repo, outside):
    (repo / "hermes" / "state").symlink_to(outside, target_is_directory=True)
    with pytest.raises(rotation.UnsafeState):
        _process(repo / "hermes" / "state", root, repo)


def test_a_state_folder_owned_by_someone_else_is_refused(state, root, repo, monkeypatch):
    rotation.submit(state, _payload("proposal-writer"))
    monkeypatch.setattr(rotation.os, "getuid", lambda: os.stat(state).st_uid + 1)
    with pytest.raises(rotation.UnsafeState, match="owned by uid"):
        _process(state, root, repo)
    assert len(_requests(state)) == 1


def test_a_symlinked_request_file_is_unlinked_never_read(state, root, repo, outside):
    link = state / "requests" / f"{REQUEST_ID}.json"
    link.symlink_to(outside / f"{REQUEST_ID}.json")
    before = _snapshot(outside)
    apply = Recorder()
    assert _process(state, root, repo, apply=apply) is None
    assert apply.calls == [] and not os.path.lexists(link)
    assert _snapshot(outside) == before
    assert list((state / "results").iterdir()) == []


def test_a_symlinked_override_file_is_refused_and_its_target_untouched(state, root, repo, outside):
    (state / "profile-overrides.yaml").symlink_to(outside / "auth.json")
    before = _snapshot(outside)
    rotation.submit(state, _payload("proposal-writer"))
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 500)
    assert "profile-overrides.yaml is not a regular file" in result["message"]
    assert "fake-outside" not in result["message"]
    assert apply.calls == [] and _snapshot(outside) == before
    assert (state / "profile-overrides.yaml").is_symlink()


def test_a_symlinked_result_entry_is_dropped_not_followed(state, root, repo, outside):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    (state / "results" / f"{request_id}.json").symlink_to(outside / "auth.json")
    before = _snapshot(outside)
    apply = Recorder()
    assert _process(state, root, repo, apply=apply) is None
    assert apply.calls == [] and _snapshot(outside) == before
    assert not os.path.lexists(state / "results" / f"{request_id}.json")
    assert _process(state, root, repo, apply=apply)["ok"] is True  # the next run claims it normally
    assert _snapshot(outside) == before


def test_other_entries_in_requests_are_removed_without_following_and_folders_left(state, root, repo, outside):
    requests = state / "requests"
    (requests / "notes.txt").write_text("junk")
    (requests / "link-to-outside").symlink_to(outside, target_is_directory=True)
    (requests / "a-folder").mkdir()
    (requests / "a-folder" / "inner.json").write_text("{}")
    fresh = requests / ".in-progress.json.tmp"
    fresh.write_text("{")
    before = _snapshot(outside)
    assert _process(state, root, repo) is None
    assert sorted(p.name for p in requests.iterdir()) == [".in-progress.json.tmp", "a-folder"]
    assert (requests / "a-folder" / "inner.json").exists()
    assert _snapshot(outside) == before


def test_final_results_older_than_seven_days_are_pruned(state, root, repo):
    old_id, new_id = "33333333-0000-4000-8000-000000000001", "33333333-0000-4000-8000-000000000002"
    for name in (old_id, new_id):
        (state / "results" / f"{name}.json").write_text(json.dumps({"state": "done", "ok": True, "status": 200,
                                                                    "message": "Rotated."}))
    stale = time.time() - rotation.RESULT_KEEP_SECONDS - 60
    os.utime(state / "results" / f"{old_id}.json", (stale, stale))
    _process(state, root, repo)
    assert sorted(p.name for p in (state / "results").iterdir()) == [f"{new_id}.json"]


def test_a_claim_that_cannot_be_written_still_deletes_the_request(state, root, repo, monkeypatch, capsys):
    rotation.submit(state, _payload("proposal-writer"))

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(rotation, "_claim", broken)
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 500)
    assert apply.calls == [] and _requests(state) == []
    assert "disk full" in capsys.readouterr().err


def test_a_final_result_that_cannot_be_written_falls_back_and_logs(state, root, repo, monkeypatch, capsys):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    real = rotation._write_json
    calls = []

    def first_fails(path, body):
        calls.append(body)
        if len(calls) == 1:
            raise OSError("quota")
        return real(path, body)

    monkeypatch.setattr(rotation, "_write_json", first_fails)
    _process(state, root, repo, apply=Recorder())
    assert rotation.status(state, request_id)["message"] == "The rotation result could not be written on the Hermes host."
    assert _requests(state) == [] and "quota" in capsys.readouterr().err


def test_the_watcher_refuses_a_suspect_folder_with_a_nonzero_exit(state, root, repo, outside, capsys):
    (state / "results").rmdir()
    (state / "results").symlink_to(outside, target_is_directory=True)
    naps = []
    code = rotate_request.main(["--repo", str(repo), "--hermes-root", str(root)], apply=Recorder(), sleep=naps.append)
    assert code != 0 and naps == [rotate_request.IDLE_WAIT_SECONDS]
    assert "rotation refused" in capsys.readouterr().err


def test_the_watcher_pauses_on_a_run_that_does_nothing(state, root, repo):
    naps = []
    assert rotate_request.main(["--repo", str(repo), "--hermes-root", str(root)], sleep=naps.append) == 0
    assert naps == [rotate_request.IDLE_WAIT_SECONDS]


# --- all or nothing: a failed apply is rolled back (C1) --------------------------------------------------------------

class Bootstraps:
    """A fake `bootstrap --apply --only` runner: each call takes the next outcome (an exception raises, else it is
    returned) and records the override file's bytes as the bootstrap would have read them."""

    def __init__(self, state, *outcomes):
        self.state = state
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, names, hermes_root, repo):
        path = self.state / "profile-overrides.yaml"
        self.calls.append((list(names), path.read_bytes() if path.exists() else None))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


OWNER_FILE = b"# the owner's file\nlayout-editor:\n  model: grok-4.6\n"


def test_a_bootstrap_that_fails_after_the_restart_is_rolled_back_and_reapplied_once(state, root, repo):
    (state / "profile-overrides.yaml").write_bytes(OWNER_FILE)
    rotation.submit(state, _payload("proposal-writer"))
    failed = rotation.RotationError("The gateway was not updated. blocked  manifest: exited 1", 502)
    runs = Bootstraps(state, failed, "Rotated proposal-writer. The gateway restarted.")

    result = _process(state, root, repo, apply=runs)

    assert result == {"state": "done", "ok": False, "status": 502, "message":
                      "Rotation failed and was rolled back: The gateway was not updated. blocked  manifest: exited 1"}
    assert (state / "profile-overrides.yaml").read_bytes() == OWNER_FILE
    assert [names for names, _ in runs.calls] == [["proposal-writer"], ["proposal-writer"]]
    assert b"proposal-writer" in runs.calls[0][1]  # the first apply saw the new entry
    assert runs.calls[1][1] == OWNER_FILE  # the re-apply ran on the restored file
    assert _requests(state) == []


def test_a_rollback_of_a_file_that_was_absent_removes_it_before_the_reapply(state, root, repo):
    runs = Bootstraps(state, RuntimeError("boom"), "ok")
    with pytest.raises(rotation.RotationFailed, match=r"^Rotation failed and was rolled back: boom$"):
        rotation.apply_rotation(state, root, repo, rotation.parse_request(_payload("proposal-writer")),
                                run_bootstrap=runs)
    assert not (state / "profile-overrides.yaml").exists()
    assert runs.calls[1] == (["proposal-writer"], None)


def test_a_timeout_is_rolled_back(state, root, repo):
    (state / "profile-overrides.yaml").write_bytes(OWNER_FILE)
    runs = Bootstraps(state, subprocess.TimeoutExpired(["bootstrap.py"], 600), "ok")
    with pytest.raises(rotation.RotationFailed, match="^Rotation failed and was rolled back: ") as caught:
        rotation.apply_rotation(state, root, repo, rotation.parse_request(_payload("proposal-writer")),
                                run_bootstrap=runs)
    assert caught.value.status == 502
    assert (state / "profile-overrides.yaml").read_bytes() == OWNER_FILE
    assert len(runs.calls) == 2


def test_a_rollback_that_also_fails_says_so(state, root, repo):
    (state / "profile-overrides.yaml").write_bytes(OWNER_FILE)
    rotation.submit(state, _payload("proposal-writer"))
    runs = Bootstraps(state, rotation.RotationError("The gateway was not updated. first", 502),
                      rotation.RotationError("The gateway was not updated. second", 502))

    result = _process(state, root, repo, apply=runs)

    assert (result["ok"], result["status"]) == (False, 502)
    assert result["message"] == (
        "Rotation failed and the rollback also failed: The gateway was not updated. first; "
        "the re-apply failed: The gateway was not updated. second; "
        "run hermes/bootstrap.py --apply from the main checkout")
    assert (state / "profile-overrides.yaml").read_bytes() == OWNER_FILE
    assert len(runs.calls) == 2


def test_a_successful_rotation_keeps_the_new_entry_and_applies_once(state, root, repo):
    (state / "profile-overrides.yaml").write_bytes(OWNER_FILE)
    runs = Bootstraps(state, "Rotated proposal-writer. The gateway restarted.")
    message = rotation.apply_rotation(state, root, repo, rotation.parse_request(_payload("proposal-writer")),
                                      run_bootstrap=runs)
    assert message == "Rotated proposal-writer. The gateway restarted."
    written = yaml.safe_load((state / "profile-overrides.yaml").read_text())
    assert written == {"layout-editor": {"model": "grok-4.6"}, "proposal-writer": GROK}
    assert len(runs.calls) == 1


# --- request entries: strict names, regular files only, opened without blocking ---------------------------------------

REQUEST_ID = "0b6f7c4e-1d2a-4c3b-9e8f-7a6b5c4d3e2f"


def test_a_request_name_must_match_whole(state):
    assert rotation.is_request_name(f"{REQUEST_ID}.json")
    assert not rotation.is_request_name(f"{REQUEST_ID}.json\n")
    assert not rotation.is_request_name("------------------------------------.json")
    (state / "requests" / f"{REQUEST_ID}.json\n").write_text("{}")
    assert not rotation.pending(state)
    rotation.submit(state, _payload("proposal-writer"))  # not refused as busy


def _odd_entries(requests):
    import socket

    (requests / f"{REQUEST_ID}.json").mkdir()
    fifo = requests / "1b6f7c4e-1d2a-4c3b-9e8f-7a6b5c4d3e2f.json"
    os.mkfifo(fifo)
    sock = socket.socket(socket.AF_UNIX)
    here = os.getcwd()
    os.chdir(requests)  # a relative name: the full temp path is longer than AF_UNIX allows
    try:
        sock.bind("2b6f7c4e-1d2a-4c3b-9e8f-7a6b5c4d3e2f.json")
    finally:
        os.chdir(here)
    return sock


def test_a_folder_fifo_or_socket_named_like_a_request_is_not_pending(state):
    sock = _odd_entries(state / "requests")
    try:
        assert not rotation.pending(state)
        request_id = rotation.submit(state, _payload("proposal-writer"))
        assert rotation.status(state, request_id) == {"state": "queued"}
    finally:
        sock.close()


def test_a_folder_fifo_or_socket_is_left_unread_in_place_and_logged_once(state, root, repo, capsys):
    requests = state / "requests"
    sock = _odd_entries(requests)
    try:
        request_id = rotation.submit(state, _payload("proposal-writer"))
        apply = Recorder()
        result = _process(state, root, repo, apply=apply)
        assert result["ok"] and rotation.status(state, request_id)["ok"]
        assert len(apply.calls) == 1
        left = sorted(p.name for p in requests.iterdir())
        assert left == sorted([f"{REQUEST_ID}.json", "1b6f7c4e-1d2a-4c3b-9e8f-7a6b5c4d3e2f.json",
                               "2b6f7c4e-1d2a-4c3b-9e8f-7a6b5c4d3e2f.json"])
        err = capsys.readouterr().err
        assert err.count("left in requests/") == 1
        assert _process(state, root, repo) is None  # the next run: nothing to apply, logged once again
        assert capsys.readouterr().err.count("left in requests/") == 1
    finally:
        sock.close()


def test_a_request_is_opened_without_following_blocking_or_taking_a_terminal(state, root, repo, monkeypatch):
    rotation.submit(state, _payload("proposal-writer"))
    flags = []
    real_open = os.open

    def recording_open(path, flag, *args, **kwargs):
        if str(path).endswith(".json") and "/requests/" in str(path) and not flag & os.O_WRONLY:
            flags.append(flag)
        return real_open(path, flag, *args, **kwargs)

    monkeypatch.setattr(rotation.os, "open", recording_open)
    assert _process(state, root, repo)["ok"]
    assert flags
    for flag in flags:
        assert flag & os.O_NOFOLLOW and flag & os.O_NONBLOCK and flag & os.O_NOCTTY


def test_a_restore_that_fails_names_the_entries_to_remove_and_skips_the_reapply(state, root, repo, monkeypatch,
                                                                                 capsys):
    (state / "profile-overrides.yaml").write_bytes(OWNER_FILE)
    runs = Bootstraps(state, rotation.RotationError("The gateway was not updated.", 502), "ok")

    def broken(state, snapshot):
        raise OSError("read-only file system")

    monkeypatch.setattr(rotation, "restore_overrides", broken)
    with pytest.raises(rotation.RotationFailed) as caught:
        rotation.apply_rotation(state, root, repo, rotation.parse_request(_payload("proposal-writer")),
                                run_bootstrap=runs)
    assert str(caught.value) == (
        "Rotation failed and the override file could not be restored (read-only file system): remove the "
        "proposal-writer entries from hermes/state/profile-overrides.yaml, then run hermes/bootstrap.py --apply "
        "from the main checkout")
    assert len(runs.calls) == 1
    assert "could not be restored: read-only file system" in capsys.readouterr().err


def test_a_failed_reapply_is_logged(state, root, repo, capsys):
    runs = Bootstraps(state, RuntimeError("first"), RuntimeError("second"))
    with pytest.raises(rotation.RotationFailed):
        rotation.apply_rotation(state, root, repo, rotation.parse_request(_payload("proposal-writer")),
                                run_bootstrap=runs)
    assert "rollback apply failed: second" in capsys.readouterr().err


def test_a_write_that_fails_applies_nothing(state, root, repo, monkeypatch):
    (state / "profile-overrides.yaml").write_bytes(OWNER_FILE)
    runs = Bootstraps(state)

    def broken(state, declaration, request):
        raise OSError("disk full")

    monkeypatch.setattr(rotation, "write_overrides", broken)
    with pytest.raises(rotation.RotationFailed) as caught:
        rotation.apply_rotation(state, root, repo, rotation.parse_request(_payload("proposal-writer")),
                                run_bootstrap=runs)
    assert str(caught.value) == ("Rotation failed: the override file could not be written (disk full); "
                                 "nothing was applied")
    assert runs.calls == []
    assert (state / "profile-overrides.yaml").read_bytes() == OWNER_FILE


def test_the_watcher_unit_outlasts_an_apply_and_its_rollback():
    import re

    unit = (REPO / "hermes" / "systemd" / "proposer-model-rotation.service.in").read_text()
    timeout = int(re.search(r"^TimeoutStartSec=(\d+)$", unit, re.M).group(1))
    assert 2 * rotation.APPLY_TIMEOUT_SECONDS + 300 <= timeout
    assert rotation.STALE_RUNNING_SECONDS > timeout


def test_the_screen_gives_up_after_the_watcher_unit_can_have_run():
    import re

    unit = (REPO / "hermes" / "systemd" / "proposer-model-rotation.service.in").read_text()
    timeout = int(re.search(r"^TimeoutStartSec=(\d+)$", unit, re.M).group(1))
    screen = REPO / "frontend" / "src" / "ModelsReview.tsx"
    if not screen.exists():
        pytest.skip("frontend source not in this image")
    source = screen.read_text()
    match = re.search(r"GIVE_UP_MS\s*=\s*(\d+)\s*\*\s*(\d+)\s*\*\s*(\d+)", source)
    assert match, "GIVE_UP_MS must be a product of integer literals"
    assert int(match.group(1)) * int(match.group(2)) * int(match.group(3)) > timeout * 1000


# --- the host checks the endpoint and the reviewer's model again (I1, I3) -------------------------------------------

def _forge(state, request_id, **fields):
    """Edit a queued request file as anything able to write requests/ could."""
    path = state / "requests" / f"{request_id}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))


def test_the_host_refuses_a_request_file_edited_to_a_forged_endpoint(state, root, repo):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    _forge(state, request_id, base_url="https://evil.example/v1")
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert result["ok"] is False and result["status"] == 422
    assert result["message"] == ("provider xai-oauth at https://evil.example/v1 is not an endpoint declared in "
                                 "profiles.yaml")
    assert apply.calls == []
    assert not (state / "profile-overrides.yaml").exists()


def test_the_host_refuses_an_http_url_that_is_not_local(state, root, repo):
    request_id = rotation.submit(state, _payload("proposal-writer"))
    _forge(state, request_id, base_url="http://api.x.ai/v1")
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert result["status"] == 422
    assert result["message"] == "base_url http://api.x.ai/v1 must be https:// or an allowed local HTTP address"
    assert apply.calls == []


def test_the_host_refuses_a_reviewer_onto_an_unverified_model(state, root, repo):
    request_id = rotation.submit(state, _payload("adversary-ceo-grok"))
    _forge(state, request_id, model="grok-5-preview")
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert result["status"] == 422 and "add it to verified_models in profiles.yaml first" in result["message"]
    assert apply.calls == []


def test_the_host_applies_a_declared_endpoint(state, root, repo):
    rotation.submit(state, _payload("adversary-ceo-sol"))
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert result["ok"] is True and apply.calls[0][0] == ["adversary-ceo-sol"]


# --- presets: one rotation over every profile the preset changes (Task 3) -------------------------------------------

QWEN_PROFILES = ["proposal-estimator", "proposal-pricing", "proposal-writer", "planning-sizer", "gov-writer",
                 "revision-editor", "commitment-auditor", "layout-editor",
                 "adversary-ceo-sol", "adversary-cfo-sol", "adversary-coo-sol", "adversary-cto-sol"]
def queue_url(name):
    """A profile's declared base_url: its own ollama-mq queue path in front of local Ollama."""
    return f"http://host.docker.internal:11435/p/{name}/v1"


def low_cost(name):
    """The Low-cost binding for `name`: the preset changes model and effort and keeps the declared base_url."""
    return {"model": "nemotron-3.5-lightning:30b-a3b-q8_0", "provider": "ollama", "base_url": queue_url(name),
            "reasoning_effort": "high"}


@pytest.fixture
def codex_root(root):
    """The Hermes root with an openai-codex token (a fake value) beside the xai-oauth one."""
    store = json.loads((root / "auth.json").read_text())
    store["credential_pool"]["openai-codex"] = [{"access_token": "fake-token"}]
    (root / "auth.json").write_text(json.dumps(store))
    return root


def _low_cost_overrides():
    return {name: low_cost(name) for name in QWEN_PROFILES}


def test_preset_request_applies_all_with_one_bootstrap(state, codex_root, repo):
    request_id = rotation.submit(state, {"preset": "low-cost"})
    apply = Recorder("Rotated.")

    result = _process(state, codex_root, repo, apply=apply)

    assert result["ok"] is True and result["status"] == 200
    assert result["message"] == "Low-cost bidding applied: 12 profiles changed"
    assert len(apply.calls) == 1 and sorted(apply.calls[0][0]) == sorted(QWEN_PROFILES)
    assert yaml.safe_load((state / "profile-overrides.yaml").read_text()) == _low_cost_overrides()
    assert rotation.status(state, request_id) == result
    assert _requests(state) == []


def test_preset_failure_rolls_back_every_profile(state, codex_root, repo):
    (state / "profile-overrides.yaml").write_bytes(OWNER_FILE)
    rotation.submit(state, {"preset": "low-cost"})
    runs = Bootstraps(state, rotation.RotationError("The gateway was not updated.", 502), "Rotated.")

    result = _process(state, codex_root, repo, apply=runs)

    assert (result["ok"], result["status"]) == (False, 502)
    assert result["message"] == "Rotation failed and was rolled back: The gateway was not updated."
    assert (state / "profile-overrides.yaml").read_bytes() == OWNER_FILE
    assert len(runs.calls) == 2 and runs.calls[0][0] == runs.calls[1][0]
    assert runs.calls[1][1] == OWNER_FILE


def test_preset_already_active_is_noop(state, codex_root, repo):
    (state / "profile-overrides.yaml").write_text(yaml.safe_dump(_low_cost_overrides()))
    before = (state / "profile-overrides.yaml").read_bytes()
    rotation.submit(state, {"preset": "low-cost"})
    apply = Recorder()

    result = _process(state, codex_root, repo, apply=apply)

    assert result == {"state": "done", "ok": True, "status": 200,
                      "message": "Low-cost bidding is already active; nothing changed"}
    assert apply.calls == []
    assert (state / "profile-overrides.yaml").read_bytes() == before


def test_preset_removes_custom_override_and_says_so(state, codex_root, repo):
    custom = {**_low_cost_overrides(), "cover-judge": dict(GROK)}
    (state / "profile-overrides.yaml").write_text(yaml.safe_dump(custom))
    rotation.submit(state, {"preset": "low-cost"})
    apply = Recorder()

    result = _process(state, codex_root, repo, apply=apply)

    assert result["ok"] is True
    assert result["message"] == "Low-cost bidding applied: 1 profile changed; removed custom binding on cover-judge"
    assert apply.calls[0][0] == ["cover-judge"]
    assert yaml.safe_load((state / "profile-overrides.yaml").read_text()) == _low_cost_overrides()
    # Exactly the preset: the merged spec now equals the resolved preset on every profile.
    presets = rotation.presets()
    declaration = rotation.load_spec(repo, apply_overrides=False)
    want = presets.resolve(presets.load_presets(repo)["low-cost"], declaration)
    merged = rotation.load_spec(repo)
    assert {name: {f: getattr(p, f) for f in rotation.FIELDS} for name, p in merged.profiles.items()} == want


def test_standard_preset_drops_every_override(state, codex_root, repo):
    (state / "profile-overrides.yaml").write_text(yaml.safe_dump({**_low_cost_overrides(),
                                                                  "cover-judge": dict(GROK)}))
    rotation.submit(state, {"preset": "standard"})
    apply = Recorder()

    result = _process(state, codex_root, repo, apply=apply)

    assert result["message"] == "Standard applied: 13 profiles changed; removed custom binding on cover-judge"
    assert sorted(apply.calls[0][0]) == sorted([*QWEN_PROFILES, "cover-judge"])
    assert not (state / "profile-overrides.yaml").exists()


def test_unknown_preset_400(state, codex_root, repo):
    rotation.submit(state, {"preset": "no-such-preset"})
    apply = Recorder()
    result = _process(state, codex_root, repo, apply=apply)
    assert result == {"state": "done", "ok": False, "status": 400, "message": "unknown preset"}
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()


@pytest.mark.parametrize("extra", [{"profiles": ["proposal-writer"]}, GROK, {"model": "gpt-6-luna"}])
def test_preset_and_binding_fields_together_400(state, codex_root, repo, extra):
    rotation.submit(state, {"preset": "low-cost", **extra})
    apply = Recorder()
    result = _process(state, codex_root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 400)
    assert result["message"] == "The rotation request cannot carry both a preset and binding fields."
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()


@pytest.mark.parametrize("name", ["", "Low-Cost", "../x", 7, None, "a" * 65])
def test_a_preset_that_is_not_a_plain_name_is_400(state, codex_root, repo, name):
    rotation.submit(state, {"preset": name})
    result = _process(state, codex_root, repo, apply=Recorder())
    assert (result["ok"], result["status"]) == (False, 400)
    assert result["message"] == "The rotation request's preset must be a preset name (a-z, 0-9, '.', '_', '-')."


def test_preset_refused_when_window_does_not_fit(state, codex_root, repo):
    (state / "role-prompt-sizes.json").write_text(json.dumps({"proposal-writer": 250000}))
    rotation.submit(state, {"preset": "low-cost"})
    apply = Recorder()

    result = _process(state, codex_root, repo, apply=apply)

    assert (result["ok"], result["status"]) == (False, 422)
    assert result["message"] == ("proposal-writer: largest prompt 250000 tokens needs 312500 with headroom, "
                                 "but nemotron-3.5-lightning:30b-a3b-q8_0 is verified at 262144")
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()


def test_preset_window_check_never_follows_a_symlinked_size_file(state, codex_root, repo, outside):
    (outside / "sizes.json").write_text(json.dumps({}))
    (state / "role-prompt-sizes.json").symlink_to(outside / "sizes.json")
    rotation.submit(state, {"preset": "low-cost"})
    apply = Recorder()
    result = _process(state, codex_root, repo, apply=apply)
    assert (result["ok"], result["status"]) == (False, 500)
    assert result["message"].startswith("state/role-prompt-sizes.json is not a readable JSON mapping")
    assert apply.calls == [] and not (state / "profile-overrides.yaml").exists()


def test_local_preset_needs_no_hosted_provider_credentials(state, root, repo):
    rotation.submit(state, {"preset": "low-cost"})
    apply = Recorder()
    result = _process(state, root, repo, apply=apply)
    assert result == {"state": "done", "ok": True, "status": 200,
                      "message": "Low-cost bidding applied: 12 profiles changed"}
    assert len(apply.calls) == 1


def test_preset_waits_for_work_in_flight(state, codex_root, repo):
    rotation.submit(state, {"preset": "low-cost"})
    apply = Recorder()
    result = _process(state, codex_root, repo, apply=apply, in_flight=lambda: ["review panel 7 is revising"])
    assert (result["ok"], result["status"]) == (False, 409)
    assert result["message"] == rotation.IN_FLIGHT_PREFIX + "review panel 7 is revising"
    assert apply.calls == []


def test_write_overrides_many_reports_what_changed(state, repo):
    declaration = rotation.load_spec(repo, apply_overrides=False)
    (state / "profile-overrides.yaml").write_text(yaml.safe_dump({"cover-judge": dict(GROK),
                                                                  "proposal-writer": low_cost("proposal-writer")}))
    changed = rotation.write_overrides_many(state, declaration, {
        "proposal-writer": low_cost("proposal-writer"),  # unchanged
        "layout-editor": low_cost("layout-editor"),  # added
        "cover-judge": {f: getattr(declaration.profiles["cover-judge"], f) for f in rotation.FIELDS},  # removed
        "gov-writer": {f: getattr(declaration.profiles["gov-writer"], f) for f in rotation.FIELDS},  # no entry
    })
    assert sorted(changed) == ["cover-judge", "layout-editor"]
    assert yaml.safe_load((state / "profile-overrides.yaml").read_text()) == {
        "proposal-writer": low_cost("proposal-writer"), "layout-editor": low_cost("layout-editor")}


@pytest.mark.parametrize("low_cost_on", [False, True])
def test_standard_never_refused_by_window_check(state, codex_root, repo, low_cost_on):
    # The ledger says proposal-writer's prompts outgrow every verified window; Standard leaves it on (or returns it
    # to) its declaration, which is never refused.
    overrides = {**(_low_cost_overrides() if low_cost_on else {}), "cover-judge": dict(GROK)}
    (state / "profile-overrides.yaml").write_text(yaml.safe_dump(overrides))
    (state / "role-prompt-sizes.json").write_text(json.dumps({"proposal-writer": 250000}))
    rotation.submit(state, {"preset": "standard"})
    apply = Recorder()

    result = _process(state, codex_root, repo, apply=apply)

    assert (result["ok"], result["status"]) == (True, 200), result
    assert sorted(apply.calls[0][0]) == sorted([*(QWEN_PROFILES if low_cost_on else []), "cover-judge"])
    assert not (state / "profile-overrides.yaml").exists()


def test_window_check_covers_only_the_profiles_a_preset_changes(state, codex_root, repo):
    # proposal-writer already uses nemotron-3.5-lightning (a custom start); its oversize ledger figure does not block the profiles
    # Low-cost still has to move.
    (state / "profile-overrides.yaml").write_text(yaml.safe_dump({"proposal-writer": low_cost("proposal-writer")}))
    (state / "role-prompt-sizes.json").write_text(json.dumps({"proposal-writer": 250000}))
    rotation.submit(state, {"preset": "low-cost"})
    apply = Recorder()

    result = _process(state, codex_root, repo, apply=apply)

    assert result["ok"] is True, result
    assert "proposal-writer" not in apply.calls[0][0] and len(apply.calls[0][0]) == 11


def test_in_flight_check_sends_the_host_key(fake_api, monkeypatch):
    key = "prop_" + "h" * 40
    monkeypatch.setenv("PROPOSER_API_KEY", key)
    assert rotation.api_in_flight(fake_api.base) == []
    assert fake_api.auth[-1] == f"Bearer {key}"


# --- ollama-mq queue paths: a rotation keeps each profile on its own /p/<profile>/v1 (2026-12-15) --------------------

SOL_REVIEWERS = ["adversary-ceo-sol", "adversary-cfo-sol", "adversary-coo-sol", "adversary-cto-sol"]


def _local(repo, base_url):
    """A local-Ollama rotation onto a verified model (the astra seats' declared one) at `base_url`."""
    model = rotation.load_spec(repo, apply_overrides=False).profiles["adversary-ceo-astra"].model
    return {"model": model, "provider": "ollama", "base_url": base_url, "reasoning_effort": "high"}


def test_a_multi_profile_rotation_keeps_each_profile_on_its_own_queue_url(state, root, repo):
    # One base_url (the first reviewer's queue path) for all four, as the Models form sends it.
    fields = _local(repo, queue_url("adversary-ceo-sol"))
    rotation.submit(state, {"profiles": SOL_REVIEWERS, **fields})

    result = _process(state, root, repo)

    assert result["ok"] is True, result
    written = yaml.safe_load((state / "profile-overrides.yaml").read_text())
    assert written == {name: {**fields, "base_url": queue_url(name)} for name in SOL_REVIEWERS}
    merged = rotation.load_spec(repo)
    assert {name: merged.profiles[name].base_url for name in SOL_REVIEWERS} == {n: queue_url(n) for n in SOL_REVIEWERS}


def test_a_single_profile_rotation_onto_another_profiles_queue_path_lands_on_its_own(state, root, repo):
    fields = _local(repo, queue_url("adversary-cto-sol"))
    rotation.submit(state, {"profiles": ["proposal-writer"], **fields})

    assert _process(state, root, repo)["ok"] is True
    written = yaml.safe_load((state / "profile-overrides.yaml").read_text())
    assert written == {"proposal-writer": {**fields, "base_url": queue_url("proposal-writer")}}


def test_a_single_profile_rotation_on_its_own_queue_url_is_unchanged(state, root, repo):
    fields = _local(repo, queue_url("proposal-writer"))
    rotation.submit(state, {"profiles": ["proposal-writer"], **fields})

    assert _process(state, root, repo)["ok"] is True
    assert yaml.safe_load((state / "profile-overrides.yaml").read_text()) == {"proposal-writer": fields}


def test_a_profile_without_its_own_queue_is_refused_another_profiles_queue_path(state, root, repo):
    path = repo / "hermes" / "profiles.yaml"
    data = yaml.safe_load(path.read_text())
    data["profiles"]["layout-editor"]["base_url"] = "http://host.docker.internal:11434/v1"
    data["rotation_endpoints"].append({"provider": "ollama", "base_url": "http://host.docker.internal:11434/v1"})
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    declaration = rotation.load_spec(repo, apply_overrides=False)
    harness = rotation.harness()

    refused = harness.rotation_refusal(declaration, ["proposal-writer", "layout-editor"], "ollama",
                                       queue_url("proposal-writer"), _local(repo, "")["model"])

    assert refused == harness.QUEUE_MESSAGE.format("layout-editor", queue_url("proposal-writer"), "proposal-writer")
    rotation.submit(state, {"profiles": ["layout-editor"], **_local(repo, queue_url("proposal-writer"))})
    result = _process(state, root, repo)
    assert result["ok"] is False and result["status"] == 422 and "queue path" in result["message"]
    assert not (state / "profile-overrides.yaml").exists()


def test_queue_mapping_keeps_the_endpoint_checks(repo):
    declaration = rotation.load_spec(repo, apply_overrides=False)
    harness = rotation.harness()
    model = _local(repo, "")["model"]
    names = ["proposal-writer"]
    # The provider must still be the one the profile's own queue URL declares.
    assert harness.rotation_refusal(declaration, names, "xai-oauth", queue_url("x"), model) == \
        harness.ENDPOINT_MESSAGE.format("xai-oauth", queue_url("proposal-writer"))
    # A non-local host is not a queue URL and stays refused by the scheme allowlist.
    assert harness.rotation_refusal(declaration, names, "ollama", "http://evil.example:11435/p/proposal-writer/v1",
                                    model).startswith("base_url ")
    # A reviewer still needs a verified model.
    assert harness.rotation_refusal(declaration, ["adversary-ceo-sol"], "ollama", queue_url("adversary-ceo-sol"),
                                    "unverified:1b") == harness.UNVERIFIED_MESSAGE.format("unverified:1b")
    assert harness.profile_base_urls(declaration, ["proposal-writer"], "https://api.x.ai/v1") == \
        {"proposal-writer": "https://api.x.ai/v1"}
    assert harness.queue_profile("http://localhost:11435/p/gov-writer/v1/") == "gov-writer"
    assert harness.queue_profile("http://host.docker.internal:11434/v1") is None
