"""The host attestation covers the two writer-side Hermes profiles when they are provisioned (roadmap quick win 7).

A writer profile that cannot be attested never stops the manifest the reviewers need: it is left out with a warning,
and the command exits non-zero afterwards so the timer unit still shows the problem (review fix 1)."""

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

# The script is a host script, not a package: load it from its file, as test_verify_gateway_cap.py does.
_spec = importlib.util.spec_from_file_location(
    "verify_adversarial_profiles",
    Path(__file__).parents[1] / "scripts" / "verify_adversarial_profiles.py",
)
vap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vap)

REVIEWERS = {
    f"adversary-{role}-{family}": model
    for family, model in (
        ("sol", "gpt-5.6-sol"),
        ("astra", "gpt-6-astra"),
        ("deepseek", "deepseek-v4.1-flash"),
        ("grok", "grok-4.6"),
    )
    for role in ("ceo", "cfo", "coo", "cto")
}
WRITERS = ("proposal-writer", "art-director")
UNKNOWN_GATEWAY = {"api_server_max_normalized_text_length": None, "api_server_source": None}


def isolated_config(model: str) -> dict:
    """What the provisioning scripts write: no API-server tools, memory off, X Search disabled, no fallback."""
    return {
        "model": {"default": model, "provider": "openai-codex"},
        "agent": {"reasoning_effort": "high", "max_turns": 4, "disabled_toolsets": ["x_search"]},
        "platform_toolsets": {"cli": [], "api_server": []},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
    }


def write_profile(root: Path, name: str, cfg: dict, soul: str = "# Persona\n") -> Path:
    directory = root / "profiles" / name
    directory.mkdir(parents=True)
    (directory / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    (directory / "SOUL.md").write_text(soul)
    return directory


def with_config(change):
    """A profile-directory mutation that rewrites config.yaml after `change` edits the parsed mapping."""

    def mutate(directory: Path) -> None:
        cfg = yaml.safe_load((directory / "config.yaml").read_text())
        change(cfg)
        (directory / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))

    return mutate


@pytest.fixture
def hermes_root(tmp_path) -> Path:
    (tmp_path / "config.yaml").write_text("{}\n")
    for name, model in REVIEWERS.items():
        write_profile(tmp_path, name, isolated_config(model))
    return tmp_path


def run_main(root: Path, monkeypatch) -> tuple[int, dict]:
    """The script's command line against root. The gateway lookup is stubbed: it reads this host's service."""
    monkeypatch.setattr(vap, "attest_gateway", lambda hermes_root, explicit=None: dict(UNKNOWN_GATEWAY))
    output = root / "manifest.json"
    code = vap.main(["--hermes-root", str(root), "--output", str(output), "--context-tokens", "32768"])
    return code, json.loads(output.read_text())


def warning_for(err: str, name: str) -> str:
    lines = [line for line in err.splitlines() if line.startswith(f"warning: {name}: ")]
    assert len(lines) == 1, err
    return lines[0]


def test_writer_profiles_are_attested_with_the_reviewer_record_shape(hermes_root, monkeypatch, capsys):
    write_profile(hermes_root, "proposal-writer", isolated_config("gpt-6-astra"), soul="# Writer\n")
    write_profile(hermes_root, "art-director", isolated_config("gpt-5.6-sol"), soul="# Art director\n")
    code, manifest = run_main(hermes_root, monkeypatch)
    assert code == 0
    assert set(manifest["profiles"]) == set(REVIEWERS) | set(WRITERS)
    writer = manifest["profiles"]["proposal-writer"]
    assert set(writer) == set(manifest["profiles"]["adversary-ceo-sol"])
    assert writer["model"] == "gpt-6-astra" and writer["context_tokens"] == 32768
    assert writer["tools_enabled"] is False and writer["memory_enabled"] is False and writer["fallback_enabled"] is False
    assert writer["reasoning_effort"] == "high" and writer["max_turns"] == 4
    assert len(writer["config_sha256"]) == 64 and len(writer["persona_sha256"]) == 64
    assert writer["persona_sha256"] != manifest["profiles"]["art-director"]["persona_sha256"]
    assert manifest["gateway"] == UNKNOWN_GATEWAY
    assert capsys.readouterr().err == ""


