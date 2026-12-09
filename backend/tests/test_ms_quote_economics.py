import json
import re
from decimal import Decimal as D

from app.offer_templates.contracts import (
    CostEntry,
    CostSnapshot,
    public_projection,
    result_hash,
)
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


def _committed(policy, *, terms=None, supplier=None, missing=False):
    """Licenses with a supplier commitment; `missing` gives them a catalog cost that has no entry (missing_cost warn)."""
    source = fx.raw(); source["policies"].update(commitment_exposure=policy, missing_cost="warn")
    source["package"]["price"] = {"kind": "fixed_amount", "amount": "7110"}
    source["terms"] = terms or {}
    source["components"][1]["supplier"] = supplier or {"term_months": 12, "billing": "monthly", "reducible": False}
    if missing:
        source["components"][1]["cost"] = {"kind": "catalog", "catalog_item_id": "00000000-0000-4000-8000-000000000001"}
    return source


def _exposure(r):
    return [(i.code, i.severity, i.path) for i in r.issues if i.code == "uncovered_commitment"]


def test_an_uncovered_commitment_on_a_missing_cost_is_still_an_issue_at_the_policy_severity():
    terms = {"customer_term_months": 36, "customer_can_reduce_quantities": False}
    supplier = {"term_months": 36, "billing": "monthly", "reducible": False}
    block = quote(_committed("block", terms=terms, supplier=supplier, missing=True), term_months=1)
    assert block.state == "invalid" and block.lines == []
    assert _exposure(block) == [("uncovered_commitment", "error", "components/1/supplier")]
    warn = quote(_committed("warn", terms=terms, supplier=supplier, missing=True), term_months=1)
    assert warn.state == "calculated" and _exposure(warn) == [("uncovered_commitment", "warning", "components/1/supplier")]
    covered = quote(_committed("block", terms=terms, supplier=supplier, missing=True), term_months=36)
    assert covered.state == "calculated" and _exposure(covered) == []
    # the probe at the supplier's minimum is covered, but the quoted 5 licenses fall short of it: unknown cost, still exposed
    short = {"term_months": 12, "billing": "annual_billed_monthly", "minimum_quantity": "10"}
    low = fx.qty(users=50, endpoints=65, licenses=5, sites=1)
    for policy, severity, state in (("block", "error", "invalid"), ("warn", "warning", "calculated")):
        r = quote(_committed(policy, terms={"customer_term_months": 12, "customer_can_reduce_quantities": False},
                             supplier=short, missing=True), quantities=low)
        assert r.state == state and _exposure(r) == [("uncovered_commitment", severity, "components/1/supplier")], policy


def test_the_request_term_decides_the_commitment_issue_rb4():
    month_to_month = {"customer_can_reduce_quantities": False}                 # the configuration's own term covers nothing
    for policy, severity in (("block", "error"), ("warn", "warning")):
        source = _committed(policy, terms=month_to_month)
        assert _exposure(quote(source)) == [("uncovered_commitment", severity, "components/1/supplier")]
        covered = quote(source, term_months=12)                               # the request's term covers the supplier's 12
        assert covered.state == "calculated" and _exposure(covered) == [] and covered.internal.commitment_exposure == 0
        twelve = _committed(policy, terms={**month_to_month, "customer_term_months": 12})
        assert quote(twelve).state == "calculated" and _exposure(quote(twelve)) == []
        short = quote(twelve, term_months=6)                                  # a shorter request term does not cover it
        assert _exposure(short) == [("uncovered_commitment", severity, "components/1/supplier")]
        assert short.state == ("invalid" if policy == "block" else "calculated")


_PATH = re.compile(r"[\w:]+(?:/[\w:]+)+|'[^']*'")                          # field paths and quoted keys may carry digits
_COST_CODES = {"zero_cost_price", "cost_missing", "cost_stale", "margin_unverifiable", "margin_below_floor", "uncovered_commitment"}


def _swept_quotes():
    from app.offer_templates.managed_services.template import ManagedServicesTemplate
    empty = CostSnapshot(as_of=fx.AS_OF, entries={})
    zero = fx.raw(); zero["components"][1].update(price={"kind": "target_margin", "margin": "0.5"}, cost={"kind": "none"})
    capped = fx.raw(); capped["policies"]["max_discount_percent"] = "5"
    tiers = fx.raw(); tiers["components"][1].update(price={"kind": "fixed_rate", "tiers": [{"up_to": "25", "unit_price": "30"}]}, cost={"kind": "none"})
    yield quote()
    yield quote(fx.extended(), term_months=24, selected_optional=["voip", "onboarding"],
                quantities=fx.qty(users=50, endpoints=65, licenses=50, sites=1, phone_seats=10))
    yield quote(zero)
    yield quote(discount_percent=D("20"))
    yield quote(capped, discount_percent=D("10"))
    yield quote(tiers)
    yield quote(_unknown_margin(), empty, discount_percent=D("10"))
    yield quote(_committed("warn"))
    yield quote(_committed("block", terms={"customer_term_months": 12, "customer_can_reduce_quantities": False},
                           supplier={"term_months": 12, "billing": "annual_billed_monthly", "minimum_quantity": "10"}, missing=True),
                quantities=fx.qty(users=50, endpoints=65, licenses=5, sites=1))
    template = ManagedServicesTemplate()
    for sample in template.samples():
        config = template.parse_config(fx.fill_numbers(sample.config))
        roles = [fx.role(a.role_key, "83.25") for a in config.activities]
        catalog = [CostEntry(allocation_key=c.cost_key, unit_cost=D("47.13"), currency="USD", source="cost_version")
                   for c in config.components if c.cost.kind == "catalog"]
        yield template.calculate_quote(fx.request(quantities={}), config, fx.costs(*roles, *catalog))


