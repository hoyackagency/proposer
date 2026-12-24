"""Deterministic planning pricing: the two owner anchors and the rounding rules.

Catalog hours are calibrated to reproduce (a) the 16-hour POC floor and (b) a
100-hour sprint for a typical greenfield SaaS plan. If an anchor test fails
after a catalog edit, the owner retuned on purpose -- update the anchor with
them, never silently.
"""

import pytest
from pydantic import ValidationError

from app.core.config import get_settings
from app.schemas.planning import PLANNING_KINDS, PlanningScopeInputs
from app.services.pricing.money import money, round_half_up
from app.services.pricing.planning import (
    AUDIT_PRICING_NOTE,
    CATALOG,
    IMPLEMENTATION_PRICING_NOTE,
    REVIEW_GROUP_LABEL,
    PlanningPricingError,
    PlanningRules,
    PlanningSettingsError,
    catalog_payload,
    item_caption,
    planning_table_to_cost_model,
    price_planning_scope,
    review_row_scope,
)


def test_money_lives_in_one_place() -> None:
    from app.services.pricing import planning

    assert planning.money is money
    assert money(78.125) == 78.13
    assert money(0.005) == 0.01
    assert money(2.675) == 2.68
    assert round_half_up(10.725, 2) == 10.73
    assert round_half_up(0.8333333, 3) == 0.833


def test_scope_inputs_normalize_llm_output() -> None:
    scope = PlanningScopeInputs(engagement_kind="greenfield", tier="", functional_areas="3", has_ux="true", rationale=["a", "b"])
    assert scope.tier is None
    assert scope.functional_areas == 3
    assert scope.has_ux is True
    assert scope.rationale == "a b"
    assert PLANNING_KINDS == ("greenfield", "brownfield", "audit")


def test_scope_inputs_reject_negative_counts_and_unknown_kinds() -> None:
    with pytest.raises(ValidationError):
        PlanningScopeInputs(engagement_kind="greenfield", functional_areas=1, ux_views=-1)
    with pytest.raises(ValidationError):
        PlanningScopeInputs(engagement_kind="greenfield", functional_areas=0)
    with pytest.raises(ValidationError):
        PlanningScopeInputs(engagement_kind="rewrite", functional_areas=1)


def test_planning_settings_defaults() -> None:
    settings = get_settings()
    assert settings.planning_efficiency_factor == 5.0
    assert settings.planning_sprint_hours == 100
    assert settings.planning_poc_floor_hours == 16
    assert settings.planning_max_hours == 1000
    assert (settings.planning_historical_fee_band_low, settings.planning_historical_fee_band_high) == (1000, 100000)
    assert settings.planning_catalog_version == "2026-10-09.1"


RULES = PlanningRules(
    efficiency_factor=5.0,
    sprint_hours=100,
    poc_floor_hours=16,
    max_hours=1000,
    historical_fee_band=(1000.0, 100000.0),
    catalog_version="test-catalog",
)


def typical_saas(**overrides) -> PlanningScopeInputs:
    """Spec 3.3 worked check: 8 areas, 12 views, prototype, 3 integrations, 2 research items, NFR."""
    base = dict(
        engagement_kind="greenfield", functional_areas=8, has_ux=True, ux_views=12, prototype=True,
        external_integrations=3, research_items=2, compliance_or_nfr=True,
    )
    base.update(overrides)
    return PlanningScopeInputs(**base)


def poc_plan(**overrides) -> PlanningScopeInputs:
    """Spec 3.3 POC check: 3 areas, UX, 4 views, no prototype, 1 integration."""
    base = dict(
        engagement_kind="greenfield", tier="poc", functional_areas=3, has_ux=True, ux_views=4,
        prototype=False, external_integrations=1,
    )
    base.update(overrides)
    return PlanningScopeInputs(**base)


def hours_by_key(table) -> dict[str, float]:
    return {item.key: item.hours for item in table.line_items if item.included}


