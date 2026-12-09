from decimal import Decimal as D

from app.offer_templates.contracts import QuantityInput, QuoteRequest
from app.offer_templates.software_development.planning import price_planning
from app.offer_templates.software_development.workload import cost_keys, estimate_workload
from tests.sd_fixtures import costs, hoyack_config, role_cost


def q(value, source="confirmed"):
    return QuantityInput(value=D(str(value)), source=source)


GREEN = {"functional_areas": q(7), "ux_views": q(4), "external_integrations": q(2), "research_items": q(1),
         "has_ux": q(1), "prototype": q(0), "client_hard_specs": q(1), "compliance_or_nfr": q(0)}
BROWN = {"functional_areas": q(3), "repos_or_locations": q(4), "approx_loc_k": q(200), "repository_access": q(1),
         "expected_monthly_hours": q(60), "client_hard_specs": q(0), "compliance_or_nfr": q(0), "has_ux": q(0),
         "ux_views": q(0), "prototype": q(0), "research_items": q(0), "external_integrations": q(1)}


def test_planning_workload_matches_price_lines():
    config = hoyack_config(("greenfield",))
    result = estimate_workload(QuoteRequest(quantities=GREEN), config, costs())
    scope = {k: v.value for k, v in GREEN.items()}
    price = price_planning(config.planning, scope, kind="greenfield", tier=None, billing="catalog_tier", rate=D(1))
    assert sum(line.hours for line in result.lines if line.cadence == "one_time") == price.raw_hours
    assert result.one_time_hours == price.raw_hours and result.monthly_hours == 0
    review = [line for line in result.lines if line.activity_key == "planning:review"]
    assert len(review) == 1 and review[0].category == "review" and review[0].hours == price.review_hours
    first = result.lines[0]
    assert first.activity_key == f"planning:{price.lines[0].key}" and first.role_key == "delivery_lead"
    assert first.category == price.lines[0].group and first.hourly_cost == D("90")
    assert first.cost == (first.hours * D("90")).quantize(D("0.01"))


def test_block_hours_use_expected_when_higher():
    config = hoyack_config(("brownfield",))
    req = QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"])
    block = [l for l in estimate_workload(req, config, costs()).lines if l.activity_key == "block:ongoing_engineering"][0]
    assert block.cadence == "monthly" and block.hours == D("60") and block.role_key == "engineer"
    low = dict(BROWN, expected_monthly_hours=q(10))
    result = estimate_workload(QuoteRequest(quantities=low, selected_optional=["ongoing_engineering"]), config, costs())
    assert [l.hours for l in result.lines if l.cadence == "monthly"] == [D("40")]
    assert result.monthly_hours == D("40") and result.hours_by_role["engineer"] == D("40")


def test_time_and_materials_hours_from_driver():
    config = hoyack_config(("greenfield",))
    quantities = dict(GREEN, tm_hours=q(25))
    result = estimate_workload(QuoteRequest(quantities=quantities, selected_optional=["tm_engineering"]), config, costs())
    tm = [l for l in result.lines if l.activity_key == "tm:tm_engineering"]
    assert len(tm) == 1 and tm[0].hours == D("25") and tm[0].cadence == "monthly"


def test_missing_role_cost_is_none_not_zero():
    config = hoyack_config(("greenfield",))
    result = estimate_workload(QuoteRequest(quantities=GREEN), config, costs(role_cost("engineer")))
    assert result.lines and all(l.hourly_cost is None and l.cost is None for l in result.lines)


def test_cost_keys_distinct_sorted():
    refs = cost_keys(hoyack_config())
    assert [(r.allocation_key, r.kind, r.ref) for r in refs] == [
        ("role:delivery_lead", "labor_role", "delivery_lead"), ("role:engineer", "labor_role", "engineer")]
    assert [r.ref for r in cost_keys(hoyack_config(("audit",)))] == ["delivery_lead", "engineer"]


def test_incomplete_quote_is_zeros():
    config = hoyack_config(("greenfield",))
    for quantities in ({}, {k: v for k, v in GREEN.items() if k != "functional_areas"}):
        result = estimate_workload(QuoteRequest(quantities=quantities), config, costs())
        assert (result.lines, result.monthly_hours, result.one_time_hours, result.hours_by_role, result.hours_by_category) == ([], 0, 0, {}, {})
    unknown = dict(GREEN, tm_hours=QuantityInput())
    assert estimate_workload(QuoteRequest(quantities=unknown, selected_optional=["tm_engineering"]), config, costs()).lines == []


def test_assessment_first_only_assessment_items_no_blocks():
    config = hoyack_config(("brownfield",))
    estimated = dict(BROWN, repos_or_locations=q(4, "estimated"))
    req = QuoteRequest(quantities=estimated, selected_optional=["ongoing_engineering"])
    result = estimate_workload(req, config, costs())
    keys = {l.activity_key for l in result.lines}
    assert keys <= {"planning:intake", "planning:inventory", "planning:inventory_loc", "planning:review"}
    assert "planning:intake" in keys and result.monthly_hours == 0
    confirmed = estimate_workload(QuoteRequest(quantities=BROWN, selected_optional=["ongoing_engineering"]), config, costs())
    assert len(confirmed.lines) > len(result.lines) and confirmed.monthly_hours == D("60")


def test_choices_pick_kind_and_invalid_choice_is_zeros():
    config = hoyack_config()
    audit = estimate_workload(QuoteRequest(quantities=BROWN, choices={"engagement_kind": "audit"}), config, costs())
    assert "planning:audit_findings" in {l.activity_key for l in audit.lines}
    bad = estimate_workload(QuoteRequest(quantities=BROWN, choices={"tier": "huge"}), config, costs())
    assert bad.lines == [] and bad.one_time_hours == 0


def test_flag_not_boolean_is_zeros():
    config = hoyack_config(("greenfield",))
    result = estimate_workload(QuoteRequest(quantities=dict(GREEN, has_ux=q(2))), config, costs())
    assert result.lines == []
