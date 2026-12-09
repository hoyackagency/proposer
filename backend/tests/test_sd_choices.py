from app.offer_templates.contracts import QuoteRequest
from app.offer_templates.software_development.choices import resolve_choices
from tests.sd_fixtures import hoyack_config


def _resolve(choices, kinds=("greenfield", "brownfield", "audit")):
    return resolve_choices(QuoteRequest(choices=choices), hoyack_config(kinds))


def test_defaults():
    r = _resolve({}, ("brownfield", "greenfield"))
    assert (r.kind, r.tier, r.billing, r.issues, r.ok) == ("brownfield", None, "catalog_tier", [], True)


def test_valid_choices():
    r = _resolve({"engagement_kind": "audit", "tier": "program", "billing": "actual_hours"})
    assert (r.kind, r.tier, r.billing, r.issues) == ("audit", "program", "actual_hours", [])


def test_kind_not_allowed_falls_back_to_default():
    r = _resolve({"engagement_kind": "audit"}, ("greenfield",))
    assert r.kind == "greenfield" and not r.ok
    assert [(i.path, i.code, i.severity) for i in r.issues] == [("choices/engagement_kind", "choice_not_allowed", "error")]


def test_unknown_kind_value_is_not_allowed():
    r = _resolve({"engagement_kind": "bogus"})
    assert [i.code for i in r.issues] == ["choice_not_allowed"]


def test_bad_tier_and_billing_and_key_are_unknown_choice():
    r = _resolve({"tier": "huge", "billing": "free", "colour": "red"})
    assert (r.tier, r.billing) == (None, "catalog_tier")
    assert [(i.path, i.code) for i in r.issues] == [
        ("choices/billing", "unknown_choice"), ("choices/colour", "unknown_choice"), ("choices/tier", "unknown_choice")]


def test_messages_name_key_never_figures():
    for i in _resolve({"tier": "huge", "colour": "red", "engagement_kind": "x"}, ("greenfield",)).issues:
        assert not any(ch.isdigit() for ch in i.message)
