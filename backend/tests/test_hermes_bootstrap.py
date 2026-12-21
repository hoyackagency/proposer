"""WS18: hermes/bootstrap.py builds and updates Hermes profiles from the declared set, against a fake Hermes root."""

import contextlib
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

# hermes/ sits at the repo root on the host and at /app/hermes in the image: walk up until it is found.
REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
sys.path.insert(0, str(REPO))

from hermes import bootstrap, harness  # noqa: E402

API_KEY = "synthetic-api-key-0001"
OLLAMA_FROM_SECRETS = "synthetic-ollama-from-secrets"
OLLAMA_EXISTING = "synthetic-ollama-existing"

SPEC = """\
hermes_version: '1'
root: {config: {gateway: {multiplex_profiles: true}}, api_server: {env: [API_SERVER_KEY]}, message_cap: 1048576}
profiles:
  alpha:
    kind: specialist
    roles: [writer]
    model: gpt-6-astra
    provider: openai-codex
    base_url: https://chatgpt.com/backend-api/codex
    reasoning_effort: max
    max_turns: 4
    soul: souls/alpha.md
    extra_env: []
    stale_timeout_seconds: 1500
  beta:
    kind: reviewer
    roles: []
    model: deepseek-v4.1-flash
    provider: ollama-cloud
    base_url: https://ollama.com/v1
    reasoning_effort: high
    max_turns: 4
    soul: souls/beta.md
    extra_env: [OLLAMA_API_KEY]
"""


@pytest.fixture
def env(tmp_path):
    """A fake declaration, Hermes root, API key file and secrets file; returns a dict of their paths."""
    decl = tmp_path / "decl"
    (decl / "souls").mkdir(parents=True)
    (decl / "profiles.yaml").write_text(SPEC)
    (decl / "souls" / "alpha.md").write_text("You are alpha.\n")
    (decl / "souls" / "beta.md").write_text("You are beta.\n")
    root = tmp_path / "hermes"
    (root / "profiles").mkdir(parents=True)
    key_file = tmp_path / "api.env"
    key_file.write_text(f"API_SERVER_KEY={API_KEY}\n")
    secrets = tmp_path / "profiles.env"
    secrets.write_text(f"# operator secrets\nOLLAMA_API_KEY={OLLAMA_FROM_SECRETS}\n")
    # The root as a working install has it: multiplexing on, the API server key set, the cap already patched.
    (root / "config.yaml").write_text("gateway:\n  multiplex_profiles: true\n")
    (root / ".env").write_text(f"API_SERVER_KEY={ROOT_KEY}\n")
    write_api_server(root, PATCHED)
    return {"spec": decl / "profiles.yaml", "root": root, "key": key_file, "secrets": secrets, "decl": decl,
            "units": tmp_path / "units"}


ROOT_KEY = "synthetic-root-key-0002"
UPSTREAM = "MAX_NORMALIZED_TEXT_LENGTH = 65_536  # 64 KB cap for normalized content parts"
PATCHED = "MAX_NORMALIZED_TEXT_LENGTH = 1_048_576  # Proposer patch (hermes/bootstrap.py): was 65_536 (64 KB)"


def write_api_server(root: Path, line: str) -> Path:
    """The gateway source tree with no gateway running: <root>/hermes-agent/gateway/platforms/api_server.py."""
    path = root / "hermes-agent" / "gateway" / "platforms" / "api_server.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"MAX_REQUEST_BYTES = 10_000_000\n{line}\n\n\ndef _cap_text(text):\n    return text\n")
    return path


