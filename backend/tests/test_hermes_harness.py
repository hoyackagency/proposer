"""WS18: the declarative Hermes profile set (hermes/profiles.yaml, hermes/souls/) and its loader/renderer."""

import copy
import dataclasses
import json
import re
import sys
from pathlib import Path

import pytest

# hermes/ sits at the repo root on the host and at /app/hermes in the image: walk up until it is found.
REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
sys.path.insert(0, str(REPO))

from hermes import harness  # noqa: E402

PROVIDER = "ollama"


def queue_url(name):
    """Each profile reaches local Ollama through its own ollama-mq queue path, so the queue knows the caller's class."""
    return f"http://host.docker.internal:11435/p/{name}/v1"


QWEN = "qwen4:35b-a3b-q4_K_M"
# Per-attempt stale budgets: queue bound plus generation (pipeline 1200 s + 1200 s; batch 3600 s + 300 s).
SPECIALIST_BUDGET = 2400
COVER_JUDGE_BUDGET = 3900
FAMILIES = {
    "sol": QWEN,
    "astra": "gpt-oss:20b",
    "deepseek": "gpt-oss:20b",
    "grok": "nemotron-cascade-2:30b-a3b-q4_K_M",
}
ROLES = {
    "estimator": "proposal-estimator",
    "pricing": "proposal-pricing",
    "writer": "proposal-writer",
    "sizer": "planning-sizer",
    "gov": "gov-writer",
    "revision": "revision-editor",
    "auditor": "commitment-auditor",
    "layout": "layout-editor",
    "setup": "setup-extractor",
    "art": "art-director",
    "judge": "cover-judge",
}
REVIEWERS = {f"adversary-{lens}-{family}" for lens in ("ceo", "cfo", "coo", "cto") for family in FAMILIES}

# A reviewer config.yaml as captured from the live machine (adversary-ceo-deepseek, 2026-10-20), with the base_url of
# the ollama-mq cutover (2026-12-15).
LIVE_REVIEWER = {
    "model": {"default": "gpt-oss:20b", "provider": "ollama", "base_url": queue_url("adversary-ceo-deepseek")},
    "agent": {"max_turns": 4, "reasoning_effort": "high", "disabled_toolsets": ["x_search", "mobile_device"]},
    "platform_toolsets": {"cli": [], "api_server": []},
    "memory": {"memory_enabled": False, "user_profile_enabled": False},
    "terminal": {"cwd": "/home/hoyack/adversarial-proposals"},
    "display": {"interface": "cli"},
    # Explicitly no fallback, so the Hermes root config's chain (Updraft's cron jobs) is never inherited.
    "fallback_providers": [],
}


@pytest.fixture(scope="module")
def spec():
    # The shipped declaration. A developer profile-overrides.yaml must not change these assertions.
    return harness.load(apply_overrides=False)


def test_root_is_the_repo_hermes_dir():
    assert harness.ROOT == REPO / "hermes"
    assert harness.DEFAULT == REPO / "hermes" / "profiles.yaml"


def test_spec_declares_every_profile_and_role(spec):
    assert len(spec.profiles) == 27
    assert set(spec.profiles) == set(ROLES.values()) | REVIEWERS
    assert harness.role_profiles(spec) == ROLES
    assert spec.hermes_version
    assert spec.root.config["gateway"]["multiplex_profiles"] is True
    assert spec.root.api_server_env == ("API_SERVER_KEY",)
    assert spec.root.message_cap == 1_048_576

    for name, profile in spec.profiles.items():
        assert profile.name == name
        assert profile.max_turns == 4
        if name in REVIEWERS:
            family = name.rsplit("-", 1)[1]
            assert profile.kind == "reviewer" and profile.roles == ()
            assert (profile.model, profile.provider, profile.base_url) == (FAMILIES[family], PROVIDER, queue_url(name))
            assert profile.reasoning_effort == "high"
            assert profile.extra_env == ()
        elif name in ("art-director", "cover-judge"):
            assert profile.kind == "art"
            expected_model = "gpt-oss:20b" if name == "art-director" else "gemma4:26b-a4b-it-q8_0"
            expected_effort = "medium" if name == "art-director" else "low"
            assert (profile.model, profile.provider, profile.base_url) == (expected_model, PROVIDER, queue_url(name))
            assert profile.reasoning_effort == expected_effort and profile.extra_env == ()
        else:
            assert profile.kind == "specialist"
            assert (profile.model, profile.provider, profile.base_url) == (QWEN, PROVIDER, queue_url(name))
            assert profile.reasoning_effort == "max" and profile.extra_env == ()