def test_poc_floor_is_sixteen_hours() -> None:
    scope = PlanningScopeInputs(engagement_kind="greenfield", tier="poc", functional_areas=1, has_ux=False)
    table = price_planning_scope(scope, 150, rules=RULES)
    assert hours_by_key(table) == {"intake": 4, "frd": 4, "backend_spec": 2, "db_spec": 2}
    assert table.subtotal_hours == 12
    assert table.review_iteration_hours == 1.8
    assert table.raw_hours == 13.8
    assert table.billed_hours == 16
    assert table.fixed_fee == 2400
    assert table.timeline_weeks == 1
    assert table.tier == "poc" and table.tier_source == "requested"
    assert price_planning_scope(scope, 125, rules=RULES).fixed_fee == 2000


def test_typical_saas_fills_one_planning_sprint() -> None:
    table = price_planning_scope(typical_saas(), 150, rules=RULES)
    assert hours_by_key(table) == {
        "intake": 4, "frd": 5, "nfr": 2, "ux_spec": 3, "ux_views": 6, "prototype": 8,
        "backend_spec": 3.5, "db_spec": 2, "research": 2, "code_planning": 16, "prds": 16, "story_points": 4,
    }
    assert table.subtotal_hours == 71.5
    assert table.review_iteration_hours == 10.73
    assert table.raw_hours == 82.23
    assert table.tier == "sprint" and table.tier_source == "calculator"
    assert table.billed_hours == 100
    assert table.fixed_fee == 15000
    assert table.sprints == 1
    assert table.timeline_weeks == 2
    assert table.implementation_pricing_note == IMPLEMENTATION_PRICING_NOTE
    assert table.audit_flags == []


def test_poc_worked_example_rounds_to_a_day() -> None:
    table = price_planning_scope(poc_plan(), 150, rules=RULES)
    assert table.subtotal_hours == 17.5
    assert table.raw_hours == 20.13
    assert table.billed_hours == 24
    assert table.fixed_fee == 3600


def test_poc_rounds_up_to_the_next_eight_hours() -> None:
    assert price_planning_scope(poc_plan(research_items=1), 150, rules=RULES).billed_hours == 24   # 21.28 raw
    assert price_planning_scope(poc_plan(research_items=5), 150, rules=RULES).billed_hours == 32   # 25.88 raw


def test_sprint_rounds_up_to_the_next_half_sprint() -> None:
    table = price_planning_scope(typical_saas(ux_views=40), 150, rules=RULES)
    assert table.raw_hours == 114.43
    assert table.tier == "sprint"
    assert table.billed_hours == 150
    assert table.sprints == 1.5
    assert table.timeline_weeks == 3
    assert table.fixed_fee == 22500


def test_large_scope_becomes_a_program_rounded_to_full_sprints() -> None:
    table = price_planning_scope(typical_saas(ux_views=80, functional_areas=30), 150, rules=RULES)
    assert table.raw_hours == 165.03
    assert table.tier == "program" and table.tier_source == "calculator"
    assert table.billed_hours == 200
    assert table.timeline_weeks == 4


def test_explicit_tier_is_honoured() -> None:
    poc = price_planning_scope(typical_saas(tier="poc"), 150, rules=RULES)
    assert "code_planning" not in hours_by_key(poc)
    assert poc.subtotal_hours == 35.5
    assert poc.billed_hours == 48
    sprint = price_planning_scope(typical_saas(ux_views=80, functional_areas=30, tier="sprint"), 150, rules=RULES)
    assert sprint.tier == "sprint" and sprint.tier_source == "requested"
    assert sprint.billed_hours == 200


def test_ceiling_raises_instead_of_pricing() -> None:
    with pytest.raises(PlanningPricingError, match="ceiling"):
        price_planning_scope(typical_saas(ux_views=2000), 150, rules=RULES)


