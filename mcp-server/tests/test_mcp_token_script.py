"""scripts/mcp_token.py writes the bearer token to an env file without ever printing it."""
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "mcp_token.py"

if not SCRIPT.is_file():  # the gate image carries no repo-root scripts/
    pytest.skip("scripts/mcp_token.py not present", allow_module_level=True)



def run(env_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), "--env", str(env_path)], capture_output=True, text=True)


def token_lines(env_path: Path) -> list[str]:
    return [ln for ln in env_path.read_text().splitlines() if ln.startswith("PROPOSER_MCP_TOKEN=")]


def test_appends_once_and_never_prints_the_token(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1\nB=two words\n")
    r = run(env)
    assert r.returncode == 0, r.stderr
    (line,) = token_lines(env)
    token = line.split("=", 1)[1]
    assert len(token) >= 32
    assert token not in r.stdout and token not in r.stderr
    assert f"PROPOSER_MCP_TOKEN written to {env}" in r.stdout
    assert env.read_text().startswith("A=1\nB=two words\n")


def test_second_run_leaves_the_file_unchanged(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1\n")
    run(env)
    before = env.read_bytes()
    r = run(env)
    assert r.returncode == 0
    assert "PROPOSER_MCP_TOKEN already set" in r.stdout
    assert env.read_bytes() == before


def test_file_without_trailing_newline_is_preserved(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_bytes(b"A=1")
    assert run(env).returncode == 0
    assert env.read_bytes().startswith(b"A=1\nPROPOSER_MCP_TOKEN=")


def test_missing_file_is_created(tmp_path: Path) -> None:
    env = tmp_path / "new.env"
    assert run(env).returncode == 0
    assert len(token_lines(env)) == 1


def test_short_existing_value_is_never_overwritten(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1\nPROPOSER_MCP_TOKEN=short\n")
    before = env.read_bytes()
    r = run(env)
    assert r.returncode == 1
    assert "PROPOSER_MCP_TOKEN is set but shorter than 32 characters" in r.stderr + r.stdout
    assert env.read_bytes() == before


def test_export_prefixed_value_counts_as_set(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("export PROPOSER_MCP_TOKEN=" + "x" * 40 + "\n")
    before = env.read_bytes()
    r = run(env)
    assert r.returncode == 0 and "already set" in r.stdout
    assert env.read_bytes() == before


def test_export_prefixed_short_value_exits_1(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("export PROPOSER_MCP_TOKEN=short\n")
    before = env.read_bytes()
    r = run(env)
    assert r.returncode == 1
    assert env.read_bytes() == before


def test_created_file_is_owner_only(tmp_path: Path) -> None:
    env = tmp_path / "new.env"
    assert run(env).returncode == 0
    assert (env.stat().st_mode & 0o777) == 0o600
