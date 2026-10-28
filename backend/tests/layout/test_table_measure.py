"""Wrapped table geometry must fit the actual hole, not a row-count estimate."""

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.charts import render, tables
from app.services.charts.data import ChartOmitted
from app.services.layout import registry, repair, table_measure
from app.services.layout.holes import Hole, LIMITS
from app.services.layout.kit import ChartCandidate, FillerSection, LayoutKit, RiskRow
from app.services.layout.overrides import LayoutOverrides


@pytest.mark.parametrize("result", ["", "[]", "[null]", "[0]", "[-2]", "[true]", "[\"big\"]", "[NaN]", "[Infinity]"])
def test_unmeasured_tables_fail_closed_and_cleanup(monkeypatch, tmp_path, result):
    monkeypatch.setattr(render, "_chromium", lambda _: SimpleNamespace(
        stdout=f'<pre id="table-measure-result">{result}</pre>'.encode()))
    assert table_measure.measure_tables({"table": "<figure/>"}, tmp_path) == {}
    assert list(tmp_path.iterdir()) == []


def test_renderer_failure_does_not_block_export(monkeypatch, tmp_path):
    def fail(_):
        raise ChartOmitted("test failure")
    monkeypatch.setattr(render, "_chromium", fail)
    assert table_measure.measure_tables({"table": "<figure/>"}, tmp_path) == {}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(render.find_chromium() is None, reason="no Chromium")
def test_wrapped_risk_table_is_measured_with_real_fonts():
    short = [dict(risk=f"Risk {i}", likelihood="Medium", impact="High", mitigation="Weekly review", owner="Team")
             for i in range(6)]
    long = [dict(row, risk="Evidence gathering delays the agreed review and approval dates",
                 mitigation="Track evidence ownership and escalate unresolved dependencies during each delivery review",
                 owner="Client governance team") for row in short]
    figures = {key: tables.table_figure_html("risk_register", rows, title="6 risks, each with a mitigation", figure="99.99")
               for key, rows in (("short", short), ("long", long))}
    # Snap Chromium cannot read /tmp; this matches the production host probes.
    with tempfile.TemporaryDirectory(dir=Path.home(), prefix="table-measure-test-") as directory:
        heights = table_measure.measure_tables(figures, Path(directory))
        assert list(Path(directory).iterdir()) == []
    assert heights["long"] > heights["short"]
    assert heights["long"] > .32  # the live Alder hole that a six-row estimate incorrectly accepted


@pytest.mark.parametrize("measured", [.48, None])
def test_labelled_rung_rejects_wrapped_or_unmeasured_table(measured):
    rows = [RiskRow(risk=f"Risk {i}", likelihood="Medium", impact="High", mitigation="Review evidence") for i in range(6)]
    filler = FillerSection(key="risk_management", heading="How we manage risk", text="Proposed risk review.", risks=rows)
    kit = LayoutKit(draft_hash="x", fillers=[filler], images={})
    candidate = next(c for c in repair.filler_candidates(kit) if c.kind == "risk_register")
    state = repair.initial_state({})
    state.table_heights = {} if measured is None else {registry.table_measure_key(candidate): measured}
    result = repair._labelled_rung(Hole(4, "Overview & Objectives", .32, "small", "section_last"), kit,
                                   cap=5, new=LayoutOverrides(), state=state, include_charts=True,
                                   limits=LIMITS, seed=0, declined=[])
    assert result is None
    assert state.charts_total == 0


def test_registry_uses_measured_height_and_can_choose_another_candidate():
    rows = [{"current": "Manual review", "future": "Tracked review"} for _ in range(4)]
    first = ChartCandidate(section="Issues You Face", kind="current_future", rows=rows, title="Wrapped")
    second = first.model_copy(update={"title": "Fits"})
    hole = Hole(5, first.section, .32, "small", "section_last")
    heights = {registry.table_measure_key(first): .48, registry.table_measure_key(second): .28}
    assert registry.choose(first.section, hole, [first, second], set(), 0, table_heights=heights) is second
    assert registry.choose(first.section, hole, [first, second], set(), 0, table_heights={}) is None


@pytest.mark.parametrize("measured, fits", [(.328679, True), (.34, False), (.05, False), (None, False)])
def test_coarse_quarter_table_uses_actual_height_window_in_small_hole(measured, fits):
    """Ironbridge: wrapping must not promote an eligible quarter table to half when its actual height fits the hole.
    The measured window still rejects tables above/below it, and missing measurements fail closed."""
    source = "Manual review becomes tracked review."
    candidate = ChartCandidate(section="Issues You Face", kind="current_future",
                               rows=[{"current": "Manual review", "future": "Tracked review"} for _ in range(4)],
                               source_quotes=[source])
    assert registry.footprint_for(registry.REGISTRY[candidate.kind], candidate) == "quarter"
    state = repair.initial_state({})
    state.table_heights = {} if measured is None else {registry.table_measure_key(candidate): measured}
    overrides, declined = LayoutOverrides(), []
    result = repair._chart_rung(Hole(5, candidate.section, .329566, "small", "section_last"),
                               LayoutKit(draft_hash="x", candidates=[candidate]), cap=5, new=overrides, state=state,
                               section_texts={candidate.section: source}, include_charts=True, limits=LIMITS, seed=0,
                               declined=declined)
    if fits:
        assert result is not None and result.kind == "current_future" and result.height == measured
        assert len(overrides.inserts) == state.charts_total == 1
        assert declined == []
    else:
        assert result is None and overrides.inserts == [] and state.charts_total == 0
        assert declined[-1].reason == repair.NO_FIT


def test_measurement_keys_survive_filler_reconstruction():
    candidate = ChartCandidate(section="Issues You Face", kind="current_future", rows=[{"future": "B", "current": "A"}])
    rebuilt = ChartCandidate.model_validate(json.loads(candidate.model_dump_json()))
    assert registry.table_measure_key(candidate) == registry.table_measure_key(rebuilt)
