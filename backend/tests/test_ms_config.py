from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.offer_templates.managed_services.config import ManagedServicesConfig
from tests import managed_services_fixtures as fx


def test_ac06_fixture_parses_with_defaults():
    c = fx.config()
    assert [d.key for d in c.drivers] == ["users", "endpoints", "licenses", "sites"] and c.drivers[0].required is True
    assert c.components[0].cost.unit_cost == D("12") and c.components[0].price.in_component == "package"
    assert c.components[0].cost_key == "tooling" and c.components[0].billing == "recurring_monthly"
    assert c.activities[0].method.minutes_per_ticket == D("35") and c.activities[0].covered_by == "package"
    assert c.package.price.margin == D("0.5") and c.policies.missing_cost == "block" and c.policies.rounding == "cents"
    assert ManagedServicesConfig().components == [] and ManagedServicesConfig().package is None
    assert fx.config({**fx.raw(), "currency": "usd"}).currency == "USD"            # record 9.4


def test_in_quote_and_drivers_used():
    c = fx.config(fx.extended())
    assert [x.key for x in c.in_quote([])] == ["tooling", "licenses", "extra_endpoints"]
    assert [x.key for x in c.in_quote(["onboarding", "voip"])] == ["tooling", "licenses", "extra_endpoints", "voip", "onboarding"]
    assert [d.key for d in c.drivers_used([])] == ["users", "endpoints", "licenses", "sites"]
    assert [d.key for d in c.drivers_used(["voip"])] == ["users", "endpoints", "licenses", "sites", "phone_seats"]


@pytest.mark.parametrize("mutate, message", [
    (lambda r: r["drivers"].append(r["drivers"][0]), "duplicate driver key: users"),
    (lambda r: r["components"].append(r["components"][0]), "duplicate component key: tooling"),
    (lambda r: r["components"][0]["quantity"].update(driver="seats"), "unknown driver: seats"),
    (lambda r: r["components"][0]["price"].update(in_component="bundle"), "unknown component: bundle"),
    (lambda r: r["activities"][0].update(covered_by="bundle"), "unknown component: bundle"),
    (lambda r: r["components"][0].update(depends_on=["tooling"]), "component tooling refers to itself"),
    (lambda r: r["components"][0].update(price={"kind": "per_seat"}), "does not match any of the expected tags"),
    (lambda r: r.update(currency="dollars"), "currency"),
    (lambda r: r.update(currency=123), "currency"),
    (lambda r: r["components"][0].update(vendor="x"), "Extra inputs are not permitted"),
    (lambda r: r["components"][1].update(key="package"), r"components\.1\.key\n.*reserved for the package line"),
    (lambda r: r["components"][1].update(key="role:l1"), r"components\.1\.key\n.*cannot start with 'role:'"),
    (lambda r: r["components"][1].update(allocation_key="role:l1"), r"components\.1\.allocation_key\n.*cannot start with 'role:'"),
])
def test_structure_errors_are_pydantic_errors(mutate, message):
    source = fx.raw(); mutate(source)
    with pytest.raises(ValidationError, match=message):
        ManagedServicesConfig.model_validate(source)


TIERED = lambda v: {"kind": "fixed_rate", "unit_price": None, "tiers": [{"up_to": None, "unit_price": v}]}  # noqa: E731
PLACES = [   # the field, and how to put a value there
    ("unit_cost", lambda r, v: r["components"][0]["cost"].update(unit_cost=v)),
    ("margin", lambda r, v: r["package"]["price"].update(margin=v)),
    ("minutes_per_ticket", lambda r, v: r["activities"][0]["method"].update(minutes_per_ticket=v)),
    ("margin_floor", lambda r, v: r["policies"].update(margin_floor=v)),
    ("unit_price", lambda r, v: r["components"][1].update(price=TIERED(v))),                  # a Part A1 model
    ("minimum_quantity", lambda r, v: r["components"][1].update(supplier={"minimum_quantity": v})),
]
BAD_NUMBERS = [float("nan"), float("inf"), "NaN", "Infinity", "1e400", 0.1 + 0.2, " 12 ", "1_000", True, "1234567890123", "0.0000001"]


@pytest.mark.parametrize("bad", BAD_NUMBERS, ids=repr)       # JSON 1e400 reaches Python as float("inf")
def test_a_number_that_is_not_finite_or_not_exact_is_refused_naming_the_field(bad):
    for field, put in PLACES:
        source = fx.raw(); put(source, bad)
        with pytest.raises(ValidationError) as caught:
            ManagedServicesConfig.model_validate(source)
        error = caught.value.errors()[0]
        assert field in f"{error['loc']} {error['msg']}", (field, bad)