class Runner:
    """Stands in for bootstrap.run_command: records every command; runs the verify script in-process (with the
    gateway lookup stubbed, since it reads this host's service) and answers systemctl as if no gateway ran."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[1:2] == [str(bootstrap.VERIFY_SCRIPT)]:
            vap = bootstrap._verify_module()
            vap.attest_gateway = lambda hermes_root, explicit=None: {
                "api_server_max_normalized_text_length": None, "api_server_source": None}
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = vap.main(argv[2:])
            return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())
        return subprocess.CompletedProcess(argv, 0, "0\n" if "show" in argv else "", "")

    def systemctl(self):
        return [call[2:] for call in self.calls if call[:2] == ["systemctl", "--user"] and "show" not in call]


@pytest.fixture(autouse=True)
def runner(monkeypatch):
    fake = Runner()
    monkeypatch.setattr(bootstrap, "run_command", fake)
    return fake


def run(env, *flags, systemd=False):
    """The bootstrap's command line against the fake root. By default as in a container (no systemd) and without
    the gateway check; systemd=True installs the units into a temp unit dir instead."""
    extra = ["--unit-dir", str(env["units"]), "--python", "/opt/py/bin/python"] if systemd else ["--no-systemd"]
    return bootstrap.main([*flags, *extra, "--no-gateway-check", "--spec", str(env["spec"]),
                           "--hermes-root", str(env["root"]), "--api-key-file", str(env["key"]),
                           "--secrets-file", str(env["secrets"])])


def plan(env):
    return {c.profile: c for c in bootstrap.plan_profiles(env["root"], harness.load(env["spec"]), env["key"], env["secrets"])}


def read_env(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line)


def test_check_reports_create_for_missing_profile(env, capsys):
    assert run(env, "--check") == 1
    out = capsys.readouterr().out
    assert "create" in out and "alpha" in out and "beta" in out
    assert list((env["root"] / "profiles").iterdir()) == []
    changes = plan(env)
    assert changes["alpha"].kind == "create" and changes["alpha"].missing_keys == []
    assert "default: gpt-6-astra" in changes["alpha"].diff and "You are alpha." in changes["alpha"].diff


def test_apply_creates_hardened_profiles(env):
    assert run(env, "--apply") == 0
    dest = env["root"] / "profiles" / "beta"
    cfg = yaml.safe_load((dest / "config.yaml").read_text())
    assert cfg["model"] == {"default": "deepseek-v4.1-flash", "provider": "ollama-cloud", "base_url": "https://ollama.com/v1"}
    assert cfg["agent"]["max_turns"] == 4 and cfg["agent"]["disabled_toolsets"] == ["x_search", "mobile_device"]
    assert cfg["platform_toolsets"] == {"cli": [], "api_server": []}
    assert cfg["memory"] == {"memory_enabled": False, "user_profile_enabled": False}
    # Explicitly no fallback, so a chain in the Hermes root config (Updraft's cron jobs) is never inherited.
    assert cfg["fallback_providers"] == [] and not any(k.startswith("fallback_") and k != "fallback_providers"
                                                       for k in cfg)
    assert (dest / "SOUL.md").read_text() == "You are beta.\n"
    assert read_env(dest / ".env") == {"API_SERVER_KEY": API_KEY, "OLLAMA_API_KEY": OLLAMA_FROM_SECRETS}
    assert (dest / ".env").stat().st_mode & 0o777 == 0o600
    assert (dest / "config.yaml").stat().st_mode & 0o777 == 0o644 == (dest / "SOUL.md").stat().st_mode & 0o777
    assert read_env(env["root"] / "profiles" / "alpha" / ".env") == {"API_SERVER_KEY": API_KEY}
    assert sorted(p.name for p in (env["root"] / "profiles").iterdir()) == ["alpha", "beta"]


def test_check_reports_no_change_for_matching_profile(env, capsys):
    assert run(env, "--apply") == 0
    # Key order and formatting are not drift: the comparison is on the parsed YAML.
    config = env["root"] / "profiles" / "alpha" / "config.yaml"
    config.write_text(yaml.safe_dump(yaml.safe_load(config.read_text()), sort_keys=True, indent=4))
    capsys.readouterr()
    # The profiles match; only the manifest, which attests the file's bytes, is out of date.
    assert run(env, "--check") == 1
    out = capsys.readouterr().out
    assert "ok       alpha" in out and "update   manifest  (alpha changed since attested)" in out
    assert {c.kind for c in plan(env).values()} == {"ok"}
    assert run(env, "--apply") == 0
    assert run(env, "--check") == 0
    assert {c.diff for c in plan(env).values()} == {""}


def test_update_writes_backup_then_config(env):
    assert run(env, "--apply") == 0
    dest = env["root"] / "profiles" / "alpha"
    cfg = yaml.safe_load((dest / "config.yaml").read_text())
    cfg["model"]["default"] = "gpt-5.6-sol"
    cfg["terminal"] = {"cwd": "/somewhere"}  # a key the declaration does not model is kept
    drifted = yaml.safe_dump(cfg, sort_keys=False)
    (dest / "config.yaml").write_text(drifted)
    (dest / "SOUL.md").write_text("An old soul.\n")
    change = plan(env)["alpha"]
    assert change.kind == "update"
    assert "-  default: gpt-5.6-sol" in change.diff and "+  default: gpt-6-astra" in change.diff
    assert "-An old soul." in change.diff and "+You are alpha." in change.diff
    assert run(env, "--apply") == 0
    config_bak = list(dest.glob("config.yaml.bak-*"))
    soul_bak = list(dest.glob("SOUL.md.bak-*"))
    assert len(config_bak) == 1 and len(soul_bak) == 1
    assert config_bak[0].read_text() == drifted and soul_bak[0].read_text() == "An old soul.\n"
    assert config_bak[0].name.endswith("Z") and config_bak[0].name[len("config.yaml.bak-"):][8] == "T"
    new = yaml.safe_load((dest / "config.yaml").read_text())
    assert new["model"]["default"] == "gpt-6-astra" and new["terminal"] == {"cwd": "/somewhere"}
    assert (dest / "SOUL.md").read_text() == "You are alpha.\n"
    assert plan(env)["alpha"].kind == "ok"


def test_env_keeps_extra_declared_keys_and_never_prints_values(env, capsys):
    assert run(env, "--apply") == 0
    dest = env["root"] / "profiles" / "beta"
    # The profile's own key differs from the secrets file's (a key rotated there): the secrets file wins, so the
    # rotation reaches the profile (Ruling S's value drift shows <changed>); an undeclared key is dropped.
    (dest / ".env").write_text(f"API_SERVER_KEY={API_KEY}\nOLLAMA_API_KEY={OLLAMA_EXISTING}\nSTRAY_KEY=synthetic-stray\n")
    os.chmod(dest / ".env", 0o644)
    capsys.readouterr()
    assert run(env, "--check") == 1
    change = plan(env)["beta"]
    assert change.kind == "update" and "-STRAY_KEY=<set>" in change.diff and "+OLLAMA_API_KEY=<changed>" in change.diff
    assert run(env, "--apply") == 0
    assert read_env(dest / ".env") == {"API_SERVER_KEY": API_KEY, "OLLAMA_API_KEY": OLLAMA_FROM_SECRETS}
    assert (dest / ".env").stat().st_mode & 0o777 == 0o600
    assert not list(dest.glob(".env.bak-*"))
    # A fresh profile takes the extra key from the secrets file; the diff names keys only.
    (env["root"] / "profiles" / "beta").rename(env["root"] / "profiles" / "beta-old")
    create = plan(env)["beta"]
    assert "+API_SERVER_KEY=<set>" in create.diff and "+OLLAMA_API_KEY=<set>" in create.diff
    assert run(env, "--check") == 1
    out = capsys.readouterr().out + repr(create) + repr(plan(env))
    for value in (API_KEY, OLLAMA_FROM_SECRETS, OLLAMA_EXISTING, "synthetic-stray"):
        assert value not in out


def test_missing_api_key_blocks_with_exit_2(env, capsys):
    env["key"].unlink()
    assert run(env, "--check") == 2
    assert run(env, "--apply") == 2
    out = capsys.readouterr().out
    assert "blocked" in out and "API_SERVER_KEY" in out
    assert list((env["root"] / "profiles").iterdir()) == []
    assert {c.kind for c in plan(env).values()} == {"blocked"}
    assert plan(env)["alpha"].missing_keys == ["API_SERVER_KEY"]


def test_missing_extra_key_blocks_only_its_profile(env, capsys):
    env["secrets"].unlink()
    changes = plan(env)
    assert changes["beta"].kind == "blocked" and changes["beta"].missing_keys == ["OLLAMA_API_KEY"]
    assert changes["alpha"].kind == "create"
    assert run(env, "--apply") == 2
    assert list((env["root"] / "profiles").iterdir()) == []
    assert "OLLAMA_API_KEY" in capsys.readouterr().out


def test_create_is_atomic(env, monkeypatch):
    def boom(path, values):
        raise OSError("disk full")

    monkeypatch.setattr(bootstrap, "_write_env", boom)
    with pytest.raises(OSError, match="disk full"):
        bootstrap.apply_profiles(list(plan(env).values()), env["root"])
    assert list((env["root"] / "profiles").iterdir()) == []


def test_placeholder_soul_is_blocked(env, capsys):
    (env["decl"] / "souls" / "alpha.md").write_text("PLACEHOLDER — written in Task 4\n")
    change = plan(env)["alpha"]
    assert change.kind == "blocked" and change.missing_keys == []
    assert run(env, "--check") == 2
    assert run(env, "--apply") == 2
    assert "soul for alpha is a placeholder" in capsys.readouterr().out
    assert list((env["root"] / "profiles").iterdir()) == []


def test_missing_soul_fails_loudly(env, capsys):
    (env["decl"] / "souls" / "beta.md").unlink()
    with pytest.raises(FileNotFoundError, match="beta"):
        plan(env)
    assert run(env, "--check") == 2
    assert "beta" in capsys.readouterr().out


def test_only_limits_the_run_to_named_profiles(env, capsys):
    # The manifest always attests the whole declaration, so a partial apply says beta is still missing.
    assert run(env, "--apply", "--only", "alpha") == 2
    assert [p.name for p in (env["root"] / "profiles").iterdir()] == ["alpha"]
    out = capsys.readouterr().out
    assert "error: beta: not provisioned" in out and "blocked  manifest" in out
    assert run(env, "--check", "--only", "alpha") == 1  # alpha is ok; there is no manifest yet
    out = capsys.readouterr().out
    assert "ok       alpha" in out and "create   manifest" in out and "beta" not in out
    assert run(env, "--check", "--only", "gamma") == 2
    assert "gamma" in capsys.readouterr().out


def test_no_hermes_root_exits_2(env, capsys):
    env["root"] = env["root"].parent / "absent"
    assert run(env, "--check") == 2
    assert "no Hermes" in capsys.readouterr().out
    assert not env["root"].exists()


def test_check_and_apply_are_exclusive(env):
    with pytest.raises(SystemExit):
        run(env, "--check", "--apply")


def test_config_diff_masks_secrets(env, capsys):
    assert run(env, "--apply") == 0
    config = env["root"] / "profiles" / "alpha" / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["model"]["api_key"] = "synthetic-model-key"
    cfg["mcp_servers"] = {"x": {"url": "https://mcp.example", "headers": {"Authorization": "synthetic-tok"},
                                "env": {"X_API_KEY": "synthetic-key"}, "args": ["--token", "synthetic-arg"]}}
    cfg["fallback_model"] = {"provider": "p", "access_token": "synthetic-fallback-token"}
    config.write_text(yaml.safe_dump(cfg, sort_keys=False))
    capsys.readouterr()
    assert run(env, "--check") == 1
    change = plan(env)["alpha"]
    out = capsys.readouterr().out + repr(change) + repr(plan(env)) + change.diff
    assert "mcp_servers:" in change.diff and "Authorization: <set>" in change.diff and "X_API_KEY: <set>" in change.diff
    for value in ("synthetic-model-key", "synthetic-tok", "synthetic-key", "synthetic-fallback-token", "synthetic-arg"):
        assert value not in out


def test_changed_api_key_is_drift_and_never_printed(env, capsys):
    assert run(env, "--apply") == 0
    env["key"].write_text("API_SERVER_KEY=synthetic-rotated-key\n")
    capsys.readouterr()
    assert run(env, "--check") == 1
    change = plan(env)["alpha"]
    assert change.kind == "update" and "+API_SERVER_KEY=<changed>" in change.diff
    assert (change.config_drift, change.soul_drift, change.env_drift) == (False, False, True)
    out = capsys.readouterr().out + repr(change)
    assert "synthetic-rotated-key" not in out and API_KEY not in out
    assert run(env, "--apply") == 0
    dest = env["root"] / "profiles" / "alpha"
    assert read_env(dest / ".env") == {"API_SERVER_KEY": "synthetic-rotated-key"}
    assert "synthetic-rotated-key" not in capsys.readouterr().out
    assert not list(dest.glob("*.bak-*"))  # only the drifted file is written; nothing else is backed up


def test_env_mode_is_drift(env):
    assert run(env, "--apply") == 0
    dest = env["root"] / "profiles" / "alpha"
    os.chmod(dest / ".env", 0o644)
    config_before = (dest / "config.yaml").stat().st_mtime_ns
    change = plan(env)["alpha"]
    assert change.kind == "update" and ".env mode 0644 -> 0600" in change.diff
    assert "API_SERVER_KEY" not in change.diff  # same keys, same values: only the mode line
    assert run(env, "--apply") == 0
    assert (dest / ".env").stat().st_mode & 0o777 == 0o600
    assert (dest / "config.yaml").stat().st_mtime_ns == config_before and not list(dest.glob("*.bak-*"))
    assert plan(env)["alpha"].kind == "ok"


def test_a_second_apply_never_overwrites_a_backup(env, monkeypatch):
    class Frozen(bootstrap.datetime):
        @classmethod
        def now(cls, tz=None):
            return bootstrap.datetime(2026, 10, 20, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(bootstrap, "datetime", Frozen)
    assert run(env, "--apply") == 0
    dest = env["root"] / "profiles" / "alpha"
    for soul in ("first\n", "second\n"):
        (dest / "SOUL.md").write_text(soul)
        assert run(env, "--apply") == 0
    backups = sorted(dest.glob("SOUL.md.bak-*"))
    assert [b.read_text() for b in backups] == ["first\n", "second\n"]
    assert [b.name for b in backups] == ["SOUL.md.bak-20261020T120000000000Z", "SOUL.md.bak-20261020T120000000000Z-1"]
    assert not list(dest.glob("config.yaml.bak-*"))


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads any file")
@pytest.mark.parametrize("which", ["key", "secrets"])
def test_unreadable_key_file_blocks_with_exit_2(env, capsys, which):
    os.chmod(env[which], 0)
    try:
        assert run(env, "--check") == 2
        assert run(env, "--apply") == 2
    finally:
        os.chmod(env[which], 0o600)
    out = capsys.readouterr().out
    assert f"cannot read {env[which]}" in out and "Traceback" not in out
    assert list((env["root"] / "profiles").iterdir()) == []


# --- Task 3: root config, the message-cap patch, systemd units, the manifest and the gateway check.


def test_patch_cap_patches_the_upstream_line_once(env):
    source = write_api_server(env["root"], UPSTREAM)
    backups = env["root"] / "backups"
    change = bootstrap.patch_cap(source, backup_dir=backups)
    assert change.kind == "update" and f"-{UPSTREAM}" in change.diff and f"+{PATCHED}" in change.diff
    assert bootstrap.patched_cap_line() == PATCHED
    bootstrap.apply_files([change])
    lines = source.read_text().splitlines()
    assert lines[1] == PATCHED and lines[0] == "MAX_REQUEST_BYTES = 10_000_000" and "def _cap_text(text):" in lines
    # The backup lives under <hermes-root>/backups, never inside the Hermes source tree.
    assert [b.read_text().splitlines()[1] for b in backups.glob("api_server.py.bak-*")] == [UPSTREAM]
    assert not list(source.parent.glob("*.bak-*"))
    assert bootstrap.patch_cap(source).kind == "ok"  # idempotent


@pytest.mark.parametrize("line", [
    PATCHED,
    "MAX_NORMALIZED_TEXT_LENGTH = 1_048_576  # Proposer local patch 2026-10-18: was 65_536 (64 KB); see proposer docs",
    "MAX_NORMALIZED_TEXT_LENGTH = 1048576",
], ids=["bootstrap-patch", "hand-patch", "plain"])
def test_patch_cap_accepts_an_already_patched_file(env, line):
    source = write_api_server(env["root"], line)
    before = source.read_text()
    assert bootstrap.patch_cap(source).kind == "ok"
    assert source.read_text() == before


@pytest.mark.parametrize("text", [
    "MAX_NORMALIZED_TEXT_LENGTH = _env_int('HERMES_MAX_TEXT', 65_536)",
    "MAX_NORMALIZED_TEXT_LENGTH = 131_072",
    "MAX_NORMALIZED_TEXT_LENGTH: int = 65_536",
    f"{UPSTREAM}\n{UPSTREAM}",
    "MAX_TEXT_LENGTH = 65_536",
], ids=["expression", "other-value", "annotated", "twice", "renamed"])
def test_patch_cap_refuses_a_changed_line_and_changes_nothing(env, capsys, text):
    source = write_api_server(env["root"], text)
    before = source.read_text()
    change = bootstrap.patch_cap(source)
    assert change.kind == "blocked" and change.files == {}
    assert "Hermes changed the message-cap line; update hermes/bootstrap.py" in change.reasons[0]
    assert run(env, "--apply") == 2
    out = capsys.readouterr().out
    assert "Hermes changed the message-cap line" in out and "blocked: nothing applied" in out
    assert source.read_text() == before and not list(source.parent.glob("*.bak-*"))
    assert list((env["root"] / "profiles").iterdir()) == []  # a blocked step applies nothing anywhere


def test_no_gateway_source_blocks(env, capsys):
    import shutil

    shutil.rmtree(env["root"] / "hermes-agent")
    assert run(env, "--check") == 2
    assert "no gateway source found" in capsys.readouterr().out


def test_gateway_source_is_the_launcher_checkout(env, monkeypatch):
    # With a running gateway, the source is the checkout its launcher puts first on sys.path, not <root>/hermes-agent.
    other = env["root"].parent / "elsewhere"
    path = write_api_server(other, UPSTREAM)
    vap = bootstrap._verify_module()
    monkeypatch.setattr(bootstrap, "_verify_module", lambda: vap)
    monkeypatch.setattr(vap, "_process_cmdline", lambda pid: f"python3 -I -c sys.path.insert(0, '{other / 'hermes-agent'}')")
    assert bootstrap.gateway_source(env["root"], pid=4242) == path
    assert bootstrap.gateway_source(env["root"]) == env["root"] / "hermes-agent" / "gateway" / "platforms" / "api_server.py"


def test_ensure_root_merges_the_declared_keys_and_keeps_the_rest(env):
    config = env["root"] / "config.yaml"
    config.write_text("model:\n  default: gpt-5.6-sol\ngateway:\n  multiplex_profiles: false\n  auto_multiplex_migration: false\n"
                      "mcp_servers:\n  x:\n    headers:\n      Authorization: synthetic-root-token\n")
    spec = harness.load(env["spec"])
    spec = bootstrap.dataclasses.replace(spec, root=bootstrap.dataclasses.replace(
        spec.root, config={"gateway": {"multiplex_profiles": True}}))
    change = bootstrap.ensure_root(env["root"], spec)
    assert change.kind == "update"
    assert "-  multiplex_profiles: false" in change.diff and "+  multiplex_profiles: true" in change.diff
    assert "synthetic-root-token" not in change.diff + repr(change)
    bootstrap.apply_files([change])
    merged = yaml.safe_load(config.read_text())
    assert merged["gateway"] == {"multiplex_profiles": True, "auto_multiplex_migration": False}
    assert merged["model"] == {"default": "gpt-5.6-sol"}
    assert merged["mcp_servers"]["x"]["headers"]["Authorization"] == "synthetic-root-token"  # the root keeps its MCP
    assert len(list(env["root"].glob("config.yaml.bak-*"))) == 1
    assert bootstrap.ensure_root(env["root"], spec).kind == "ok"


def test_the_real_declaration_turns_multiplexing_on(env):
    (env["root"] / "config.yaml").write_text("gateway:\n  multiplex_profiles: false\n")
    change = bootstrap.ensure_root(env["root"], harness.load())
    assert change.kind == "update" and "+  multiplex_profiles: true" in change.diff


def test_root_env_must_name_the_api_server_key_and_values_never_print(env, capsys):
    (env["root"] / ".env").write_text("OTHER_KEY=synthetic-other-value\n")
    change = bootstrap.ensure_root(env["root"], harness.load(env["spec"]))
    assert change.kind == "blocked" and change.missing_keys == ["API_SERVER_KEY"]
    assert run(env, "--apply") == 2
    out = capsys.readouterr().out
    assert "root .env does not set API_SERVER_KEY" in out
    assert "synthetic-other-value" not in out + repr(change) and ROOT_KEY not in out
    assert list((env["root"] / "profiles").iterdir()) == []
    (env["root"] / ".env").write_text(f"export API_SERVER_KEY={ROOT_KEY}\n")
    assert bootstrap.ensure_root(env["root"], harness.load(env["spec"])).kind == "ok"


@pytest.mark.parametrize("where", ["root", "profile"])
def test_a_config_that_does_not_parse_blocks_without_quoting_it(env, capsys, where):
    if where == "profile":
        assert run(env, "--apply") == 0
        config = env["root"] / "profiles" / "alpha" / "config.yaml"
    else:
        config = env["root"] / "config.yaml"
    config.write_text("model:\n  api_key: synthetic-leaky-secret: [unclosed\n")
    capsys.readouterr()
    assert run(env, "--check") == 2
    out = capsys.readouterr().out
    assert f"blocked  cannot parse {config}" in out
    assert "synthetic-leaky-secret" not in out and "Traceback" not in out


def test_units_render_with_this_machines_python_and_paths(env, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    units = bootstrap.render_units(env["root"], env["units"], "/opt/py/bin/python", repo=Path("/srv/proposer"))
    assert set(units) == {
        "hermes-gateway.service", "proposer-review-manifest.service", "proposer-review-manifest.timer",
        "proposer-model-rotation.service", "proposer-model-rotation.path",
    }
    assert not any("@" in text.replace("$MAINPID", "") for text in units.values())
    root = env["root"]
    gateway = units["hermes-gateway.service"]
    assert f'ExecStart="{root}/hermes-agent/.hermes/bin/hermes" "gateway" "run"' in gateway
    assert f"WorkingDirectory={root}\n" in gateway and f'Environment="HERMES_HOME={root}"' in gateway
    assert f'Environment="PATH={root}/hermes-agent/node_modules/.bin:{root}/node/bin:' in gateway
    assert "Restart=always" in gateway and "WantedBy=default.target" in gateway
    manifest = units["proposer-review-manifest.service"]
    assert (f"ExecStart=/opt/py/bin/python /srv/proposer/backend/scripts/verify_adversarial_profiles.py "
            f"--hermes-root {root} --output {root}/proposer-manifest/review-profiles.json\n") in manifest
    timer = units["proposer-review-manifest.timer"]
    assert "OnBootSec=2min\n" in timer and "OnUnitActiveSec=6h\n" in timer and "Persistent=true\n" in timer
    assert "WantedBy=timers.target" in timer
    rotation = units["proposer-model-rotation.service"]
    assert "ExecStart=/opt/py/bin/python /srv/proposer/hermes/rotate_request.py --hermes-root " in rotation
    assert f"--hermes-root {root} --repo /srv/proposer\n" in rotation
    watcher = units["proposer-model-rotation.path"]
    assert "DirectoryNotEmpty=/srv/proposer/hermes/state/requests\n" in watcher
    assert "PathModified" not in watcher
    assert "TimeoutStartSec=1500\n" in rotation
    assert "Unit=proposer-model-rotation.service\n" in watcher


def test_apply_creates_the_rotation_state_folders_private_to_the_host_user(env):
    # Root in the container ignores the mode; nobody else on the host may write the queue.
    assert run(env, "--apply", systemd=True) == 0
    for folder in (env["decl"] / "state", env["decl"] / "state" / "requests", env["decl"] / "state" / "results"):
        info = folder.lstat()
        assert folder.is_dir() and not folder.is_symlink()
        assert info.st_mode & 0o777 == 0o700 and info.st_uid == os.getuid()


def test_apply_tightens_an_open_state_folder_and_refuses_a_symlinked_one(env, tmp_path, capsys):
    (env["decl"] / "state" / "requests").mkdir(parents=True)
    (env["decl"] / "state" / "requests").chmod(0o777)
    assert run(env, "--apply", systemd=True) == 0
    assert (env["decl"] / "state" / "requests").stat().st_mode & 0o777 == 0o700
    (env["decl"] / "state" / "results").rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (env["decl"] / "state" / "results").symlink_to(elsewhere, target_is_directory=True)
    capsys.readouterr()
    assert run(env, "--apply", systemd=True) == 2
    assert "is a symlink" in capsys.readouterr().out


def test_a_container_bootstrap_creates_no_rotation_queue(env):
    assert run(env, "--apply") == 0
    assert not (env["decl"] / "state").exists()


def test_a_legacy_override_file_blocks_the_bootstrap(env, capsys):
    (env["decl"] / "profile-overrides.yaml").write_text("alpha:\n  model: grok-4.6\n")
    assert run(env, "--check") == 2
    out = capsys.readouterr().out
    assert "blocked  move hermes/profile-overrides.yaml to hermes/state/" in out and "Traceback" not in out


def test_the_rotation_watcher_restarts_only_when_its_units_changed(env, runner):
    watcher = ["restart", "proposer-model-rotation.path"]
    assert run(env, "--apply", systemd=True) == 0
    assert watcher in runner.systemctl()
    (env["units"] / "proposer-review-manifest.timer").write_text("[Timer]\n")  # another unit: no watcher restart
    runner.calls.clear()
    assert run(env, "--apply", systemd=True) == 0
    assert ["daemon-reload"] in runner.systemctl() and watcher not in runner.systemctl()
    (env["units"] / "proposer-model-rotation.path").write_text("[Path]\n")  # an upgraded watcher: re-armed
    runner.calls.clear()
    assert run(env, "--apply", systemd=True) == 0
    assert watcher in runner.systemctl()
    runner.calls.clear()
    assert run(env, "--apply", systemd=True) == 0
    assert runner.systemctl() == []


def test_the_retired_codex_failover_is_never_installed_or_enabled(env, runner):
    assert run(env, "--apply", systemd=True) == 0
    assert not any("codex-failover" in " ".join(call) for call in runner.systemctl())
    assert not any("codex-failover" in path.name for path in env["units"].iterdir())


def test_an_installed_gateway_unit_keeps_its_path(env):
    env["units"].mkdir()
    (env["units"] / "hermes-gateway.service").write_text('[Service]\nEnvironment="PATH=/machine/bin:/usr/bin"\n')
    gateway = bootstrap.render_units(env["root"], env["units"], "/opt/py/bin/python")["hermes-gateway.service"]
    assert 'Environment="PATH=/machine/bin:/usr/bin"\n' in gateway


def test_the_gateway_restarts_only_when_something_changed(env, runner, capsys):
    assert run(env, "--apply", systemd=True) == 0
    assert sorted(p.name for p in env["units"].iterdir()) == sorted(bootstrap.UNITS)
    # The timer is enabled with the units but started only after the manifest is written, so they cannot race.
    assert runner.systemctl() == [["daemon-reload"], ["enable", "hermes-gateway.service"],
                                  ["enable", "proposer-review-manifest.timer"],
                                  ["enable", "--now", "proposer-model-rotation.path"],
                                  ["restart", "proposer-model-rotation.path"],
                                  ["restart", "hermes-gateway.service"], ["start", "proposer-review-manifest.timer"]]
    verify_at = next(i for i, call in enumerate(runner.calls) if call[1:2] == [str(bootstrap.VERIFY_SCRIPT)])
    start_at = runner.calls.index(["systemctl", "--user", "start", "proposer-review-manifest.timer"])
    assert verify_at < start_at and runner.calls[verify_at][0] == "/opt/py/bin/python"
    # Nothing changed: no reload, no restart, no manifest.
    runner.calls.clear()
    assert run(env, "--apply", systemd=True) == 0
    assert runner.systemctl() == [] and "nothing to do" in capsys.readouterr().out
    assert run(env, "--check", systemd=True) == 0
    # Each kind of change restarts it: a unit, the cap patch, the root config, a profile.
    for change in (
        lambda: (env["units"] / "proposer-review-manifest.timer").write_text("[Timer]\n"),
        lambda: write_api_server(env["root"], UPSTREAM),
        lambda: (env["root"] / "config.yaml").write_text("gateway:\n  multiplex_profiles: false\n"),
        lambda: (env["root"] / "profiles" / "alpha" / "SOUL.md").write_text("drifted\n"),
    ):
        change()
        runner.calls.clear()
        assert run(env, "--check", systemd=True) == 1
        assert runner.systemctl() == []  # --check never touches systemd
        assert run(env, "--apply", systemd=True) == 0
        assert ["restart", "hermes-gateway.service"] in runner.systemctl()
        assert run(env, "--check", systemd=True) == 0


def test_a_failed_systemctl_call_blocks_without_a_traceback(env, monkeypatch, capsys):
    def failing(argv):
        if argv[:4] == ["systemctl", "--user", "restart", "hermes-gateway.service"]:
            return subprocess.CompletedProcess(argv, 1, "", "Unit hermes-gateway.service not found.")
        return subprocess.CompletedProcess(argv, 0, "0\n", "")

    monkeypatch.setattr(bootstrap, "run_command", failing)
    assert run(env, "--apply", systemd=True) == 2
    out = capsys.readouterr().out
    assert "blocked  systemctl --user restart hermes-gateway.service failed: Unit hermes-gateway.service not found." in out


def test_no_systemd_skips_units_and_restart_and_says_so(env, runner, capsys):
    assert run(env, "--apply") == 0
    out = capsys.readouterr().out
    assert "the gateway loads these changes when it starts" in out and "systemd units" not in out
    assert runner.systemctl() == [] and not env["units"].exists()
    assert not [call for call in runner.calls if call[0] == "systemctl"]  # not even the MainPID lookup
    assert run(env, "--apply") == 0
    assert "the gateway loads these changes" not in capsys.readouterr().out


def test_apply_writes_a_manifest_of_every_declared_profile(env):
    import json

    # Test normal container directory permissions independently of the operator's umask.
    old = os.umask(0o022)
    try:
        assert run(env, "--apply") == 0
    finally:
        os.umask(old)
    manifest = json.loads((env["root"] / "proposer-manifest" / "review-profiles.json").read_text())
    assert manifest["schema_version"] == "1.2" and set(manifest["profiles"]) == {"alpha", "beta"}
    assert stat_mode(env["root"] / "proposer-manifest") == 0o755  # non-secret: the backend container reads it


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


class Gateway:
    """A local stand-in for the gateway's /p/<profile>/v1/models: 200 for a served profile and the right key."""

    def __init__(self, served, key):
        import http.server
        import threading

        outer = self
        self.paths = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.paths.append(self.path)
                name = self.path.split("/")[2]
                ok = self.headers.get("Authorization") == f"Bearer {key}" and self.path.endswith("/v1/models")
                status = 200 if ok and name in served else 401 if not ok else 404
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b'{"data": []}')

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_check_gateway_asks_each_profile_for_its_models(capsys):
    gateway = Gateway({"alpha", "beta"}, API_KEY)
    try:
        changes = bootstrap.check_gateway(gateway.url, API_KEY, ["alpha", "beta", "gamma"])
        assert gateway.paths == ["/p/alpha/v1/models", "/p/beta/v1/models", "/p/gamma/v1/models"]
        assert [(c.profile, c.kind) for c in changes] == [
            ("gateway /p/alpha", "ok"), ("gateway /p/beta", "ok"), ("gateway /p/gamma", "blocked")]
        assert changes[2].reasons == ["HTTP 404 from /p/gamma/v1/models"]
        wrong = bootstrap.check_gateway(gateway.url, "synthetic-wrong-key", ["alpha"])
        assert wrong[0].kind == "blocked" and "HTTP 401" in wrong[0].reasons[0]
        assert "synthetic-wrong-key" not in repr(wrong)
    finally:
        gateway.close()


