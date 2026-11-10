"""hermes/codex_failover.py: the Codex-spent detector and the preset switch. No gateway, no ~/.hermes, no network."""

import json
import sys
from pathlib import Path

import pytest

REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
sys.path.insert(0, str(REPO))

from hermes import codex_failover as cf, harness, presets as presets_mod  # noqa: E402

NOW = 1_794_321_000.0
# The shapes `hermes usage --provider openai-codex --json` and `hermes auth list openai-codex` printed on 2026-11-10.
SPENT_USAGE = json.dumps({
    "provider": "openai-codex", "source": "usage_api", "title": "Account limits", "plan": "Pro",
    "fetched_at": "2026-11-10T14:40:21+00:00",
    "windows": [{"label": "Weekly", "used_percent": 100.0, "resets_at": "2026-11-11T00:49:46+00:00", "detail": None}],
    "details": ["You have 1 reset banked - use /usage reset to activate"], "unavailable_reason": None})
POOL_SPENT = """openai-codex (3 credentials):
  #1  device_code          oauth   id=b58407 priority=0 device_code ←
  #2  openai-codex-oauth-2 oauth   id=57b9ad priority=1 device_code rate-limited usage_limit_reached (429) (10h 33m left)
  #3  reauth-20260925      oauth   id=302bbc priority=2 device_code rate-limited usage_limit_reached (429) (10h 33m left)
"""
POOL_FREE = """openai-codex (3 credentials):
  #1  device_code          oauth   id=b58407 priority=0 device_code ←
  #2  openai-codex-oauth-2 oauth   id=57b9ad priority=1 device_code
  #3  reauth-20260925      oauth   id=302bbc priority=2 device_code rate-limited (429) (2h left)
"""
NAMES = frozenset({"standard", "low-cost", cf.OUTAGE_PRESET})


def usage(percent, resets="2026-11-11T00:49:46+00:00"):
    return cf.Usage(percent, resets)


def presets(active, closest=None):
    return cf.Presets(active, closest or active or "standard", NAMES)


SPENT = (usage(100.0), cf.parse_pool(POOL_SPENT))


# --- parsing --------------------------------------------------------------------------------------------------------

def test_usage_and_pool_parse_the_live_shapes():
    assert cf.parse_usage(SPENT_USAGE) == cf.Usage(100.0, "2026-11-11T00:49:46+00:00")
    assert cf.parse_pool(POOL_SPENT) == cf.Pool(3, 1)
    assert cf.parse_pool(POOL_FREE) == cf.Pool(3, 2)
    assert cf.spent(*SPENT)
    # A second unmarked credential may still have quota: Hermes rotates onto it, no failover.
    assert not cf.spent(usage(100.0), cf.parse_pool(POOL_FREE))
    assert not cf.spent(usage(99.5), cf.parse_pool(POOL_SPENT))


@pytest.mark.parametrize("text", [
    "not json",
    json.dumps({"provider": "anthropic", "windows": [{"used_percent": 1}]}),
    json.dumps({"provider": "openai-codex", "windows": [], "unavailable_reason": None}),
    json.dumps({"provider": "openai-codex", "windows": [{"used_percent": 5}], "unavailable_reason": "no plan"}),
    json.dumps({"provider": "openai-codex", "windows": [{"used_percent": True}]}),
])
def test_an_unreadable_usage_document_is_refused(text):
    with pytest.raises(ValueError):
        cf.parse_usage(text)


def test_the_highest_window_counts():
    text = json.dumps({"provider": "openai-codex", "unavailable_reason": None, "windows": [
        {"used_percent": 12.0, "resets_at": "2026-11-10T19:00:00+00:00"},
        {"used_percent": 100, "resets_at": "2026-11-11T00:49:46+00:00"}]})
    assert cf.parse_usage(text) == cf.Usage(100.0, "2026-11-11T00:49:46+00:00")