def test_issue_messages_carry_no_cost_figure():
    swept = list(_swept_quotes())
    assert {i.code for r in swept for i in r.issues} >= {"zero_cost_price", "margin_below_floor", "margin_unverifiable",
                                                          "discount_exceeds_maximum", "quantity_above_last_tier",
                                                          "uncovered_commitment", "cost_missing", "quantity_unknown"}
    for r in swept:
        figures = {e.unit_cost.normalize() for e in r.cost_snapshot.entries.values() if e.unit_cost}
        figures |= {line.cost.normalize() for line in r.lines if line.cost} | {line.hourly_cost.normalize() for line in r.workload.lines if line.hourly_cost}
        figures |= {v.normalize() for v in (r.internal.recurring_monthly_cost, r.internal.one_time_cost, r.internal.commitment_exposure) if v}
        for issue in r.issues:
            for text in (issue.message, issue.remediation):
                numbers = {D(n).normalize() for n in re.findall(r"\d+(?:\.\d+)?", _PATH.sub("", text))}
                assert not numbers & figures, (issue.code, text)
            if issue.code in _COST_CODES:                                  # not even a cost of nothing, in words or digits
                assert not re.search(r"\bzero\b|\d", _PATH.sub("", issue.message), re.IGNORECASE), (issue.code, issue.message)


def test_a_shared_rules_own_text_never_reaches_an_issue(monkeypatch):
    from app.offer_templates.managed_services import quote as quote_module
    from app.offer_templates.shared import RuleError

    def leaky(*args, **kwargs):
        raise RuleError("quantity_above_last_tier", "1100.00 is above 25")

    def leaky_quantity(*args, **kwargs):
        raise RuleError("negative_quantity", "Quantity -1100.00 cannot be negative.")

    tiers = fx.raw(); tiers["components"][1].update(price={"kind": "fixed_rate", "tiers": [{"up_to": None, "unit_price": "30"}]}, cost={"kind": "none"})
    monkeypatch.setattr(quote_module, "volume_price", leaky)
    refused = quote(tiers)
    monkeypatch.setattr(quote_module, "resolve_quantity", leaky_quantity)
    negative = quote()
    assert [(i.code, i.message) for i in refused.issues] == [("quantity_above_last_tier", "The quantity is above the last tier.")]
    assert {(i.code, i.message) for i in negative.issues} == {("negative_quantity", "A quantity this line uses cannot be negative.")}


def test_margin_unverifiable_sits_beside_a_discount_over_the_maximum_and_never_beside_a_floor_breach():
    empty = CostSnapshot(as_of=fx.AS_OF, entries={})
    unknown = _unknown_margin(); unknown["policies"]["max_discount_percent"] = "5"
    r = quote(unknown, empty, discount_percent=D("10"))
    assert r.state == "needs_approval" and [(i.code, i.severity, i.path) for i in r.issues] == [
        ("cost_missing", "warning", "activities/0/role_key"),
        ("discount_exceeds_maximum", "approval_required", "policies/max_discount_percent"),
        ("margin_unverifiable", "approval_required", "policies/margin_floor")]
    known = fx.raw(); known["policies"]["max_discount_percent"] = "5"
    below = quote(known, discount_percent=D("20"))                       # costs known: the floor is checked, not unverifiable
    assert below.state == "needs_approval" and [(i.code, i.path) for i in below.issues] == [
        ("discount_exceeds_maximum", "policies/max_discount_percent"), ("margin_below_floor", "policies/margin_floor")]


def test_commitment_exposure_is_rounded_to_cents():
    locked = {"term_months": 12, "billing": "monthly", "reducible": False}          # 50 licenses x 12 months, nobody pays
    for cost, shown in (({"kind": "pooled", "monthly_cost": "1000", "denominator": "3"}, "200000.00"),
                        ({"kind": "fixed", "unit_cost": "22.375"}, "13425.00")):
        source = fx.raw(); source["components"][1].update(cost=cost, supplier=locked)
        assert str(quote(source).internal.commitment_exposure) == shown


# --- Plan 2b task 6: onboarding exposure ---
def _amortized(**terms):
    from tests.test_ms_quote import _onboarding
    return calculate_quote(fx.request(selected_optional=["onboarding"], term_months=12), fx.config(_onboarding("amortize", **terms)), fx.costs())


def test_onboarding_exposure():
    r = _amortized()
    assert r.internal.onboarding_exposure == D("1375.00")             # 1500 less the first installment of 125
    assert [(i.code, i.severity, i.path) for i in r.issues] == [("onboarding_exposure", "warning", "components/4/onboarding")]
    assert r.state == "calculated" and not any(ch.isdigit() for ch in r.issues[0].message)
    assert _amortized(early_termination="unamortized_onboarding").issues == []
    assert _amortized(early_termination="unamortized_onboarding").internal.onboarding_exposure == D("1375.00")
    plain = quote()
    assert plain.internal.onboarding_exposure == 0 and plain.issues == []


def test_onboarding_exposure_is_internal():
    r = _amortized()
    shown = public_projection(r)
    assert "internal" not in shown
    assert "1375" not in json.dumps(shown) and "onboarding_exposure" not in {k for k in shown}
    assert all("onboarding_exposure" not in str(k) for k in shown)
