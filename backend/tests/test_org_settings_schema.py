import pytest
from pydantic import ValidationError

from app.schemas.company_profile import CompanyProfile
from app.schemas.org_settings import (
    GROUPS, InternalPricingSettings, OrgSettings, OrgSettingsRead, WriterSettings, from_profile, to_profile,
)
from app.services.profile_defaults import DEFAULT_PROFILE, NEUTRAL_PROFILE


def test_every_profile_field_lives_in_exactly_one_group():
    grouped = [name for model in GROUPS.values() for name in model.model_fields]
    assert sorted(grouped) == sorted(CompanyProfile.model_fields) and len(grouped) == len(set(grouped))


def test_the_default_profile_round_trips_unchanged():
    assert to_profile(from_profile(DEFAULT_PROFILE)) == DEFAULT_PROFILE
    assert to_profile(from_profile(NEUTRAL_PROFILE)) == NEUTRAL_PROFILE  # a None support percent and a rate floor of 0 survive


def test_unknown_keys_are_refused_in_the_document_and_in_a_group():
    with pytest.raises(ValidationError):
        OrgSettings.model_validate({"commercial": {}, "extra": 1})
    with pytest.raises(ValidationError):
        OrgSettings.model_validate({"identity": {"prepared_by": "A", "legal_name": "B"}})


def test_group_validators_are_the_profile_validators():
    with pytest.raises(ValidationError):
        WriterSettings(check_severities={"no-such-check": "warn"})
    with pytest.raises(ValidationError):
        InternalPricingSettings(labor_cost_rates={"senior": -1})
    assert WriterSettings(policies=["  a ", "", " "]).policies == ["a"]
    entry = DEFAULT_PROFILE.past_performance[0].model_dump()
    with pytest.raises(ValidationError):
        WriterSettings(past_performance=[entry, entry])


def test_the_read_shape_may_leave_internal_pricing_out():
    assert OrgSettingsRead.model_validate({}).internal_pricing is None