def test_an_empty_pool_listing_is_refused():
    with pytest.raises(ValueError):
        cf.parse_pool("openai-codex (0 credentials):\n")


# --- decide ---------------------------------------------------------------------------------------------------------

def test_spent_codex_applies_the_outage_preset_and_remembers_the_active_one():
    d = cf.decide(*SPENT, presets("low-cost"), {}, NOW)
    assert (d.action, d.preset) == ("apply", cf.OUTAGE_PRESET)
    assert d.state["mode"] == "failover" and d.state["previous_preset"] == "low-cost"
    assert d.state["previous_exact"] is True and d.state["switched_at"] == NOW


def test_custom_bindings_remember_the_closest_preset():
    d = cf.decide(*SPENT, presets(None, closest="low-cost"), {}, NOW)
    assert d.state["previous_preset"] == "low-cost" and d.state["previous_exact"] is False


def test_available_codex_changes_nothing():
    d = cf.decide(usage(40.0), cf.parse_pool(POOL_SPENT), presets("standard"), {}, NOW)
    assert (d.action, d.state) == ("none", {})


def test_an_outage_preset_chosen_by_hand_is_left_alone():
    d = cf.decide(*SPENT, presets(cf.OUTAGE_PRESET), {}, NOW)
    assert (d.action, d.state) == ("none", {})


def test_an_undeclared_outage_preset_changes_nothing():
    d = cf.decide(*SPENT, cf.Presets("standard", "standard", frozenset({"standard"})), {}, NOW)
    assert d.action == "none" and "not declared" in d.reason


def failover_state(**extra):
    return {"mode": "failover", "previous_preset": "low-cost", "previous_exact": True, "switched_at": NOW, **extra}


def test_a_refused_outage_apply_is_asked_again_while_codex_stays_spent():
    d = cf.decide(*SPENT, presets("low-cost"), failover_state(), NOW + 300)
    assert (d.action, d.preset) == ("apply", cf.OUTAGE_PRESET) and d.state["mode"] == "failover"


def test_codex_recovering_before_the_outage_preset_landed_forgets_it():
    d = cf.decide(usage(0.0), cf.parse_pool(POOL_SPENT), presets("low-cost"), failover_state(), NOW + 300)
    assert (d.action, d.state) == ("forget", {})


def test_a_landed_outage_preset_holds_while_codex_is_spent():
    d = cf.decide(*SPENT, presets(cf.OUTAGE_PRESET), failover_state(), NOW + 300)
    assert d.action == "none" and d.state["applied"] is True


def test_recovery_restores_the_remembered_preset_after_the_dwell():
    state = failover_state(applied=True)
    early = cf.decide(usage(0.0), cf.parse_pool(POOL_FREE), presets(cf.OUTAGE_PRESET), state, NOW + 600)
    assert early.action == "none" and "dwell" in early.reason
    late = cf.decide(usage(0.0), cf.parse_pool(POOL_FREE), presets(cf.OUTAGE_PRESET), state, NOW + 1800)
    assert (late.action, late.preset) == ("apply", "low-cost")
    assert late.state["mode"] == "restoring" and late.state["restore_to"] == "low-cost"


def test_recovery_needs_usage_below_the_threshold():
    state = failover_state(applied=True)
    d = cf.decide(usage(95.0), cf.parse_pool(POOL_FREE), presets(cf.OUTAGE_PRESET), state, NOW + 7200)
    assert d.action == "none" and "still spent" in d.reason


def test_an_unknown_previous_preset_restores_standard():
    state = failover_state(applied=True, previous_preset="retired")
    d = cf.decide(usage(0.0), cf.parse_pool(POOL_FREE), presets(cf.OUTAGE_PRESET), state, NOW + 7200)
    assert d.preset == "standard"


def test_a_preset_changed_by_hand_during_the_failover_is_kept():
    d = cf.decide(*SPENT, presets("standard"), failover_state(applied=True), NOW + 600)
    assert (d.action, d.state) == ("forget", {})


