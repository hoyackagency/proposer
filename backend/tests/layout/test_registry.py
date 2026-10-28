"""Task 7: the owner's chart catalog as code. REGISTRY is built from the catalog page's registry JSON (design §5.4, §5.11, A10);
selection follows §5.4 and §9 call 26: section fit, schema and density, the window on the computed height h, then smallest h, lowest
tier, priority, seed."""

import json
from pathlib import Path
from typing import get_args
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.services.charts import data
from app.services.layout import registry
from app.services.layout.holes import Hole
from app.services.layout.kit import ChartCandidate
from app.services.layout.registry import (ALIASES, CATALOG_PATH, FOOTPRINT_FRACTION, HAND_ADDED, REGISTRY, SECTION_MAP,
                                          SCOPE_ROW_ERROR, SECTION_OVERRIDES, TIER_MAP, TITLE_OVERRIDES, RowsData, ScopeRow, choose,
                                          footprint_for_height, kinds_for_section, variety_seed)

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


SECTION = "Solutions That Define Success"
HOLE_MEDIUM = Hole(page=6, section=SECTION, free=0.40, cls="medium", origin="section_last")   # §5.4's window: [0.40 - 0.25, 0.40] = [0.15, 0.40]
# h = (drawn px + CAPTION_PX 32) / 902: CAP 48 + 22 x 8 = 224 px -> 0.284 (P24: a map needs 8 capabilities over 3 milestones);
# STATE 48 + 22 x 4 = 136 px -> 0.186; KPI 72 + 30 x 2 = 132 px -> 0.182
CAP = ChartCandidate(section=SECTION, kind="capability_map", rows=[{"capability": f"C{i}", "milestones": [f"M{i % 3 + 1}"]} for i in range(8)])
STATE = ChartCandidate(section=SECTION, kind="current_future", rows=[{"current": f"c{i}", "future": f"f{i}"} for i in range(4)])
KPI = ChartCandidate(section=SECTION, kind="kpi_before_after", assumption="Figures from the discovery notes",
                     rows=[{"metric": "Hours per week on data entry", "current": 12, "target": 4, "unit": "hours/week"},
                           {"metric": "Days to close the books", "current": 9, "target": 3, "unit": "days"}])


def test_choose_skips_used_kind() -> None:
    # both fit [0.15, 0.40]; STATE's 0.186 is the smaller h (CAP draws 0.284), so it wins (at any seed: test_choose_orders_...)
    assert choose(SECTION, HOLE_MEDIUM, [CAP, STATE], set(), 0) is STATE
    assert choose(SECTION, HOLE_MEDIUM, [CAP, STATE], {"current_future"}, 0) is CAP
    assert choose(SECTION, HOLE_MEDIUM, [CAP, STATE], {"capability_map", "current_future"}, 0) is None
    # never chosen: another section's candidate, an unregistered kind, a kind without a renderer, rows the schema refuses, too few rows
    others = [ChartCandidate(section="Pricing", kind="pricing_bar", rows=[{}, {}, {}]),
              ChartCandidate(section=SECTION, kind="nope", rows=[]),
              ChartCandidate(section=SECTION, kind="architecture", rows=[{}, {}]),
              ChartCandidate(section=SECTION, kind="current_future", rows=[{"current": "only one side"}] * 4),
              ChartCandidate(section=SECTION, kind="current_future", rows=[{"current": f"c{i}", "future": f"f{i}"} for i in range(3)]),  # the page says ≥ 4 per side
              ChartCandidate(section=SECTION, kind="capability_map", rows=None)]
    assert choose(SECTION, HOLE_MEDIUM, others, set(), 0) is None
    # A controlled kind without a schema, a density rule or a height (the registries Tasks 8 and 9 build) is judged on its class fraction
    # alone — height_fraction answers None and call 26 falls back to 0.25, inside [0.15, 0.40] — never an AttributeError.
    bare = registry.ChartKind(key="bare", label="bare", tier=1, data_source="proposal_content", fits_sections=(SECTION,), renderer="table",
                              data_schema=None, min_density=None, footprint="quarter", action_title_template="t", claim="c", priority=1)
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(REGISTRY, "bare", bare)
        assert choose(SECTION, HOLE_MEDIUM, [ChartCandidate(section=SECTION, kind="bare")], set(), 0).kind == "bare"
        assert registry.footprint_for(bare, ChartCandidate(section=SECTION, kind="bare")) == "quarter"
        assert registry.height_fraction(bare, ChartCandidate(section=SECTION, kind="bare")) is None