def test_render_keeps_unknown_keys_and_hardens(spec):
    existing = {
        "model": {"default": "old-model", "provider": "old", "base_url": "https://old.test", "context_length": 262144},
        "agent": {"max_turns": 9, "reasoning_effort": "low", "disabled_toolsets": ["web"], "personality": "terse"},
        "platform_toolsets": {"cli": ["terminal"], "api_server": ["terminal"], "telegram": ["web"]},
        "memory": {"memory_enabled": True, "user_profile_enabled": True, "provider": "builtin"},
        "terminal": {"cwd": "/somewhere"},
        "custom": {"kept": True},
    }
    before = copy.deepcopy(existing)
    profile = spec.profiles["proposal-pricing"]
    cfg = harness.render_config(profile, existing)

    assert existing == before  # the input is not mutated
    assert cfg["model"] == {
        "default": QWEN, "provider": PROVIDER, "base_url": queue_url("proposal-pricing"), "context_length": 262144,
    }
    assert cfg["agent"] == {
        "max_turns": 4, "reasoning_effort": "max", "disabled_toolsets": ["web", "x_search", "mobile_device"],
        "personality": "terse",
    }
    assert cfg["platform_toolsets"] == {"cli": [], "api_server": [], "telegram": ["web"]}
    assert cfg["memory"] == {"memory_enabled": False, "user_profile_enabled": False, "provider": "builtin"}
    assert cfg["terminal"] == {"cwd": "/somewhere"}
    assert cfg["custom"] == {"kept": True}
    assert cfg["providers"] == {"ollama": {"models": {QWEN: {"stale_timeout_seconds": SPECIALIST_BUDGET}}}}
    # Key order follows the existing file; the budget appends providers, then the explicit empty fallback chain.
    assert list(cfg) == [*existing, "providers", "fallback_providers"]


def test_render_without_existing_builds_a_hardened_minimal_config(spec):
    cfg = harness.render_config(spec.profiles["planning-sizer"], None)
    assert cfg == {
        "model": {"default": QWEN, "provider": PROVIDER, "base_url": queue_url("planning-sizer")},
        "agent": {"max_turns": 4, "reasoning_effort": "max", "disabled_toolsets": ["x_search", "mobile_device"]},
        "platform_toolsets": {"cli": [], "api_server": []},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "display": {"interface": "cli"},
        "providers": {"ollama": {"models": {QWEN: {"stale_timeout_seconds": SPECIALIST_BUDGET}}}},
        "fallback_providers": [],
    }


def test_render_strips_mcp_and_fallback(spec):
    existing = {
        "model": {"default": "x", "fallback_model": "y"},
        "agent": {"fallback_providers": ["z"]},
        "mcp_servers": {"proposer": {"url": "http://mcp.test"}},
        "fallback_model": "gpt-5.6-sol",
        "fallback_providers": ["openai"],
    }
    cfg = harness.render_config(spec.profiles["commitment-auditor"], existing)
    assert "mcp_servers" not in cfg
    for section in (cfg["model"], cfg["agent"]):
        assert not [key for key in section if key.startswith("fallback_")]
    # Top level: every inherited or stale chain is gone, replaced by an explicit empty one.
    assert [key for key in cfg if key.startswith("fallback_")] == ["fallback_providers"]
    assert cfg["fallback_providers"] == []


def test_reviewer_render_matches_live_shape(spec):
    cfg = harness.render_config(spec.profiles["adversary-ceo-deepseek"], copy.deepcopy(LIVE_REVIEWER))
    assert cfg == LIVE_REVIEWER
    assert list(cfg) == list(LIVE_REVIEWER)
    assert list(cfg["agent"]) == list(LIVE_REVIEWER["agent"])


def test_souls_exist_for_every_profile(spec):
    for profile in spec.profiles.values():
        assert profile.soul.is_file(), profile.name
        assert profile.soul.parent == harness.ROOT / "souls"
        assert harness.soul_text(profile) == profile.soul.read_text()
        assert harness.soul_text(profile).strip(), profile.name