def test_an_unreachable_gateway_is_blocked_with_a_clear_message():
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    changes = bootstrap.check_gateway(f"http://127.0.0.1:{port}", API_KEY, ["alpha", "beta"], timeout=2)
    assert [(c.profile, c.kind) for c in changes] == [("gateway", "blocked")]
    assert changes[0].reasons[0].startswith(f"gateway not reachable at http://127.0.0.1:{port}")
    assert API_KEY not in repr(changes)


def test_main_runs_the_gateway_check_when_nothing_is_pending(env, capsys):
    assert run(env, "--apply") == 0
    gateway = Gateway({"alpha"}, API_KEY)
    try:
        argv = ["--check", "--no-systemd", "--gateway-url", gateway.url, "--spec", str(env["spec"]),
                "--hermes-root", str(env["root"]), "--api-key-file", str(env["key"]), "--secrets-file", str(env["secrets"])]
        capsys.readouterr()
        assert bootstrap.main(argv) == 2  # beta is not served
        out = capsys.readouterr().out
        assert "ok       gateway /p/alpha" in out and "blocked  gateway /p/beta  (HTTP 404" in out
        assert API_KEY not in out and OLLAMA_FROM_SECRETS not in out
        assert bootstrap.main([*argv, "--only", "alpha"]) == 0
        (env["root"] / "profiles" / "alpha" / "SOUL.md").write_text("drifted\n")
        gateway.paths.clear()
        assert bootstrap.main(argv) == 1  # changes pending: the gateway is not asked
        assert gateway.paths == [] and "gateway  check skipped: changes pending" in capsys.readouterr().out
    finally:
        gateway.close()


