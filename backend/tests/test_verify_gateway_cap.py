"""The host attestation records the running gateway's per-message text cap (WS9, Task 4)."""

import importlib.util
import os
from pathlib import Path

# The script is a host script, not a package: load it from its file, as test_adversarial.py does.
_spec = importlib.util.spec_from_file_location(
    "verify_adversarial_profiles",
    Path(__file__).parents[1] / "scripts" / "verify_adversarial_profiles.py",
)
vap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vap)


def fake_api_server(tmp_path: Path, value: str) -> Path:
    """The gateway source tree the launcher names: <root>/hermes-agent/gateway/platforms/api_server.py."""
    root = tmp_path / "hermes-agent" / "gateway" / "platforms"
    root.mkdir(parents=True)
    path = root / "api_server.py"
    path.write_text(f"MAX_REQUEST_BYTES = 10_000_000\nMAX_NORMALIZED_TEXT_LENGTH = {value}  # cap\n")
    return path


def launcher_command(root: Path) -> str:
    """The hermes-gateway service's command line as /proc/<pid>/cmdline reads once NULs become spaces."""
    return (
        "/usr/bin/python3 -I -c import os, sys\n"
        f"sys.path.insert(0, '{root}')\n"
        "from hermes_cli.main import main\n"
        "main() gateway run"
    )


def test_api_server_text_cap_parses_underscored_integers(tmp_path):
    assert vap.api_server_text_cap(fake_api_server(tmp_path, "65_536")) == 65_536
    assert vap.api_server_text_cap(fake_api_server(tmp_path / "b", "1048576")) == 1_048_576
    other = tmp_path / "c.py"
    other.write_text("MAX_CONTENT_LIST_SIZE = 1_000\n")
    assert vap.api_server_text_cap(other) is None
    assert vap.api_server_text_cap(tmp_path / "missing.py") is None


def test_gateway_source_prefers_the_explicit_path_then_the_launcher_command(tmp_path, monkeypatch):
    path = fake_api_server(tmp_path, "65_536")
    assert vap.gateway_source(tmp_path, explicit=path) == path
    assert vap.gateway_source(tmp_path, explicit=tmp_path / "nope.py") is None  # a wrong override is not papered over
    # The launcher's sys.path root wins over hermes_root: here hermes_root holds no checkout at all.
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: launcher_command(tmp_path / "hermes-agent"))
    assert vap.gateway_source(tmp_path / "elsewhere", main_pid=4242) == path
    # Without a usable command line the git checkout under hermes_root is the fallback, when it exists.
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: "")
    assert vap.gateway_source(tmp_path, main_pid=4242) == path
    assert vap.gateway_source(tmp_path / "elsewhere", main_pid=4242) is None
    # A root named by the launcher that holds no api_server.py also falls back to hermes_root.
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: launcher_command(tmp_path / "gone"))
    assert vap.gateway_source(tmp_path, main_pid=4242) == path


def test_process_cmdline_reads_proc_and_is_empty_for_a_missing_process():
    own = vap._process_cmdline(os.getpid())
    assert "pytest" in own and "\0" not in own
    assert vap._process_cmdline(2**31 - 1) == ""  # above PID_MAX_LIMIT: no such /proc entry


def test_attest_gateway_records_null_when_the_source_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(vap, "_gateway_main_pid", lambda: None)
    assert vap.attest_gateway(tmp_path) == {"api_server_max_normalized_text_length": None, "api_server_source": None}
    path = fake_api_server(tmp_path, "1_048_576")
    assert vap.attest_gateway(tmp_path, explicit=path) == {
        "api_server_max_normalized_text_length": 1_048_576, "api_server_source": str(path)}
