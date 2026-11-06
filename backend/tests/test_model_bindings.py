"""Per-profile model overrides, including a review seat, and the panel's manifest refresh."""

import shutil
from pathlib import Path

import pytest
import yaml

from app.schemas.adversarial import PanelConfig
from app.schemas.model_bindings import SaveBindings
from app.services import hermes_client
from app.services.adversarial.store import refresh_expected_models
from app.services.model_bindings import list_bindings, save_bindings

REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())


@pytest.fixture
def declaration(tmp_path):
    shutil.copy(REPO / "hermes" / "profiles.yaml", tmp_path / "profiles.yaml")
    return tmp_path


def test_the_list_covers_writing_jobs_and_the_review_panel(declaration):
    body = list_bindings(declaration)
    sections = {row["section"] for row in body["profiles"]}
    assert sections == {"writing", "panel"}
    assert sum(row["section"] == "writing" for row in body["profiles"]) == 10
    assert sum(row["section"] == "panel" for row in body["profiles"]) == 16
    writer = next(row for row in body["profiles"] if row["name"] == "proposal-writer")
    assert writer["job"] == "Write" and writer["declared"]["model"] == "gpt-6-astra" and writer["override"] is None
    seat = next(row for row in body["profiles"] if row["name"] == "adversary-ceo-grok")
    assert seat["job"] == "CEO · Grok" and seat["section"] == "panel"
    assert body["apply_command"] == ""


def test_save_changes_only_the_selected_profiles(declaration):
    payload = SaveBindings(
        profiles=["proposal-writer", "adversary-cto-deepseek"],
        model="grok-4.6",
        provider="xai-oauth",
        base_url="https://api.x.ai/v1",
        reasoning_effort="high",
    )
    body = save_bindings(payload, declaration)
    written = yaml.safe_load((declaration / "profile-overrides.yaml").read_text())
    assert set(written) == {"adversary-cto-deepseek", "proposal-writer"}
    assert written["proposal-writer"]["model"] == "grok-4.6"
    writer = next(row for row in body["profiles"] if row["name"] == "proposal-writer")
    estimator = next(row for row in body["profiles"] if row["name"] == "proposal-estimator")
    seat = next(row for row in body["profiles"] if row["name"] == "adversary-cfo-deepseek")
    assert writer["effective"]["model"] == "grok-4.6"
    assert estimator["effective"]["model"] == "gpt-6-astra" and estimator["override"] is None
    assert seat["effective"]["model"] == "deepseek-v4.1-flash"
    assert "proposal-writer" in body["saved_command"] and "adversary-cto-deepseek" in body["saved_command"]
    assert "proposal-estimator" not in body["saved_command"]

    save_bindings(
        SaveBindings(
            profiles=["adversary-ceo-sol"],
            model="gpt-5.6-sol",
            provider="openai-codex",
            base_url="https://chatgpt.com/backend-api/codex",
            reasoning_effort="low",
        ),
        declaration,
    )
    written = yaml.safe_load((declaration / "profile-overrides.yaml").read_text())
    assert set(written) == {"adversary-ceo-sol", "adversary-cto-deepseek", "proposal-writer"}


def test_saving_the_declaration_drops_that_override(declaration):
    save_bindings(
        SaveBindings(
            profiles=["proposal-writer"],
            model="grok-4.6",
            provider="xai-oauth",
            base_url="https://api.x.ai/v1",
            reasoning_effort="high",
        ),
        declaration,
    )
    save_bindings(
        SaveBindings(
            profiles=["proposal-writer"],
            model="gpt-6-astra",
            provider="openai-codex",
            base_url="https://chatgpt.com/backend-api/codex",
            reasoning_effort="max",
        ),
        declaration,
    )
    assert not (declaration / "profile-overrides.yaml").exists()


def test_an_unknown_profile_is_rejected(declaration):
    with pytest.raises(Exception, match="Unknown profile"):
        save_bindings(
            SaveBindings(
                profiles=["not-a-profile"],
                model="grok-4.6",
                provider="xai-oauth",
                base_url="https://api.x.ai/v1",
                reasoning_effort="high",
            ),
            declaration,
        )


def test_a_fresh_manifest_sets_the_seat_model_without_rewriting_storage(monkeypatch):
    cfg = PanelConfig()
    before = cfg.reviewers[0].expected_model
    monkeypatch.setattr(
        hermes_client,
        "manifest_profile",
        lambda name: {"model": "replacement-model"} if name == "adversary-ceo-sol" else None,
    )
    refreshed = refresh_expected_models(cfg)
    assert refreshed.reviewers[0].profile == "adversary-ceo-sol"
    assert refreshed.reviewers[0].expected_model == "replacement-model"
    assert refreshed.reviewers[1].expected_model == cfg.reviewers[1].expected_model
    assert cfg.reviewers[0].expected_model == before
