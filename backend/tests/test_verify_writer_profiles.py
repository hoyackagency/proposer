"""The host attestation covers the two writer-side Hermes profiles when they are provisioned (roadmap quick win 7)."""

import importlib.util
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


@pytest.fixture
def hermes_root(tmp_path) -> Path:
    (tmp_path / "config.yaml").write_text("{}\n")
    for name, model in REVIEWERS.items():
        write_profile(tmp_path, name, isolated_config(model))
    return tmp_path


def test_writer_profiles_are_attested_with_the_reviewer_record_shape(hermes_root, capsys):
    write_profile(hermes_root, "proposal-writer", isolated_config("gpt-6-astra"), soul="# Writer\n")
    write_profile(hermes_root, "art-director", isolated_config("gpt-5.6-sol"), soul="# Art director\n")
    manifest = vap.verify(hermes_root, 32768)
    assert set(manifest["profiles"]) == set(REVIEWERS) | set(WRITERS)
    writer = manifest["profiles"]["proposal-writer"]
    assert set(writer) == set(manifest["profiles"]["adversary-ceo-sol"])
    assert writer["model"] == "gpt-6-astra" and writer["context_tokens"] == 32768
    assert writer["tools_enabled"] is False and writer["memory_enabled"] is False and writer["fallback_enabled"] is False
    assert writer["reasoning_effort"] == "high" and writer["max_turns"] == 4
    assert len(writer["config_sha256"]) == 64 and len(writer["persona_sha256"]) == 64
    assert writer["persona_sha256"] != manifest["profiles"]["art-director"]["persona_sha256"]
    assert capsys.readouterr().err == ""


def test_the_writer_model_is_recorded_not_asserted(hermes_root):
    # Hermes owns the writer's model; the attestation records what config.yaml says. The context window given on the
    # command line was verified for the four reviewer models only, so a writer on another model records none.
    write_profile(hermes_root, "proposal-writer", isolated_config("kimi-k2-thinking"))
    manifest = vap.verify(hermes_root, 32768)
    assert manifest["profiles"]["proposal-writer"]["model"] == "kimi-k2-thinking"
    assert manifest["profiles"]["proposal-writer"]["context_tokens"] is None


def test_a_missing_writer_profile_is_a_warning_not_a_failure(hermes_root, capsys):
    manifest = vap.verify(hermes_root, 32768)
    assert set(manifest["profiles"]) == set(REVIEWERS)
    err = capsys.readouterr().err
    assert "warning" in err.lower() and "proposal-writer" in err and "art-director" in err


@pytest.mark.parametrize(
    "break_isolation",
    [
        lambda cfg: cfg["platform_toolsets"].__setitem__("api_server", ["web"]),
        lambda cfg: cfg["memory"].__setitem__("memory_enabled", True),
        lambda cfg: cfg["memory"].__setitem__("user_profile_enabled", True),
        lambda cfg: cfg.__setitem__("fallback_model", "gpt-5.6-sol"),
        lambda cfg: cfg["agent"].__setitem__("disabled_toolsets", []),
    ],
    ids=["api_server tools", "memory", "user profile", "fallback", "x_search"],
)
def test_an_unisolated_writer_profile_fails_the_manifest(hermes_root, break_isolation):
    cfg = isolated_config("gpt-6-astra")
    break_isolation(cfg)
    write_profile(hermes_root, "proposal-writer", cfg)
    with pytest.raises(ValueError, match="proposal-writer"):
        vap.verify(hermes_root, 32768)


def test_reviewer_attestation_is_unchanged_by_writer_profiles(hermes_root):
    before = vap.verify(hermes_root, 32768)["profiles"]
    write_profile(hermes_root, "proposal-writer", isolated_config("gpt-6-astra"))
    after = vap.verify(hermes_root, 32768)["profiles"]
    assert {name: after[name] for name in REVIEWERS} == before
