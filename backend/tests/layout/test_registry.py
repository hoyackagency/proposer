"""Task 7: the owner's chart catalog as code. REGISTRY is built from the catalog page's registry JSON (design §5.4, §5.11, A10);
selection follows §5.4 and §9 call 26: section fit, schema and density, the window on the computed height h, then smallest h, lowest
tier, priority, seed."""

import json
from pathlib import Path
from uuid import UUID

import pytest

from app.services.charts import data
from app.services.layout import registry
from app.services.layout.holes import Hole
from app.services.layout.kit import ChartCandidate
from app.services.layout.registry import (ALIASES, CATALOG_PATH, FOOTPRINT_FRACTION, HAND_ADDED, REGISTRY, SECTION_MAP,
                                          SECTION_OVERRIDES, TIER_MAP, TITLE_OVERRIDES, RowsData, choose, footprint_for_height,
                                          kinds_for_section, variety_seed)

ENTRIES = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))["entries"]   # the page's REG array, vendored verbatim (34 entries)
SECTIONS = {"Engagement at a Glance", "Overview & Objectives", "Issues You Face", "Solutions That Define Success", "Relevant Experience",
            "Scope Limitations (Phase 1)", "Pricing", "Appendices", "Executive Summary",
            "How we run the engagement", "How we manage risk", "Phase gates"}  # the standard template plus the three fillers
D3 = {"phases", "timeline", "hours", "investment", "cone", "heatmap", "pricing_bar", "kpi_before_after", "risk_heatmap", "phase_gate", "milestone"}
TABLES = {"capability_map", "scope_table", "commitments", "current_future", "phase_gates", "cadence", "risk_register"}
NUMERIC = {"phases", "timeline", "hours", "investment", "cone", "heatmap", "pricing_bar", "milestone"}   # registry code computes their data
UNPLACED = {"architecture", "good_better_best", "weighted_matrix", "competitive_2x2", "harvey_balls"}   # Options / Why Us / Technical Approach (§5.11)
RISKS = [{"risk": "Source data quality", "likelihood": "Low", "impact": "Low", "mitigation": "Profile the data in week 1"},
         {"risk": "Stakeholder availability", "likelihood": "Medium", "impact": "High", "mitigation": "Fixed weekly review slot", "owner": "Hoyack"},
         {"risk": "Scope growth", "likelihood": "High", "impact": "High", "mitigation": "Change log reviewed at each gate"},
         {"risk": "Legacy export format", "likelihood": "Medium", "impact": "Medium", "mitigation": "Parser tested on six months of files"},
         {"risk": "Low adoption", "likelihood": "Low", "impact": "High", "mitigation": "Train-the-trainer during the pilot"}]


def test_registry_matches_the_catalog_json() -> None:
    """A10: every page entry is carried with the page's fields unchanged (tier, fp, min, tpl, render, assume); the page's generic
    section names are mapped to the template's headings (§5.11); the two page entries that are today's kinds are aliased, never
    duplicated (§5.8); the rest of today's kinds and the design's two tables are hand-added."""
    assert CATALOG_PATH.name == "catalog_registry.json" and len(ENTRIES) == 34
    assert ALIASES == {"gantt": "phases", "payment_schedule": "investment"}
    assert HAND_ADDED == ("timeline", "hours", "cone", "heatmap", "commitments", "phase_gates")
    assert TIER_MAP == {1: "proposal_content", 2: "estimate", 3: "client_data"}
    assert len(REGISTRY) == len(ENTRIES) + len(HAND_ADDED) and all(kind.key == key for key, kind in REGISTRY.items())
    for entry in ENTRIES:
        kind = REGISTRY[ALIASES.get(entry["id"], entry["id"])]
        assert (kind.label, kind.tier, kind.data_source) == (entry["name"], entry["tier"], TIER_MAP[entry["tier"]]), entry["id"]
        assert (kind.fp, kind.min_text, kind.tpl) == (entry["fp"], entry["min"], entry["tpl"]), entry["id"]
        assert (kind.reference, kind.assumption) == (entry["render"], entry.get("assume")), entry["id"]
        mapped = tuple(dict.fromkeys(s for page_section in entry["sections"] for s in SECTION_MAP[page_section]))
        assert kind.fits_sections == SECTION_OVERRIDES.get(kind.key, mapped), entry["id"]
        assert kind.action_title_template == TITLE_OVERRIDES.get(kind.key, entry["tpl"]), entry["id"]
    assert SECTION_OVERRIDES == {"kpi_before_after": ("Issues You Face", "Solutions That Define Success", "Executive Summary"),  # §5.8 item 2
                                 "investment": ("Engagement at a Glance", "Pricing")}                                           # where the glance chart prints
    assert set(TITLE_OVERRIDES) == {"risk_heatmap", "current_future", "cadence", "risk_register", "kpi_before_after"}  # the page's wording hard-codes its sample there
    assert {k.key for k in REGISTRY.values() if k.renderer == "d3"} == D3
    assert {k.key for k in REGISTRY.values() if k.renderer == "table"} == TABLES
    assert {k.key for k in REGISTRY.values() if k.numeric} == NUMERIC and all(registry.computes_own_data(REGISTRY[k]) for k in NUMERIC)
    assert len([k for k in REGISTRY.values() if k.renderer is None]) == 22  # registered, no renderer yet (design §5.4)
    assert {k.key for k in REGISTRY.values() if not k.fits_sections} == UNPLACED  # registered, not placed this round (§5.11)
    for kind in REGISTRY.values():
        assert set(kind.fits_sections) <= SECTIONS, kind.key
        assert kind.renderer is None or kind.fits_sections, kind.key
        assert kind.data_schema is not None and kind.min_density is not None and kind.claim, kind.key
        assert kind.action_title_template and kind.tpl and kind.min_text and kind.fp in FOOTPRINT_FRACTION, kind.key
        assert kind.reference or kind.key in HAND_ADDED, kind.key   # every page kind points at the page's drawing function
    assert REGISTRY["phase_gates"].label == "Phase-gate table" and REGISTRY["phase_gates"].fp == "quarter"   # the item-8 table beside the page's chevron