def test_overrides_replace_only_the_named_profiles(tmp_path):
    target = tmp_path / "profiles.yaml"
    target.write_text((REPO / "hermes" / "profiles.yaml").read_text())
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "profile-overrides.yaml").write_text(
        "proposal-writer:\n"
        "  model: grok-4.6\n"
        "  provider: xai-oauth\n"
        "  base_url: https://api.x.ai/v1\n"
        "  reasoning_effort: high\n"
        "adversary-ceo-grok:\n"
        "  model: grok-4.5\n"
    )
    merged = harness.load(target)
    writer = merged.profiles["proposal-writer"]
    assert (writer.model, writer.provider, writer.base_url, writer.reasoning_effort) == (
        "grok-4.6", "xai-oauth", "https://api.x.ai/v1", "high",
    )
    seat = merged.profiles["adversary-ceo-grok"]
    assert seat.model == "grok-4.5"
    assert seat.provider == "ollama" and seat.reasoning_effort == "high"
    assert merged.profiles["proposal-estimator"].model == "qwen4:35b-a3b-q4_K_M"
    assert merged.profiles["adversary-cfo-grok"].model == "nemotron-cascade-2:30b-a3b-q4_K_M"
    bare = harness.load(target, apply_overrides=False)
    assert bare.profiles["proposal-writer"].model == "qwen4:35b-a3b-q4_K_M"


def test_a_missing_override_file_leaves_the_declaration(tmp_path):
    target = tmp_path / "profiles.yaml"
    target.write_text((REPO / "hermes" / "profiles.yaml").read_text())
    assert harness.load(target).profiles["proposal-writer"].model == "qwen4:35b-a3b-q4_K_M"


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("not-a-profile:\n  model: x\n", "unknown profile"),
        ("proposal-writer:\n  soul: souls/other.md\n", "unknown fields"),
        ("proposal-writer:\n  model: '  '\n", "non-empty string"),
        ("proposal-writer: []\n", "must be a mapping"),
    ],
)
def test_overrides_reject_a_bad_file(tmp_path, text, match):
    target = tmp_path / "profiles.yaml"
    target.write_text((REPO / "hermes" / "profiles.yaml").read_text())
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "profile-overrides.yaml").write_text(text)
    with pytest.raises(ValueError, match=match):
        harness.load(target)


def test_the_override_file_lives_in_the_state_folder(tmp_path):
    target = tmp_path / "profiles.yaml"
    assert harness.overrides_path(target) == tmp_path / "state" / "profile-overrides.yaml"


def test_a_legacy_override_file_beside_the_declaration_is_refused(tmp_path):
    target = tmp_path / "profiles.yaml"
    target.write_text((REPO / "hermes" / "profiles.yaml").read_text())
    (tmp_path / "profile-overrides.yaml").write_text("proposal-writer:\n  model: grok-4.6\n")
    with pytest.raises(ValueError) as raised:
        harness.load(target)
    assert str(raised.value) == "move hermes/profile-overrides.yaml to hermes/state/"
    # The bare declaration (the role map) still loads, so the backend keeps routing while the file is moved.
    assert harness.load(target, apply_overrides=False).profiles["proposal-writer"].model == "qwen4:35b-a3b-q4_K_M"


def test_load_refuses_a_role_claimed_twice(tmp_path):
    (tmp_path / "profiles.yaml").write_text(
        "hermes_version: '1'\nroot: {config: {}, api_server: {env: [API_SERVER_KEY]}, message_cap: 1048576}\nprofiles:\n"
        + "".join(
            f"  {name}: {{kind: specialist, roles: [writer], model: m, provider: p, base_url: b,"
            f" reasoning_effort: max, max_turns: 4, soul: souls/{name}.md, extra_env: []}}\n"
            for name in ("one", "two")
        )
    )
    with pytest.raises(ValueError, match="writer"):
        harness.load(tmp_path / "profiles.yaml")


def test_load_refuses_an_unknown_kind(tmp_path):
    (tmp_path / "profiles.yaml").write_text(
        "hermes_version: '1'\nroot: {config: {}, api_server: {env: [API_SERVER_KEY]}, message_cap: 1048576}\nprofiles:\n"
        "  one: {kind: wizard, roles: [], model: m, provider: p, base_url: b, reasoning_effort: max, max_turns: 4,"
        " soul: souls/one.md, extra_env: []}\n"
    )
    with pytest.raises(ValueError, match="kind"):
        harness.load(tmp_path / "profiles.yaml")