@pytest.mark.parametrize(
    "scope_kwargs, message",
    [
        (dict(engagement_kind="greenfield", functional_areas=2, prototype=True, ux_views=0), "prototype"),
        (dict(engagement_kind="greenfield", functional_areas=2, has_ux=False, ux_views=3), "has_ux"),
        (dict(engagement_kind="audit", functional_areas=2, repos_or_locations=0), "repos"),
        (dict(engagement_kind="audit", functional_areas=2, repos_or_locations=1, ux_views=2), "audit"),
    ],
)
def test_incoherent_inputs_raise(scope_kwargs, message) -> None:
    with pytest.raises(PlanningPricingError, match=message):
        price_planning_scope(PlanningScopeInputs(**scope_kwargs), 150, rules=RULES)


def test_non_positive_rate_or_factor_raises() -> None:
    with pytest.raises(PlanningPricingError, match="billing_rate"):
        price_planning_scope(poc_plan(), -1, rules=RULES)
    with pytest.raises(PlanningPricingError, match="Prices are hidden for this proposal. Enter a rate"):  # 0 is a choice
        price_planning_scope(poc_plan(), 0, rules=RULES)
    with pytest.raises(PlanningPricingError, match="efficiency"):
        price_planning_scope(poc_plan(), 150, efficiency_factor=0, rules=RULES)


def test_audit_kind_prices_inventory_and_findings_only() -> None:
    scope = PlanningScopeInputs(engagement_kind="audit", functional_areas=4, repos_or_locations=2, approx_loc_k=300)
    table = price_planning_scope(scope, 150, rules=RULES)
    hours = hours_by_key(table)
    assert hours["inventory"] == 16          # 2 repos x 8
    assert hours["inventory_loc"] == 12      # 3 x 100k LOC x 4
    assert hours["audit_findings"] == 16     # 8 + 2 x 4
    for excluded in ("ux_spec", "ux_views", "prototype", "backend_spec", "db_spec"):
        assert excluded not in hours
    assert table.tier == "sprint"            # 59.8 raw before the sprint items, at or above 50
    assert table.billed_hours == 150         # 101.2 raw with code planning, PRDs, story points
    assert table.implementation_pricing_note == AUDIT_PRICING_NOTE


def test_small_audit_is_a_poc() -> None:
    scope = PlanningScopeInputs(engagement_kind="audit", functional_areas=2, repos_or_locations=1)
    table = price_planning_scope(scope, 150, rules=RULES)
    assert table.tier == "poc" and table.tier_source == "calculator"
    assert table.raw_hours == 32.2
    assert table.billed_hours == 40


def test_brownfield_adds_inventory_to_the_greenfield_items() -> None:
    scope = typical_saas(engagement_kind="brownfield", repos_or_locations=1, approx_loc_k=50)
    hours = hours_by_key(price_planning_scope(scope, 150, rules=RULES))
    assert hours["inventory"] == 8 and hours["inventory_loc"] == 2
    assert "audit_findings" not in hours
    assert hours["ux_spec"] == 3 and hours["backend_spec"] == 3.5


def test_efficiency_factor_scales_every_line_item_and_is_recorded() -> None:
    at_five = price_planning_scope(typical_saas(), 150, rules=RULES)
    at_three = price_planning_scope(typical_saas(), 150, efficiency_factor=3.0, rules=RULES)
    assert at_three.efficiency_factor == 3.0 and at_five.efficiency_factor == 5.0
    for five, three in zip(at_five.line_items, at_three.line_items):
        if five.included:
            assert abs(three.hours - five.hours * 5 / 3) < 0.02, five.key
    assert at_three.raw_hours > at_five.raw_hours


def test_every_line_item_ties_to_its_fixed_and_unit_hours() -> None:
    table = price_planning_scope(typical_saas(engagement_kind="brownfield", repos_or_locations=3, approx_loc_k=250, client_hard_specs=True), 150, efficiency_factor=3.0, rules=RULES)
    for item in table.line_items:
        if item.included:
            assert abs(item.hours - (item.fixed_hours + item.unit_hours * item.quantity)) <= 0.05, item.key
            assert item.hours > 0
        else:
            assert item.hours == 0 and item.quantity == 0


