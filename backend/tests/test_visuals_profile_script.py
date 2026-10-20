"""provision_art_director_profile: clones a no-tools reviewer profile, writes the SOUL, copies only the gateway key."""

import importlib.util
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "provision_art_director_profile.py"
# The souls live in hermes/souls/ at the repo root (/app/hermes in the image).
HERMES = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists()) / "hermes"
SOUL = HERMES / "souls" / "art-director.md"


def load():
    spec = importlib.util.spec_from_file_location("provision_art_director_profile", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hermes(tmp_path):
    source = tmp_path / "profiles" / "adversary-ceo-sol"
    source.mkdir(parents=True)
    # Deliberately non-compliant, so each override in the script has an effect the tests can see.
    (source / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": "gpt-5.6-sol", "provider": "openai-codex"},
        "agent": {"max_turns": 4, "reasoning_effort": "high"},
        "platform_toolsets": {"cli": [], "api_server": ["terminal"]},
        "memory": {"memory_enabled": True, "user_profile_enabled": True},
    }))
    (source / "SOUL.md").write_text("# Reviewer\n")
    (source / ".env").write_text("API_SERVER_KEY=synthetic\nUNRELATED_SECRET=never-copy\n")
    return tmp_path


def test_dry_run_writes_nothing(hermes) -> None:
    assert load().provision(hermes) == "would-create"
    assert not (hermes / "profiles" / "art-director").exists()


def test_apply_creates_the_profile(hermes) -> None:
    assert load().provision(hermes, apply=True) == "created"
    dest = hermes / "profiles" / "art-director"
    cfg = yaml.safe_load((dest / "config.yaml").read_text())
    assert cfg["model"]["default"] == "gpt-5.6-sol" and cfg["agent"]["reasoning_effort"] == "medium"
    assert cfg["platform_toolsets"]["api_server"] == [] and cfg["memory"]["memory_enabled"] is False
    assert cfg["memory"]["user_profile_enabled"] is False
    assert "x_search" in cfg["agent"]["disabled_toolsets"]
    assert (dest / "SOUL.md").read_text() == SOUL.read_text()
    env = dest / ".env"
    assert env.read_text() == "API_SERVER_KEY=synthetic\n" and env.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in (hermes / "profiles").iterdir() if p.name.startswith(".")] == []


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        ([], ["x_search"]),
        (["web"], ["web", "x_search"]),
        (["x_search"], ["x_search"]),
        (["web", "x_search"], ["web", "x_search"]),
    ],
    ids=["empty-list", "others-kept", "x-search-only", "no-duplicate"],
)
def test_x_search_is_added_once_and_existing_entries_are_kept(hermes, listed, expected) -> None:
    source = hermes / "profiles" / "adversary-ceo-sol" / "config.yaml"
    cfg = yaml.safe_load(source.read_text())
    cfg["agent"]["disabled_toolsets"] = listed
    source.write_text(yaml.safe_dump(cfg))
    assert load().provision(hermes, apply=True) == "created"
    created = yaml.safe_load((hermes / "profiles" / "art-director" / "config.yaml").read_text())
    assert created["agent"]["disabled_toolsets"] == expected


def test_existing_profile_is_never_overwritten_unless_updating_the_soul(hermes) -> None:
    script = load()
    script.provision(hermes, apply=True)
    soul = hermes / "profiles" / "art-director" / "SOUL.md"
    soul.write_text("edited")
    assert script.provision(hermes, apply=True) == "exists" and soul.read_text() == "edited"
    assert script.provision(hermes, apply=False, update_soul=True) == "would-update-soul" and soul.read_text() == "edited"
    assert script.provision(hermes, apply=True, update_soul=True) == "soul-updated" and soul.read_text() == SOUL.read_text()


def test_missing_gateway_key_is_an_error(hermes) -> None:
    (hermes / "profiles" / "adversary-ceo-sol" / ".env").write_text("OTHER=1\n")
    with pytest.raises(ValueError, match="API_SERVER_KEY"):
        load().provision(hermes, apply=True)