@pytest.mark.parametrize("field", ["roles", "extra_env"])
@pytest.mark.parametrize("value", ["null", "writer", "[1]", "{a: b}"])
def test_load_requires_lists_of_strings(tmp_path, field, value):
    entry = {"roles": "[]", "extra_env": "[]", field: value}
    (tmp_path / "profiles.yaml").write_text(
        "hermes_version: '1'\nroot: {config: {}, api_server: {env: [API_SERVER_KEY]}, message_cap: 1048576}\nprofiles:\n"
        f"  one: {{kind: specialist, roles: {entry['roles']}, model: m, provider: p, base_url: b,"
        f" reasoning_effort: max, max_turns: 4, soul: souls/one.md, extra_env: {entry['extra_env']}}}\n"
    )
    with pytest.raises(ValueError, match=f"profile one {field} must be a list of strings"):
        harness.load(tmp_path / "profiles.yaml")


@pytest.mark.parametrize("cap", ["65536", "1", "true", "'1048576'", "null", "1.5e6"])
def test_load_requires_a_message_cap_above_upstream(tmp_path, cap):
    path = tmp_path / "profiles.yaml"
    path.write_text(f"hermes_version: '1'\nroot: {{config: {{}}, api_server: {{env: [API_SERVER_KEY]}}, message_cap: {cap}}}\n"
                    "profiles: {}\n")
    with pytest.raises(ValueError, match="root message_cap must be an integer above 65536"):
        harness.load(path)


# Task 4: each specialist soul names its expert's boundary; the writer soul is narrowed to section writing.
SOUL_BOUNDARIES = {
    "proposal-estimator": "never write client-facing text",
    "proposal-pricing": "never invent a rate",
    "planning-sizer": "never price",
    "gov-writer": "never claim a certification",
    "revision-editor": "never mention the review",
    "commitment-auditor": "judge meaning",
    "layout-editor": "never a quotation attributed to a person",
}
WRITTEN_SOULS = (*SOUL_BOUNDARIES, "proposal-writer")


def _soul(spec, name):
    return harness.soul_text(spec.profiles[name])


def test_specialist_souls_state_their_boundaries(spec):
    for name, phrase in SOUL_BOUNDARIES.items():
        assert phrase in _soul(spec, name).lower(), name


@pytest.mark.parametrize("name", WRITTEN_SOULS)
def test_specialist_souls_keep_the_shared_rules(spec, name):
    text = _soul(spec, name).lower()
    assert "they/them" in text
    assert "only facts in the request" in text
    assert "never mention being an ai or a model" in text


@pytest.mark.parametrize("name", WRITTEN_SOULS)
def test_specialist_souls_are_sized_and_plain(spec, name):
    text = _soul(spec, name)
    assert 1000 <= len(text) <= 3000, (name, len(text))
    assert text.startswith("# ")
    for marker in ("**", "`", "__", "[", "|", ">"):
        assert marker not in text, (name, marker)
    assert not re.search(r"\b(he|she|him|her|his|hers)\b", text, re.IGNORECASE), name


def test_no_soul_is_a_placeholder(spec):
    for profile in spec.profiles.values():
        assert "placeholder" not in harness.soul_text(profile).lower(), profile.name


def test_writer_soul_is_narrowed_to_section_writing(spec):
    text = _soul(spec, "proposal-writer").lower()
    assert "estimator" not in text and "pricing modeler" not in text
    for duty in ("section", "planning", "milestone"):
        assert duty in text, duty
    assert "thunderstaff" not in text


# Phase A: a specialist declares the gateway's per-attempt stale budget; render_config writes it per provider and model.
def _one_profile_declaration(tmp_path, extra=""):
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "hermes_version: '1'\nroot: {config: {}, api_server: {env: [API_SERVER_KEY]}, message_cap: 1048576}\nprofiles:\n"
        "  one: {kind: specialist, roles: [], model: m, provider: p, base_url: b, reasoning_effort: max, max_turns: 4,"
        f" soul: souls/one.md, extra_env: []{extra}}}\n"
    )
    return path


