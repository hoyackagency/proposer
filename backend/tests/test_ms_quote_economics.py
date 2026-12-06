import json
from decimal import Decimal as D

from app.offer_templates.contracts import CostSnapshot, public_projection, result_hash
from app.offer_templates.managed_services.quote import calculate_quote
from tests import managed_services_fixtures as fx
from tests.quote_fixtures import all_keys


def quote(source=None, costs=None, **over):
    return calculate_quote(fx.request(**over), fx.config(source), costs or fx.costs())


def line(result, key):
    return next(l for l in result.lines if l.key == key)


def test_ac06_margin_and_break_even():
    r = quote()
    assert r.internal.blended_margin == D("0.5") and r.internal.margin_by_category == {"package": D("0.5")}
    assert r.internal.break_even_monthly_labor_hours == D("104.6") and r.internal.commitment_exposure == 0
    assert line(r, "package").margin == D("0.5") and line(r, "tooling").margin is None


def test_ac10_discount_below_the_floor_needs_approval():
    r = quote(discount_percent=D("20"))
    assert line(r, "package").amount == D("5688.00") and r.internal.blended_margin == D("0.375")
    assert r.state == "needs_approval"
    assert [(i.code, i.severity, i.path) for i in r.issues] == [("margin_below_floor", "approval_required", "policies/margin_floor")]
    assert "Discount of 20% applied to recurring and one-time lines." in r.assumptions
    shown = json.dumps(public_projection(r))                              # the issue stays; the margin figure does not
    assert "margin_below_floor" in shown and "0.375" not in shown and "37.5" not in shown
    assert quote(discount_percent=D("10")).state == "calculated"                 # 6399.00, margin 0.4444
    capped = fx.raw(); capped["policies"]["max_discount_percent"] = "5"
    over = quote(capped, discount_percent=D("10"))
    assert over.state == "needs_approval" and [i.code for i in over.issues] == ["discount_exceeds_maximum"]
    floored = fx.raw(); floored["package"]["minimum_monthly_revenue"] = "6500"   # the floor applies after the discount
    assert line(quote(floored, discount_percent=D("20")), "package").amount == D("6500")
    extra = line(quote(fx.extended(), discount_percent=D("20")), "extra_endpoints")          # 15 x 20, less 20%
    assert (extra.quantity, extra.unit_price, extra.amount) == (D("15"), D("16"), D("240"))
    for bad in (D("100"), D("120"), D("-5")):
        refused = quote(discount_percent=bad)
        assert refused.state == "invalid" and refused.lines == [] and refused.totals.recurring_monthly == 0
        assert [(i.code, i.severity, i.path) for i in refused.issues] == [("discount_out_of_range", "error", "discount_percent")]


def test_usage_lines_are_not_discounted():
    source = fx.raw(); source["components"][1].update(billing="usage", price={"kind": "fixed_rate", "unit_price": "30"})
    r = quote(source, discount_percent=D("20"))
    assert (line(r, "licenses").amount, line(r, "package").amount) == (D("1500"), D("3928.00"))     # 4910 less 20%
    assert (r.totals.recurring_monthly, r.totals.usage_estimate_monthly) == (D("3928"), D("1500"))
    assert r.internal.recurring_monthly_cost == D("3555")                 # usage cost is inside the recurring cost


def test_ac08_commitment_exposure_amount():
    source = fx.raw()
    source["components"][1]["supplier"] = {"term_months": 12, "billing": "annual_billed_monthly", "reducible": False}
    r = quote(source)
    assert r.state == "calculated" and r.internal.commitment_exposure == D("13200")       # 50 x 22 x 12
    assert [(i.code, i.severity) for i in r.issues] == [("uncovered_commitment", "warning")]
    source["terms"] = {"customer_term_months": 12, "customer_can_reduce_quantities": False}
    assert quote(source).internal.commitment_exposure == 0 and quote(source).issues == []
    source["components"][1]["supplier"] = {"billing": "annual_billed_monthly", "minimum_quantity": "1"}
    assert quote(source).issues == []                                     # covered while a license is quoted
    none = quote(source, quantities=fx.qty(users=50, endpoints=65, licenses=0, sites=1))
    assert none.internal.commitment_exposure == D("264")                  # the minimum of 1 x 22 x 12, nobody pays
    assert [(i.code, i.severity, i.path) for i in none.issues] == [("uncovered_commitment", "warning", "components/1/supplier")]


def test_warning_level_missing_cost_leaves_margins_undefined():
    source = fx.raw(); source["policies"]["missing_cost"] = "warn"
    source["package"]["price"] = {"kind": "fixed_amount", "amount": "7110"}
    r = quote(source, CostSnapshot(as_of=fx.AS_OF, entries={}))
    assert r.state == "calculated" and line(r, "package").cost is None
    assert (r.internal.blended_margin, r.internal.break_even_monthly_labor_hours) == (None, None)


def test_content_hash_is_a_function_of_request_config_and_costs():
    base = quote()
    assert base.content_hash == quote().content_hash and len(base.content_hash) == 64
    assert base.content_hash == result_hash(base.model_dump(mode="json"))
    margin = fx.raw(); margin["package"]["price"]["margin"] = "0.45"
    changed = [quote(quantities=fx.qty(users=51, endpoints=65, licenses=50, sites=1)), quote(margin),
               quote(costs=fx.costs(fx.role("l1", "51")))]
    assert len({base.content_hash, *(r.content_hash for r in changed)}) == 4


def test_public_projection_of_a_real_quote_carries_no_cost_or_margin():
    public = public_projection(quote())
    assert all_keys(public).isdisjoint({"cost", "margin", "internal", "cost_snapshot", "hourly_cost", "unit_cost"})
    assert D(str(public["totals"]["recurring_monthly"])) == D("7110")


def _unknown_margin(floor="0.4"):
    source = fx.raw(); source["policies"]["missing_cost"] = "warn"
    source["package"]["price"] = {"kind": "fixed_amount", "amount": "7110"}
    source["policies"]["margin_floor"] = floor
    return source


def test_a_floor_that_cannot_be_checked_needs_approval_when_a_discount_is_given():
    empty = CostSnapshot(as_of=fx.AS_OF, entries={})
    r = quote(_unknown_margin(), empty, discount_percent=D("10"))
    assert r.internal.blended_margin is None and r.state == "needs_approval"
    flag = [i for i in r.issues if i.code == "margin_unverifiable"]
    assert [(i.severity, i.path) for i in flag] == [("approval_required", "policies/margin_floor")]
    assert "margin_unverifiable" in json.dumps(public_projection(r)) and not any(ch.isdigit() for ch in flag[0].message + (flag[0].remediation or ""))
    for other in (quote(_unknown_margin(), empty), quote(_unknown_margin(None), empty, discount_percent=D("10"))):
        assert other.state == "calculated" and "margin_unverifiable" not in {i.code for i in other.issues}