# Ported from the retired provisioning scripts' tests (provision_writer_profile, provision_art_director_profile,
# extend_adversarial_profiles): the assertions that still describe the harness.


@pytest.mark.parametrize(
    ("listed", "expected"),
    [([], ["x_search", "mobile_device"]),
     (["web"], ["web", "x_search", "mobile_device"]),
     (["x_search", "mobile_device"], ["x_search", "mobile_device"]),
     (["web", "x_search", "mobile_device"], ["web", "x_search", "mobile_device"])],
    ids=["empty-list", "others-kept", "already-disabled", "no-duplicate"],
)
def test_disabled_toolsets_are_added_once_and_existing_entries_are_kept(env, listed, expected):
    assert run(env, "--apply") == 0
    config = env["root"] / "profiles" / "alpha" / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["agent"]["disabled_toolsets"] = listed
    config.write_text(yaml.safe_dump(cfg))
    assert run(env, "--apply") == 0
    assert yaml.safe_load(config.read_text())["agent"]["disabled_toolsets"] == expected


def test_reviewers_match_the_panel_registry_and_attest(tmp_path):
    from app.schemas.adversarial import PanelConfig

    spec = harness.load()
    reviewers = {name: p for name, p in spec.profiles.items() if p.kind == "reviewer"}
    assert {name: p.model for name, p in reviewers.items()} == {
        r.profile: r.expected_model for r in PanelConfig().reviewers}
    # The bootstrap's rendering of every reviewer passes the attestation's isolation checks.
    root = tmp_path / "hermes"
    (root / "profiles").mkdir(parents=True)
    (root / "config.yaml").write_text("{}\n")
    secrets = tmp_path / "s.env"
    secrets.write_text("OLLAMA_API_KEY=synthetic-ollama\n")
    key = tmp_path / "k.env"
    key.write_text(f"API_SERVER_KEY={API_KEY}\n")
    only = bootstrap.dataclasses.replace(spec, profiles=reviewers)
    bootstrap.apply_profiles(bootstrap.plan_profiles(root, only, key, secrets), root)
    vap = bootstrap._verify_module()
    manifest = vap.verify(root, only)
    assert {name: info["model"] for name, info in manifest["profiles"].items()} == {
        n: p.model for n, p in reviewers.items()}
    for name in reviewers:
        assert stat_mode(root / "profiles" / name / ".env") == 0o600
    target = root / "profiles" / "adversary-cto-grok" / "config.yaml"
    cfg = yaml.safe_load(target.read_text())
    cfg["agent"]["disabled_toolsets"] = []
    target.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ValueError, match="adversary-cto-grok"):
        vap.verify(root, only)


# --- Task 3 fix round: edge cases.


def test_apply_prints_the_cap_backup_under_the_root_backups_dir(env, capsys):
    source = write_api_server(env["root"], UPSTREAM)
    assert run(env, "--apply") == 0
    backups = list((env["root"] / "backups").glob("api_server.py.bak-*"))
    assert len(backups) == 1 and f"backup   {backups[0]}" in capsys.readouterr().out
    assert not list(source.parent.glob("*.bak-*"))


@pytest.mark.parametrize("cap", [65_536, 1, 0, -5, True, "1048576", 1.5e6])
def test_patch_cap_refuses_a_cap_at_or_below_upstream(env, cap):
    source = write_api_server(env["root"], UPSTREAM)
    before = source.read_text()
    change = bootstrap.patch_cap(source, cap)
    assert change.kind == "blocked" and change.files == {} and "above 65536" in change.reasons[0]
    assert source.read_text() == before


@pytest.mark.parametrize("value", ["on", "[a, b]", "3", "null"])
def test_a_non_mapping_root_section_is_an_update_not_a_traceback(env, value):
    (env["root"] / "config.yaml").write_text(f"gateway: {value}\nmodel: {{default: x}}\n")
    change = bootstrap.ensure_root(env["root"], harness.load(env["spec"]))
    assert change.kind == "update"
    bootstrap.apply_files([change])
    merged = yaml.safe_load((env["root"] / "config.yaml").read_text())
    assert merged == {"gateway": {"multiplex_profiles": True}, "model": {"default": "x"}}


@pytest.mark.parametrize("text", ['{"verified_at": 1e12, "profiles": []}', '{"verified_at": 1e12, "profiles": "x"}',
                                  '[]', '"text"', '{"verified_at": "soon", "profiles": {}}'])
def test_a_manifest_of_the_wrong_shape_is_unreadable(env, text):
    output = env["root"] / "proposer-manifest" / "review-profiles.json"
    output.parent.mkdir()
    output.write_text(text)
    change = bootstrap.plan_manifest(env["root"], harness.load(env["spec"]), output)
    assert (change.kind, change.reasons) == ("update", ["unreadable"])


def test_a_broken_reviewer_config_never_leaks_through_verify_or_the_bootstrap(env, capsys):
    assert run(env, "--apply") == 0
    config = env["root"] / "profiles" / "beta" / "config.yaml"
    config.write_text("model:\n  default: deepseek-v4.1-flash\n  api_key: synthetic-reviewer-secret: [unclosed\n")
    vap = bootstrap._verify_module()
    with pytest.raises(ValueError, match=r"^beta: config.yaml is not valid YAML$") as caught:
        vap.verify(env["root"], harness.load(env["spec"]))
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    # The bootstrap blocks on the profile itself (cannot parse) before it would run verify ...
    capsys.readouterr()
    assert run(env, "--apply") == 2
    out = capsys.readouterr().out
    assert "cannot parse" in out and "synthetic-reviewer-secret" not in out
    # ... and verify's own command line, whose output the bootstrap relays, says only that the YAML is invalid.
    output = env["root"] / "m.json"
    argv = ["--hermes-root", str(env["root"]), "--output", str(output), "--context-tokens", "32768",
            "--spec", str(env["spec"])]
    vap.attest_gateway = lambda hermes_root, explicit=None: {
        "api_server_max_normalized_text_length": None, "api_server_source": None}
    assert vap.main(argv) == 1
    captured = capsys.readouterr()
    assert "beta: config.yaml is not valid YAML; no manifest written" in captured.err
    assert "synthetic-reviewer-secret" not in captured.out + captured.err and not output.exists()


def test_the_bootstrap_relays_a_failed_verify_without_secrets(env, runner, capsys, monkeypatch):
    # verify fails after the bootstrap's own planning passed (the file broke in between): the relay stays clean.
    assert run(env, "--apply") == 0
    real = bootstrap.write_manifest

    def break_then_verify(root, spec_path, python, output, gateway_source=None):
        (Path(root) / "profiles" / "beta" / "config.yaml").write_text("api_key: synthetic-relay-secret: [x\n")
        return real(root, spec_path, python, output, gateway_source)

    monkeypatch.setattr(bootstrap, "write_manifest", break_then_verify)
    (env["root"] / "profiles" / "alpha" / "SOUL.md").write_text("drifted\n")
    capsys.readouterr()
    assert run(env, "--apply") == 2
    out = capsys.readouterr().out
    assert "beta: config.yaml is not valid YAML" in out and "blocked  manifest" in out
    assert "synthetic-relay-secret" not in out


def test_the_manifest_is_replaced_atomically(env, monkeypatch):
    import json

    assert run(env, "--apply") == 0
    output = env["root"] / "proposer-manifest" / "review-profiles.json"
    replaced = []
    vap = bootstrap._verify_module()
    real_replace = vap.os.replace
    monkeypatch.setattr(vap.os, "replace", lambda src, dst: (replaced.append((Path(src), Path(dst))),
                                                              real_replace(src, dst)))
    vap.attest_gateway = lambda hermes_root, explicit=None: {
        "api_server_max_normalized_text_length": None, "api_server_source": None}
    argv = ["--hermes-root", str(env["root"]), "--output", str(output), "--context-tokens", "32768",
            "--spec", str(env["spec"])]
    assert vap.main(argv) == 0
    assert len(replaced) == 1 and replaced[0][1] == output and replaced[0][0].parent == output.parent
    assert json.loads(output.read_text())["schema_version"] == "1.2"
    assert sorted(p.name for p in output.parent.iterdir()) == [output.name]  # no temp file left


# --- The container path (hermes/docker/, docker-compose.hermes.yml) ---


@pytest.fixture(autouse=True)
def no_api_server_key_in_env(monkeypatch):
    """The container path reads API_SERVER_KEY from the process environment; never let the host's leak into a test."""
    monkeypatch.delenv("API_SERVER_KEY", raising=False)


def test_a_container_takes_the_api_key_from_its_environment(env, monkeypatch, capsys):
    env["key"].write_text("# the key comes from the container's secret\n")
    (env["root"] / ".env").write_text("OTHER_KEY=synthetic-other-value\n")
    assert run(env, "--apply", systemd=True) == 2  # a host install still needs both files
    out = capsys.readouterr().out
    assert "missing keys: API_SERVER_KEY" in out and "root .env does not set API_SERVER_KEY" in out
    monkeypatch.setenv("API_SERVER_KEY", "synthetic-env-key-0003")
    assert run(env, "--check") == 1  # --no-systemd: the environment counts for the profiles and the root
    out = capsys.readouterr().out
    assert "update   root .env" in out and "+API_SERVER_KEY=<set>" in out
    assert run(env, "--apply") == 0
    assert read_env(env["root"] / "profiles" / "alpha" / ".env") == {"API_SERVER_KEY": "synthetic-env-key-0003"}
    # A multiplexing gateway reads its own key only from the root .env: the bootstrap writes it there, 0600.
    root_env = env["root"] / ".env"
    assert root_env.read_text() == "OTHER_KEY=synthetic-other-value\nAPI_SERVER_KEY=synthetic-env-key-0003\n"
    assert stat_mode(root_env) == 0o600 and not list(env["root"].glob(".env.bak-*"))
    assert "synthetic-env-key-0003" not in capsys.readouterr().out
    assert bootstrap.ensure_root(env["root"], harness.load(env["spec"]), {"API_SERVER_KEY": ""}).kind == "ok"
    root_env.write_text("OTHER_KEY=synthetic-other-value\n")
    assert bootstrap.ensure_root(env["root"], harness.load(env["spec"]), {"API_SERVER_KEY": ""}).kind == "blocked"


def test_a_container_key_replaces_the_one_upstream_generated(env, monkeypatch, capsys):
    env["key"].write_text("")  # the key comes only from the container's environment
    root_env = env["root"] / ".env"
    root_env.write_text(f"# seeded\nTERMINAL_TIMEOUT=60\nAPI_SERVER_KEY={ROOT_KEY}\n# API_SERVER_KEY=commented\n")
    monkeypatch.setenv("API_SERVER_KEY", "synthetic-env-key-0003")
    assert run(env, "--check") == 1
    out = capsys.readouterr().out
    assert "-API_SERVER_KEY=<set>" in out and "+API_SERVER_KEY=<changed>" in out and ROOT_KEY not in out
    assert run(env, "--apply") == 0
    assert root_env.read_text() == ("# seeded\nTERMINAL_TIMEOUT=60\n# API_SERVER_KEY=commented\n"
                                    "API_SERVER_KEY=synthetic-env-key-0003\n")
    assert bootstrap.plan_root_key(env["root"], "synthetic-env-key-0003").kind == "ok"
    assert bootstrap.plan_root_key(env["root"], None).kind == "ok"  # no key at all: the file is left alone