def test_choose_orders_by_footprint_then_tier_then_priority_then_seed() -> None:
    """§5.4 / §9 call 26: among the kinds whose computed height h fits, the smallest h, then the lowest tier, then priority; the seed
    rotates only inside the final tie group (§5.7), so kinds that fit equally vary across proposals (A5). Heights as at the top."""
    import dataclasses

    # STATE 0.186 < CAP 0.284: the smaller h wins whatever the seed
    assert [choose(SECTION, HOLE_MEDIUM, [CAP, STATE], set(), seed).kind for seed in range(4)] == ["current_future"] * 4
    # P24: a map needs 8 capabilities, 48 + 22 x 8 = 224 px; eight state pairs draw the same 224 px: equal h, tier and priority,
    # so seed % 2 alone separates them
    state8 = ChartCandidate(section=SECTION, kind="current_future", rows=[{"current": f"c{i}", "future": f"f{i}"} for i in range(8)])
    assert [choose(SECTION, HOLE_MEDIUM, [CAP, state8], set(), seed).kind for seed in range(4)] == ["capability_map", "current_future",
                                                                                                   "capability_map", "current_future"]
    # h before tier: the Tier 2 KPI bars (0.182) are shorter than the Tier 1 table (0.186), so they win whatever the seed
    assert all(choose(SECTION, HOLE_MEDIUM, [KPI, STATE], set(), seed) is KPI for seed in range(3))
    # tier before priority and seed: a Tier 2 twin of current_future draws STATE's 136 px exactly, so Tier 1 wins whatever the seed
    twin_kind = dataclasses.replace(REGISTRY["current_future"], key="current_future_t2", tier=2, data_source="estimate")
    twin = STATE.model_copy(update={"kind": "current_future_t2", "assumption": "Pairs from the discovery notes"})
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(REGISTRY, "current_future_t2", twin_kind)
        assert all(choose(SECTION, HOLE_MEDIUM, [twin, STATE], set(), seed) is STATE for seed in range(3))
    assert choose(SECTION, HOLE_MEDIUM, [KPI], set(), 7) is KPI
    exec_section, exec_hole = "Executive Summary", Hole(page=9, section="Executive Summary", free=0.42, cls="medium", origin="section_last")
    commitments = ChartCandidate(section=exec_section, kind="commitments", rows=[{"what": f"w{i}", "by_when": "W3", "milestone": "M1"} for i in range(4)])
    milestones = ChartCandidate(section=exec_section, kind="milestone", rows=[{"label": f"M{i}", "week": 4 * i} for i in range(3)])  # rows as resolve_kit fills them
    # window [0.17, 0.42]: four commitments (136 + 32 = 168 px, 0.186) and the milestone line (150 + 32 = 182 px, 0.202) both fit; the smaller wins
    assert {choose(exec_section, exec_hole, [commitments, milestones], set(), seed).kind for seed in range(2)} == {"commitments"}
    # three commitments (114 + 32 = 146 px, 0.162) are under the 0.17 floor: placed, they would leave the page at 0.58 + 0.162 = 0.742
    three = commitments.model_copy(update={"rows": commitments.rows[:3]})
    assert choose(exec_section, exec_hole, [three, milestones], set(), 0) is milestones
    big = Hole(page=6, section=SECTION, free=0.55, cls="medium", origin="section_last")
    # ten capabilities: 48 + 22 x 10 = 268 px, a half by class; h = (268 + 32) / 902 = 0.333
    half_map = ChartCandidate(section=SECTION, kind="capability_map",
                              rows=[{"capability": f"C{i}", "milestones": [f"M{i % 3 + 1}"]} for i in range(10)])   # P24: spans three milestones
    assert choose(SECTION, big, [CAP, half_map], set(), 0) is half_map   # window [0.30, 0.55]: CAP's 0.284 is under the floor, 0.333 fits
    assert choose(SECTION, HOLE_MEDIUM, [CAP, half_map], set(), 0) is CAP   # window [0.15, 0.40]: both fit (the class's 0.50 would not) and the smaller wins
    assert variety_seed(UUID(int=0)) == 314128252 == variety_seed(UUID(int=0))  # sha256 of the id's text, first four bytes
    assert variety_seed(UUID(int=1)) != variety_seed(UUID(int=0))


