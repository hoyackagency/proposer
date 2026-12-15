"""The host attestation covers every profile declared in hermes/profiles.yaml (WS18; roadmap quick win 7).

A non-reviewer profile that is missing or cannot be attested never stops the manifest the reviewers need: it is left
out with a warning, and the command exits non-zero afterwards so the timer unit still shows the problem (review fix 1).
"""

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

SPEC = vap.harness.load()
REVIEWERS = {name: profile.model for name, profile in SPEC.profiles.items() if profile.kind == "reviewer"}
# Every declared profile that is not a reviewer: the specialists and the art-director.
WRITERS = {name: p.model for name, p in SPEC.profiles.items() if p.kind != "reviewer"}
UNKNOWN_GATEWAY = {"api_server_max_normalized_text_length": None, "api_server_source": None}


def isolated_config(model: str) -> dict:
    """What the bootstrap writes: no API-server tools, memory off, optional toolsets disabled, no fallback."""
    return {
        "model": {"default": model, "provider": "ollama"},
        "agent": {"reasoning_effort": "high", "max_turns": 4, "disabled_toolsets": ["x_search", "mobile_device"]},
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


def write_writers(root: Path, skip=()) -> None:
    for name, model in WRITERS.items():
        if name not in skip:
            write_profile(root, name, isolated_config(model), soul=f"# {name}\n")


def warning_for(err: str, name: str) -> str:
    lines = [line for line in err.splitlines() if line.startswith(f"warning: {name}: ")]
    assert len(lines) == 1, err
    return lines[0]


def test_the_declaration_is_the_reviewer_set_plus_the_writers():
    seats = {
        f"adversary-{role}-{family}"
        for family in ("sol", "astra", "deepseek", "grok")
        for role in ("ceo", "cfo", "coo", "cto")
    }
    assert set(REVIEWERS) == seats
    assert all(REVIEWERS.values())
    assert {"proposal-writer", "art-director", "proposal-estimator", "commitment-auditor"} <= set(WRITERS)


def test_every_declared_profile_is_attested_with_the_reviewer_record_shape(hermes_root, monkeypatch, capsys):
    write_writers(hermes_root)
    code, manifest = run_main(hermes_root, monkeypatch)
    assert code == 0
    assert manifest["schema_version"] == "1.2"
    assert set(manifest["profiles"]) == set(REVIEWERS) | set(WRITERS) == set(SPEC.profiles)
    writer = manifest["profiles"]["proposal-writer"]
    assert set(writer) == set(manifest["profiles"]["adversary-ceo-sol"])
    assert writer["model"] == SPEC.profiles["proposal-writer"].model
    # Context comes from verified_models in the declaration, never from --context-tokens; null for a model not listed.
    assert writer["context_tokens"] == SPEC.verified_models.get(writer["model"])
    assert {manifest["profiles"][name]["context_tokens"] for name in REVIEWERS} == {131072, 262144}
    assert writer["tools_enabled"] is False and writer["memory_enabled"] is False and writer["fallback_enabled"] is False
    assert writer["reasoning_effort"] == "high" and writer["max_turns"] == 4
    assert len(writer["config_sha256"]) == 64 and len(writer["persona_sha256"]) == 64
    assert writer["persona_sha256"] != manifest["profiles"]["art-director"]["persona_sha256"]
    assert manifest["gateway"] == UNKNOWN_GATEWAY
    assert capsys.readouterr().err == ""


def test_the_writer_model_is_recorded_not_asserted(hermes_root):
    # Hermes owns the writer's model; the attestation records what config.yaml says. A model outside verified_models
    # records no context window.
    write_profile(hermes_root, "proposal-writer", isolated_config("kimi-k2-thinking"))
    manifest = vap.verify(hermes_root)
    assert manifest["profiles"]["proposal-writer"]["model"] == "kimi-k2-thinking"
    assert manifest["profiles"]["proposal-writer"]["context_tokens"] is None


def test_a_missing_declared_profile_is_a_warning_and_a_nonzero_exit(hermes_root, monkeypatch, capsys):
    write_writers(hermes_root, skip={"proposal-pricing"})
    code, manifest = run_main(hermes_root, monkeypatch)
    assert code == 1
    assert set(manifest["profiles"]) == set(SPEC.profiles) - {"proposal-pricing"}
    err = capsys.readouterr().err
    assert [line for line in err.splitlines() if line.startswith("warning:")] == [warning_for(err, "proposal-pricing")]
    assert "not provisioned" in warning_for(err, "proposal-pricing")
    assert "proposal-pricing (not provisioned)" in err.rsplit("error:", 1)[1]


def test_no_writer_provisioned_lists_every_one(hermes_root, monkeypatch, capsys):
    code, manifest = run_main(hermes_root, monkeypatch)
    assert code == 1 and set(manifest["profiles"]) == set(REVIEWERS)
    err = capsys.readouterr().err
    for name in WRITERS:
        assert "not provisioned" in warning_for(err, name) and warning_for(err, name).endswith("; not attested")


def test_a_missing_reviewer_stops_the_manifest(hermes_root):
    import shutil

    shutil.rmtree(hermes_root / "profiles" / "adversary-cto-grok")
    with pytest.raises(ValueError, match="adversary-cto-grok: not provisioned"):
        vap.verify(hermes_root)


def test_a_reviewer_on_another_model_stops_the_manifest(hermes_root):
    with_config(lambda cfg: cfg["model"].__setitem__("default", "gpt-6-astra"))(
        hermes_root / "profiles" / "adversary-ceo-sol")
    with pytest.raises(ValueError, match="adversary-ceo-sol"):
        vap.verify(hermes_root)


ROOT_CHAIN = "fallback_providers:\n  - {provider: xai-oauth, model: grok-4.7, base_url: https://api.x.ai/v1}\n"


def test_a_root_fallback_chain_is_inherited_by_a_profile_that_does_not_opt_out(hermes_root):
    (hermes_root / "config.yaml").write_text(ROOT_CHAIN)
    with pytest.raises(ValueError, match="isolation is not accepted"):
        vap.verify(hermes_root)


def test_an_explicit_empty_chain_opts_out_of_the_root_chain(hermes_root):
    # What the harness renders (fallback_providers: []): Updraft's root chain no longer reaches a Proposer profile.
    (hermes_root / "config.yaml").write_text(ROOT_CHAIN)
    for name in REVIEWERS:
        with_config(lambda cfg: cfg.__setitem__("fallback_providers", []))(hermes_root / "profiles" / name)
    assert set(vap.verify(hermes_root)["profiles"]) >= set(REVIEWERS)


def test_spec_option_attests_another_declaration(hermes_root, monkeypatch, tmp_path_factory, capsys):
    decl = tmp_path_factory.mktemp("decl")
    reviewers = "".join(
        f"  {name}:\n    kind: reviewer\n    roles: []\n    model: {model}\n    provider: p\n    base_url: u\n"
        f"    reasoning_effort: high\n    max_turns: 4\n    soul: s.md\n    extra_env: []\n"
        for name, model in REVIEWERS.items()
    )
    (decl / "profiles.yaml").write_text(
        "hermes_version: '1'\nroot: {config: {}, api_server: {env: [API_SERVER_KEY]}, message_cap: 1048576}\nprofiles:\n"
        + reviewers
        + "  extra-one:\n    kind: specialist\n    roles: [x]\n    model: m\n    provider: p\n    base_url: u\n"
        "    reasoning_effort: max\n    max_turns: 4\n    soul: s.md\n    extra_env: []\n"
    )
    monkeypatch.setattr(vap, "attest_gateway", lambda hermes_root, explicit=None: dict(UNKNOWN_GATEWAY))
    output = hermes_root / "manifest.json"
    argv = ["--hermes-root", str(hermes_root), "--output", str(output), "--context-tokens", "32768",
            "--spec", str(decl / "profiles.yaml")]
    assert vap.main(argv) == 1
    assert "extra-one (not provisioned)" in capsys.readouterr().err
    write_profile(hermes_root, "extra-one", isolated_config("m"))
    assert vap.main(argv) == 0
    assert set(json.loads(output.read_text())["profiles"]) == set(REVIEWERS) | {"extra-one"}


def test_hermes_client_reads_the_new_manifest(hermes_root, monkeypatch):
    from app.core.config import get_settings
    from app.services import hermes_client

    write_writers(hermes_root)
    code, manifest = run_main(hermes_root, monkeypatch)
    assert code == 0
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(hermes_root / "manifest.json"))
    record = hermes_client.manifest_profile("proposal-estimator")
    assert record == manifest["profiles"]["proposal-estimator"] and record["model"] == "qwen4:35b-a3b-q4_K_M"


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
    write_writers(hermes_root)
    mutate(hermes_root / "profiles" / "proposal-writer")
    code, manifest = run_main(hermes_root, monkeypatch)
    assert code != 0
    # The reviewers and the other writers are still attested; the broken writer is simply absent.
    assert set(manifest["profiles"]) == set(SPEC.profiles) - {"proposal-writer"}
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
    manifest = vap.verify(hermes_root)
    assert set(manifest["profiles"]) == set(REVIEWERS)