def test_the_key_file_wins_over_the_environment(env, monkeypatch):
    monkeypatch.setenv("API_SERVER_KEY", "synthetic-env-key-0003")
    assert run(env, "--apply") == 0
    assert read_env(env["root"] / "profiles" / "alpha" / ".env")["API_SERVER_KEY"] == API_KEY
    assert read_env(env["root"] / ".env")["API_SERVER_KEY"] == API_KEY  # the root and the profiles share one key


def test_a_host_install_never_writes_the_root_env(env, monkeypatch):
    monkeypatch.setenv("API_SERVER_KEY", "synthetic-env-key-0003")
    assert run(env, "--apply", systemd=True) == 0
    assert (env["root"] / ".env").read_text() == f"API_SERVER_KEY={ROOT_KEY}\n"


def test_gateway_source_names_the_install_tree(env, runner, capsys):
    import shutil

    shutil.rmtree(env["root"] / "hermes-agent")  # an image: the gateway's source is not under HERMES_HOME
    source = write_api_server(env["root"].parent / "opt-hermes", PATCHED)
    assert run(env, "--apply", "--gateway-source", str(source)) == 0
    verify = next(call for call in runner.calls if call[1:2] == [str(bootstrap.VERIFY_SCRIPT)])
    assert verify[-2:] == ["--gateway-source", str(source)]
    missing = env["root"].parent / "nowhere" / "api_server.py"
    assert run(env, "--check", "--gateway-source", str(missing)) == 2
    assert f"no gateway source found at {missing}" in capsys.readouterr().out


DOCKER = REPO / "hermes" / "docker"
OVERLAY = REPO / "docker-compose.hermes.yml"


class _ComposeLoader(yaml.SafeLoader):
    """Compose YAML: !override and !reset are merge directives on an ordinary node."""


for _tag in ("!override", "!reset"):
    _ComposeLoader.add_constructor(_tag, lambda loader, node: (
        loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode)
        else loader.construct_mapping(node, deep=True) if isinstance(node, yaml.MappingNode)
        else loader.construct_scalar(node)))


# The gate image (backend/Dockerfile's test stage, which sets FRONTEND_DIST) copies both compose files and hermes/:
# there a missing file is a failure, not a skip.
IN_GATE_IMAGE = bool(os.environ.get("FRONTEND_DIST"))


def _compose(path: Path) -> dict:
    if not path.is_file():
        assert not IN_GATE_IMAGE, f"{path.name} is missing from the gate image (backend/Dockerfile test stage)"
        pytest.skip(f"{path.name} is not in this checkout")
    return yaml.load(path.read_text(), Loader=_ComposeLoader)


def _script_argv(path: Path, program: str) -> list[str]:
    """The arguments a shell script passes to `program` (continuation lines joined, quotes dropped)."""
    import shlex

    text = path.read_text().replace("\\\n", " ")
    line = next(line for line in text.splitlines() if program in line and not line.lstrip().startswith("#"))
    words = shlex.split(line.split(program, 1)[1].split("||")[0])
    return words


def test_the_overlay_adds_a_hermes_service_on_loopback_with_its_volumes_and_healthcheck():
    overlay = _compose(OVERLAY)
    hermes = overlay["services"]["hermes"]
    assert hermes["build"]["dockerfile"] == "hermes/docker/Dockerfile"
    assert hermes["build"]["args"]["HERMES_UPSTREAM_IMAGE"] == overlay["services"]["hermes-upstream"]["image"]
    assert hermes["volumes"] == ["hermes_home:/opt/data", "hermes_manifest:/opt/manifest"]
    assert {"hermes_home", "hermes_manifest"} <= set(overlay["volumes"])
    [port] = hermes["ports"]
    assert port.startswith("127.0.0.1:") and port.endswith(":8642")
    test = " ".join(hermes["healthcheck"]["test"])
    assert "/v1/models" in test and "Authorization: Bearer" in test and "container_environment/API_SERVER_KEY" in test
    assert hermes["environment"]["API_SERVER_HOST"] == "0.0.0.0"  # inside the container; the port is loopback-only
    assert overlay["services"]["hermes-upstream"]["profiles"] == ["hermes-build"]  # build-only, never up


def test_the_overlay_pins_the_declared_hermes_version():
    overlay = _compose(OVERLAY)
    ref = f"v{harness.load().hermes_version}"
    upstream = overlay["services"]["hermes-upstream"]
    assert upstream["build"]["context"] == f"https://github.com/NousResearch/hermes-agent.git#${{HERMES_REF:-{ref}}}"
    assert overlay["services"]["hermes"]["build"]["args"]["HERMES_REF"] == f"${{HERMES_REF:-{ref}}}"
    dockerfile = (DOCKER / "Dockerfile").read_text()
    assert f"ARG HERMES_REF={ref}" in dockerfile
    assert f"ARG HERMES_UPSTREAM_IMAGE=proposer-hermes-upstream:{ref}" in dockerfile
    assert upstream["image"] == f"proposer-hermes-upstream:${{HERMES_REF:-{ref}}}"


def test_the_overlay_reads_secrets_from_operator_files_and_inlines_none():
    import re

    overlay = _compose(OVERLAY)
    assert overlay["secrets"] == {
        "hermes_api_key": {"file": "${HERMES_ENV_FILE:-${HOME}/.hermes/secrets/proposer-ceo-api.env}"},
        "hermes_profile_secrets": {"file": "${HERMES_PROFILE_SECRETS_FILE:-${HOME}/.hermes/secrets/hermes-profiles.env}"},
    }
    assert overlay["services"]["hermes"]["secrets"] == ["hermes_api_key", "hermes_profile_secrets"]
    assert overlay["services"]["backend"]["secrets"] == ["hermes_api_key"]
    for service in overlay["services"].values():
        for name, value in (service.get("environment") or {}).items():
            assert not bootstrap._secret_key(name) or str(value).startswith("/run/"), name
    text = OVERLAY.read_text()
    assert not re.search(r"(?m)^[^#\n]*\b[A-Z_]*(KEY|TOKEN|SECRET|PASSWORD)[A-Z_]*[ \t]*(=|:[ \t])[ \t]*[^\s$/#{]", text)


def test_the_overlay_points_the_backend_at_the_hermes_service():
    base, overlay = _compose(REPO / "docker-compose.yml"), _compose(OVERLAY)
    backend = overlay["services"]["backend"]
    assert backend["environment"]["HERMES_API_BASE"] == "http://hermes:8642"
    assert backend["environment"]["HERMES_API_KEY_FILE"] == "/run/secrets/hermes_api_key"
    manifest = backend["environment"]["HERMES_REVIEW_MANIFEST_FILE"]
    assert "hermes_manifest:/run/hermes-manifest:ro" in backend["volumes"]
    assert manifest == "/run/hermes-manifest/review-profiles.json"
    assert backend["depends_on"] == {"hermes": {"condition": "service_healthy"}}
    # !override replaces the backend's volumes: the base list without its two host-side Hermes binds, in step with it.
    host_binds = [v for v in base["services"]["backend"]["volumes"]
                  if v.endswith(":/run/secrets/hermes.env:ro") or v.endswith(":/run/hermes-manifest:ro")]
    assert len(host_binds) == 2
    kept = [v for v in base["services"]["backend"]["volumes"] if v not in host_binds]
    assert [v for v in backend["volumes"] if not v.startswith("hermes_manifest:")] == kept
    assert "volumes: !override" in OVERLAY.read_text()


def test_the_image_keeps_upstreams_init_and_ships_the_bootstrap_with_the_verify_script():
    dockerfile = (DOCKER / "Dockerfile").read_text()
    lines = [line for line in dockerfile.splitlines() if line and not line.startswith("#")]
    assert lines[:2] == ["ARG HERMES_UPSTREAM_IMAGE=proposer-hermes-upstream:v0.21.6", "FROM ${HERMES_UPSTREAM_IMAGE}"]
    assert not any(line.startswith("ENTRYPOINT") for line in lines)  # upstream's dispatcher execs s6's /init
    assert "COPY hermes /opt/proposer/hermes" in lines
    assert ("COPY backend/scripts/verify_adversarial_profiles.py "
            "/opt/proposer/backend/scripts/verify_adversarial_profiles.py") in lines
    assert "bootstrap.patch_cap(" in dockerfile and "change.kind == 'blocked' and sys.exit(2)" in dockerfile
    for script in ("00-proposer-env", "03-proposer-bootstrap"):
        assert f"COPY --chmod=0755 hermes/docker/cont-init.d/{script} /etc/cont-init.d/{script}" in lines
    assert "COPY hermes/docker/s6-rc.d/ /etc/s6-overlay/s6-rc.d/" in lines
    assert "ENV S6_BEHAVIOUR_IF_STAGE2_FAILS=2" in lines and lines[-1] == 'CMD [ "gateway", "run" ]'
    # The paths the image copies to are the ones bootstrap.py and the verify script resolve from.
    # (The backend image flattens backend/ into /app, so there the script is scripts/ beside hermes/.)
    assert bootstrap.VERIFY_SCRIPT.is_file()
    assert bootstrap.VERIFY_SCRIPT.relative_to(bootstrap.REPO) in (
        Path("backend/scripts/verify_adversarial_profiles.py"), Path("scripts/verify_adversarial_profiles.py"))


def test_the_container_bootstrap_runs_apply_without_systemd_into_the_volume():
    script = DOCKER / "cont-init.d" / "03-proposer-bootstrap"
    assert os.access(script, os.X_OK) and script.read_text().startswith("#!/command/with-contenv sh\n")
    argv = _script_argv(script, "/opt/proposer/hermes/bootstrap.py")
    assert argv[:4] == ["--apply", "--no-systemd", "--no-gateway-check", "--hermes-root"]
    args = bootstrap._parse([word.replace("$HERMES_HOME", "/opt/data") for word in argv])
    assert args.apply and args.no_systemd and args.no_gateway_check and args.hermes_root == Path("/opt/data")
    assert args.gateway_source == Path("/opt/hermes/gateway/platforms/api_server.py")
    assert str(args.manifest) == "$manifest" and str(args.api_key_file) == "$private/api.env"
    assert 'manifest="${PROPOSER_MANIFEST:-/opt/manifest/review-profiles.json}"' in script.read_text()
    assert "s6-setuidgid hermes" in script.read_text()  # the gateway's user owns what the bootstrap writes


def test_the_manifest_refresh_is_a_supervised_service_every_six_hours_at_most():
    service = DOCKER / "s6-rc.d" / "proposer-manifest"
    assert (service / "type").read_text().strip() == "longrun"
    assert (DOCKER / "s6-rc.d" / "user" / "contents.d" / "proposer-manifest").is_file()
    assert (service / "dependencies.d" / "base").is_file()
    run_script = service / "run"
    text = run_script.read_text()
    assert os.access(run_script, os.X_OK) and text.startswith("#!/command/with-contenv sh\n")
    assert 'interval="${PROPOSER_MANIFEST_INTERVAL_SECONDS:-21600}"' in text
    assert '[ "$interval" -gt 21600 ] && interval=21600' in text and 6 * 3600 == 21600
    argv = _script_argv(run_script, "verify_adversarial_profiles.py")
    assert "--context-tokens" not in argv  # context windows come from verified_models in the declaration
    assert argv[argv.index("--output") + 1] == "$manifest"
    assert argv[argv.index("--gateway-source") + 1] == "/opt/hermes/gateway/platforms/api_server.py"
    assert 'manifest="${PROPOSER_MANIFEST:-/opt/manifest/review-profiles.json}"' in text


def test_the_gateway_key_reaches_the_environment_before_upstream_generates_one():
    # Upstream's 01-hermes-setup writes a random API_SERVER_KEY into the root .env (which wins at runtime) unless the
    # container environment has one: 00-proposer-env sorts before it and puts the secret's key there.
    env_script = DOCKER / "cont-init.d" / "00-proposer-env"
    assert "00-proposer-env" < "01-hermes-setup" and "02-reconcile-profiles" < "03-proposer-bootstrap"  # run order
    text = env_script.read_text()
    assert os.access(env_script, os.X_OK) and text.startswith("#!/command/with-contenv sh\n")
    assert "/run/s6/container_environment/API_SERVER_KEY" in text and "umask 077" in text
    assert 'if [ -z "${API_SERVER_KEY:-}" ]' in text  # a key already in the environment is kept
    assert "echo" not in text.split("set -eu", 1)[1]  # nothing is printed, least of all the key


