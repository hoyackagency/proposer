"""WS18: hermes/bootstrap.py builds and updates Hermes profiles from the declared set, against a fake Hermes root."""

import os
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
root: {config: {}, api_server: true, message_cap: 1}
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
    return {"spec": decl / "profiles.yaml", "root": root, "key": key_file, "secrets": secrets, "decl": decl}


def run(env, *flags):
    return bootstrap.main([*flags, "--spec", str(env["spec"]), "--hermes-root", str(env["root"]),
                           "--api-key-file", str(env["key"]), "--secrets-file", str(env["secrets"])])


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
    assert cfg["agent"]["max_turns"] == 4 and cfg["agent"]["disabled_toolsets"] == ["x_search"]
    assert cfg["platform_toolsets"] == {"cli": [], "api_server": []}
    assert cfg["memory"] == {"memory_enabled": False, "user_profile_enabled": False}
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
    assert run(env, "--check") == 0
    out = capsys.readouterr().out
    assert "ok" in out and "alpha" in out
    assert {c.kind for c in plan(env).values()} == {"ok"}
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
    # The operator set the profile's own key by hand; an undeclared key is dropped.
    (dest / ".env").write_text(f"API_SERVER_KEY={API_KEY}\nOLLAMA_API_KEY={OLLAMA_EXISTING}\nSTRAY_KEY=synthetic-stray\n")
    os.chmod(dest / ".env", 0o644)
    capsys.readouterr()
    assert run(env, "--check") == 1
    change = plan(env)["beta"]
    assert change.kind == "update" and "-STRAY_KEY=<set>" in change.diff
    assert run(env, "--apply") == 0
    assert read_env(dest / ".env") == {"API_SERVER_KEY": API_KEY, "OLLAMA_API_KEY": OLLAMA_EXISTING}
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
    assert run(env, "--apply", "--only", "alpha") == 0
    assert [p.name for p in (env["root"] / "profiles").iterdir()] == ["alpha"]
    capsys.readouterr()
    assert run(env, "--check", "--only", "alpha") == 0
    assert "beta" not in capsys.readouterr().out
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