def test_reviewer_attestation_is_unchanged_by_writer_profiles(hermes_root):
    before = vap.verify(hermes_root)["profiles"]
    write_profile(hermes_root, "proposal-writer", isolated_config("gpt-6-astra"))
    after = vap.verify(hermes_root)["profiles"]
    assert {name: after[name] for name in REVIEWERS} == before


# --- a pending override names its profile (C1) ------------------------------------------------------------------------

PENDING = ("profile {} has a pending override in hermes/state/profile-overrides.yaml that is not applied; "
           "apply it or remove the entry")


def _declaration_with_override(tmp_path_factory, overrides: dict) -> Path:
    decl = tmp_path_factory.mktemp("repo-hermes")
    (decl / "profiles.yaml").write_bytes(vap.harness.DEFAULT.read_bytes())
    (decl / "state").mkdir()
    (decl / "state" / "profile-overrides.yaml").write_text(yaml.safe_dump(overrides))
    return decl / "profiles.yaml"


def test_a_pending_reviewer_override_stops_the_manifest_with_the_profile_named(hermes_root, tmp_path_factory):
    write_writers(hermes_root)
    spec_path = _declaration_with_override(tmp_path_factory, {"adversary-ceo-sol": {"model": "grok-4.6"}})
    with pytest.raises(ValueError) as caught:
        vap.attest(hermes_root, vap.harness.load(spec_path),
                   declared=vap.harness.load(spec_path, apply_overrides=False))
    assert str(caught.value) == PENDING.format("adversary-ceo-sol")