def test_render_emits_the_per_model_stale_budget_for_a_profile_that_declares_one(spec):
    profile = spec.profiles["gov-writer"]
    existing = {"providers": {"ollama": {"models": {"other": {"x": 1}}}}, "custom": {"kept": True}}
    before = copy.deepcopy(existing)
    cfg = harness.render_config(profile, existing)
    assert existing == before  # the input is not mutated
    assert cfg["providers"] == {
        "ollama": {"models": {"other": {"x": 1}, "qwen4:35b-a3b-q4_K_M": {"stale_timeout_seconds": SPECIALIST_BUDGET}}},
    }
    assert cfg["custom"] == {"kept": True}


def test_render_merges_the_budget_over_the_providers_tree_and_the_declared_value_wins(spec):
    existing = {
        "providers": {
            "ollama": {
                "request_timeout_seconds": 120,
                "models": {"qwen4:35b-a3b-q4_K_M": {"timeout_seconds": 90, "stale_timeout_seconds": 600}},
            },
            "ollama-cloud": {"models": {"deepseek-v4.1-flash": {"stale_timeout_seconds": 300}}},
        },
    }
    cfg = harness.render_config(spec.profiles["gov-writer"], existing)
    assert cfg["providers"] == {
        "ollama": {
            "request_timeout_seconds": 120,
            "models": {"qwen4:35b-a3b-q4_K_M": {"timeout_seconds": 90, "stale_timeout_seconds": SPECIALIST_BUDGET}},
        },
        "ollama-cloud": {"models": {"deepseek-v4.1-flash": {"stale_timeout_seconds": 300}}},
    }


@pytest.mark.parametrize("providers", [
    None,
    {},
    {"ollama": None},
    {"ollama": {"models": None}},
    {"ollama": {"models": {"qwen4:35b-a3b-q4_K_M": None}}},
], ids=["null", "empty", "null-provider", "null-models", "null-model"])
def test_render_treats_an_empty_level_of_the_providers_tree_as_absent(spec, providers):
    cfg = harness.render_config(spec.profiles["gov-writer"], {"providers": providers})
    assert cfg["providers"] == {"ollama": {"models": {QWEN: {"stale_timeout_seconds": SPECIALIST_BUDGET}}}}


def test_render_keys_the_budget_by_the_profiles_own_provider_and_model(spec):
    profile = dataclasses.replace(spec.profiles["gov-writer"], provider="some-provider", model="some-model",
                                  stale_timeout_seconds=7)
    assert harness.render_config(profile, None)["providers"] == {
        "some-provider": {"models": {"some-model": {"stale_timeout_seconds": 7}}},
    }


def test_render_leaves_providers_alone_without_a_declared_budget(spec):
    reviewer = spec.profiles["adversary-cfo-sol"]
    assert "providers" not in harness.render_config(reviewer, None)
    existing = {"providers": {"p": {"stale_timeout_seconds": 7}}}
    assert harness.render_config(reviewer, existing)["providers"] == {"p": {"stale_timeout_seconds": 7}}


def test_the_real_declaration_gives_every_specialist_a_2400s_budget_and_nobody_else(spec):
    # The cover judge is the one non-specialist with a budget: one vision call in the batch class, 3900 s
    # (3600 s queue bound + generation).
    for name, profile in spec.profiles.items():
        expected = (SPECIALIST_BUDGET if profile.kind == "specialist"
                    else COVER_JUDGE_BUDGET if name == "cover-judge" else None)
        assert profile.stale_timeout_seconds == expected, name


@pytest.mark.parametrize("value", [0, -5, "1500", True, 1.5, 1500.0])
def test_load_refuses_a_stale_budget_that_is_not_a_positive_integer(tmp_path, value):
    path = _one_profile_declaration(tmp_path, f", stale_timeout_seconds: {json.dumps(value)}")
    with pytest.raises(ValueError, match="profile one stale_timeout_seconds must be a positive integer"):
        harness.load(path)


@pytest.mark.parametrize("extra, expected", [
    ("", None),
    (", stale_timeout_seconds: null", None),
    (", stale_timeout_seconds: 1234", 1234),
], ids=["absent", "null", "positive-integer"])
def test_load_reads_a_declared_stale_budget_and_none_when_absent_or_null(tmp_path, extra, expected):
    profile = harness.load(_one_profile_declaration(tmp_path, extra)).profiles["one"]
    assert profile.stale_timeout_seconds == expected


SPECIALISTS = sorted(name for name, profile in harness.load().profiles.items() if profile.kind == "specialist")


