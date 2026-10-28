"""Phase A budgets: Proposer's Hermes wait follows the gateway attempt, the review panel reserves time for its
reviews, the master revision and the commitment audit, and the gov section writer has its own two knobs."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.schemas.adversarial import PanelConfig


def test_defaults_follow_the_gateway_budget():
    s = Settings(_env_file=None)
    assert s.hermes_timeout_seconds == 1800.0
    assert s.gov_section_workers == 4 and s.gov_section_reasoning_effort == "high"


def test_gov_section_workers_stay_within_one_to_eight():
    assert Settings(_env_file=None, gov_section_workers=1).gov_section_workers == 1
    assert Settings(_env_file=None, gov_section_workers=8).gov_section_workers == 8
    for bad in (0, 9):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, gov_section_workers=bad)


def test_panel_config_reserves_time_for_reviews_revision_and_audit():
    cfg = PanelConfig()
    assert (cfg.revision_timeout_seconds, cfg.max_duration_seconds) == (1800, 5400)
    assert PanelConfig(revision_timeout_seconds=3600).revision_timeout_seconds == 3600
    with pytest.raises(ValidationError):
        PanelConfig(revision_timeout_seconds=3601)


def test_the_gov_section_effort_travels_without_whitespace_and_a_blank_one_means_the_profiles_own(monkeypatch):
    # The value is sent to the gateway and recorded in the ledger as given: " high " would travel as is.
    assert Settings(_env_file=None, gov_section_reasoning_effort=" max ").gov_section_reasoning_effort == "max"
    assert Settings(_env_file=None, gov_section_reasoning_effort="   ").gov_section_reasoning_effort == ""
    monkeypatch.setenv("GOV_SECTION_REASONING_EFFORT", "\txhigh  ")
    assert Settings(_env_file=None).gov_section_reasoning_effort == "xhigh"
    # The values themselves are the gateway's to accept: nothing is listed or refused here.
    assert Settings(_env_file=None, gov_section_reasoning_effort="ultra").gov_section_reasoning_effort == "ultra"


def test_pricing_reasoning_effort_default_and_whitespace():
    assert Settings(_env_file=None).pricing_reasoning_effort == "high"
    assert Settings(_env_file=None, pricing_reasoning_effort=" max ").pricing_reasoning_effort == "max"
    assert Settings(_env_file=None, pricing_reasoning_effort="   ").pricing_reasoning_effort == ""