def test_a_pending_writer_override_fails_attestation_with_the_profile_named(
        hermes_root, tmp_path_factory, monkeypatch, capsys):
    """A writer still never stops the reviewers' manifest: it is left out, named, and the command exits 1."""
    write_writers(hermes_root)
    spec_path = _declaration_with_override(tmp_path_factory, {"proposal-writer": {"model": "grok-4.6"}})
    monkeypatch.setattr(vap, "attest_gateway", lambda hermes_root, explicit=None: dict(UNKNOWN_GATEWAY))
    output = hermes_root / "manifest.json"
    code = vap.main(["--hermes-root", str(hermes_root), "--output", str(output), "--context-tokens", "32768",
                     "--spec", str(spec_path)])
    assert code == 1
    assert PENDING.format("proposal-writer") in capsys.readouterr().err
    assert "proposal-writer" not in json.loads(output.read_text())["profiles"]


def test_the_manifest_refresh_names_a_pending_override(hermes_root, tmp_path_factory, monkeypatch, capsys):
    """The 24 h refresh unit runs the script with the default declaration (no --spec)."""
    write_writers(hermes_root)
    spec_path = _declaration_with_override(tmp_path_factory, {"adversary-cto-grok": {"model": "gpt-6-astra"}})
    monkeypatch.setattr(vap.harness, "DEFAULT", spec_path)
    monkeypatch.setattr(vap, "attest_gateway", lambda hermes_root, explicit=None: dict(UNKNOWN_GATEWAY))
    output = hermes_root / "manifest.json"
    code = vap.main(["--hermes-root", str(hermes_root), "--output", str(output), "--context-tokens", "32768"])
    assert code == 1
    err = capsys.readouterr().err
    assert PENDING.format("adversary-cto-grok") in err
    assert err.strip() != "error: no manifest written"
    assert not output.exists()