def restoring_state():
    return failover_state(applied=True, mode="restoring", restore_to="low-cost")


def test_a_landed_restore_ends_the_failover():
    d = cf.decide(usage(0.0), cf.parse_pool(POOL_FREE), presets("low-cost"), restoring_state(), NOW + 3600)
    assert (d.action, d.state) == ("none", {})


def test_a_refused_restore_is_asked_again():
    d = cf.decide(usage(0.0), cf.parse_pool(POOL_FREE), presets(cf.OUTAGE_PRESET), restoring_state(), NOW + 3600)
    assert (d.action, d.preset) == ("apply", "low-cost")


def test_codex_spent_again_during_a_restore_stays_on_grok():
    d = cf.decide(*SPENT, presets(cf.OUTAGE_PRESET), restoring_state(), NOW + 3600)
    assert d.action == "none" and d.state["mode"] == "failover" and d.state["switched_at"] == NOW + 3600


def test_a_hand_change_during_a_restore_is_kept():
    d = cf.decide(usage(0.0), cf.parse_pool(POOL_FREE), presets("standard"), restoring_state(), NOW + 3600)
    assert (d.action, d.state) == ("forget", {})


# --- the declared preset --------------------------------------------------------------------------------------------

def test_the_outage_preset_moves_every_codex_profile_onto_grok_4_7():
    decl = harness.load(REPO / "hermes" / "profiles.yaml", apply_overrides=False)
    resolved = presets_mod.resolve(presets_mod.load_presets(REPO)[cf.OUTAGE_PRESET], decl)
    for name, profile in decl.profiles.items():
        if profile.provider == "openai-codex":
            assert resolved[name] == {"model": "grok-4.7", "provider": "xai-oauth",
                                      "base_url": "https://api.x.ai/v1", "reasoning_effort": "high"}, name
        else:
            assert resolved[name]["provider"] == profile.provider and resolved[name]["model"] == profile.model
    assert "grok-4.7" in decl.verified_models


# --- run_once (fake hermes reads and API) ---------------------------------------------------------------------------

@pytest.fixture
def repo(tmp_path):
    (tmp_path / "hermes" / "state").mkdir(parents=True)
    return tmp_path


def args(repo, **extra):
    values = {"repo": str(repo), "hermes": "/nonexistent/hermes", "api_base": "http://api.test",
              "recover_below": 90.0, "min_dwell_minutes": 30.0, "dry_run": False,
              "usage_json": SPENT_USAGE, "pool_text": POOL_SPENT, **extra}
    return type("Args", (), values)()


class FakeAPI:
    def __init__(self, active, apply_status=202):
        self.active, self.apply_status, self.posts = active, apply_status, []

    def __call__(self, method, url, body=None):
        if method == "GET" and url == "http://api.test/api/v1/llm/model-presets":
            return 200, json.dumps({"presets": [{"name": n} for n in sorted(NAMES)], "active": self.active,
                                    "closest": self.active or "standard"})
        if method == "POST" and url == "http://api.test/api/v1/llm/model-presets/apply":
            self.posts.append(body)
            if self.apply_status == 202:
                return 202, json.dumps({"id": "req-1"})
            return self.apply_status, json.dumps({"detail": "a rotation is already pending"})
        raise AssertionError((method, url))


def state_file(repo):
    return repo / "hermes" / "state" / cf.STATE_NAME


def test_a_spent_run_posts_the_outage_preset_and_saves_the_failover(repo, monkeypatch):
    api = FakeAPI("low-cost")
    monkeypatch.setattr(cf, "_http", api)
    report = cf.run_once(args(repo), now=NOW)
    assert report["ok"] and report["action"] == "apply" and report["request_id"] == "req-1"
    assert api.posts == [{"preset": cf.OUTAGE_PRESET}]
    saved = json.loads(state_file(repo).read_text())
    assert saved["mode"] == "failover" and saved["previous_preset"] == "low-cost"


