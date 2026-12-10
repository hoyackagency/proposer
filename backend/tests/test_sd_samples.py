import json
from decimal import Decimal as D
from importlib import resources
from pathlib import Path

import pytest

from app.offer_templates.contracts import CostEntry, CostSnapshot, QuoteRequest
from app.offer_templates.software_development import template as module
from app.offer_templates.software_development.config import AssessmentPolicy
from app.offer_templates.software_development.quote import calculate_quote
from app.offer_templates.software_development.template import (
    SoftwareDevelopmentTemplate,
)
from app.schemas.planning import PlanningScopeInputs
from app.services.pricing import planning as legacy
from app.services.pricing.planning import price_planning_scope
from tests.sd_fixtures import AS_OF, hoyack_config
from tests.test_sd_quote import GREEN, q

T = SoftwareDevelopmentTemplate()
SAMPLES = {s.sample_key: s for s in T.samples()}
FILES = sorted((Path(module.__file__).parent / "samples").glob("*.json"))
KINDS = {"brownfield_development": ("brownfield",), "greenfield_development": ("greenfield",),
         "orphan_adoption": ("audit", "brownfield")}


def test_three_samples_in_file_order():
    assert [f.name for f in FILES] == ["brownfield_development.json", "greenfield_development.json", "orphan_adoption.json"]
    assert sorted(SAMPLES) == ["brownfield_development", "greenfield_development", "orphan_adoption"]


@pytest.mark.parametrize("key", sorted(KINDS))
def test_samples_parse_and_equal_blank_config(key):
    s = SAMPLES[key]
    parsed = T.parse_config(s.config)
    assert (s.commercial_template, s.template_version, s.catalog) == ("software_development", "1.0.0", [])
    assert set(s.offering) == {"name", "description", "deliverables", "exclusions"}
    assert (s.offering["name"], s.offering["description"]) == (s.name, s.description)
    assert s.config == T.blank_config(parsed)
    reference = hoyack_config(KINDS[key])
    assert s.config == T.blank_config(reference)
    assert parsed.planning.items == reference.planning.items and parsed.planning.rules == reference.planning.rules
    assert parsed.default_engagement_kind == KINDS[key][0] and parsed.engagement_kinds == list(KINDS[key])
    assert parsed.planning.rate_role == "delivery_lead" and all(r.bill_rate is None for r in parsed.roles)
    assert parsed.planning.rules.historical_fee_band_low is None and parsed.planning.rules.historical_fee_band_high is None


def test_sample_shapes():
    g = T.parse_config(SAMPLES["greenfield_development"].config)
    assert [(t.key, t.role, t.hours_driver) for t in g.time_and_materials] == [("tm_engineering", "engineer", "tm_hours")] and not g.capacity_blocks
    assert g.assessment == AssessmentPolicy()
    for key in ("brownfield_development", "orphan_adoption"):
        b = T.parse_config(SAMPLES[key].config)
        assert b.assessment.items == ["intake", "inventory", "inventory_loc"] and not b.time_and_materials
        block = b.capacity_blocks[0]
        assert (block.key, block.role, block.expected_hours_driver) == ("ongoing_engineering", "engineer", "expected_monthly_hours")
        assert block.included_hours is None and block.block_price is None and block.overage_rate is None
        assert "ongoing infrastructure operations unless explicitly scoped as project work" in " ".join(SAMPLES[key].offering["exclusions"]).lower()
    assert len(SAMPLES["greenfield_development"].offering["exclusions"]) == 3


def test_brownfield_and_orphan_adoption_are_separate_offers():
    """Owner decision 2026-12-09: an active system (brownfield) and an abandoned one (orphan) are different offers.
    Orphan adoption opens with an audit and a keep-or-retire decision; brownfield development goes straight to planned change."""
    brown, orphan = SAMPLES["brownfield_development"], SAMPLES["orphan_adoption"]
    assert (brown.name, orphan.name) == ("Brownfield Development", "Orphaned Application Adoption")
    assert T.parse_config(brown.config).default_engagement_kind == "brownfield"
    assert T.parse_config(orphan.config).default_engagement_kind == "audit"
    assert "Keep-or-retire recommendation" in orphan.offering["deliverables"]
    assert not any("retire" in d.lower() for d in brown.offering["deliverables"])
    assert "orphan" not in brown.description.lower() and "active existing system" in brown.description


def test_sample_catalog_matches_legacy():
    """A failure means the legacy calculator changed: report to the owner, never edit the sample to match."""
    legacy_rules = legacy.PlanningRules.from_settings()
    for key, s in SAMPLES.items():
        c = T.parse_config(s.config)
        assert [i.key for i in c.planning.items] == [i.key for i in legacy.CATALOG]
        for item, old in zip(c.planning.items, legacy.CATALOG):
            assert (item.fixed_hours, item.unit_hours, item.group, item.kinds, item.label, item.unit) == (
                D(str(old.fixed_hours)), D(str(old.unit_hours)), old.group, list(old.kinds), old.label, old.unit), item.key
        r = c.planning.rules
        assert (r.efficiency_factor, r.sprint_hours, r.poc_floor_hours, r.max_hours, r.catalog_version) == (
            D(str(legacy_rules.efficiency_factor)), legacy_rules.sprint_hours, legacy_rules.poc_floor_hours,
            legacy_rules.max_hours, legacy_rules.catalog_version)
        assert r.calibration_efficiency_factor == D(str(legacy.CALIBRATION_EFFICIENCY_FACTOR))
        assert r.review_iteration_pct == D(str(legacy.REVIEW_ITERATION_PCT)) and r.day_hours == legacy.DAY_HOURS
        assert r.program_threshold_hours == legacy.PROGRAM_THRESHOLD_HOURS
        assert r.audit_sprint_threshold_hours == legacy.AUDIT_SPRINT_THRESHOLD_HOURS
        assert (r.historical_fee_band_low, r.historical_fee_band_high) == (None, None)
        assert c.terms.implementation_note == legacy.IMPLEMENTATION_PRICING_NOTE and c.terms.audit_note == legacy.AUDIT_PRICING_NOTE
        assert c.assessment.tier == "poc" and c.policies.rounding == "cents"