def test_exact_numbers_are_kept_exactly():
    source = fx.raw()
    source["components"][0]["cost"]["unit_cost"] = 12.5          # a float with a short exact form
    source["package"]["price"]["margin"] = "0.50"
    source["policies"]["margin_floor"] = 0
    c = ManagedServicesConfig.model_validate(source)
    assert (c.components[0].cost.unit_cost, str(c.package.price.margin), c.policies.margin_floor) == (D("12.5"), "0.50", D(0))


def test_a_defaulted_multiplier_serializes_like_an_explicit_one_and_a_dump_is_a_fixed_point():
    import json
    import warnings

    from app.offer_templates.managed_services.template import ManagedServicesTemplate
    from app.services.offer_templates.lifecycle import canonical
    defaulted = ManagedServicesConfig.model_validate(fx.raw()).components[0].quantity
    explicit = fx.raw(); explicit["components"][0]["quantity"]["multiplier"] = "1"
    with warnings.catch_warnings():
        warnings.simplefilter("error")                                    # no serializer warning either
        assert defaulted.model_dump(mode="json") == fx.config(explicit).components[0].quantity.model_dump(mode="json")
        sources = [fx.raw(), fx.extended(), *(json.loads(json.dumps(s.config)) for s in ManagedServicesTemplate().samples())]
        for source in sources:
            once = canonical(ManagedServicesConfig.model_validate(source).model_dump(mode="json"))[0]
            assert canonical(ManagedServicesConfig.model_validate(json.loads(once)).model_dump(mode="json"))[0] == once


@pytest.mark.parametrize("where", ["component", "activity", "unit_rates"])
def test_uncovered_driver_cannot_be_priced(where):
    src = fx.raw()
    src["drivers"][3]["covered"] = False                      # "sites": used by the site-visit activity in the fixture
    if where == "component":
        src["activities"].pop(); src["components"][0]["quantity"] = {"kind": "driver", "driver": "sites"}
    elif where == "unit_rates":
        src["activities"].pop(); src["package"]["price"] = {"kind": "unit_rates", "rates": [{"driver": "sites", "unit_price": "5"}]}
    with pytest.raises(ValidationError, match="driver sites is counted but not covered and cannot be priced"):
        fx.config(src)


def test_covered_defaults_true_and_drivers_counted_lists_uncovered():
    c = fx.config()
    assert all(d.covered for d in c.drivers) and c.drivers_counted() == []
    src = fx.raw(); src["drivers"].append({"key": "printers", "label": "Printers", "unit": "printer", "classification": "custom", "covered": False})
    c = fx.config(src)
    assert [d.key for d in c.drivers_counted()] == ["printers"] and "printers" not in [d.key for d in c.drivers_used([])]


def test_a_factor_naming_an_unknown_activity_is_refused():
    src = fx.raw()
    src["complexity_factors"] = [{"key": "f", "label": "F", "multiplier": "1.2", "activities": ["nope"]}]
    with pytest.raises(ValidationError, match="unknown activity: nope"):
        fx.config(src)
    src["complexity_factors"] = [{"key": "f", "label": "F", "activities": ["reactive"]}, {"key": "f", "label": "G", "activities": []}]
    with pytest.raises(ValidationError, match="duplicate complexity factor key: f"):
        fx.config(src)


def test_new_2b_fields_are_omitted_from_a_dump_at_their_defaults():
    dumped = fx.config().model_dump(mode="json")
    assert "complexity_factors" not in dumped and "max_complexity_multiplier" not in dumped["policies"]
    assert "covered" not in dumped["drivers"][0]


def _src(**extra):
    src = fx.raw(); src.update(extra); return src


def test_new_terms_and_eligibility_are_omitted_at_their_defaults_and_round_trip():
    dumped = fx.config().model_dump(mode="json")
    assert set(dumped["terms"]) == {"customer_term_months", "customer_billing", "customer_can_reduce_quantities", "service_window",
                                    "response_objective", "restoration_objective", "exclusions"}
    assert "eligibility" not in dumped
    src = _src(eligibility={"size_driver": "users", "min_size": 10, "regions": ["US", "US-CA"]})
    src["terms"].update(coverage="extended_12x5", true_up="monthly", priorities=[{"key": "p1", "label": "P1"}])
    cfg = fx.config(src)
    again = ManagedServicesConfig.model_validate(cfg.model_dump(mode="json"))
    assert again == cfg and again.terms.true_up == "monthly" and again.eligibility.regions == ["US", "US-CA"]


def test_duplicate_priority_keys_unknown_size_driver_and_bad_region_are_refused():
    src = fx.raw(); src["terms"]["priorities"] = [{"key": "p", "label": "A"}, {"key": "p", "label": "B"}]
    with pytest.raises(ValidationError, match="duplicate priority key: p"):
        fx.config(src)
    with pytest.raises(ValidationError, match="unknown driver: nope"):
        fx.config(_src(eligibility={"size_driver": "nope"}))
    for bad in ("us", "USA", "US-abcd"):
        with pytest.raises(ValidationError):
            fx.config(_src(eligibility={"regions": [bad]}))
