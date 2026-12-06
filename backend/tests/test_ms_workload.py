from decimal import Decimal as D

from app.offer_templates.contracts import CostSnapshot, QuantityInput
from app.offer_templates.managed_services.workload import estimate_workload
from tests import managed_services_fixtures as fx


def test_ac06_hours_and_labor_cost():
    w = estimate_workload(fx.request(), fx.config(), fx.costs())
    assert [(l.activity_key, l.hours, l.hourly_cost, l.cost) for l in w.lines] == [
        ("reactive", D("17.5"), D("50"), D("875.00")), ("proactive", D("12"), D("50"), D("600.00")),
        ("site_visit", D("4"), D("50"), D("200.00"))]
    assert w.monthly_hours == D("33.5") and w.one_time_hours == 0 and sum(l.cost for l in w.lines) == D("1675")
    assert w.hours_by_role == {"l1": D("33.5")}
    assert w.hours_by_category == {"reactive": D("17.5"), "proactive": D("12"), "onsite": D("4")}


def test_requires_component_cadence_and_the_other_methods():
    c = fx.config(fx.extended())
    assert estimate_workload(fx.request(), c, fx.costs()).monthly_hours == D("33.5")
    q = fx.qty(users=50, endpoints=65, licenses=50, sites=1, phone_seats=10)
    w = estimate_workload(fx.request(quantities=q, selected_optional=["voip", "onboarding"]), c, fx.costs())
    assert [(l.activity_key, l.cadence, l.hours, l.covered_by) for l in w.lines[3:]] == [
        ("voip_admin", "monthly", D("4"), "voip"), ("onboard", "one_time", D("6"), "onboarding")]
    assert (w.monthly_hours, w.one_time_hours) == (D("37.5"), D("6"))
    assert w.hours_by_role == {"l1": D("43.5")} and w.hours_by_category["proactive"] == D("16")


def test_unknown_quantity_skips_the_activity_and_missing_role_cost_is_none():
    q = fx.qty(users=None, endpoints=65, licenses=50, sites=1)
    w = estimate_workload(fx.request(quantities=q), fx.config(), CostSnapshot(as_of=fx.AS_OF, entries={}))
    assert [(l.activity_key, l.hourly_cost, l.cost) for l in w.lines] == [("proactive", None, None), ("site_visit", None, None)]
    assert w.monthly_hours == D("16")


def test_a_refused_quantity_skips_the_activity_instead_of_raising():
    q = {**fx.qty(endpoints=65, licenses=50), "users": QuantityInput(value=D(-1), source="confirmed"),
         "sites": QuantityInput(value=D(3), source="estimated", low=D(4), high=D(2))}
    w = estimate_workload(fx.request(quantities=q), fx.config(), fx.costs())
    assert [l.activity_key for l in w.lines] == ["proactive"] and w.monthly_hours == D("12")


def test_a_non_finite_or_overflowing_computation_skips_the_activity(monkeypatch):
    import decimal

    from app.offer_templates.managed_services import workload

    def boom(*_a, **_k):
        raise decimal.InvalidOperation()

    monkeypatch.setattr(workload, "resolve_quantity", boom)
    w = estimate_workload(fx.request(), fx.config(), fx.costs())
    assert [l.activity_key for l in w.lines] == ["proactive"] and w.monthly_hours == D("12")


def _huge_tickets(count):
    source = fx.raw()
    source["activities"] = [{**source["activities"][0], "key": f"t{n}",
                             "method": {"kind": "ticket_rate", "driver": "users", "tickets_per_unit": "999999999999",
                                        "minutes_per_ticket": "9999"}} for n in range(count)]
    return source


def test_a_total_too_large_to_hold_drops_the_activity_and_never_raises():
    q = fx.qty(users="999999999999", endpoints=65, licenses=50, sites=1)  # each activity is about 1.7e26 hours
    w = estimate_workload(fx.request(quantities=q), fx.config(_huge_tickets(80)), fx.costs())
    assert 0 < len(w.lines) < 80 and w.monthly_hours == sum(l.hours for l in w.lines) == w.hours_by_role["l1"]