def test_choose_respects_footprint_vs_free() -> None:
    """§5.4 / A4 / §9 call 26: a chart is placed only when free - 0.25 <= h <= free, h its computed height as a fraction of the 902 px
    body (the spec's drawn height plus CAPTION_PX) — it fits the hole and lifts the page above 75 %. The class only pre-filters."""
    assert FOOTPRINT_FRACTION == {"quarter": 0.25, "half": 0.50, "full": 1.00}   # the fallback h of a kind without a computed height
    assert footprint_for_height(160) == "quarter" and footprint_for_height(190) == "half" and footprint_for_height(400) == "full"
    assert (registry.PAGE_BODY_PX, registry.CAPTION_PX) == (902, 32)
    assert {k.key for k in REGISTRY.values() if k.renderer and k.height_px is None} == {"investment"}   # every other rendered kind has a drawn height (Step 3)
    risk_section = "How we manage risk"
    heat = ChartCandidate(section=risk_section, kind="risk_heatmap", rows=RISKS)
    register = ChartCandidate(section=risk_section, kind="risk_register", rows=RISKS)   # 48 + 22 x 5 = 158 px: a quarter under its "full" cap
    # heat: the fixed RISKMAP_HEIGHT, (320 + 32) / 902 = 0.390, with or without rows; register: (158 + 32) / 902 = 0.211
    assert registry.height_fraction(REGISTRY["risk_heatmap"], heat) == pytest.approx(352 / 902) == registry.height_fraction(REGISTRY["risk_heatmap"], None)
    assert registry.height_fraction(REGISTRY["risk_register"], register) == pytest.approx(190 / 902)
    assert registry.height_fraction(REGISTRY["risk_register"], None) is None and registry.height_fraction(REGISTRY["wbs"], None) is None  # a formula needs rows; no renderer, no height
    small = Hole(page=9, section=risk_section, free=0.30, cls="small", origin="section_last")
    medium = Hole(page=9, section=risk_section, free=0.55, cls="medium", origin="section_last")
    large = Hole(page=9, section=risk_section, free=0.80, cls="large", origin="spill")
    assert choose(risk_section, small, [heat], set(), 0) is None            # window [0.05, 0.30]: 0.390 does not fit
    assert choose(risk_section, medium, [heat], set(), 0) is heat           # window [0.30, 0.55]: 0.390 fits
    assert choose(risk_section, large, [heat], set(), 0) is None            # window [0.55, 0.80]: 0.390 would leave the page at 0.20 + 0.390 = 0.590
    assert choose(risk_section, small, [heat, register], set(), 0) is register   # 0.211 fits [0.05, 0.30]; 0.390 does not
    assert choose(risk_section, medium, [heat, register], set(), 0) is heat      # 0.211 is under the 0.30 floor; 0.390 fits
    scope_section = "Scope Limitations (Phase 1)"
    scope = ChartCandidate(section=scope_section, kind="scope_table", rows=[{"in_scope": f"i{i}", "out_of_scope": f"o{i}"} for i in range(3)])
    small_scope = Hole(page=7, section=scope_section, free=0.30, cls="small", origin="section_last")
    large_scope = Hole(page=7, section=scope_section, free=0.70, cls="large", origin="spill")
    assert choose(scope_section, small_scope, [scope], set(), 0) is scope  # 48 + 22 x 3 = 114 px, (114 + 32) / 902 = 0.162: fits [0.05, 0.30]
    assert choose(scope_section, large_scope, [scope], set(), 0) is None   # 0.162 cannot lift a 0.70 page above 75 %
    # twelve rows, the page's cap: 48 + 22 x 12 = 312 px, a half by class; h = (312 + 32) / 902 = 0.381
    tall = ChartCandidate(section=scope_section, kind="scope_table", rows=[{"in_scope": f"i{i}", "out_of_scope": f"o{i}"} for i in range(12)])
    assert choose(scope_section, large_scope, [tall], set(), 0) is None    # window [0.45, 0.70]: 0.381 would leave the page at 0.30 + 0.381 = 0.681
    wide = Hole(page=7, section=scope_section, free=0.62, cls="large", origin="spill")
    assert choose(scope_section, wide, [tall], set(), 0) is tall           # window [0.37, 0.62]: 0.381 fits and lifts the page to 0.38 + 0.381 = 0.761
    empty = Hole(page=7, section=scope_section, free=1.0, cls="large", origin="spill")
    assert choose(scope_section, empty, [tall], set(), 0) is None          # an empty page needs h >= 0.75, 645 px drawn; twelve rows draw 312


def test_choose_rejects_chart_that_leaves_page_under_75() -> None:
    """§5.4 / A4 / §9 call 26: the window tests the computed height, never the class maximum. Four commitments are a quarter, and the
    class fraction 0.25 would pass the window of a 0.45-free hole, [0.20, 0.45]; but the table prints 48 + 22 x 4 + 32 = 168 px =
    0.186 of the body and would leave the page at 0.55 + 0.186 = 0.736. Six rows, 48 + 22 x 6 + 32 = 212 px = 0.235, lift it to 0.785."""
    exec_section = "Executive Summary"
    hole = Hole(page=9, section=exec_section, free=0.45, cls="medium", origin="section_last")
    four, six = (ChartCandidate(section=exec_section, kind="commitments",
                                rows=[{"what": f"w{i}", "by_when": "W3", "milestone": "M1"} for i in range(n)]) for n in (4, 6))
    assert footprint_for_height(48 + 22 * 4) == "quarter" and hole.free - 0.25 <= FOOTPRINT_FRACTION["quarter"] <= hole.free   # the class proxy would place it
    assert registry.height_fraction(REGISTRY["commitments"], four) == pytest.approx(168 / 902)
    assert registry.height_fraction(REGISTRY["commitments"], six) == pytest.approx(212 / 902)
    assert choose(exec_section, hole, [four], set(), 0) is None
    assert choose(exec_section, hole, [six], set(), 0) is six
    assert choose(exec_section, hole, [four, six], set(), 0) is six        # the smaller h never rescues a chart outside the window