def test_the_writer_model_is_recorded_not_asserted(hermes_root):
    # Hermes owns the writer's model; the attestation records what config.yaml says. The context window given on the
    # command line was verified for the four reviewer models only, so a writer on another model records none.
    write_profile(hermes_root, "proposal-writer", isolated_config("kimi-k2-thinking"))
    manifest = vap.verify(hermes_root, 32768)
    assert manifest["profiles"]["proposal-writer"]["model"] == "kimi-k2-thinking"
    assert manifest["profiles"]["proposal-writer"]["context_tokens"] is None


def test_a_missing_writer_profile_is_a_warning_and_a_clean_exit(hermes_root, monkeypatch, capsys):
    code, manifest = run_main(hermes_root, monkeypatch)
    assert code == 0
    assert set(manifest["profiles"]) == set(REVIEWERS)
    err = capsys.readouterr().err
    for name in WRITERS:
        assert "not provisioned" in warning_for(err, name) and warning_for(err, name).endswith("; not attested")


@pytest.mark.parametrize(
    "mutate, reason",
    [
        pytest.param(with_config(lambda cfg: cfg["platform_toolsets"].__setitem__("api_server", ["web"])), "isolation",
                     id="api_server tools"),
        pytest.param(with_config(lambda cfg: cfg["memory"].__setitem__("memory_enabled", True)), "isolation", id="memory"),
        pytest.param(with_config(lambda cfg: cfg["memory"].__setitem__("user_profile_enabled", True)), "isolation",
                     id="user profile"),
        pytest.param(with_config(lambda cfg: cfg.__setitem__("fallback_model", "gpt-5.6-sol")), "isolation", id="fallback"),
        pytest.param(with_config(lambda cfg: cfg["agent"].__setitem__("disabled_toolsets", [])), "isolation", id="x_search"),
        pytest.param(with_config(lambda cfg: cfg.__setitem__("model", "gpt-6-astra")), "no model", id="string model"),
        pytest.param(with_config(lambda cfg: cfg.pop("model")), "no model", id="missing model"),
        pytest.param(lambda directory: (directory / "config.yaml").write_text("model: [unclosed\n"), "not valid YAML",
                     id="yaml error"),
        pytest.param(lambda directory: (directory / "config.yaml").unlink(), "config.yaml is missing", id="missing config"),
        pytest.param(lambda directory: (directory / "SOUL.md").unlink(), "SOUL.md is missing", id="missing soul"),
    ],
)
def test_an_unattestable_writer_profile_is_left_out_with_a_warning_and_a_nonzero_exit(
    hermes_root, monkeypatch, capsys, mutate, reason
):
    mutate(write_profile(hermes_root, "proposal-writer", isolated_config("gpt-6-astra")))
    write_profile(hermes_root, "art-director", isolated_config("gpt-5.6-sol"))
    code, manifest = run_main(hermes_root, monkeypatch)
    assert code != 0
    # The reviewers and the other writer are still attested; the broken writer is simply absent.
    assert set(manifest["profiles"]) == set(REVIEWERS) | {"art-director"}
    assert {name: info["model"] for name, info in manifest["profiles"].items() if name in REVIEWERS} == REVIEWERS
    err = capsys.readouterr().err
    warning = warning_for(err, "proposal-writer")
    assert reason in warning and warning.endswith("; not attested")
    if reason == "no model":
        assert "isolation" not in warning  # the cause is the model line, not tools, memory or fallback
    assert "error:" in err and "proposal-writer" in err.rsplit("error:", 1)[1]


def test_verify_never_raises_for_a_writer_profile(hermes_root):
    # verify() keeps its contract for callers that want only the manifest: a broken writer is left out, no exception.
    write_profile(hermes_root, "proposal-writer", isolated_config("gpt-6-astra"))
    (hermes_root / "profiles" / "proposal-writer" / "SOUL.md").unlink()
    manifest = vap.verify(hermes_root, 32768)
    assert set(manifest["profiles"]) == set(REVIEWERS)


def test_reviewer_attestation_is_unchanged_by_writer_profiles(hermes_root):
    before = vap.verify(hermes_root, 32768)["profiles"]
    write_profile(hermes_root, "proposal-writer", isolated_config("gpt-6-astra"))
    after = vap.verify(hermes_root, 32768)["profiles"]
    assert {name: after[name] for name in REVIEWERS} == before
