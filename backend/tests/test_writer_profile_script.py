"""provision_writer_profile: a tool-less writer profile cloned from art-director with its own model, persona and key."""

import importlib.util
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "provision_writer_profile.py"
# The souls live in hermes/souls/ at the repo root (/app/hermes in the image).
HERMES = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists()) / "hermes"
SOUL = HERMES / "souls" / "proposal-writer.md"


def load():
    spec = importlib.util.spec_from_file_location("provision_writer_profile", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hermes(tmp_path):
    source = tmp_path / "profiles" / "art-director"
    source.mkdir(parents=True)
    # Deliberately non-compliant, so each override in the script has an effect the tests can see.
    (source / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": "gpt-5.6-sol", "provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex"},
        "agent": {"max_turns": 9, "reasoning_effort": "medium", "disabled_toolsets": ["web"]},
        "platform_toolsets": {"cli": ["terminal"], "api_server": ["terminal"]},
        "memory": {"memory_enabled": True, "user_profile_enabled": True},
        "fallback_model": "gpt-5.6-sol",
        "terminal": {"cwd": "/home/hoyack/adversarial-proposals"},
        # The gateway's /toolsets never lists MCP servers, so the live preflight could not catch one.
        "mcp_servers": {"proposer": {"command": "proposer-mcp", "timeout": 300}},
    }))
    (source / "SOUL.md").write_text("# Art director\n")
    (source / ".env").write_text("API_SERVER_KEY=synthetic\nUNRELATED_SECRET=never-copy\n")
    return tmp_path


def test_dry_run_writes_nothing(hermes) -> None:
    assert load().provision(hermes) == "would-create"
    assert not (hermes / "profiles" / "proposal-writer").exists()


def test_apply_creates_the_astra_max_profile(hermes) -> None:
    assert load().provision(hermes, apply=True) == "created"
    dest = hermes / "profiles" / "proposal-writer"
    cfg = yaml.safe_load((dest / "config.yaml").read_text())
    assert cfg["model"] == {"default": "gpt-6-astra", "provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex"}
    assert cfg["agent"]["reasoning_effort"] == "max" and cfg["agent"]["max_turns"] == 4
    assert cfg["agent"]["disabled_toolsets"] == ["web", "x_search"]
    assert cfg["platform_toolsets"] == {"cli": [], "api_server": []}
    assert cfg["memory"] == {"memory_enabled": False, "user_profile_enabled": False}
    assert "fallback_model" not in cfg and cfg["terminal"] == {"cwd": "/home/hoyack/adversarial-proposals"}
    assert "mcp_servers" not in cfg
    assert (dest / "SOUL.md").read_text() == SOUL.read_text()
    env = dest / ".env"
    assert env.read_text() == "API_SERVER_KEY=synthetic\n" and env.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in (hermes / "profiles").iterdir() if p.name.startswith(".")] == []


def test_another_writer_is_the_same_command_with_a_model(hermes) -> None:
    script = load()
    result = script.provision(hermes, apply=True, name="kimi-writer", model="kimi-k2.5", provider="custom",
                              base_url="https://api.moonshot.ai/v1", reasoning="high")
    assert result == "created"
    cfg = yaml.safe_load((hermes / "profiles" / "kimi-writer" / "config.yaml").read_text())
    assert cfg["model"] == {"default": "kimi-k2.5", "provider": "custom", "base_url": "https://api.moonshot.ai/v1"}
    assert cfg["agent"]["reasoning_effort"] == "high" and cfg["platform_toolsets"]["api_server"] == []


def test_an_unknown_reasoning_level_is_refused_before_anything_is_read(hermes) -> None:
    with pytest.raises(ValueError, match="reasoning must be one of"):
        load().provision(hermes, apply=True, reasoning="turbo")
    assert not (hermes / "profiles" / "proposal-writer").exists()


def test_existing_profile_is_never_overwritten_unless_updating_the_soul(hermes) -> None:
    script = load()
    script.provision(hermes, apply=True)
    soul = hermes / "profiles" / "proposal-writer" / "SOUL.md"
    soul.write_text("edited")
    assert script.provision(hermes, apply=True) == "exists" and soul.read_text() == "edited"
    assert script.provision(hermes, apply=False, update_soul=True) == "would-update-soul" and soul.read_text() == "edited"
    assert script.provision(hermes, apply=True, update_soul=True) == "soul-updated" and soul.read_text() == SOUL.read_text()


def test_missing_gateway_key_is_an_error(hermes) -> None:
    (hermes / "profiles" / "art-director" / ".env").write_text("OTHER=1\n")
    with pytest.raises(ValueError, match="API_SERVER_KEY"):
        load().provision(hermes, apply=True)
