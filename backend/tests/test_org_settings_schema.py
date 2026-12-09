import pytest
from pydantic import ValidationError

from app.schemas.company_profile import CompanyProfile
from app.schemas.org_settings import (
    BASE_GROUPS, GROUPS, NON_PROFILE_FIELDS, PROFILE_COMMERCIAL_FIELDS, HourlyTerms, InternalPricingSettings, OrgSettings, OrgSettingsRead,
    WriterSettings, from_profile, to_profile,
)
from app.schemas.payment_terms import PaymentTerms
from app.services.org_settings_seed import seed_commercial, seed_settings
from app.services.profile_defaults import DEFAULT_PROFILE, NEUTRAL_PROFILE
from tests.identity_fixtures import identity_body


def test_every_profile_field_lives_in_exactly_one_group():
    grouped = [name for group, model in GROUPS.items() if group not in ("commercial", *BASE_GROUPS)
               for name in model.model_fields if name not in NON_PROFILE_FIELDS]
    grouped += ["prepared_by"]  # the one identity field a profile holds; the rest come from from_profile's base
    grouped += PROFILE_COMMERCIAL_FIELDS  # the profile's default_payment_terms is commercial.payment_terms.hourly
    assert sorted(grouped) == sorted(CompanyProfile.model_fields) and len(grouped) == len(set(grouped))
    held = {name for group in BASE_GROUPS for name in GROUPS[group].model_fields if name in CompanyProfile.model_fields}
    assert held == {"prepared_by"}


def test_the_default_profile_round_trips_unchanged():
    assert to_profile(from_profile(DEFAULT_PROFILE, seed_commercial(None))) == DEFAULT_PROFILE
    # a None support percent and a rate floor of 0 survive
    assert to_profile(from_profile(NEUTRAL_PROFILE, seed_commercial(None))) == NEUTRAL_PROFILE


def test_the_profile_keeps_the_commercial_fields_it_does_not_hold():
    commercial = seed_commercial(None).model_copy(update={"default_billing_rate": 150, "weekly_pace_hours": 20})
    settings = from_profile(DEFAULT_PROFILE.model_copy(update={"default_support_annual_percent": 12}), commercial)
    assert (settings.commercial.default_billing_rate, settings.commercial.weekly_pace_hours) == (150, 20)
    assert settings.commercial.default_support_annual_percent == 12


def test_profile_payment_terms_are_the_hourly_terms():
    hourly = PaymentTerms(type="deposit_monthly", advance_percent=25, net_days=10)
    settings = from_profile(DEFAULT_PROFILE.model_copy(update={"default_payment_terms": hourly}), seed_commercial(None))
    assert settings.commercial.payment_terms.hourly == HourlyTerms(advance_percent=25, net_days=10)
    assert to_profile(settings).default_payment_terms == hourly
    assert to_profile(seed_settings(None)).default_payment_terms is None  # the seed reads as no terms, as before
    with pytest.raises(ValueError):
        from_profile(DEFAULT_PROFILE.model_copy(update={"default_payment_terms": PaymentTerms(type="net", net_days=30)}),
                     seed_commercial(None))


def test_unknown_keys_are_refused_in_the_document_and_in_a_group():
    with pytest.raises(ValidationError):
        OrgSettings.model_validate({"commercial": {}, "extra": 1})
    with pytest.raises(ValidationError):
        OrgSettings.model_validate({**seed_settings(None).model_dump(), "identity": identity_body(slogan="B")})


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
    stored = seed_settings(None).model_dump(mode="json")
    stored.pop("internal_pricing")
    assert OrgSettingsRead.model_validate(stored).internal_pricing is None


def test_a_profile_write_keeps_the_margin_defaults_it_does_not_hold():
    from decimal import Decimal
    from app.schemas.org_settings import OrgMarginDefaults
    base = seed_settings(None)
    base = base.model_copy(update={"internal_pricing": base.internal_pricing.model_copy(update={
        "margin_defaults": OrgMarginDefaults(default=Decimal("0.35"), by_category={"endpoints": Decimal("0.4")})})})
    written = from_profile(DEFAULT_PROFILE.model_copy(update={"rate_floor": 200}), base.commercial, base=base)
    assert written.internal_pricing.rate_floor == 200 and written.internal_pricing.margin_defaults == base.internal_pricing.margin_defaults
    assert from_profile(DEFAULT_PROFILE, base.commercial).internal_pricing.margin_defaults is None   # no base: nothing to keep
    assert "margin_defaults" not in to_profile(written).model_dump()
