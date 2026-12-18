"""The Models screen's list of per-profile bindings, and the panel's manifest refresh. Overrides are written by
hermes/rotation.py on the host (test_hermes_rotation.py)."""

import shutil
from pathlib import Path

import pytest

from app.schemas.adversarial import PanelConfig
from app.services import hermes_client, model_bindings
from app.services.adversarial.store import refresh_expected_models
from app.services.model_bindings import list_bindings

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
    assert writer["job"] == "Write" and writer["declared"]["model"] == "qwen4:35b-a3b-q4_K_M" and writer["override"] is None
    seat = next(row for row in body["profiles"] if row["name"] == "adversary-ceo-grok")
    assert seat["job"] == "CEO · Grok" and seat["section"] == "panel"
    assert body["apply_command"] == ""


def test_the_backend_no_longer_writes_overrides():
    # C1: an override is written only by the host's rotation, after its checks, never saved without an apply.
    assert not hasattr(model_bindings, "save_bindings")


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
