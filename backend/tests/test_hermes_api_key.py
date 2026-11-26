"""hermes/api_key.py: the key the host jobs call the API with."""

import sys
from pathlib import Path

REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
sys.path.insert(0, str(REPO))

from hermes import api_key, codex_failover as cf  # noqa: E402

KEY = "prop_" + "a" * 40


def test_env_key_wins(tmp_path):
    (tmp_path / "k.txt").write_text("prop_" + "b" * 40)
    env = {"PROPOSER_API_KEY": KEY, "PROPOSER_API_KEY_FILE": str(tmp_path / "k.txt")}
    assert api_key.auth_headers(env) == {"Authorization": f"Bearer {KEY}"}


def test_key_file_may_hold_the_whole_create_output(tmp_path):
    (tmp_path / "k.txt").write_text(f"Created key 'host-jobs' (member)\n{KEY}\nShown once; store it now.\n")
    assert api_key.find_key({"PROPOSER_API_KEY_FILE": str(tmp_path / "k.txt")}) == KEY


def test_no_key_means_no_header(tmp_path):
    assert api_key.auth_headers({"PROPOSER_API_KEY_FILE": str(tmp_path / "missing.txt")}) == {}
    (tmp_path / "junk.txt").write_text("nothing here")
    assert api_key.auth_headers({"PROPOSER_API_KEY_FILE": str(tmp_path / "junk.txt")}) == {}


def test_failover_requests_carry_the_key(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(request, timeout):
        seen.update({k.lower(): v for k, v in request.header_items()})
        return Resp()

    monkeypatch.setenv("PROPOSER_API_KEY", KEY)
    monkeypatch.setattr(cf.urllib.request, "urlopen", fake_urlopen)
    assert cf._http("GET", "http://api/api/v1/llm/model-presets") == (200, "{}")
    assert seen["authorization"] == f"Bearer {KEY}"