def test_height_fraction_counts_the_wrapped_title_line() -> None:
    """P81: render._prepare grows the drawing by render.TITLE_LINE_PX when the title passes TITLE_MAX_CHARS, so the page the chart
    prints on is taller than height_px + CAPTION_PX; height_fraction counts that line, from the given title."""
    kind = REGISTRY["risk_heatmap"]
    base = (kind.height_px + registry.CAPTION_PX) / registry.PAGE_BODY_PX
    assert registry.height_fraction(kind, None, "x" * 90) == pytest.approx(base) == registry.height_fraction(kind, None)   # 90 fit
    assert registry.height_fraction(kind, None, "x" * 91) == pytest.approx(base + 15 / 902)   # one past the limit wraps
    assert registry.height_fraction(kind, None, " ".join(["word"] * 19)) == pytest.approx(base + 15 / 902)   # 94 characters
    assert registry.render.TITLE_LINE_PX == 15 and registry.render.TITLE_MAX_CHARS == 90 and registry.PAGE_BODY_PX == 902


AUTHORED_ROW_MODELS = {"PhaseGateRow", "CapabilityRow", "ScopeRow", "CommitmentRow", "StateRow", "GateRow", "CadenceRow", "KpiPair",
                       "RiskRow"}


def test_every_authored_row_model_forbids_extras() -> None:
    """rc.3 P2: a row with a guessed field name ({item, status}) fails its kind's schema instead of validating with every field None."""
    models = {get_args(k.data_schema.model_fields["rows"].annotation)[0] for k in REGISTRY.values() if k.renderer and not k.numeric}
    assert {m.__name__ for m in models} == AUTHORED_ROW_MODELS
    for model in models:
        assert model.model_config.get("extra") == "forbid", model.__name__
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        REGISTRY["scope_table"].data_schema.model_validate({"rows": [{"item": "Intake queue", "status": "in"}]})


def test_scope_row_needs_a_cell() -> None:
    with pytest.raises(ValidationError, match=SCOPE_ROW_ERROR):
        ScopeRow()
    assert ScopeRow(in_scope="Intake queue").out_of_scope is None and ScopeRow(out_of_scope="Payroll").in_scope is None


def test_stretchable_pricing_bar_is_scored_at_its_target() -> None:
    """§3.9 item 1: choose filtered the fixed 150 px bar (h 0.202) out of a 0.53 hole (window [0.28, 0.53]) before any redraw. A
    stretchable kind is scored at clamp((free - 0.03) x 902 - 32 - wrap, 150, 420): 419 px, h 0.500 for LMI p. 12's hole."""
    bar_kind = REGISTRY["pricing_bar"]
    assert bar_kind.stretch_px == (150, 420) and {k.key for k in REGISTRY.values() if k.stretch_px} == {"pricing_bar"}
    assert registry.STRETCH_MARGIN == 0.03
    bar = ChartCandidate(section="Pricing", kind="pricing_bar", rows=[{"label": f"M{i}", "price": 1000} for i in range(3)])
    lmi = Hole(page=12, section="Pricing", free=0.53, cls="medium", origin="section_last")
    assert registry.height_fraction(bar_kind, bar) == pytest.approx(182 / 902)            # the fixed drawing: under the 0.28 floor
    assert registry.stretch_target(bar_kind, 0.53, None) == 419
    assert registry.height_fraction(bar_kind, bar, px=419) == pytest.approx(451 / 902)
    assert choose("Pricing", lmi, [bar], set(), 0) is bar
    assert registry.stretch_target(bar_kind, 0.30, None) == 211
    assert registry.stretch_target(bar_kind, 0.20, None) == 150 and registry.stretch_target(bar_kind, 0.90, None) == 420
    assert registry.stretch_target(bar_kind, 0.53, "w " * 50) == 404                      # a two-line title: 15 px less
    assert registry.stretch_target(REGISTRY["phases"], 0.53, None) is None                 # fixed-height kinds do not stretch
    assert registry.height_fraction(REGISTRY["risk_heatmap"], None, px=100) == pytest.approx(132 / 902)   # px overrides height_px