def test_samples_are_files_not_state():
    first = T.samples()
    first[0].config["planning"]["rules"]["max_hours"] = 1
    first[0].offering["deliverables"].append("x")
    first.pop()
    again = T.samples()
    assert len(again) == 3 and again[0].config["planning"]["rules"]["max_hours"] == 1000
    assert json.loads(FILES[0].read_text(encoding="utf-8"))["config"]["planning"]["rules"]["max_hours"] == 1000
    assert "x" not in again[0].offering["deliverables"]


def test_package_data_ships_samples():
    base = resources.files("app.offer_templates.software_development") / "samples"
    for name in ("brownfield_development.json", "greenfield_development.json", "orphan_adoption.json"):
        assert json.loads((base / name).read_text(encoding="utf-8"))["sample_key"] == name.removesuffix(".json")
    assert '"app.offer_templates.software_development" = ["samples/*.json"]' in (
        Path(module.__file__).resolve().parents[3] / "pyproject.toml").read_text(encoding="utf-8")


def _snapshot():
    return CostSnapshot(as_of=AS_OF, entries={f"role:{k}": CostEntry(allocation_key=f"role:{k}", unit_cost=D(90), currency="USD",
                                                                      source="labor_role", ref_id=k) for k in ("delivery_lead", "engineer")})


def _fee(result):
    return next(l for l in result.lines if l.key == "planning_fee")


def test_sample_copies_are_independent():
    """Organizations A and B import the same sample: A's edits to an item's hours and the planning rate never reach B or samples()."""
    before = T.samples()[1].config
    a = T.parse_config(SAMPLES["greenfield_development"].config).model_dump(mode="json")
    b = T.parse_config(SAMPLES["greenfield_development"].config).model_dump(mode="json")
    a["planning"]["items"][0]["fixed_hours"] = "40"
    a["roles"][0]["bill_rate"] = "300"
    assert a["planning"]["items"][0]["key"] == "intake" and b["planning"]["items"][0]["fixed_hours"] == "4"
    assert "bill_rate" not in b["roles"][0] and T.samples()[1].config == before
    assert T.samples()[1].config["planning"]["items"][0]["fixed_hours"] == "4" and "bill_rate" not in T.samples()[1].config["roles"][0]
    costs = _snapshot()
    request = QuoteRequest(quantities=GREEN)
    assert calculate_quote(request, T.parse_config(b), costs).state == "invalid"   # B has no planning rate yet
    b["roles"][0]["bill_rate"] = "150"
    quote_a = calculate_quote(request, T.parse_config(a), costs)
    quote_b = calculate_quote(request, T.parse_config(b), costs)
    assert quote_a.state == quote_b.state == "calculated", (quote_a.issues, quote_b.issues)
    assert _fee(quote_a).unit_price == D(300) and _fee(quote_b).unit_price == D(150)
    assert _fee(quote_a).amount != _fee(quote_b).amount and _fee(quote_a).quantity > _fee(quote_b).quantity
    legacy_b = price_planning_scope(PlanningScopeInputs(engagement_kind="greenfield", functional_areas=12, ux_views=14,
                                                        external_integrations=4, research_items=2, has_ux=True, prototype=True,
                                                        client_hard_specs=False, compliance_or_nfr=True), billing_rate=150)
    assert _fee(quote_b).amount == D(str(legacy_b.fixed_fee)) and _fee(quote_b).quantity == D(int(legacy_b.billed_hours))


def test_planning_only_quote_needs_only_the_planning_rate_and_cost():
    raw = T.parse_config(SAMPLES["greenfield_development"].config).model_dump(mode="json")
    raw["roles"][0]["bill_rate"] = "150"
    config = T.parse_config(raw)
    only_lead = CostSnapshot(as_of=AS_OF, entries={"role:delivery_lead": _snapshot().entries["role:delivery_lead"]})
    planning = calculate_quote(QuoteRequest(quantities=GREEN), config, only_lead)
    assert planning.state == "calculated", planning.issues
    assert {i.code: i.severity for i in planning.issues if i.code in ("price_not_configured", "cost_missing")} == {
        "price_not_configured": "warning", "cost_missing": "warning"}
    selected = calculate_quote(QuoteRequest(quantities={**GREEN, "tm_hours": q(10)}, selected_optional=["tm_engineering"]), config, only_lead)
    assert selected.state == "invalid"
    assert {(i.code, i.path, i.severity) for i in selected.issues} >= {("price_not_configured", "roles/1/bill_rate", "error"),
                                                                          ("cost_missing", "roles/1/labor_role", "error")}