def test_a_409_keeps_the_intent_for_the_next_run(repo, monkeypatch):
    api = FakeAPI("low-cost", apply_status=409)
    monkeypatch.setattr(cf, "_http", api)
    report = cf.run_once(args(repo), now=NOW)
    assert report["apply_status"] == 409 and "already pending" in report["apply_detail"]
    assert json.loads(state_file(repo).read_text())["mode"] == "failover"
    report = cf.run_once(args(repo), now=NOW + 300)
    assert report["action"] == "apply" and api.posts == [{"preset": cf.OUTAGE_PRESET}] * 2


def test_the_full_cycle_restores_the_previous_preset(repo, monkeypatch):
    api = FakeAPI("low-cost")
    monkeypatch.setattr(cf, "_http", api)
    cf.run_once(args(repo), now=NOW)
    api.active = cf.OUTAGE_PRESET  # the host applied it
    recovered = {"usage_json": SPENT_USAGE.replace("100.0", "0.0"), "pool_text": POOL_FREE}
    assert cf.run_once(args(repo, **recovered), now=NOW + 600)["action"] == "none"  # dwell
    report = cf.run_once(args(repo, **recovered), now=NOW + 2400)
    assert report["action"] == "apply" and report["preset"] == "low-cost"
    api.active = "low-cost"
    assert cf.run_once(args(repo, **recovered), now=NOW + 2700)["action"] == "none"
    assert not state_file(repo).exists()
    assert api.posts == [{"preset": cf.OUTAGE_PRESET}, {"preset": "low-cost"}]


def test_a_dry_run_posts_and_saves_nothing(repo, monkeypatch):
    api = FakeAPI("standard")
    monkeypatch.setattr(cf, "_http", api)
    report = cf.run_once(args(repo, dry_run=True), now=NOW)
    assert report["action"] == "apply" and report["dry_run"] is True
    assert api.posts == [] and not state_file(repo).exists()


def test_an_unreachable_api_fails_closed(repo, monkeypatch):
    def down(method, url, body=None):
        raise cf.urllib.error.URLError("connection refused")
    monkeypatch.setattr(cf, "_http", down)
    report = cf.run_once(args(repo), now=NOW)
    assert report["ok"] is False and report["action"] == "none" and not state_file(repo).exists()


def test_a_failed_hermes_read_fails_closed(repo, monkeypatch):
    api = FakeAPI("standard")
    monkeypatch.setattr(cf, "_http", api)
    report = cf.run_once(args(repo, usage_json=None), now=NOW)  # runs the nonexistent hermes binary
    assert report["ok"] is False and api.posts == []


def test_a_missing_state_folder_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(cf, "_http", FakeAPI("standard"))
    report = cf.run_once(args(tmp_path), now=NOW)
    assert report["ok"] is False and "not a real directory" in report["reason"]


def test_keep_forgets_the_failover_so_the_outage_preset_stays(repo, monkeypatch):
    api = FakeAPI("low-cost")
    monkeypatch.setattr(cf, "_http", api)
    cf.run_once(args(repo), now=NOW)
    api.active = cf.OUTAGE_PRESET
    assert cf.status(str(repo))["failover"]["previous_preset"] == "low-cost"
    kept = cf.keep(str(repo))
    assert kept["forgot"]["previous_preset"] == "low-cost" and cf.status(str(repo))["failover"] is None
    recovered = {"usage_json": SPENT_USAGE.replace("100.0", "0.0"), "pool_text": POOL_FREE}
    assert cf.run_once(args(repo, **recovered), now=NOW + 7200)["action"] == "none"
    assert api.posts == [{"preset": cf.OUTAGE_PRESET}]  # never restored


def test_keep_without_a_failover_changes_nothing(repo):
    assert "nothing to do" in cf.keep(str(repo))["reason"]