def test_package_registry_matches_docs_copy() -> None:
    """A10 / §5.4, host only: the shipped catalog_registry.json is the owner's docs/ copy byte for byte. docs/ is git-ignored and
    excluded from the gate image (.dockerignore:4), so the test skips there; on the host a mismatch means the owner edited the
    catalog page: re-sync the package copy with Step 3's cp and commit it."""
    docs_copy = Path(__file__).resolve().parents[3] / "docs" / "chart-catalog-registry-2026-10-25.json"   # tests/layout -> the repo root
    if not docs_copy.exists():
        pytest.skip("docs/chart-catalog-registry-2026-10-25.json is absent (no docs/ here: the gate image, a worktree)")
    assert CATALOG_PATH.read_bytes() == docs_copy.read_bytes(), (
        'catalog_registry.json differs from the owner\'s copy: cp "docs/chart-catalog-registry-2026-10-25.json" '
        "backend/app/services/layout/catalog_registry.json")


def test_existing_kinds_registered_with_sections() -> None:
    for kind in data.KINDS:
        assert REGISTRY[kind].renderer == "d3" and REGISTRY[kind].data_schema is RowsData and REGISTRY[kind].numeric, kind
    assert REGISTRY["phases"].fits_sections == ("Pricing", "Overview & Objectives") and REGISTRY["phases"].label == "Gantt / phase roadmap"
    assert REGISTRY["investment"].fits_sections == ("Engagement at a Glance", "Pricing") and REGISTRY["investment"].label == "Payment milestone schedule"
    assert REGISTRY["hours"].fits_sections == REGISTRY["timeline"].fits_sections == ("Pricing",)
    assert REGISTRY["timeline"].label == "Delivery timeline" and REGISTRY["milestone"].label == "Milestone timeline"  # the page's milestone kind is its own (§5.8 item 3b)
    assert REGISTRY["cone"].data_source == REGISTRY["heatmap"].data_source == "estimate" and REGISTRY["cone"].tier == 2
    assert [k.key for k in kinds_for_section("Pricing")] == ["phases", "pricing_bar", "investment", "hours", "timeline", "cone", "heatmap"]  # priority, then registry order
    assert all(k.renderer for k in kinds_for_section("Pricing"))
    assert {k.key for k in kinds_for_section("Overview & Objectives")} == {"phases", "phase_gate", "phase_gates"}
    assert {k.key for k in kinds_for_section("Executive Summary")} == {"milestone", "kpi_before_after", "commitments"}
    assert {k.key for k in kinds_for_section("Issues You Face")} == {"current_future", "kpi_before_after"}
    assert {k.key for k in kinds_for_section("Solutions That Define Success")} == {"capability_map", "current_future", "kpi_before_after"}
    assert kinds_for_section("Relevant Experience") == [] and [k.key for k in kinds_for_section("How we run the engagement")] == ["cadence"]
    assert [k.key for k in kinds_for_section("How we manage risk")] == ["risk_heatmap", "risk_register"]  # the register (priority 2) follows the heat map; below five risks neither risk figure qualifies
    # A5: the kinds the design lists together for a section share a priority, so §5.4's order ends in the seed (§5.7).
    assert {REGISTRY[k].priority for k in ("current_future", "kpi_before_after", "capability_map", "phase_gate", "phase_gates", "phases",
                                            "pricing_bar", "hours", "investment", "commitments", "milestone", "scope_table", "risk_heatmap", "cadence")} == {1}
    assert REGISTRY["risk_register"].priority == 2 and {REGISTRY[k].priority for k in ("timeline", "cone", "heatmap")} == {2}
    assert REGISTRY["pricing_bar"].action_title_template == data.STACKED_TITLE == REGISTRY["pricing_bar"].tpl  # the page's template is the house template
    assert REGISTRY["pricing_bar"].footprint == "quarter" and REGISTRY["risk_heatmap"].footprint == "half" == REGISTRY["risk_heatmap"].fp
    assert not registry.computes_own_data(REGISTRY["kpi_before_after"]) and not registry.computes_own_data(REGISTRY["phase_gate"])


