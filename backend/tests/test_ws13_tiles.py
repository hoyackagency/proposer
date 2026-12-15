"""WS13 Task 5: the at-a-glance tile strip. Rendering only: the Markdown (and its summary sentence) never changes."""

import json
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.document_service as docs
from app.models import Client
from app.services import engagement, engagement_binding
from app.services.charts import render
from app.services.engagement import GLANCE_HEADING, glance_tiles
from app.services.engine_pricing import bind_standard
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

HEADER = ("LMI Ops", "Lighting Maintenance Inc.")


def _bound_draft(s, p):
    draft = bind_standard(s, p, docs.latest_proposal_draft(s, p.id), charts=True)
    return engagement_binding.bind(s, p, draft, charts=True)


def _schedule(s, p):
    return _bound_draft(s, p).engagement["schedule"]


def _html(s, p, base_dir: Path) -> str:
    client = s.get(Client, p.client_id)
    draft = _bound_draft(s, p)
    visuals = docs._export_visuals(s, p, client, draft)
    markdown = docs._render_markdown(p, client, [], None, draft, base_dir, visuals=visuals)
    return docs._markdown_text_to_print_html(markdown, base_dir, "t", charts=docs._draft_charts(draft), visuals=visuals,
                                             header=HEADER, tiles=docs._print_tiles(p, client, draft))


def test_engine_tiles(offered) -> None:
    s, p, _run, _tmp = offered
    tiles = glance_tiles(_schedule(s, p))
    assert [label for label, _ in tiles] == ["Total price", "Duration", "Team", "Estimated completion"]
    assert all(value for _, value in tiles)


def test_model_tiles(standard_bound) -> None:
    s, p, _tmp = standard_bound
    sched = _schedule(s, p)
    tiles = glance_tiles(sched)
    assert [label for label, _ in tiles] == ["Total price", "Duration", "Pace", "Milestones"]
    values = dict(tiles)
    assert values["Total price"] == engagement._price(sched, sched.total_price)
    assert values["Duration"] == f"{max(round(sched.timeline_weeks), 1)} weeks"
    assert values["Pace"] == f"{sched.weekly_hours:g} hrs/week"
    assert values["Milestones"] == str(len(sched.phases))


def test_missing_pace_drops_the_tile(standard_bound) -> None:
    s, p, _tmp = standard_bound
    tiles = glance_tiles(replace(_schedule(s, p), weekly_hours=0.0))
    assert len(tiles) == 3 and all(v for _, v in tiles) and "Pace" not in dict(tiles)


def test_missing_team_and_completion_drop_tiles(offered) -> None:
    s, p, _run, _t = offered
    engine = _schedule(s, p)
    assert "Team" not in dict(glance_tiles(replace(engine, team="")))
    no_dates = replace(engine, phases=[replace(ph, end_date=None) for ph in engine.phases])
    assert "Estimated completion" not in dict(glance_tiles(no_dates))
    assert "Estimated completion" not in dict(glance_tiles(replace(engine, phases=[])))


def _assert_distinct(tiles) -> None:
    values = [v for _, v in tiles]
    assert len(set(values)) == len(values) and len({label for label, _ in tiles}) == len(tiles)


def test_no_engine_tile_repeats_another_figure(offered) -> None:
    _assert_distinct(glance_tiles(_schedule(offered[0], offered[1])))


def test_no_model_tile_repeats_another_figure(standard_bound) -> None:
    _assert_distinct(glance_tiles(_schedule(standard_bound[0], standard_bound[1])))


