"""The host attestation records the running gateway's per-message text cap (WS9, Task 4; review fixes F2, F4)."""

import importlib.util
import os
import time
from pathlib import Path

# The script is a host script, not a package: load it from its file, as test_adversarial.py does.
_spec = importlib.util.spec_from_file_location(
    "verify_adversarial_profiles",
    Path(__file__).parents[1] / "scripts" / "verify_adversarial_profiles.py",
)
vap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vap)

UNKNOWN = {"api_server_max_normalized_text_length": None, "api_server_source": None}


def fake_api_server(tmp_path: Path, value: str) -> Path:
    """The gateway source tree the launcher names: <root>/hermes-agent/gateway/platforms/api_server.py."""
    root = tmp_path / "hermes-agent" / "gateway" / "platforms"
    root.mkdir(parents=True)
    path = root / "api_server.py"
    path.write_text(f"MAX_REQUEST_BYTES = 10_000_000\nMAX_NORMALIZED_TEXT_LENGTH = {value}  # cap\n")
    return path


def launcher_command(*roots: Path) -> str:
    """The hermes-gateway service's command line as /proc/<pid>/cmdline reads once NULs become spaces. Each
    sys.path.insert(0, ...) goes in front of the earlier ones, so the last insert is sys.path[0]."""
    inserts = "\n".join(f"sys.path.insert(0, '{root}')" for root in roots)
    return f"/usr/bin/python3 -I -c import os, sys\n{inserts}\nfrom hermes_cli.main import main\nmain() gateway run"


def test_api_server_text_cap_parses_underscored_integers(tmp_path):
    assert vap.api_server_text_cap(fake_api_server(tmp_path, "65_536")) == 65_536
    assert vap.api_server_text_cap(fake_api_server(tmp_path / "b", "1048576")) == 1_048_576
    other = tmp_path / "c.py"
    other.write_text("MAX_CONTENT_LIST_SIZE = 1_000\n")
    assert vap.api_server_text_cap(other) is None
    assert vap.api_server_text_cap(tmp_path / "missing.py") is None


def test_api_server_text_cap_needs_exactly_one_whole_line_integer_assignment(tmp_path):
    # (F4) A value computed at import time cannot be read from the source: null, never a guess.
    computed = tmp_path / "computed.py"
    computed.write_text('MAX_NORMALIZED_TEXT_LENGTH = _env_int("HERMES_MAX_TEXT", 65_536)\n')
    assert vap.api_server_text_cap(computed) is None
    # Two assignments: the file does not say which one the process runs.
    twice = tmp_path / "twice.py"
    twice.write_text("MAX_NORMALIZED_TEXT_LENGTH = 65_536\nMAX_NORMALIZED_TEXT_LENGTH = 1_048_576  # patched\n")
    assert vap.api_server_text_cap(twice) is None
    # An expression, an indented (conditional) assignment and a similarly named constant are not the constant.
    expression = tmp_path / "expression.py"
    expression.write_text("MAX_NORMALIZED_TEXT_LENGTH = 64 * 1024\n")
    assert vap.api_server_text_cap(expression) is None
    indented = tmp_path / "indented.py"
    indented.write_text("if True:\n    MAX_NORMALIZED_TEXT_LENGTH = 65_536\n")
    assert vap.api_server_text_cap(indented) is None
    lookalike = tmp_path / "lookalike.py"
    lookalike.write_text("OLD_MAX_NORMALIZED_TEXT_LENGTH = 1\nMAX_NORMALIZED_TEXT_LENGTH_V2 = 2\nMAX_NORMALIZED_TEXT_LENGTH = 65_536\n")
    assert vap.api_server_text_cap(lookalike) == 65_536
    # A trailing comment and Windows line endings are fine.
    commented = tmp_path / "commented.py"
    commented.write_text("MAX_NORMALIZED_TEXT_LENGTH = 1_048_576   # raised on this host\r\n")
    assert vap.api_server_text_cap(commented) == 1_048_576


def test_gateway_source_precedence(tmp_path, monkeypatch):
    path = fake_api_server(tmp_path, "65_536")
    # An explicit path wins; a wrong override is not papered over.
    assert vap.gateway_source(tmp_path, explicit=path) == path
    assert vap.gateway_source(tmp_path, explicit=tmp_path / "nope.py") is None
    # With a running gateway only the root its launcher put on sys.path counts, wherever hermes_root is.
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: launcher_command(tmp_path / "hermes-agent"))
    assert vap.gateway_source(tmp_path / "elsewhere", main_pid=4242) == path
    # (F2b) A live process whose command line names no root, or names a root without the file, gives None:
    # the hermes_root checkout could be a file that process never imported.
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: "")
    assert vap.gateway_source(tmp_path, main_pid=4242) is None
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: launcher_command(tmp_path / "gone"))
    assert vap.gateway_source(tmp_path, main_pid=4242) is None
    # Only without a gateway process is the git checkout under hermes_root used, when it exists.
    assert vap.gateway_source(tmp_path) == path
    assert vap.gateway_source(tmp_path / "elsewhere") is None