def test_the_key_line_parsers_match_the_bootstraps_env_reader(tmp_path):
    """00-proposer-env reads the key secret with sed; it must read the line bootstrap._read_env reads."""
    import shutil
    import subprocess

    if not shutil.which("sed"):
        pytest.skip("no sed")
    text = (DOCKER / "cont-init.d" / "00-proposer-env").read_text()
    expression = text.split("sed -n '", 1)[1].split("'", 1)[0]
    for line in ("API_SERVER_KEY=synthetic-a", "export API_SERVER_KEY=synthetic-b", "# API_SERVER_KEY=nope\nAPI_SERVER_KEY=c"):
        path = tmp_path / "api.env"
        path.write_text(line + "\n")
        out = subprocess.run(["sed", "-n", expression, str(path)], capture_output=True, text=True, check=True).stdout
        assert out.splitlines()[-1] == bootstrap._read_env(path)["API_SERVER_KEY"]


def test_the_gate_image_ships_what_the_container_tests_read():
    if not IN_GATE_IMAGE:
        pytest.skip("only inside the gate image")
    for path in (REPO / "docker-compose.yml", OVERLAY, DOCKER / "Dockerfile", REPO / "hermes" / "profiles.yaml"):
        assert path.is_file(), path


def test_the_manifest_refresh_attests_before_it_sleeps():
    # The bootstrap writes a manifest only when something is pending; after a long stop on an unchanged volume the
    # refresh's first pass is what makes it fresh, so it must not sleep first.
    loop = (DOCKER / "s6-rc.d" / "proposer-manifest" / "run").read_text().split("while :; do", 1)[1]
    assert loop.index("verify_adversarial_profiles.py") < loop.index('sleep "$interval"') < loop.index("done")


@pytest.mark.parametrize("line", ["API_SERVER_KEY=synthetic-secret-file-key", "export API_SERVER_KEY=synthetic-secret-file-key"])
def test_the_backend_reads_the_key_secret_format(tmp_path, monkeypatch, line):
    """/run/secrets/hermes_api_key carries the operator's API_SERVER_KEY=<key> line; the backend reads it as is."""
    from app.core import config

    path = tmp_path / "hermes_api_key"
    path.write_text(f"# the gateway key\n{line}\n")
    monkeypatch.setattr(config, "_dotenv_value", lambda names: None)
    monkeypatch.setenv("HERMES_API_KEY_FILE", str(path))
    config.get_settings.cache_clear()
    try:
        assert config.get_hermes_api_key() == "synthetic-secret-file-key"
    finally:
        monkeypatch.delenv("HERMES_API_KEY_FILE")
        config.get_settings.cache_clear()


def test_the_base_compose_mounts_the_manifest_directory_not_the_file():
    # Ruling AA: verify_adversarial_profiles.py replaces the manifest atomically (a new inode); a single-file bind
    # mount keeps the old inode, so the backend would read a frozen manifest that expires after 24 h.
    backend = _compose(REPO / "docker-compose.yml")["services"]["backend"]
    environment = backend["environment"]
    assert environment["HERMES_REVIEW_MANIFEST_FILE"] == "/run/hermes-manifest/review-profiles.json"
    assert environment["HERMES_REQUIRE_ATTESTATION"] == "${HERMES_REQUIRE_ATTESTATION:-true}"
    mounts = [v for v in backend["volumes"] if "manifest" in v]
    assert mounts == ["${HERMES_REVIEW_MANIFEST_DIR:-${HOME}/.hermes/proposer-manifest}:/run/hermes-manifest:ro"]
    assert not any(".json" in v or "/.hermes/secrets}" in v or v.split(":")[0].endswith("/secrets")
                   for v in backend["volumes"])
    # The host's writers (the bootstrap default and the timer's unit) write into that directory.
    root = Path("/home/u/.hermes")
    assert bootstrap.default_manifest(root) == root / "proposer-manifest" / "review-profiles.json"
    unit = (bootstrap.SYSTEMD / "proposer-review-manifest.service.in").read_text()
    assert "--output @HERMES_ROOT@/proposer-manifest/review-profiles.json" in unit
    assert "secrets" not in unit


def test_a_key_the_secrets_file_does_not_set_is_kept_from_the_profile(env):
    assert run(env, "--apply") == 0
    dest = env["root"] / "profiles" / "beta"
    (dest / ".env").write_text(f"API_SERVER_KEY={API_KEY}\nOLLAMA_API_KEY={OLLAMA_EXISTING}\n")
    os.chmod(dest / ".env", 0o600)
    env["secrets"].write_text("")
    assert plan(env)["beta"].kind == "ok"


def test_unit_diffs_mask_environment_values(env, capsys):
    (env["units"]).mkdir(exist_ok=True)
    gateway = env["units"] / "hermes-gateway.service"
    gateway.write_text('[Service]\nEnvironment="PATH=/synthetic/path"\nEnvironment="HERMES_HOME=/x"\n'
                       'Environment=SYNTHETIC_TOKEN=synthetic-unit-secret\n')
    change = bootstrap.install_units(env["root"], env["units"], "/opt/py/bin/python", repo=Path("/srv/proposer"))
    assert 'Environment="HERMES_HOME=<set>"' in change.diff and "-Environment=SYNTHETIC_TOKEN=<set>" in change.diff
    assert "synthetic-unit-secret" not in change.diff and "/synthetic/path" not in change.diff
    assert str(env["root"]) not in "".join(line for line in change.diff.splitlines() if "Environment" in line)


def test_repo_names_the_checkout_the_manifest_unit_runs_from(env, tmp_path):
    other = tmp_path / "main-checkout"
    (other / "backend" / "scripts").mkdir(parents=True)
    (other / "backend" / "scripts" / "verify_adversarial_profiles.py").write_text("")
    assert bootstrap._parse(["--repo", str(other)]).repo == other
    assert bootstrap._parse([]).repo == bootstrap.REPO
    units = bootstrap.render_units(env["root"], env["units"], "/py", repo=other)
    assert f"/py {other}/backend/scripts/verify_adversarial_profiles.py" in units["proposer-review-manifest.service"]
    assert run(env, "--check", "--repo", str(tmp_path / "not-a-checkout"), systemd=True) == 2


# Phase A: after the gateway check the bootstrap resolves each declared stale budget the way the running gateway does
# (its own interpreter, its venv, Hermes's own resolver, HERMES_HOME at the profile) and blocks on a mismatch.

REAL_RUN_COMMAND = bootstrap.run_command  # the autouse `runner` replaces it per test; one test below wants the real one
GATEWAY_PYTHON = "/opt/hermes/tools/bin/python3.14"
GATEWAY_SITE_PACKAGES = "/opt/hermes/installs/abc/venv/lib/python3.14/site-packages"


def fake_gateway_process(tmp_path, monkeypatch, pid=4242, interpreter=GATEWAY_PYTHON, site_packages=GATEWAY_SITE_PACKAGES):
    """/proc/<pid> of a gateway as a directory: exe links to the interpreter, maps names the venv's packages after
    lines that name no venv, and then a user site: the first site-packages in the maps is the one that counts."""
    proc = tmp_path / "proc"
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "exe").symlink_to(interpreter)
    (proc / str(pid) / "maps").write_text(
        f"00400000-00401000 r--p 00000000 08:20 100                              {interpreter}\n"
        "7f1c29000000-7f1c29021000 r--p 00000000 08:20 200                       /usr/lib/x86_64-linux-gnu/libc.so.6\n"
        f"7f1c2a000000-7f1c2a021000 r-xp 00000000 08:20 5253                      {site_packages}/pydantic_core/_core.so\n"
        f"7f1c2b000000-7f1c2b021000 r-xp 00000000 08:20 5254                      {site_packages}/yaml/_yaml.so (deleted)\n"
        "7f1c2c000000-7f1c2c021000 r-xp 00000000 08:20 5255                      /home/u/.local/lib/python3.14/site-packages/x/_x.so\n")
    monkeypatch.setattr(bootstrap, "PROC", proc)
    return proc


def test_the_budget_check_is_ok_when_resolved_equals_declared(env, monkeypatch):
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda root, profile, provider, model, pid: 1500.0)
    changes = bootstrap.check_stale_budgets(env["root"], harness.load(env["spec"]), pid=4242)
    assert [(c.profile, c.kind) for c in changes] == [("stale budget alpha", "ok")]  # beta declares none
    assert changes[0].reasons == []


def test_the_budget_check_reports_a_mismatch_as_blocked(env, monkeypatch):
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *a, **k: None)
    (change,) = bootstrap.check_stale_budgets(env["root"], harness.load(env["spec"]), pid=4242)
    assert change.kind == "blocked" and change.reasons == ["resolved None, declared 1500"]


@pytest.mark.parametrize("resolved", [600.0, 1499.5, float("inf")])
def test_the_budget_check_blocks_any_other_resolved_value_and_names_it(env, monkeypatch, resolved):
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *a, **k: resolved)
    (change,) = bootstrap.check_stale_budgets(env["root"], harness.load(env["spec"]), pid=4242)
    assert change.kind == "blocked" and change.reasons == [f"resolved {resolved}, declared 1500"]


def test_the_budget_check_asks_for_each_declaring_profile_with_its_own_provider_and_model(env, monkeypatch):
    calls = []
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *args: calls.append(args) or 1500.0)
    declaration = env["spec"].read_text().replace("    extra_env: [OLLAMA_API_KEY]\n",
                                                  "    extra_env: [OLLAMA_API_KEY]\n    stale_timeout_seconds: 900\n")
    env["spec"].write_text(declaration)
    changes = bootstrap.check_stale_budgets(env["root"], harness.load(env["spec"]), pid=4242)
    assert calls == [(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242),
                     (env["root"], "beta", "ollama-cloud", "deepseek-v4.1-flash", 4242)]
    # beta declares 900 and the stand-in resolves 1500: one profile ok, the other blocked, each on its own number.
    assert [(c.profile, c.kind) for c in changes] == [("stale budget alpha", "ok"), ("stale budget beta", "blocked")]
    assert changes[1].reasons == ["resolved 1500.0, declared 900"]


def test_the_budget_check_blocks_every_declaring_profile_when_no_gateway_runs(env, monkeypatch):
    def never(*args):
        raise AssertionError("there is no process to resolve against")

    monkeypatch.setattr(bootstrap, "resolve_stale_budget", never)
    (change,) = bootstrap.check_stale_budgets(env["root"], harness.load(env["spec"]), pid=None)
    assert (change.profile, change.kind) == ("stale budget alpha", "blocked")
    assert change.reasons == ["no running gateway to resolve against"]


def test_a_budget_resolver_that_cannot_run_blocks_with_its_own_reason_not_as_a_resolved_none(env, monkeypatch):
    reason = "the gateway's Python exited 1: ModuleNotFoundError: No module named 'ruamel'"

    def broken(*args):
        raise bootstrap.Blocked(reason)

    monkeypatch.setattr(bootstrap, "resolve_stale_budget", broken)
    (change,) = bootstrap.check_stale_budgets(env["root"], harness.load(env["spec"]), pid=4242)
    assert (change.profile, change.kind, change.reasons) == ("stale budget alpha", "blocked", [reason])


def test_the_budget_check_has_nothing_to_resolve_when_no_profile_declares_a_budget(env, monkeypatch):
    env["spec"].write_text(env["spec"].read_text().replace("    stale_timeout_seconds: 1500\n", ""))
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *a: pytest.fail("nothing declared, nothing resolved"))
    assert bootstrap.check_stale_budgets(env["root"], harness.load(env["spec"]), pid=None) == []