def test_catalog_version_and_fee_band_flag() -> None:
    table = price_planning_scope(poc_plan(), 150, rules=RULES)
    assert table.catalog_version == "test-catalog"
    assert price_planning_scope(typical_saas(), 150).catalog_version == get_settings().planning_catalog_version
    cheap = price_planning_scope(PlanningScopeInputs(engagement_kind="greenfield", tier="poc", functional_areas=1, has_ux=False), 60, rules=RULES)
    assert cheap.fixed_fee == 960
    assert cheap.audit_flags == ["planning_fee_outside_historical_band"]


def test_catalog_unit_hours_match_the_spec_table() -> None:
    by_key = {item.key: item for item in CATALOG}
    assert (by_key["intake"].fixed_hours, by_key["intake"].unit_hours) == (4, 0)
    assert (by_key["frd"].fixed_hours, by_key["frd"].unit_hours) == (4, 1)
    assert (by_key["ux_views"].fixed_hours, by_key["ux_views"].unit_hours) == (0, 0.5)
    assert (by_key["prototype"].fixed_hours, by_key["prototype"].unit_hours) == (2, 0.5)
    assert (by_key["backend_spec"].fixed_hours, by_key["backend_spec"].unit_hours) == (2, 0.5)
    assert (by_key["inventory"].fixed_hours, by_key["inventory"].unit_hours) == (0, 8)
    assert (by_key["inventory_loc"].fixed_hours, by_key["inventory_loc"].unit_hours) == (0, 4)
    assert (by_key["audit_findings"].fixed_hours, by_key["audit_findings"].unit_hours) == (8, 4)
    assert (by_key["code_planning"].fixed_hours, by_key["prds"].fixed_hours, by_key["story_points"].fixed_hours) == (16, 16, 4)


def test_sprint_table_maps_to_four_groups_plus_review_and_ties_out() -> None:
    table = price_planning_scope(typical_saas(), 150, rules=RULES)
    model = planning_table_to_cost_model(table)
    assert [m.milestone for m in model.milestones] == [
        "Discovery and requirements", "Design specifications", "Code planning", "Estimation", REVIEW_GROUP_LABEL,
    ]
    assert [m.hours for m in model.milestones] == [11, 24.5, 32, 4, 28.5]
    assert sum(m.hours for m in model.milestones) == model.total_hours == 100
    assert sum(m.estimate for m in model.milestones) == model.total_budget == 15000
    assert model.billing_rate == 150
    assert model.timeline_weeks == 2
    assert model.recommended_weekly_hours == 50 and model.weekly_burn == 7500
    assert IMPLEMENTATION_PRICING_NOTE in model.constraint_rationale
    assert table.rounding_note in model.constraint_rationale
    assert "Spec against client-supplied hard specs" in model.deferred_items
    assert "Existing-system inventory" not in model.deferred_items
    discovery = model.milestones[0]
    assert [t.task for t in discovery.tasks] == [
        "Specification meeting, whiteboarding, research kickoff",
        "Functional requirements document (8 functional areas)",
        "Non-functional requirements document",
    ]


def test_poc_table_maps_without_empty_groups() -> None:
    model = planning_table_to_cost_model(price_planning_scope(poc_plan(), 150, rules=RULES))
    assert [m.milestone for m in model.milestones] == ["Discovery and requirements", "Design specifications", REVIEW_GROUP_LABEL]
    assert model.total_hours == 24 and model.total_budget == 3600
    assert model.timeline_weeks == 1 and model.recommended_weekly_hours == 24
    assert "Code-level implementation planning" in model.deferred_items


def test_mapping_ties_out_at_a_non_round_rate() -> None:
    model = planning_table_to_cost_model(price_planning_scope(typical_saas(), 137.5, rules=RULES))
    assert model.total_budget == 13750
    assert round(sum(m.estimate for m in model.milestones), 2) == 13750