def test_the_real_declaration_has_nine_specialists():
    assert len(SPECIALISTS) == 9


@pytest.mark.parametrize("name", SPECIALISTS)
def test_rendering_a_specialists_own_rendered_config_again_changes_nothing(spec, name):
    # A clean bootstrap --check after --apply depends on it: the second render is what --check compares with the file.
    profile = spec.profiles[name]
    once = harness.render_config(profile, None)
    assert harness.render_config(profile, copy.deepcopy(once)) == once
    assert once["providers"][profile.provider]["models"][profile.model] == {"stale_timeout_seconds": SPECIALIST_BUDGET}


def test_profile_declared_specialist_max_2400(spec):
    """The layout editor is a specialist like the seven before it: qwen4:35b-a3b-q4_K_M, declared max (called at high), 2400 s."""
    profile = spec.profiles["layout-editor"]
    assert profile.kind == "specialist" and profile.roles == ("layout",)
    assert (profile.model, profile.provider, profile.base_url) == ("qwen4:35b-a3b-q4_K_M", PROVIDER,
                                                                   queue_url("layout-editor"))
    assert profile.reasoning_effort == "max" and profile.max_turns == 4 and profile.extra_env == ()
    assert profile.stale_timeout_seconds == SPECIALIST_BUDGET
    assert profile.soul == harness.ROOT / "souls" / "layout-editor.md"


def test_layout_editor_soul_carries_the_proposed_approach_exception(spec):
    """Spec 5.5 (owner's Q2 = b): the one persona allowed to propose operating detail, printed under the fixed label;
    the shared 'only facts in the request' rule still stands for prices, hours, dates and commitments."""
    text = _soul(spec, "layout-editor").lower()
    assert "only facts in the request" in text
    # Phase 11: the soul is shared by every workspace, so it names "the vendor"; the renderer prints the workspace's name.
    assert "the vendor's proposed approach for this engagement; confirmed at kickoff" in text
    for phrase in ("low, medium or high", "18 words", "70 percent", "verbatim", "never a number"):
        assert phrase in text, phrase


RC3_SOUL_PINS = {
    "proposal-writer": ("provisional", "never defer a direct ask to validation", "the client's own budget, cap and dates are client facts",
                        "prices, hours and rates come only from the pricing model"),
    "proposal-pricing": ("never raise it to meet a date", "the app computes any faster option",
                         "give the one-sentence reason in the field the task provides"),
    "proposal-estimator": ("record a provisional figure and its assumption for the writer",),
    "layout-editor": ("five to nine risks", "using exactly the listed field names", "verbatim source quotes from any",
                      "never add a word or swap one for a synonym", "never restate a"),
}


@pytest.mark.parametrize("name", sorted(RC3_SOUL_PINS))
def test_rc3_soul_rules(spec, name):
    text = " ".join(_soul(spec, name).lower().split())   # souls wrap lines; pins read the words
    for phrase in RC3_SOUL_PINS[name]:
        assert phrase in text, (name, phrase)


def test_pricing_called_at_high(spec):
    """§5.2: proposal-pricing stays declared max in profiles.yaml and is called at high per call (§4.7), as layout-editor is."""
    from app.core.config import get_settings

    assert get_settings().pricing_reasoning_effort == "high"
    assert spec.profiles["proposal-pricing"].reasoning_effort == "max"


def test_gateway_run_cap_covers_three_concurrent_panels(spec):
    """Live 2026-11-08: the default cap of 10 refused 2nd and 3rd panels' reviewers with HTTP 429. The declared cap must
    hold three panels' reviewers at once plus room for a writer, revision or layout kit per panel."""
    live_reviewers_per_panel = 8  # the saved panel config's concurrency on the live machine (schema default is 3)
    cap = spec.root.config["gateway"]["api_server"]["max_concurrent_runs"]
    assert cap >= 3 * live_reviewers_per_panel + 3