def test_an_applied_override_attests(hermes_root, tmp_path_factory, monkeypatch):
    write_writers(hermes_root)
    spec_path = _declaration_with_override(tmp_path_factory, {"proposal-writer": {"model": "grok-4.6"}})
    with_config(lambda cfg: cfg["model"].__setitem__("default", "grok-4.6"))(hermes_root / "profiles" / "proposal-writer")
    manifest, problems = vap.attest(hermes_root, vap.harness.load(spec_path),
                                    declared=vap.harness.load(spec_path, apply_overrides=False))
    assert problems == [] and "proposal-writer" in manifest["profiles"]


def test_every_pending_reviewer_is_named_in_one_message(hermes_root, tmp_path_factory):
    write_writers(hermes_root)
    spec_path = _declaration_with_override(
        tmp_path_factory, {"adversary-ceo-sol": {"model": "grok-4.6"}, "adversary-cto-grok": {"model": "gpt-6-astra"}})
    with pytest.raises(ValueError) as caught:
        vap.attest(hermes_root, vap.harness.load(spec_path),
                   declared=vap.harness.load(spec_path, apply_overrides=False))
    message = str(caught.value)
    assert "adversary-ceo-sol" in message and "adversary-cto-grok" in message
    assert "pending overrides in hermes/state/profile-overrides.yaml" in message


def test_the_seeded_verified_models_cover_the_reviewer_models_at_their_declared_windows():
    assert {m: SPEC.verified_models.get(m) for m in set(REVIEWERS.values())} == {
        "qwen4:35b-a3b-q4_K_M": 262144,
        "gpt-oss:20b": 131072,
        "nemotron-cascade-2:30b-a3b-q4_K_M": 262144,
    }


def test_context_tokens_come_from_verified_models_not_the_command_line(hermes_root, tmp_path, monkeypatch):
    spec_path = tmp_path / "spec" / "profiles.yaml"
    spec_path.parent.mkdir()
    data = yaml.safe_load(vap.harness.DEFAULT.read_text())
    for name, entry in data["profiles"].items():
        entry["soul"] = str(vap.harness.DEFAULT.parent / entry["soul"])
    spec_path.write_text(yaml.safe_dump(data))
    write_writers(hermes_root, skip=("proposal-writer",))
    write_profile(hermes_root, "proposal-writer", isolated_config("kimi-k2-thinking"))
    monkeypatch.setattr(vap, "attest_gateway", lambda hermes_root, explicit=None: dict(UNKNOWN_GATEWAY))
    output = hermes_root / "manifest.json"
    vap.main(["--hermes-root", str(hermes_root), "--output", str(output), "--context-tokens", "32768",
              "--spec", str(spec_path)])
    profiles = json.loads(output.read_text())["profiles"]
    assert profiles["adversary-ceo-astra"]["context_tokens"] == 131072
    assert profiles["adversary-ceo-sol"]["context_tokens"] == 262144
    assert profiles["proposal-writer"]["context_tokens"] is None