def test_catalog_payload_describes_the_rules() -> None:
    payload = catalog_payload(RULES)
    assert payload.catalog_version == "test-catalog"
    assert payload.efficiency_factor == 5.0
    assert {item.key for item in payload.items} == {item.key for item in CATALOG}
    assert payload.floors == {"poc_hours": 16, "sprint_hours": 100}
    assert set(payload.rounding) == {"poc", "sprint", "program"}
    assert payload.ceiling_hours == 1000
    assert payload.historical_fee_band == [1000.0, 100000.0]
    assert payload.implementation_pricing_note == IMPLEMENTATION_PRICING_NOTE
    scaled = catalog_payload(PlanningRules(3.0, 100, 16, 1000, (1000.0, 100000.0), "v"))
    views = next(item for item in scaled.items if item.key == "ux_views")
    assert abs(views.unit_hours - 0.833) < 0.001


def test_rate_ceiling_and_invalid_rules_raise() -> None:
    with pytest.raises(PlanningPricingError, match="billing_rate"):
        price_planning_scope(poc_plan(), 1e30, rules=RULES)
    with pytest.raises(PlanningPricingError, match="billing_rate"):
        price_planning_scope(poc_plan(), 10_001, rules=RULES)
    assert price_planning_scope(poc_plan(), 10_000, rules=RULES).fixed_fee == 240000
    with pytest.raises(PlanningPricingError, match="efficiency"):
        PlanningRules(0.0, 100, 16, 1000, (1000.0, 100000.0), "v")
    with pytest.raises(PlanningPricingError, match="efficiency"):
        catalog_payload(PlanningRules(-1.0, 100, 16, 1000, (1000.0, 100000.0), "v"))
    with pytest.raises(PlanningPricingError, match="positive"):
        PlanningRules(5.0, 0, 16, 1000, (1000.0, 100000.0), "v")


def test_review_scope_and_rounding_note_follow_the_tier() -> None:
    tiny = PlanningScopeInputs(engagement_kind="greenfield", tier="poc", functional_areas=1, has_ux=False)
    floor = price_planning_scope(tiny, 150, rules=RULES)
    assert floor.review_scope.endswith("billed at the 16-hour minimum for a planning proof of concept.")
    assert "(2 days)" in floor.rounding_note
    assert price_planning_scope(poc_plan(), 150, rules=RULES).review_scope.endswith("rounded up to whole days.")
    sprint = price_planning_scope(typical_saas(), 150, rules=RULES)
    assert sprint.review_scope.endswith("billed as one full planning sprint.")
    assert review_row_scope(sprint) == sprint.review_scope
    half = price_planning_scope(typical_saas(ux_views=40), 150, rules=RULES)
    assert half.review_scope.endswith("rounded up to the next half sprint.")
    assert "(1.5 sprints)" in half.rounding_note
    program = price_planning_scope(typical_saas(tier="program", ux_views=0, prototype=False), 150, rules=RULES)
    assert program.billed_hours == 100
    assert program.review_scope.endswith("rounded up to whole planning sprints.")
    assert "(1 sprint)" in program.rounding_note
    tall_floor = PlanningRules(5.0, 100, 24, 1000, (1000.0, 100000.0), "v")
    assert "24-hour minimum" in price_planning_scope(tiny, 150, rules=tall_floor).review_scope


def test_item_caption_pluralises_a_single_functional_area() -> None:
    single = price_planning_scope(PlanningScopeInputs(engagement_kind="greenfield", tier="poc", functional_areas=1, has_ux=False), 150, rules=RULES)
    frd = next(item for item in single.line_items if item.key == "frd")
    assert item_caption(frd, single.scope) == "Functional requirements document (1 functional area)"
    eight = price_planning_scope(typical_saas(), 150, rules=RULES)
    assert item_caption(next(item for item in eight.line_items if item.key == "frd"), eight.scope) == "Functional requirements document (8 functional areas)"