def test_min_density_uses_the_page_values() -> None:
    """A4 and §9 call 22: the page's densities win where the design's were looser — risk heat map ≥ 5 risks (below five risks neither
    risk figure qualifies: the register table is ≥ 5 rows too, P23), gantt ≥ 3 phases, payments ≥ 3, cadence ≥ 3 meeting types, pricing bar ≥ 3 components, scope ≥ 3 per column."""
    heat = REGISTRY["risk_heatmap"]
    assert heat.min_text == "≥ 5 risks"
    assert heat.min_density(heat.data_schema.model_validate({"rows": RISKS[:4]})) is False
    assert heat.min_density(heat.data_schema.model_validate({"rows": RISKS})) is True
    phases = REGISTRY["phases"]
    assert phases.min_density(RowsData(rows=[{"id": "M1"}, {"id": "M2"}])) is False
    assert phases.min_density(RowsData(rows=[{"id": f"M{i}"} for i in range(3)])) is True
    for key in ("pricing_bar", "investment", "cadence", "milestone"):
        kind = REGISTRY[key]
        two, three = ([{"meeting": f"m{i}", "frequency": "Weekly", "attendees": "all"} for i in range(n)] for n in (2, 3))
        assert kind.min_density(kind.data_schema.model_validate({"rows": two})) is False, key
        assert kind.min_density(kind.data_schema.model_validate({"rows": three})) is True, key
    scope = REGISTRY["scope_table"]
    lopsided = scope.data_schema.model_validate({"rows": [{"in_scope": "a"}, {"in_scope": "b"}, {"in_scope": "c"}]})
    assert scope.min_density(lopsided) is False  # ≥ 3 items per column
    gate = REGISTRY["phase_gate"]
    assert gate.min_density(gate.data_schema.model_validate({"rows": [{"phase": f"P{i}", "exit_criteria": ["a", "b"]} for i in range(2)]})) is False  # 3–6 phases
    assert gate.min_density(gate.data_schema.model_validate({"rows": [{"phase": f"P{i}", "exit_criteria": ["a"]} for i in range(3)]})) is False  # ≥ 2 criteria each
    assert gate.min_density(gate.data_schema.model_validate({"rows": [{"phase": f"P{i}", "exit_criteria": ["a", "b"]} for i in range(3)]})) is True
    with pytest.raises(ValueError):  # 3–6 phases: the schema caps the rows, as every row cap does (§5.4)
        gate.data_schema.model_validate({"rows": [{"phase": f"P{i}", "exit_criteria": ["a", "b"]} for i in range(7)]})
    with pytest.raises(ValueError):  # KPI bars never show money saved or ROI (design §5.8 item 2): the schema refuses the row
        REGISTRY["kpi_before_after"].data_schema.model_validate({"rows": [{"metric": "Annual savings", "current": 0, "target": 5, "unit": "$ saved"}] * 2,
                                                                 "assumption": "a"})
    commitments = REGISTRY["commitments"]
    with pytest.raises(ValueError):  # a quarter table holds at most 6 rows ((182 - 48) // 22): a 7-row table is declined, never classed half
        commitments.data_schema.model_validate({"rows": [{"what": "w", "by_when": "W1", "milestone": "M1"}] * 7})
    six = commitments.data_schema.model_validate({"rows": [{"what": "w", "by_when": "W1", "milestone": "M1"}] * 6})
    assert commitments.footprint(six) == "quarter" == commitments.fp
    register = REGISTRY["risk_register"]   # P23: the register keeps the page's ≥ 5 rows; below five risks no risk figure qualifies
    assert register.min_text.startswith("≥ 5")
    assert register.min_density(register.data_schema.model_validate({"rows": RISKS[:4]})) is False
    assert register.min_density(register.data_schema.model_validate({"rows": RISKS})) is True
    cap = REGISTRY["capability_map"]   # P24: the page's "≥ 3 domains, ≥ 8 capabilities": rows are capabilities, domains are milestones
    assert cap.min_text == "≥ 3 domains, ≥ 8 capabilities"

    def cap_rows(n, milestones):
        return cap.data_schema.model_validate({"rows": [{"capability": f"C{i}", "milestones": [f"M{i % milestones + 1}"]} for i in range(n)]})

    assert cap.min_density(cap_rows(7, 3)) is False    # 7 rows over 3 milestones: one capability short
    assert cap.min_density(cap_rows(8, 2)) is False    # 8 rows over 2 milestones: one domain short
    assert cap.min_density(cap_rows(8, 3)) is True
    wbs = REGISTRY["wbs"]   # an unrendered kind keeps the page's text and a row floor from its first integer
    assert wbs.min_text == "≥ 2 levels, ≥ 8 leaves" and wbs.min_density(RowsData(rows=[{}])) is False and wbs.min_density(RowsData(rows=[{}, {}])) is True