def test_gateway_source_uses_the_last_sys_path_insert(tmp_path, monkeypatch):
    # (F2c) sys.path.insert(0, A) then sys.path.insert(0, B) leaves B first on sys.path: the last insert wins.
    fake_api_server(tmp_path / "first", "65_536")
    last = fake_api_server(tmp_path / "last", "1_048_576")
    monkeypatch.setattr(
        vap,
        "_process_cmdline",
        lambda pid: launcher_command(tmp_path / "first" / "hermes-agent", tmp_path / "last" / "hermes-agent"),
    )
    assert vap.gateway_source(tmp_path, main_pid=4242) == last


def test_process_cmdline_reads_proc_and_is_empty_for_a_missing_process():
    own = vap._process_cmdline(os.getpid())
    assert "pytest" in own and "\0" not in own
    assert vap._process_cmdline(2**31 - 1) == ""  # above PID_MAX_LIMIT: no such /proc entry


def test_process_started_at_reads_proc_and_is_none_when_unknown():
    started = vap._process_started_at(os.getpid())
    assert started is not None and 0 <= time.time() - started < 86_400  # this test process started today
    assert vap._process_started_at(2**31 - 1) is None


def test_attest_gateway_records_null_when_the_source_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(vap, "_gateway_main_pid", lambda: None)
    assert vap.attest_gateway(tmp_path) == UNKNOWN
    path = fake_api_server(tmp_path, "1_048_576")
    assert vap.attest_gateway(tmp_path, explicit=path) == {
        "api_server_max_normalized_text_length": 1_048_576, "api_server_source": str(path)}
    # (F2b) A live gateway whose command line names no root: null, not the checkout under hermes_root.
    monkeypatch.setattr(vap, "_gateway_main_pid", lambda: 4242)
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: "")
    assert vap.attest_gateway(tmp_path) == UNKNOWN


def test_attest_gateway_records_null_when_the_file_is_newer_than_the_process(tmp_path, monkeypatch):
    # (F2a) A file patched after the gateway started may not be what the process runs: the source is named, the
    # value is null until the gateway restarts and the manifest refreshes.
    path = fake_api_server(tmp_path, "1_048_576")
    monkeypatch.setattr(vap, "_gateway_main_pid", lambda: 4242)
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: launcher_command(tmp_path / "hermes-agent"))
    started = time.time() - 3_600
    monkeypatch.setattr(vap, "_process_started_at", lambda pid: started)
    named = {"api_server_max_normalized_text_length": 1_048_576, "api_server_source": str(path)}
    unloaded = {"api_server_max_normalized_text_length": None, "api_server_source": str(path)}
    os.utime(path, (started - 60, started - 60))  # written before the gateway started: loaded
    assert vap.attest_gateway(tmp_path) == named
    os.utime(path, (started + 60, started + 60))  # written after it started: not vouched for
    assert vap.attest_gateway(tmp_path) == unloaded
    # An unknown start time is treated as unknown, not as "loaded".
    os.utime(path, (started - 60, started - 60))
    monkeypatch.setattr(vap, "_process_started_at", lambda pid: None)
    assert vap.attest_gateway(tmp_path) == unloaded
    # The rule applies to an explicit --gateway-source as well.
    monkeypatch.setattr(vap, "_process_started_at", lambda pid: started)
    os.utime(path, (started + 60, started + 60))
    assert vap.attest_gateway(tmp_path, explicit=path) == unloaded
    os.utime(path, (started - 60, started - 60))
    assert vap.attest_gateway(tmp_path, explicit=path) == named


def test_attest_gateway_never_aborts_the_manifest(tmp_path, monkeypatch):
    # (F4) Whatever fails in the gateway lookup, the reviewer profiles still get their manifest.
    def boom():
        raise RuntimeError("systemctl is unavailable")

    monkeypatch.setattr(vap, "_gateway_main_pid", boom)
    assert vap.attest_gateway(tmp_path) == UNKNOWN
    path = fake_api_server(tmp_path, "1_048_576")
    monkeypatch.setattr(vap, "_gateway_main_pid", lambda: 4242)
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: launcher_command(tmp_path / "hermes-agent"))

    def unreadable(path):
        raise PermissionError("no")

    monkeypatch.setattr(vap, "api_server_text_cap", unreadable)
    assert vap.attest_gateway(tmp_path) == UNKNOWN