def test_settings_errors_are_distinct_and_sprint_hours_need_a_half() -> None:
    with pytest.raises(PlanningSettingsError):
        PlanningRules(0.0, 100, 16, 1000, (1000.0, 100000.0), "v")
    with pytest.raises(PlanningSettingsError, match="at least 2"):
        PlanningRules(5.0, 1, 16, 1000, (1000.0, 100000.0), "v")
    assert issubclass(PlanningSettingsError, PlanningPricingError)
    # Factor 10 halves the catalog: 12 h subtotal -> 6.9 raw, below a 12-hour floor.
    twelve = PlanningRules(10.0, 100, 12, 1000, (1000.0, 100000.0), "v")
    assert "(1.5 days)" in price_planning_scope(PlanningScopeInputs(engagement_kind="greenfield", tier="poc", functional_areas=1, has_ux=False), 150, rules=twelve).rounding_note


def test_captions_pluralise_every_count_and_review_scope_falls_back() -> None:
    scope = PlanningScopeInputs(engagement_kind="brownfield", tier="poc", functional_areas=1, ux_views=1, prototype=True, external_integrations=1, research_items=1, repos_or_locations=1)
    table = price_planning_scope(scope, 150, rules=RULES)
    captions = {item.key: item_caption(item, table.scope) for item in table.line_items if item.included}
    assert captions["ux_views"].endswith("(1 view)") and captions["prototype"].endswith("(1 view)")
    assert captions["backend_spec"].endswith("(1 integration)") and captions["research"].endswith("(1 item)")
    assert captions["inventory"].endswith("(1 repo/location)")
    older = table.model_copy(update={"review_scope": ""})
    assert review_row_scope(older) == table.review_scope


def test_no_internal_words_in_planning_labels():
    import json
    from app.services.pricing.planning import REVIEW_ITERATION_LABEL
    text = json.dumps(planning_table_to_cost_model(price_planning_scope(typical_saas(), 137.5, rules=RULES)).model_dump())
    assert "agent pipeline" not in text and "maximum-thinking" not in text
    assert REVIEW_ITERATION_LABEL in text


# Updraft 16.3 (D-FPP2): opt-in actual-hours billing. A planning-only engagement the client asked for is
# billed at its real hours; every caller that does not ask keeps the catalog tier rounding unchanged.
from app.schemas.planning import PlanningPricingTable
from app.services.pricing.planning import _billed_hours


def small_script_plan(**overrides) -> PlanningScopeInputs:
    """The job 2119657152489131855 shape: 52 deliverable hours plus 15% review is 59.8 raw hours."""
    base = dict(engagement_kind="greenfield", functional_areas=5, has_ux=False, external_integrations=0, research_items=4)
    base.update(overrides)
    return PlanningScopeInputs(**base)


def test_actual_hours_bills_whole_hours_with_no_tier_floor() -> None:
    assert _billed_hours("sprint", 59.8, RULES, "actual_hours") == 60
    assert _billed_hours("sprint", 60.0, RULES, "actual_hours") == 60
    assert _billed_hours("sprint", 60.01, RULES, "actual_hours") == 61
    assert _billed_hours("poc", 8.5, RULES, "actual_hours") == 9  # below the 16-hour POC floor
    assert _billed_hours("program", 412.3, RULES, "actual_hours") == 413
    assert _billed_hours("sprint", 59.8, RULES) == 100  # the catalog default is unchanged
    assert _billed_hours("sprint", 59.8, RULES, "catalog_tier") == 100