def test_tiles_render_only_on_glance_page(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    html = _html(s, p, tmp_path)
    assert html.count('<div class="tiles">') == 1
    heading = re.search(rf"<h1>(?:<span[^>]*>[^<]*</span> )?{re.escape(GLANCE_HEADING)}</h1>", html)
    assert heading and html[heading.end():].lstrip().startswith('<div class="tiles">')
    assert html.count('<div class="tile">') == 4
    assert '<div class="tile"><div class="tile-value">' in html and '<div class="tile-label">Total price</div>' in html


def test_tiles_are_escaped_and_upwork_safe(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    html = docs._markdown_text_to_print_html(f"# Proposal\n\n# {GLANCE_HEADING}\n\ntext\n", tmp_path, "t", header=HEADER,
                                             tiles=[("A<b>", "x & y")])
    assert '<div class="tile-value">x &amp; y</div><div class="tile-label">A&lt;b&gt;</div>' in html


@pytest.mark.skipif(render.find_chromium() is None, reason="no Chromium")
@pytest.mark.parametrize("width", [816, 640, 390])
def test_preview_prices_fit_even_without_web_fonts(tmp_path, width) -> None:
    css = docs.design_tokens.print_css(preview=True, charts=False, visuals=False, header_left="", header_right="",
                                       footer_left="", fonts="")
    rows = "".join(docs._tiles_html([("Total price", price), ("Duration", "8 weeks"),
                                    ("Team", "1 specialist at 30 hours/week"), ("Estimated completion", "February 5, 2027")])
                   for price in ("$7,785.00", "$35,415.00", "$19,830.00", "$123,456.78"))
    # Measure the actual glyph run. An overflowing div can still have the same width as its parent.
    probe = """<script>
    for (const strip of document.querySelectorAll('.tiles')) {
      const tile = strip.firstElementChild, rect = tile.getBoundingClientRect();
      const range = document.createRange();
      range.selectNodeContents(tile.firstElementChild);
      const price = range.getBoundingClientRect();
      const pad = parseFloat(getComputedStyle(tile).paddingLeft);
      if (range.getClientRects().length === 1 && price.left >= rect.left + pad && price.right <= rect.right - pad
          && rect.right <= strip.getBoundingClientRect().right + 1)
        tile.dataset.fits = 'yes';
    }
    </script>"""
    page = tmp_path / "glance.html"
    page.write_text(f"<!doctype html><style>{css}</style><body>{rows}{probe}</body>", encoding="utf-8")
    dom = render._chromium([f"--window-size={width},900", "--dump-dom", page.as_uri()]).stdout.decode()
    assert dom.count('data-fits="yes"') == 4


def test_no_schedule_no_tiles(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    p.include_glance = False
    s.add(p)
    s.commit()
    client = s.get(Client, p.client_id)
    assert docs._print_tiles(p, client, _bound_draft(s, p)) is None
    html = _html(s, p, tmp_path)
    assert 'class="tiles"' not in html and GLANCE_HEADING not in html


def test_markdown_unchanged_by_tiles(standard_bound) -> None:
    s, p, tmp_path = standard_bound
    client = s.get(Client, p.client_id)
    draft = _bound_draft(s, p)
    before = docs._render_markdown(p, client, [], None, draft, tmp_path)
    docs._markdown_text_to_print_html(before, tmp_path, "t", header=HEADER, tiles=docs._print_tiles(p, client, draft))
    assert docs._render_markdown(p, client, [], None, draft, tmp_path) == before
    assert "Estimated completion" not in before and "Total price" not in before
    assert re.search(r"\d+ milestones?, about", before)  # the summary sentence stays in the Markdown


def test_tiles_add_print_units_for_the_glance_heading_only() -> None:
    base = docs._estimate_print_units(GLANCE_HEADING, "body")
    assert docs._estimate_print_units(GLANCE_HEADING, "body", tiles=True) == base + docs.TILES_PRINT_UNITS == base + 350
    assert docs._estimate_print_units("Pricing", "body", tiles=True) == docs._estimate_print_units("Pricing", "body")


def test_glance_page_is_one_page_in_pdf(fake_render, offered, monkeypatch, request) -> None:
    """Ruling R9 (Task 9 calibration): the engine glance page (tiles, both tables, the terms callout, the capped chart,
    assumptions and out of scope) fits one page. It did not before the WS13 calibration; with the real chart renderer
    it already spilled before WS13 and fits after it too (task-9 report)."""
    if not (shutil.which("chromium") or shutil.which("google-chrome") or shutil.which("chromium-browser")):
        pytest.skip("Chromium is not installed")
    s, p, _run, _tmp = offered
    directory = Path(tempfile.mkdtemp(prefix="pdf-out-", dir=Path(__file__).resolve().parent))
    request.addfinalizer(lambda: shutil.rmtree(directory, ignore_errors=True))
    monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    record = docs.generate_pdf(s, p.id, force=True, persist=False)
    pages = docs._pdf_page_text(directory / record.storage_key)
    g = next(i for i, t in enumerate(pages) if i >= 2 and GLANCE_HEADING in t)
    assert "Total price" in pages[g].title() or "TOTAL PRICE" in pages[g].upper()
    assert "Overview & Objectives" in pages[g + 1], pages[g:g + 2]


def test_tiles_reach_the_packing_estimate_for_the_glance_heading(monkeypatch) -> None:
    """The packing estimate is told about the tile strip for the glance section (and only then); Overview still starts
    its own page, so the glance never lets a following section pack onto it."""
    seen: list[tuple[str, bool]] = []
    real = docs._estimate_print_units

    def spy(heading, body, *, tiles=False):
        seen.append((heading, tiles))
        return real(heading, body, tiles=tiles)

    monkeypatch.setattr(docs, "_estimate_print_units", spy)
    md = f"# Proposal\n\n# {GLANCE_HEADING}\n\n{'x' * 3200}\n\n# Overview & Objectives\n\nshort\n\n# Issues You Face\n\nshort\n"
    with_tiles = docs._compact_headings_for_markdown(md, tiles=True)
    assert (GLANCE_HEADING, True) in seen and ("Overview & Objectives", True) in seen
    seen.clear()
    without = docs._compact_headings_for_markdown(md)
    assert (GLANCE_HEADING, False) in seen and (GLANCE_HEADING, True) not in seen
    assert "Overview & Objectives" not in with_tiles and with_tiles == without
    monkeypatch.undo()
    assert docs._estimate_print_units(GLANCE_HEADING, "x" * 3200, tiles=True) > docs.PAGE_UNIT_CAPACITY >= docs._estimate_print_units(GLANCE_HEADING, "x" * 2700)


def test_print_html_passes_tiles_to_the_packing_estimate(monkeypatch, tmp_path) -> None:
    calls = []
    monkeypatch.setattr(docs, "_compact_headings_for_markdown", lambda md, *, tiles=False: calls.append(tiles) or set())
    docs._markdown_text_to_print_html(f"# P\n\n# {GLANCE_HEADING}\n\nx\n", tmp_path, "t", tiles=[("A", "1")])
    docs._markdown_text_to_print_html(f"# P\n\n# {GLANCE_HEADING}\n\nx\n", tmp_path, "t")
    assert calls == [True, False]


def test_one_week_is_singular() -> None:
    from datetime import date
    from app.services.engagement import EngagementSchedule
    sched = EngagementSchedule(basis="model", start_date=None, total_hours=10, total_price=1000, weekly_hours=10, weekly_burn=1,
                               timeline_weeks=0.6, phases=[], invoices=[], terms=None, target_date=None)
    assert dict(glance_tiles(sched))["Duration"] == "1 week"


def test_long_tile_value_sets_smaller() -> None:
    """Task 9: the engine Team value ("6 specialists at 34 hours/week") would wrap to three lines in a quarter of the
    row; a value over TILE_LONG_VALUE characters carries the `long` class (smaller type, wider tile)."""
    html = docs._tiles_html([("Team", "6 specialists at 34 hours/week"), ("Duration", "12 weeks")])
    assert '<div class="tile-value long">6 specialists at 34 hours/week</div>' in html
    assert '<div class="tile"><div class="tile-value">12 weeks</div>' in html
    assert ".tile .tile-value.long" in docs.design_tokens._component_css()