def _chat_declaration(tmp_path, **changes):
    path = tmp_path / "profiles.yaml"
    profile = {
        "kind": "specialist", "roles": [], "provider": "custom", "base_url": "https://model.test",
        "model": "chat", "reasoning_effort": "high", "max_turns": 16, "soul": "souls/chat.md",
        "extra_env": ["NORTHSTAR_TOOLS_KEY"],
        "mcp_servers": {"northstar": {
            "url": "http://bridge.test/mcp", "timeout": 120,
            "headers": {"Authorization": "Bearer ${NORTHSTAR_TOOLS_KEY}"},
        }},
        **changes,
    }
    path.write_text(json.dumps({
        "hermes_version": "0.21.6",
        "root": {"config": {}, "message_cap": 1048576, "api_server": {"env": ["API_SERVER_KEY"]}},
        "profiles": {"northstar-chat": profile},
    }))
    return path


def test_chat_mcp_replaces_all_existing_servers_without_enabling_native_tools(tmp_path):
    profile = harness.load(_chat_declaration(tmp_path)).profiles["northstar-chat"]
    existing = {"mcp_servers": {"old": {"command": "old"}}, "platform_toolsets": {"api_server": ["web"]}}
    expected = {"northstar": {"url": "http://bridge.test/mcp", "timeout": 120,
                              "headers": {"Authorization": "Bearer ${NORTHSTAR_TOOLS_KEY}"}}}
    config = harness.render_config(profile, existing)
    assert config["platform_toolsets"] == {"cli": [], "api_server": []}
    assert config["mcp_servers"] == expected
    assert config["tools"]["tool_search"] == {"enabled": "off"}
    assert existing["mcp_servers"] == {"old": {"command": "old"}}
    config["mcp_servers"]["northstar"]["headers"].clear()
    assert harness.render_config(profile, config)["mcp_servers"] == expected
    with pytest.raises(TypeError):
        profile.mcp_servers["new"] = profile.mcp_servers["northstar"]


def test_mcp_plain_reference_and_no_auth_are_supported(tmp_path):
    servers = {"one": {"url": "https://example.test/mcp", "headers": {"X-Token": "${NORTHSTAR_TOOLS_KEY}"}},
               "two": {"url": "http://host.docker.internal:7000/mcp"}}
    profile = harness.load(_chat_declaration(tmp_path, mcp_servers=servers)).profiles["northstar-chat"]
    assert harness.render_config(profile, None)["mcp_servers"] == servers


@pytest.mark.parametrize("change", [
    {"roles": ["writer"]}, {"kind": "reviewer"}, {"kind": "art"}, {"extra_env": []},
    {"mcp_servers": []}, {"mcp_servers": None}, {"mcp_servers": {"northstar": "malformed"}},
])
def test_refuse_mcp_on_proposer_profiles_and_invalid_declarations(tmp_path, change):
    with pytest.raises(ValueError, match="northstar-chat"):
        harness.load(_chat_declaration(tmp_path, **change))


@pytest.mark.parametrize("value", [
    {"command": "bad"}, {"args": []}, {"env": {}}, {"url": "file:///tmp/local"}, {"url": "https:///nohost"},
    {"url": "https://user:literal@bridge.test"}, {"url": "https://bridge.test?key=literal"},
    {"url": "http://bridge.test:bad"}, {"url": "https://bridge.test/${SECRET}"}, {"url": None},
    {"timeout": True}, {"timeout": 0}, {"timeout": -1}, {"timeout": "120"}, {"headers": []},
    {"headers": {"Authorization": "Bearer literal"}}, {"headers": {"Authorization": "Bearer ${OTHER}"}},
    {"headers": {"Authorization": "Bearer ${NORTHSTAR_TOOLS_KEY} literal"}},
    {"headers": {"X-Token": "Bearer ${NORTHSTAR_TOOLS_KEY}"}}, {"headers": {"X-Token": None}},
    {"headers": {"X-A\nB": "${NORTHSTAR_TOOLS_KEY}"}},
])
def test_refuse_unsafe_mcp_server_without_printing_header_or_url_values(tmp_path, value):
    servers = {"northstar": {"url": "http://bridge.test/mcp", **value}}
    with pytest.raises(ValueError, match="northstar-chat") as error:
        harness.load(_chat_declaration(tmp_path, mcp_servers=servers))
    assert "literal" not in str(error.value)


def test_shipped_profiles_keep_native_tools_and_mcp_disabled(spec):
    for profile in spec.profiles.values():
        assert not profile.mcp_servers
        config = harness.render_config(profile, {"mcp_servers": {"old": {"url": "http://old.test"}}})
        assert "mcp_servers" not in config
        assert config["platform_toolsets"] == {"cli": [], "api_server": []}