def test_small_script_job_is_billed_sixty_hours_not_a_hundred() -> None:
    """Job 2119657152489131855 (a small Python lookup script) was priced 100 h / $15,000 for documents only.

    Billed at its actual hours it is 60 h, $9,000 at $150.
    """
    catalog = price_planning_scope(small_script_plan(), 150, rules=RULES)
    assert catalog.subtotal_hours == 52 and catalog.raw_hours == 59.8
    assert catalog.billed_hours == 100 and catalog.fixed_fee == 15000 and catalog.billing_mode == "catalog_tier"
    actual = price_planning_scope(small_script_plan(), 150, rules=RULES, billing="actual_hours")
    assert actual.billing_mode == "actual_hours"
    assert actual.subtotal_hours == 52 and actual.review_iteration_hours == 7.8 and actual.raw_hours == 59.8
    assert actual.billed_hours == 60
    assert actual.fixed_fee == 9000.0 == actual.billed_hours * 150
    assert actual.timeline_weeks == 2 and actual.sprints == 0.6
    assert actual.rounding_note == (
        "52 deliverable hours plus 7.8 review and iteration hours (15%) total 59.8 hours, "
        "billed as 60 whole hours with no tier minimum."
    )
    assert "sprint" not in actual.rounding_note.lower()
    assert actual.review_scope == "Review and iteration of the planning documents."
    assert "sprint" not in actual.review_scope.lower()
    model = planning_table_to_cost_model(actual)
    assert model.total_budget == 9000 and model.total_hours == 60
    assert sum(m.hours for m in model.milestones) == 60 and sum(m.estimate for m in model.milestones) == 9000
    review = model.milestones[-1]
    assert review.milestone == REVIEW_GROUP_LABEL
    assert [task.task for task in review.tasks] == ["Review and iteration of the planning documents", "Whole-hour rounding"]
    assert review.tasks[1].hours == 0.2
    assert [task.task for task in planning_table_to_cost_model(catalog).milestones[-1].tasks][1] == "Tier rounding"


def test_actual_hours_drops_the_poc_floor_and_still_respects_the_ceiling() -> None:
    tiny = PlanningScopeInputs(engagement_kind="greenfield", tier="poc", functional_areas=1, has_ux=False)
    actual = price_planning_scope(tiny, 150, rules=RULES, billing="actual_hours")
    assert actual.raw_hours == 13.8 and actual.billed_hours == 14 and actual.fixed_fee == 2100
    assert actual.timeline_weeks == 1
    assert "minimum for a planning proof of concept" not in actual.review_scope
    with pytest.raises(PlanningPricingError, match="ceiling"):
        price_planning_scope(typical_saas(ux_views=2000), 150, rules=RULES, billing="actual_hours")
    program = price_planning_scope(typical_saas(ux_views=80, functional_areas=30), 150, rules=RULES, billing="actual_hours")
    assert program.tier == "program" and program.raw_hours == 165.03 and program.billed_hours == 166
    assert program.timeline_weeks == 4 and "sprint" not in program.rounding_note.lower()


def test_unknown_billing_mode_raises() -> None:
    with pytest.raises(PlanningPricingError, match="billing mode"):
        price_planning_scope(poc_plan(), 150, rules=RULES, billing="hourly")
    with pytest.raises(PlanningPricingError, match="billing mode"):
        _billed_hours("sprint", 10, RULES, "bogus")


@pytest.mark.parametrize(
    "scope",
    [
        typical_saas(),
        poc_plan(),
        poc_plan(research_items=5),
        typical_saas(ux_views=40),
        typical_saas(ux_views=80, functional_areas=30),
        typical_saas(tier="poc"),
        typical_saas(tier="program", ux_views=0, prototype=False),
        PlanningScopeInputs(engagement_kind="greenfield", tier="poc", functional_areas=1, has_ux=False),
        PlanningScopeInputs(engagement_kind="audit", functional_areas=2, repos_or_locations=1),
        small_script_plan(),
    ],
)
def test_the_catalog_default_is_unchanged_for_every_caller(scope) -> None:
    default = price_planning_scope(scope, 150, rules=RULES)
    explicit = price_planning_scope(scope, 150, rules=RULES, billing="catalog_tier")
    assert default.billing_mode == "catalog_tier"
    assert default.model_dump() == explicit.model_dump()
    assert "whole hours" not in default.rounding_note
    assert [task.task for task in planning_table_to_cost_model(default).milestones[-1].tasks][1] == "Tier rounding"


def test_a_table_without_billing_mode_reads_as_catalog_tier() -> None:
    stored = price_planning_scope(typical_saas(), 150, rules=RULES).model_dump()
    stored.pop("billing_mode")
    assert PlanningPricingTable.model_validate(stored).billing_mode == "catalog_tier"
    actual = price_planning_scope(small_script_plan(), 150, rules=RULES, billing="actual_hours")
    older = actual.model_copy(update={"review_scope": ""})
    assert review_row_scope(older) == "Review and iteration of the planning documents."