def test_resolve_stale_budget_runs_the_gateways_own_python_isolated_at_the_profile(env, tmp_path, monkeypatch):
    fake_gateway_process(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", "/synthetic/bin:/usr/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_HOME", "/somewhere/else")  # nothing the operator's shell exports may redirect Hermes
    monkeypatch.setenv("PYTHONPATH", "/somewhere/else")
    seen = []

    def fake(argv, env=None):
        seen.append((list(argv), env))
        return subprocess.CompletedProcess(argv, 0, "1500.0\n", "")

    monkeypatch.setattr(bootstrap, "run_command", fake)
    assert bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242) == 1500.0
    ((argv, environment),) = seen
    assert argv[0] == GATEWAY_PYTHON and argv[1] == "-I"  # the process's own interpreter, isolated from PYTHON* and cwd
    # The values ride as arguments, never spliced into the code: the Hermes checkout, the venv's packages, the question.
    assert argv[-4:] == [str(env["root"] / "hermes-agent"), GATEWAY_SITE_PACKAGES, "openai-codex", "gpt-6-astra"]
    assert environment == {"PATH": "/synthetic/bin:/usr/bin", "HOME": str(tmp_path / "home"),
                           "HERMES_HOME": str(env["root"] / "profiles" / "alpha")}
    assert "openai-codex" not in argv[argv.index("-c") + 1] and "gpt-6-astra" not in argv[argv.index("-c") + 1]


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [("1500.0\n", 1500.0), ("None\n", None), ("600.0", 600.0), ("a line Hermes printed on import\n1500.0\n", 1500.0)],
    ids=["float", "none", "no-newline", "noise-before-the-answer"],
)
def test_resolve_stale_budget_reads_the_answer_the_resolver_prints(env, tmp_path, monkeypatch, stdout, expected):
    fake_gateway_process(tmp_path, monkeypatch)
    monkeypatch.setattr(bootstrap, "run_command", lambda argv, env=None: subprocess.CompletedProcess(argv, 0, stdout, ""))
    assert bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242) == expected


@pytest.mark.parametrize(
    ("completed", "reason"),
    [
        (subprocess.CompletedProcess([], 1, "", "Traceback (most recent call last):\n  File \"<string>\", line 1, in <module>\n"
                                               "ModuleNotFoundError: No module named 'ruamel'\n"),
         "the gateway's Python exited 1: ModuleNotFoundError: No module named 'ruamel'"),
        (subprocess.CompletedProcess([], 2, "", ""), "the gateway's Python exited 2"),
        (subprocess.CompletedProcess([], 0, "<Response 200>\n", ""), "unreadable answer"),
        (subprocess.CompletedProcess([], 0, "", ""), "unreadable answer"),
    ],
    ids=["import-error", "silent-failure", "not-a-number", "no-answer"],
)
def test_resolve_stale_budget_blocks_on_a_run_that_did_not_answer(env, tmp_path, monkeypatch, completed, reason):
    fake_gateway_process(tmp_path, monkeypatch)
    monkeypatch.setattr(bootstrap, "run_command", lambda argv, env=None: completed)
    with pytest.raises(bootstrap.Blocked) as caught:
        bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242)
    assert reason in str(caught.value)


@pytest.mark.parametrize("failure", [FileNotFoundError(2, "No such file or directory"),
                                     subprocess.TimeoutExpired(["python"], 300)], ids=["no-interpreter", "hung"])
def test_resolve_stale_budget_blocks_when_the_gateways_python_cannot_run(env, tmp_path, monkeypatch, failure):
    fake_gateway_process(tmp_path, monkeypatch)

    def failing(argv, env=None):
        raise failure

    monkeypatch.setattr(bootstrap, "run_command", failing)
    with pytest.raises(bootstrap.Blocked, match="cannot run the gateway's Python"):
        bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242)


def test_resolve_stale_budget_reads_a_memory_map_that_is_not_all_utf8(env, tmp_path, monkeypatch):
    fake_gateway_process(tmp_path, monkeypatch)
    maps = bootstrap.PROC / "4242" / "maps"
    maps.write_bytes(b"7f00-7f01 r--p 0 08:20 1  /opt/odd\xff\xfename.so\n" + maps.read_bytes())
    seen = []
    monkeypatch.setattr(bootstrap, "run_command",
                        lambda argv, env=None: seen.append(argv) or subprocess.CompletedProcess(argv, 0, "1500.0\n", ""))
    assert bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242) == 1500.0
    assert seen[0][-3] == GATEWAY_SITE_PACKAGES


def test_resolve_stale_budget_blocks_when_the_process_or_its_venv_cannot_be_found(env, tmp_path, monkeypatch):
    fake_gateway_process(tmp_path, monkeypatch)
    monkeypatch.setattr(bootstrap, "run_command", lambda *a, **k: pytest.fail("nothing to run without a venv"))
    with pytest.raises(bootstrap.Blocked, match="cannot read the gateway process 9999"):  # no such pid under /proc
        bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 9999)
    (bootstrap.PROC / "4242" / "maps").write_text("00400000-00401000 r--p 00000000 08:20 100  /usr/bin/python3.14\n")
    with pytest.raises(bootstrap.Blocked, match="no site-packages in the gateway's memory map"):
        bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242)
    (bootstrap.PROC / "4242" / "exe").unlink()
    with pytest.raises(bootstrap.Blocked, match="cannot read the gateway process 4242"):
        bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242)


def stub_hermes(root: Path, site_packages: Path) -> None:
    """A hermes-agent whose resolver behaves as Hermes's does: it imports its config loader inside a try and answers
    None when that fails (so a venv without the loader's dependency reads as "no budget"), else reads the profile's
    budget.txt. The loader needs a package only the venv carries."""
    package = root / "hermes-agent" / "hermes_cli"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "config.py").write_text("import a_package_only_the_venv_has\n")
    (package / "timeouts.py").write_text(
        "import os\n"
        "from pathlib import Path\n\n\n"
        "def get_provider_stale_timeout(provider, model=None):\n"
        "    try:\n"
        "        from hermes_cli import config  # noqa: F401\n"
        "    except Exception:\n"
        "        return None\n"
        "    budget = Path(os.environ['HERMES_HOME']) / 'budget.txt'\n"
        "    ok = (provider, model) == ('openai-codex', 'gpt-6-astra') and budget.is_file()\n"
        "    return float(budget.read_text()) if ok else None\n")
    site_packages.mkdir(parents=True)
    (site_packages / "a_package_only_the_venv_has.py").write_text("")


def test_resolve_stale_budget_end_to_end_against_a_stand_in_hermes(env, tmp_path, monkeypatch):
    # The real command line, run for real (the interpreter is this one): the checkout and the venv reach sys.path, the
    # profile reaches HERMES_HOME, and the answer comes back as a float or None.
    venv = tmp_path / "venv" / "lib" / "python3.14" / "site-packages"
    stub_hermes(env["root"], venv)
    fake_gateway_process(tmp_path, monkeypatch, interpreter=sys.executable, site_packages=str(venv))
    monkeypatch.setattr(bootstrap, "run_command", REAL_RUN_COMMAND)
    profile = env["root"] / "profiles" / "alpha"
    profile.mkdir(parents=True)
    assert bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242) is None  # no budget yet
    (profile / "budget.txt").write_text("1500")
    assert bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242) == 1500.0
    assert bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "another-model", 4242) is None


def test_resolve_stale_budget_never_reads_a_venv_that_cannot_load_hermes_as_no_budget(env, tmp_path, monkeypatch):
    # The false negative this check exists to avoid: Hermes's resolver swallows the failed import and says None, which
    # would read as "the profile declares no budget". A venv that lacks the loader's dependency must block, loudly.
    stub_hermes(env["root"], tmp_path / "the-right-venv" / "site-packages")
    wrong = tmp_path / "another-venv" / "site-packages"
    wrong.mkdir(parents=True)
    fake_gateway_process(tmp_path, monkeypatch, interpreter=sys.executable, site_packages=str(wrong))
    monkeypatch.setattr(bootstrap, "run_command", REAL_RUN_COMMAND)
    (env["root"] / "profiles" / "alpha").mkdir(parents=True)
    (env["root"] / "profiles" / "alpha" / "budget.txt").write_text("1500")
    with pytest.raises(bootstrap.Blocked, match="No module named 'a_package_only_the_venv_has'"):
        bootstrap.resolve_stale_budget(env["root"], "alpha", "openai-codex", "gpt-6-astra", 4242)


def host_argv(env, *flags, gateway=None):
    """The bootstrap's command line as on the host: systemd mode (so there is a pid to resolve against) with the
    gateway check on (`gateway` is the fake) or off. The pid is a stand-in and /proc has no launcher to read, so the
    gateway source is named."""
    source = env["root"] / "hermes-agent" / "gateway" / "platforms" / "api_server.py"
    check = ["--gateway-url", gateway.url] if gateway else ["--no-gateway-check"]
    return [*flags, *check, "--unit-dir", str(env["units"]), "--python", "/opt/py/bin/python",
            "--gateway-source", str(source), "--spec", str(env["spec"]), "--hermes-root", str(env["root"]),
            "--api-key-file", str(env["key"]), "--secrets-file", str(env["secrets"])]


def test_the_budget_check_runs_in_the_gateway_check_and_only_when_nothing_is_pending(env, runner, capsys, monkeypatch):
    resolved = []
    monkeypatch.setattr(bootstrap, "_gateway_pid", lambda: 4242)
    monkeypatch.setattr(bootstrap, "resolve_stale_budget",
                        lambda root, profile, provider, model, pid: resolved.append((profile, pid)) or 1500.0)
    gateway = Gateway({"alpha", "beta"}, API_KEY)
    try:
        # Changes pending (nothing is built yet): the gateway is not asked and no budget is resolved.
        assert bootstrap.main(host_argv(env, "--check", gateway=gateway)) == 1
        out = capsys.readouterr().out
        assert "gateway  check skipped: changes pending" in out and "stale budget" not in out
        assert gateway.paths == [] and resolved == []
        # After --apply the gateway is asked, then each profile that declares a budget is resolved (beta declares none).
        assert bootstrap.main(host_argv(env, "--apply", gateway=gateway)) == 0
        out = capsys.readouterr().out
        assert "ok       gateway /p/alpha" in out and "ok       gateway /p/beta" in out
        assert "ok       stale budget alpha\n" in out and "stale budget beta" not in out
        assert out.index("gateway /p/beta") < out.index("stale budget alpha")  # the budgets follow the gateway check
        assert resolved == [("alpha", 4242)]
        # A clean --check does the same; with --no-gateway-check neither the gateway nor the budgets are asked.
        assert bootstrap.main(host_argv(env, "--check", gateway=gateway)) == 0
        assert "ok       stale budget alpha\n" in capsys.readouterr().out and len(resolved) == 2
        gateway.paths.clear()
        assert bootstrap.main(host_argv(env, "--check")) == 0
        assert "stale budget" not in capsys.readouterr().out and len(resolved) == 2 and gateway.paths == []
    finally:
        gateway.close()


def test_a_stale_budget_the_gateway_does_not_resolve_fails_the_run_with_exit_2(env, capsys, monkeypatch):
    monkeypatch.setattr(bootstrap, "_gateway_pid", lambda: 4242)
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *args: 1500.0)
    gateway = Gateway({"alpha", "beta"}, API_KEY)
    try:
        assert bootstrap.main(host_argv(env, "--apply", gateway=gateway)) == 0
        capsys.readouterr()
        monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *args: None)  # the live profile lost its block
        assert bootstrap.main(host_argv(env, "--check", gateway=gateway)) == 2
        out = capsys.readouterr().out
        assert "ok       gateway /p/alpha" in out
        assert "blocked  stale budget alpha  (resolved None, declared 1500)" in out
        monkeypatch.setattr(bootstrap, "_gateway_pid", lambda: None)  # no gateway process to read
        assert bootstrap.main(host_argv(env, "--check", gateway=gateway)) == 2
        assert "blocked  stale budget alpha  (no running gateway to resolve against)" in capsys.readouterr().out
    finally:
        gateway.close()


def test_the_budget_check_resolves_against_the_gateway_the_apply_restarted(env, runner, capsys, monkeypatch):
    # The pid read before the apply is the old process; a restart replaces it, so the budgets are resolved against the
    # pid the gateway has once it answers.
    restarted = ["systemctl", "--user", "restart", "hermes-gateway.service"]
    monkeypatch.setattr(bootstrap, "_gateway_pid", lambda: 222 if restarted in runner.calls else 111)
    pids = []
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda root, profile, provider, model, pid: pids.append(pid) or 1500.0)
    gateway = Gateway({"alpha", "beta"}, API_KEY)
    try:
        assert bootstrap.main(host_argv(env, "--apply", gateway=gateway)) == 0
        assert restarted in runner.calls and pids == [222]
    finally:
        gateway.close()


def test_the_budget_check_is_skipped_without_systemd_and_says_so(env, capsys, monkeypatch):
    # A container has no systemd to name the gateway's process (and the gateway starts after the bootstrap): nothing to
    # resolve against, so the check is skipped aloud rather than blocked, and no process lookup is made.
    monkeypatch.setattr(bootstrap, "_gateway_pid", lambda: pytest.fail("no systemd, no process lookup"))
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *args: pytest.fail("nothing to resolve against"))
    assert run(env, "--apply") == 0
    gateway = Gateway({"alpha", "beta"}, API_KEY)
    try:
        argv = ["--check", "--no-systemd", "--gateway-url", gateway.url, "--spec", str(env["spec"]),
                "--hermes-root", str(env["root"]), "--api-key-file", str(env["key"]), "--secrets-file", str(env["secrets"])]
        capsys.readouterr()
        assert bootstrap.main(argv) == 0
        out = capsys.readouterr().out
        assert "ok       gateway /p/alpha" in out and "stale budget  check skipped: --no-systemd" in out
    finally:
        gateway.close()


def test_a_profile_applied_before_its_stale_budget_was_declared_updates_by_the_providers_block_alone(env, capsys):
    """The deploy migration path (spec D6): the live specialists' config.yaml files were written before
    stale_timeout_seconds existed. --check reports exactly the providers block as the update, --apply writes it (and keeps
    the file it replaced as config.yaml.bak-<stamp>, the exact pre-deploy state), and --check is then clean."""
    declared = env["spec"].read_text()
    env["spec"].write_text(declared.replace("    stale_timeout_seconds: 1500\n", ""))
    assert run(env, "--apply") == 0
    env["spec"].write_text(declared)
    capsys.readouterr()
    assert run(env, "--check") == 1
    out = capsys.readouterr().out
    assert "update   alpha" in out and "ok       beta" in out
    lines = plan(env)["alpha"].diff.splitlines()
    assert [line for line in lines if line.startswith("+") and not line.startswith("+++")] == [
        "+providers:", "+  openai-codex:", "+    models:", "+      gpt-6-astra:", "+        stale_timeout_seconds: 1500"]
    assert not [line for line in lines if line.startswith("-") and not line.startswith("---")]
    assert lines[0] == "--- a/config.yaml" and not any(name in line for line in lines for name in ("SOUL.md", ".env"))
    assert run(env, "--apply") == 0
    (backup,) = (env["root"] / "profiles" / "alpha").glob("config.yaml.bak-*")
    assert "providers" not in yaml.safe_load(backup.read_text())
    assert run(env, "--check") == 0 and {c.kind for c in plan(env).values()} == {"ok"}


def test_a_blocked_gateway_check_skips_the_budget_check_with_one_note(env, capsys, monkeypatch):
    """With a gateway that does not serve every profile, or does not answer, there is nothing trustworthy to resolve
    against: the budgets are not asked, and one note replaces a derivative blocked line per declared budget. The run still
    exits 2 on the gateway's own lines."""
    monkeypatch.setattr(bootstrap, "_gateway_pid", lambda: 4242)
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *args: 1500.0)
    served = Gateway({"alpha", "beta"}, API_KEY)
    try:
        assert bootstrap.main(host_argv(env, "--apply", gateway=served)) == 0
    finally:
        served.close()
    monkeypatch.setattr(bootstrap, "resolve_stale_budget", lambda *args: pytest.fail("a blocked gateway is not asked"))
    half = Gateway({"beta"}, API_KEY)  # alpha is not served
    try:
        capsys.readouterr()
        assert bootstrap.main(host_argv(env, "--check", gateway=half)) == 2
        out = capsys.readouterr().out
        assert "blocked  gateway /p/alpha  (HTTP 404 from /p/alpha/v1/models)" in out
        assert out.count("stale budget") == 1 and "stale budget  check skipped: the gateway check is blocked" in out
    finally:
        half.close()
    assert bootstrap.main(host_argv(env, "--check", gateway=half)) == 2  # nothing listens on its port any more
    out = capsys.readouterr().out
    assert "blocked  gateway  (gateway not reachable at" in out
    assert out.count("stale budget") == 1 and "stale budget  check skipped: the gateway check is blocked" in out


def test_the_backend_sees_hermes_state_read_only_except_the_request_queue():
    for compose in (REPO / "docker-compose.yml", REPO / "docker-compose.hermes.yml"):
        volumes = yaml.safe_load(compose.read_text().replace("!override", ""))["services"]["backend"]["volumes"]
        hermes = [v for v in volumes if ":/app/hermes" in v]
        assert hermes == ["./hermes/state:/app/hermes/state:ro", "./hermes/state/requests:/app/hermes/state/requests"], compose


PENDING = ("profile {} has a pending override in hermes/state/profile-overrides.yaml that is not applied; "
           "apply it or remove the entry")


def test_a_pending_override_outside_only_names_the_profile(env, capsys):
    """A rotation's --only apply attests every profile: one with an unapplied override is named, not a bare exit."""
    assert run(env, "--apply") == 0
    state = env["decl"] / "state"
    state.mkdir()
    (state / "profile-overrides.yaml").write_text(
        "alpha:\n  model: grok-4.6\nbeta:\n  model: gpt-6-astra\n")
    capsys.readouterr()

    assert run(env, "--apply", "--only", "alpha") == 2

    out = capsys.readouterr().out
    assert f"blocked  manifest: {PENDING.format('beta')}" in out
    assert "exited 1" not in out
    assert PENDING.format("beta") + "; no manifest written" in out  # the verify script's own line, indented


def test_an_applied_override_attests_through_the_bootstrap(env):
    assert run(env, "--apply") == 0
    state = env["decl"] / "state"
    state.mkdir()
    (state / "profile-overrides.yaml").write_text("beta:\n  model: gpt-6-astra\n")
    assert run(env, "--apply", "--only", "beta") == 0


# --- a provider's sign-in key reaches a profile rotated onto it (I2) ------------------------------------------------

def _rotate_alpha_onto_ollama(env):
    state = env["decl"] / "state"
    state.mkdir()
    (state / "profile-overrides.yaml").write_text(
        "alpha: {model: deepseek-v4.1-flash, provider: ollama-cloud, base_url: 'https://ollama.com/v1'}\n")


def test_a_profile_rotated_onto_ollama_cloud_gets_its_key_name_rendered(env):
    _rotate_alpha_onto_ollama(env)
    assert harness.load(env["spec"], apply_overrides=False).profiles["alpha"].extra_env == ()
    assert harness.load(env["spec"]).profiles["alpha"].extra_env == ("OLLAMA_API_KEY",)
    change = plan(env)["alpha"]
    assert change.kind == "create" and change.missing_keys == []
    bootstrap.apply_profiles([change], env["root"])
    # Key names only: no assertion here compares or prints a value.
    assert sorted(read_env(env["root"] / "profiles" / "alpha" / ".env")) == ["API_SERVER_KEY", "OLLAMA_API_KEY"]
    key_lines = [line for line in change.diff.splitlines() if "OLLAMA_API_KEY=" in line]
    assert key_lines and all(line.endswith("=<set>") for line in key_lines)


def test_a_rotated_profile_without_the_key_anywhere_is_blocked_by_key_name(env):
    _rotate_alpha_onto_ollama(env)
    env["secrets"].write_text("# operator secrets\n")
    change = plan(env)["alpha"]
    assert change.kind == "blocked" and change.missing_keys == ["OLLAMA_API_KEY"]


def test_the_manifest_call_passes_no_context_tokens(tmp_path, monkeypatch):
    """The window per model comes from verified_models; the verify script still accepts the flag for old units."""
    calls = []
    monkeypatch.setattr(bootstrap, "run_command", lambda argv, *args, **kwargs: calls.append(argv))
    bootstrap.write_manifest(tmp_path, tmp_path / "profiles.yaml", "python", tmp_path / "out" / "manifest.json")
    assert len(calls) == 1 and "--context-tokens" not in calls[0]
    assert "--context-tokens" not in (bootstrap.SYSTEMD / "proposer-review-manifest.service.in").read_text()


# The northstar-spine token reaches the image build only as the BuildKit secret `spine_token`: a build argument is
# kept in the image history on the machine that built it.
def test_dockerfile_takes_no_token_argument():
    dockerfile = REPO / "backend" / "Dockerfile"
    if not dockerfile.is_file():
        assert not IN_GATE_IMAGE, "backend/Dockerfile is missing from the gate image (its test stage copies it)"
        pytest.skip("backend/Dockerfile is not in this checkout")
    lines = [line for line in dockerfile.read_text().splitlines() if not line.lstrip().startswith("#")]
    assert not [line for line in lines if "ARG SPINE_READ_TOKEN" in line or "$SPINE_READ_TOKEN" in line
                or "${SPINE_READ_TOKEN" in line]
    assert any("--mount=type=secret,id=spine_token" in line for line in lines)

    compose = _compose(REPO / "docker-compose.yml")
    assert compose["secrets"] == {"spine_token": {"environment": "SPINE_READ_TOKEN"}}
    built = {name: service["build"] for name, service in compose["services"].items() if "build" in service}
    assert built, "no service builds from the Dockerfile"
    for name, build in built.items():
        assert "SPINE_READ_TOKEN" not in str(build.get("args", "")), f"{name} passes the token as a build argument"
        if build.get("dockerfile") == "backend/Dockerfile":
            assert build.get("secrets") == ["spine_token"], f"{name} does not mount the secret spine_token"


# Phase 11 (criterion 8, FB-23): the souls are shared by every workspace's runtime, so none names the internal vendor;
# the request names the vendor (prepared_by). The visual souls fix no palette: the style comes from the request.
SOULS = REPO / "hermes" / "souls"
HEX_COLOUR = __import__("re").compile(r"#[0-9A-Fa-f]{3}(?:[0-9A-Fa-f]{3})?\b")


def test_no_soul_names_the_internal_vendor():
    named = sorted(p.name for p in SOULS.glob("*.md") if "hoyack" in p.read_text().lower())
    assert named == []


@pytest.mark.parametrize("name", ["art-director.md", "cover-judge.md"])
def test_the_visual_souls_fix_no_palette(name):
    text = (SOULS / name).read_text()
    assert not HEX_COLOUR.search(text)
    for colour in ("navy", "electric blue", "amber"):
        assert colour not in text.lower()
    assert "request" in text  # the style and palette come from the request


def test_every_declared_profile_renders_a_non_empty_soul(env):
    changes = bootstrap.plan_profiles(env["root"], harness.load(), env["key"], env["secrets"])
    assert changes
    for change in changes:
        assert change.soul.strip(), change.profile
        assert not change.soul.lstrip().startswith(bootstrap.PLACEHOLDER), change.profile


def test_setup_extractor_is_a_specialist_without_extra_credentials():
    profile = harness.load().profiles["setup-extractor"]
    assert profile.kind == "specialist" and list(profile.roles) == ["setup"]
    assert not profile.extra_env
    instructions = (REPO / "hermes/souls/setup-extractor.md").read_text()
    for requirement in ("verbatim", "200 characters", "internal costs", "rate floors", "only JSON"):
        assert requirement in instructions


def test_chat_mcp_token_is_required_and_stays_in_the_chat_env_only(env, capsys):
    declaration = yaml.safe_load(SPEC)
    alpha = declaration["profiles"]["alpha"]
    alpha.update(roles=[], extra_env=["NORTHSTAR_TOOLS_KEY"], mcp_servers={"northstar": {
        "url": "http://bridge.test/mcp", "headers": {"Authorization": "Bearer ${NORTHSTAR_TOOLS_KEY}"}, "timeout": 120,
    }})
    env["spec"].write_text(yaml.safe_dump(declaration))
    assert plan(env)["alpha"].missing_keys == ["NORTHSTAR_TOOLS_KEY"]
    env["secrets"].write_text(env["secrets"].read_text() + "NORTHSTAR_TOOLS_KEY=synthetic-chat-token\n")
    assert run(env, "--apply") == 0
    profiles = env["root"] / "profiles"
    config = (profiles / "alpha/config.yaml").read_text()
    assert yaml.safe_load(config)["mcp_servers"] == alpha["mcp_servers"]
    assert "synthetic-chat-token" not in config
    assert read_env(profiles / "alpha/.env")["NORTHSTAR_TOOLS_KEY"] == "synthetic-chat-token"
    assert "NORTHSTAR_TOOLS_KEY" not in read_env(profiles / "beta/.env")
    assert plan(env)["alpha"].kind == "ok"
    captured = capsys.readouterr()
    assert "synthetic-chat-token" not in captured.out + captured.err
