import hashlib
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image

from app.services import design_tokens
from app.services.charts import render
from app.services.charts.data import ChartOmitted, cone_spec, heatmap_spec, timeline_spec
from tests.test_charts_data import build
from tests.test_engine_pricing_gov import generate, offer, seed, session  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401

needs_chromium = pytest.mark.skipif(render.find_chromium() is None, reason="no Chromium")
STATIC = Path(render.__file__).resolve().parents[2] / "charts_static"


def test_d3_checksum_matches_version() -> None:
    lines = (STATIC / "VERSION").read_text().split()
    assert lines[0] == "d3@7.9.0"
    assert hashlib.sha256((STATIC / "d3.min.js").read_bytes()).hexdigest() == lines[2]


@needs_chromium
@pytest.mark.parametrize("make", ["cone", "heatmap", "timeline"])
def test_each_chart_renders_svg_and_png(tmp_path_factory, make) -> None:
    view, run = build()
    spec = {"cone": lambda: cone_spec(view, run), "heatmap": lambda: heatmap_spec(view, run), "timeline": lambda: timeline_spec(view)}[make]()
    cache = Path.home() / ".cache" / "proposer-chart-tests" / make
    image = render.render_chart(spec, cache_dir=cache)
    assert image.svg.startswith("<svg") and image.svg.rstrip().endswith("</svg>")
    assert "<title>" in image.svg and "<desc>" in image.svg
    assert Image.open(image.png_path).size[0] == 2 * 624
    if make == "heatmap":
        assert image.svg.count('class="cell"') == len(spec["rows"]) * len(spec["months"])
    if make == "timeline":
        assert image.svg.count('class="bar"') == len(spec["bars"])
    if make == "cone":
        assert image.svg.count('class="marker"') == 3


@needs_chromium
def test_cache_hit_runs_no_subprocess(monkeypatch) -> None:
    view, run = build()
    spec = timeline_spec(view)
    cache = Path.home() / ".cache" / "proposer-chart-tests" / "hit"
    render.render_chart(spec, cache_dir=cache)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("chromium called")))
    assert render.render_chart(spec, cache_dir=cache).svg


def test_timeout_and_missing_chromium_omit(monkeypatch, tmp_path) -> None:
    view, run = build()
    monkeypatch.setattr(render, "find_chromium", lambda: None)
    with pytest.raises(ChartOmitted):
        render.render_chart(timeline_spec(view), cache_dir=tmp_path)
    monkeypatch.setattr(render, "find_chromium", lambda: "/bin/chromium")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("chromium", 20)))
    with pytest.raises(ChartOmitted):
        render.render_chart(timeline_spec(view), cache_dir=tmp_path)


def test_pages_are_written_under_the_cache_dir(monkeypatch, tmp_path) -> None:
    seen = []
    monkeypatch.setattr(render, "find_chromium", lambda: "/bin/chromium")

    def fake_run(args, **kwargs):
        seen.append(args[-1])
        raise subprocess.TimeoutExpired("chromium", 20)

    monkeypatch.setattr(subprocess, "run", fake_run)
    view, run = build()
    with pytest.raises(ChartOmitted):
        render.render_chart(timeline_spec(view), cache_dir=tmp_path / "charts")
    assert seen and all(str(tmp_path / "charts") in s for s in seen)


def test_cache_write_is_atomic(tmp_path) -> None:
    target = tmp_path / "a.svg"
    render._write_atomic(target, b"<svg/>")
    assert target.read_bytes() == b"<svg/>" and not list(tmp_path.glob("*.tmp"))


def _all_specs():
    view, run = build()
    return [cone_spec(view, run), heatmap_spec(view, run), timeline_spec(view)]


@needs_chromium
def test_svg_carries_its_own_scoped_style() -> None:
    cache = Path.home() / ".cache" / "proposer-chart-tests" / "styled"
    for spec in _all_specs():
        svg = render.render_chart(spec, cache_dir=cache).svg
        assert 'class="hoyack-chart' in svg.split(">", 1)[0]
        assert "<style>" in svg and "svg.hoyack-chart text.title{" in svg
        theme = design_tokens.chart_theme()
        assert f"svg.hoyack-chart .grid line{{stroke:{theme['axis']}" in svg
        assert f"svg.hoyack-chart text{{font-family:{theme['font']}" in svg
        rules = svg.split("<style>", 1)[1].split("</style>", 1)[0]
        selectors = [sel for rule in rules.split("}") if rule.strip() for sel in rule.split("{", 1)[0].split(",")]
        assert selectors and all(sel.strip().startswith("svg.hoyack-chart") for sel in selectors)


HOSTILE = """<!doctype html><html><head><meta charset='utf-8'>
<style>body{font-size:16pt;font-weight:700;font-family:serif;margin:0} text{fill:red}</style></head><body>%s
<script>
const bad = [];
document.querySelectorAll("svg.hoyack-chart").forEach(svg => {
  const r = svg.getBoundingClientRect();
  svg.querySelectorAll("text").forEach(t => { const b = t.getBoundingClientRect();
    if (b.left < r.left - 0.5 || b.top < r.top - 0.5 || b.right > r.right + 0.5 || b.bottom > r.bottom + 0.5)
      bad.push("overflow:" + t.textContent); });
  const title = getComputedStyle(svg.querySelector("text.title"));
  if (title.fontWeight !== "700" || title.fontSize !== "13px") bad.push("title " + title.fontWeight + " " + title.fontSize);
  svg.querySelectorAll("text.label").forEach(t => { const c = getComputedStyle(t);
    if (c.fontSize !== "10px" || (c.fontWeight !== "400" && !t.style.fontWeight)) bad.push("label " + c.fontSize + " " + t.textContent); });
  svg.querySelectorAll(".grid line").forEach(l => { if (getComputedStyle(l).stroke === "none") bad.push("grid stroke"); });
});
document.body.dataset.bad = bad.length ? bad.join("|") : "none";
</script></body></html>"""


@needs_chromium
def test_svg_holds_up_inline_in_a_hostile_document() -> None:
    cache = Path.home() / ".cache" / "proposer-chart-tests" / "styled"
    svgs = [render.render_chart(spec, cache_dir=cache).svg for spec in _all_specs()]
    page = cache / "work" / "hostile.html"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(HOSTILE % "\n".join(svgs), encoding="utf-8")
    dom = render._chromium(["--dump-dom", page.as_uri()]).stdout.decode("utf-8")
    assert dom.count("svg.hoyack-chart text.title{") == 3
    assert 'data-bad="none"' in dom, dom.split("data-bad=", 1)[1][:400]


def test_spec_json_cannot_close_the_script() -> None:
    view, run = build()
    spec = {**timeline_spec(view), "title": "</script><!-- x"}
    page = render._page(spec)
    assert "</script><!--" not in page and "\\u003c/script>\\u003c!-- x" in page


def test_os_errors_omit(monkeypatch, tmp_path) -> None:
    view, run = build()
    monkeypatch.setattr(render, "_read", lambda name: (_ for _ in ()).throw(PermissionError(name)))
    with pytest.raises(ChartOmitted):
        render.render_chart(timeline_spec(view), cache_dir=tmp_path)


def test_work_files_are_unique_per_render(monkeypatch, tmp_path) -> None:
    seen = []
    monkeypatch.setattr(render, "find_chromium", lambda: "/bin/chromium")

    def fake_run(args, **kwargs):
        seen.append(args[-1])
        raise subprocess.TimeoutExpired("chromium", 20)

    monkeypatch.setattr(subprocess, "run", fake_run)
    view, run = build()
    for _ in range(2):
        with pytest.raises(ChartOmitted):
            render.render_chart(timeline_spec(view), cache_dir=tmp_path)
    assert len(seen) == 2 and seen[0] != seen[1]


def test_write_atomic_temp_names_are_unique_per_thread(tmp_path, monkeypatch) -> None:
    import threading
    names = []
    real = Path.write_bytes
    monkeypatch.setattr(Path, "write_bytes", lambda self, data: (names.append(self.name), real(self, data))[1])
    target = tmp_path / "chart.svg"
    render._write_atomic(target, b"a")
    worker = threading.Thread(target=render._write_atomic, args=(target, b"b"))
    worker.start()
    worker.join()
    assert len(names) == 2 and names[0] != names[1] and target.read_bytes() == b"b"
    assert not list(tmp_path.glob("*.tmp"))


@needs_chromium
@pytest.mark.parametrize("kind", ["phases", "hours", "investment"])
def test_schedule_charts_render(kind) -> None:
    from app.services.charts import data
    from tests.test_charts_data import _schedule

    spec = getattr(data, f"{kind}_spec")(_schedule())
    image = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / kind)
    assert image.svg.startswith("<svg") and "<title>" in image.svg and "<desc>" in image.svg
    assert Image.open(image.png_path).size[0] == 1248
    if kind == "investment":
        assert image.svg.count('class="bar"') == len(spec["points"])
    else:
        assert image.svg.count('class="bar"') == len(spec["bars"])


def _small_final_schedule():
    from app.services.engagement import EngagementSchedule, Invoice
    from tests.test_charts_data import _schedule

    base = _schedule()
    rows = [("Deposit", 0.0, 7200.0), ("Month 1", 4.345, 14040.0), ("Month 2", 8.69, 14040.0), ("Final", 12.0, 720.0)]
    invoices, running = [], 0.0
    for label, week, amount in rows:
        running += amount
        invoices.append(Invoice(label, week, None, amount, running))
    return EngagementSchedule(**{**base.__dict__, "invoices": invoices})



@needs_chromium
@pytest.mark.parametrize("height, labels", [(300, 5), (design_tokens.GLANCE_CHART_HEIGHT_PX, 5), (design_tokens.GLANCE_CHART_FIT_HEIGHT_PX, 3)])
def test_investment_y_axis_labels_do_not_overlap(height, labels) -> None:
    """The y axis asks for four ticks from 160 px up and two below it. The largest-payment domain determines the exact count;
    a 10 px label needs a 12 px line at each of the Pricing and glance heights."""
    from app.services.charts import data

    spec = data.investment_spec(_small_final_schedule(), height=height)
    image = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / f"investment-ticks-{height}")
    ys = sorted(float(y) for y in re.findall(r'class="tick"[^>]*transform="translate\(0,(-?[\d.]+)\)"', image.svg))
    assert all(low - high >= 12 for high, low in zip(ys, ys[1:])), ys  # a 10 px label needs a 12 px line of its own
    assert 2 <= len(ys) <= labels
    assert {float(v) for v in re.findall(r'font-size="([\d.]+)"', image.svg)} == {10.0}  # drawn at 10 px, not scaled down




def test_chart_page_carries_theme_and_fonts(monkeypatch) -> None:
    spec = {"kind": "phases", "title": "t", "alt": "a", "width": 624, "height": 200, "rows": []}
    html = render._page(spec)
    assert html.index("window.CHART_THEME=") < html.index("window.CHART_SPEC=")
    assert '"Open Sans"' in html and html.count("@font-face") == 5
    before = render._key(spec)
    theme = design_tokens.chart_theme()
    monkeypatch.setattr(render, "chart_theme", lambda: {**theme, "series": ["#123456", *theme["series"][1:]]})
    assert render._key(spec) != before


def test_chart_labels_at_least_10px() -> None:
    """A4: no printed chart label below 7 pt. Charts print at 1 SVG px = 0.75 pt, so every font size a kind script or
    common.js sets is at least 10 px (7.5 pt): the source line and the heatmap percentages move up from 9 px."""
    for script in STATIC.glob("*.js"):
        if script.name == "d3.min.js":
            continue
        text = script.read_text(encoding="utf-8")
        sizes = [float(v) for v in re.findall(r"font-size:\s*([\d.]+)px", text)]
        sizes += [float(v) for v in re.findall(r'"font-size",\s*([\d.]+)', text)]
        assert all(size >= 10 for size in sizes), (script.name, sizes)
    common = (STATIC / "common.js").read_text(encoding="utf-8")
    assert "text.source{font-size:10px" in common and "text.pct{font-size:10px" in common and "9px" not in common


@needs_chromium
def test_rendered_chart_labels_at_least_10px() -> None:
    from app.services.charts import data
    from tests.test_charts_data import _schedule

    cache = Path.home() / ".cache" / "proposer-chart-tests" / "labels"
    specs = _all_specs() + [getattr(data, f"{kind}_spec")(_schedule()) for kind in ("phases", "hours", "investment")]
    for spec in specs:
        svg = render.render_chart(spec, cache_dir=cache).svg
        sizes = [float(v) for v in re.findall(r"font-size:\s*([\d.]+)px", svg)]
        sizes += [float(v) for v in re.findall(r'font-size="([\d.]+)"', svg)]
        assert sizes and min(sizes) >= 10, (spec["kind"], sorted(set(sizes)))


def test_kit_scripts_contract() -> None:
    from app.services.charts import data

    for kind in data.KIT_KINDS:   # pricing_bar, kpi_before_after, risk_heatmap, phase_gate, milestone: the page's ids are the file names
        script = (STATIC / f"{kind}.js").read_text()
        assert 'document.body.dataset.ready = "1"' in script and "window.hoyackChart(s)" in script and "window.hoyackCatalog" in script, kind
    assert "s.assumption" in (STATIC / "kpi_before_after.js").read_text()  # the assumption line prints on the chart (design §5.8 item 2)
    common, catalog = (STATIC / "common.js").read_text(), (STATIC / "catalog.js").read_text()
    assert "P.series" in (STATIC / "pricing_bar.js").read_text() and "series:" in common  # every theme colour reachable
    assert "status:" in common and "ramp:" in common and "P.status" in (STATIC / "risk_heatmap.js").read_text()  # §5.11: the status ramp tints the heat map
    assert "P.ramp" in (STATIC / "phase_gate.js").read_text()  # the page's q1-q5 chevrons become the house blue ramp
    assert "window.hoyackCatalog = " in catalog and all(f"{name}:" in catalog for name in ("rect", "bar", "text", "textLines", "line", "circle", "path", "legend"))
    assert "data-tip" not in catalog and "hoverCols" not in catalog and "esc(" not in catalog  # hover tooltips and HTML escaping are the page's, not print's
    assert render.SCRIPTS == ("d3.min.js", "common.js", "catalog.js")


@needs_chromium
@pytest.mark.parametrize("kind", ["pricing_bar", "kpi_before_after", "risk_heatmap", "phase_gate", "milestone"])
def test_kit_charts_render(kind) -> None:
    """Drawn from the page's Ridgeline fixtures (A10: the owner compares them with the page by eye in round 3)."""
    from app.services.charts import data
    from tests.test_charts_data import ASSUMPTION, KPI_PAIRS, PAGE_RISKS, PHASE_GATES, _ridgeline_schedule

    spec = {"pricing_bar": lambda: data.stacked_spec(_ridgeline_schedule()), "kpi_before_after": lambda: data.kpi_spec(KPI_PAIRS, ASSUMPTION),
            "risk_heatmap": lambda: data.riskmap_spec(PAGE_RISKS), "phase_gate": lambda: data.phase_gate_spec(PHASE_GATES),
            "milestone": lambda: data.milestone_spec(_ridgeline_schedule())}[kind]()
    image = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / kind)
    assert image.svg.startswith("<svg") and "<title>" in image.svg and "<desc>" in image.svg
    assert Image.open(image.png_path).size == (1248, 2 * spec["height"])
    if kind == "pricing_bar":
        assert image.svg.count('class="segment"') == len(spec["parts"]) == image.svg.count('class="swatch"')
    if kind == "kpi_before_after":
        assert image.svg.count('class="bar target"') == len(spec["bars"]) == image.svg.count('class="bar now"')
        assert f">{ASSUMPTION}</text>" in image.svg
    if kind == "risk_heatmap":
        assert image.svg.count('class="cell"') == 9 and image.svg.count('class="risk"') == len(spec["points"])
        assert design_tokens.COLORS["crit"].lower() in image.svg.lower() and design_tokens.COLORS["good"].lower() in image.svg.lower()
    if kind == "phase_gate":
        assert image.svg.count('class="chevron"') == len(spec["phases"]) == image.svg.count('class="gate"')
    if kind == "milestone":
        assert image.svg.count('class="milestone"') == len(spec["points"]) and 'class="spine"' in image.svg


def _dom_fake(monkeypatch, dom: bytes, seen: list) -> None:
    def run(args):
        seen.append(args)
        if "--dump-dom" in args:
            return subprocess.CompletedProcess(args, 0, dom, b"")
        shot = next(a for a in args if a.startswith("--screenshot=")).split("=", 1)[1]
        Path(shot).write_bytes(b"png")
        return subprocess.CompletedProcess(args, 0, b"", b"")
    monkeypatch.setattr(render, "_chromium", run)


def test_render_without_data_ready_is_omitted(monkeypatch, tmp_path) -> None:
    view, run = build()
    seen: list = []
    _dom_fake(monkeypatch, b'<html><body><div id="chart"><svg class="hoyack-chart"><title>t</title></svg></div></body></html>', seen)
    with pytest.raises(ChartOmitted, match="the chart did not finish drawing"):
        render.render_chart(timeline_spec(view), cache_dir=tmp_path)
    assert len(seen) == 1 and not list(tmp_path.glob("*.svg"))  # no screenshot launched, nothing cached: never a half chart
    seen.clear()
    _dom_fake(monkeypatch, b'<html><body data-ready="1"><div id="chart"><svg class="hoyack-chart"><title>t</title></svg></div></body></html>', seen)
    image = render.render_chart(timeline_spec(view), cache_dir=tmp_path)
    assert len(seen) == 2 and image.svg.startswith("<svg")
    assert image.width == 624 and image.height == timeline_spec(view)["height"]  # ChartImage now carries its size


def test_long_title_wraps_to_two_lines_and_grows_the_height() -> None:
    view, run = build()
    base = timeline_spec(view)
    short = render._prepare(base)
    assert short["title_lines"] == [base["title"]] and short["height"] == base["height"]
    long_title = "Phase 1 recovers the cost of the build by month four while the team keeps every existing integration running"  # 108 chars
    spec = render._prepare({**base, "title": long_title})
    assert spec["title"] == long_title and len(spec["title_lines"]) == 2 and all(len(line) <= 90 for line in spec["title_lines"])
    assert spec["title_lines"][0].endswith("keeps every existing") and spec["title_lines"][1] == "integration running"
    assert spec["height"] == base["height"] + render.TITLE_LINE_PX == base["height"] + 15
    assert len(render._prepare({**base, "title": "x" * 300})["title_lines"]) == 2  # never more than two lines; the second is cut
    assert render._key(spec) != render._key({**spec, "title_lines": [long_title]})  # the wrap is part of the cache key


def test_cache_evicts_old_entries(monkeypatch, tmp_path) -> None:
    import os
    import time

    from tests.test_app_logging import fake_chromium

    root = tmp_path / "charts"
    (root / "work").mkdir(parents=True)
    (root / "work" / "a.html").write_text("x")
    now = time.time()

    def pair(stem, age_days):
        for ext in ("svg", "png"):
            path = root / f"{stem}.{ext}"
            path.write_bytes(b"x")
            os.utime(path, (now - age_days * 86400,) * 2)

    for i in range(5):
        pair(f"k{i}", i + 1)  # one to five days old
    pair("old", 31)
    monkeypatch.setattr(render, "CACHE_MAX_ENTRIES", 3)
    assert render.CACHE_MAX_AGE_DAYS == 30
    assert render._evict(root, now=now) == 3  # "old" is over 30 days; k3 and k4 are the oldest beyond the cap of 3
    assert sorted(p.stem for p in root.glob("*.svg")) == ["k0", "k1", "k2"] and (root / "work" / "a.html").exists()
    calls: list = []
    monkeypatch.setattr(render, "_evict", lambda r, now=None: calls.append(r))
    fake_chromium(monkeypatch)
    view, _ = build()
    spec = timeline_spec(view)
    render.render_chart(spec, cache_dir=root)
    assert calls == [root]  # a miss evicts after storing
    key = render._key(render._prepare(spec))
    os.utime(root / f"{key}.svg", (now - 86400,) * 2)
    render.render_chart(spec, cache_dir=root)
    assert len(calls) == 1 and (root / f"{key}.svg").stat().st_mtime > now - 60  # a hit only refreshes the pair's age


@needs_chromium
@pytest.mark.parametrize("height", [150, 420])
@pytest.mark.parametrize("parts", [4, 8])
def test_pricing_bar_lays_out_against_its_height(height, parts) -> None:
    """§3.9 item 1: bar height clamp(0.25 h, 36, 72); the two-column legend spreads its row pitch (13.5 to 28 px) and stays inside the
    SVG, above the source line, at the 150 px default and the 420 px cap."""
    from app.services.charts import data
    from tests.test_charts_data import _ridgeline_schedule, _schedule

    spec = data.stacked_spec(_ridgeline_schedule() if parts == 4 else _schedule(milestones=9), height=height)
    image = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / f"pricing-bar-{height}-{parts}")
    bar_h = {float(h) for h in re.findall(r'<rect x="[^"]*" y="[^"]*" width="[^"]*" height="([\d.]+)"[^>]*class="segment"', image.svg)}
    assert bar_h == {min(72.0, max(36.0, 0.25 * height))}
    bar_bottom = 30 + min(72.0, max(36.0, 0.25 * height))
    ys = sorted(float(y) for y in re.findall(r'<text x="[^"]*" y="([\d.]+)" class="label"', image.svg))
    assert len(ys) == len(spec["parts"]) and all(bar_bottom < y <= height - 18 for y in ys), ys
    rows = sorted(set(ys))
    assert all(13.5 - 0.1 <= b - a <= 28 + 0.1 for a, b in zip(rows, rows[1:])), rows


def _word_prefix(printed: str, label: str) -> bool:
    """The label, or whole words of it plus '…'; a single word longer than its box is the only hard cut (still ending in '…')."""
    if printed == label:
        return True
    head = printed[:-1]
    return printed.endswith("…") and label.startswith(head) and (label[len(head):len(head) + 1] == " " or " " not in head)


def _texts_outside_axis(svg: str) -> list[str]:
    ns, out = "{http://www.w3.org/2000/svg}", []

    def walk(node, in_axis: bool) -> None:
        in_axis = in_axis or "axis" in (node.get("class") or "").split()
        if node.tag == ns + "text" and not in_axis:
            out.append("".join(node.itertext()))
        for child in node:
            walk(child, in_axis)

    walk(ET.fromstring(svg), False)
    return out


@needs_chromium
@pytest.mark.parametrize("kind", ["phases", "hours"])
def test_long_milestone_names_end_at_a_word(kind) -> None:
    """§3.3: the 218 px gutter shortens by whole words; one over-long word is cut and still ends in '…'."""
    from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate
    from app.services.charts import data
    from app.services.engagement import from_pricing_model
    from tests.test_charts_data import LONG

    names = [LONG, "Supercalifragilisticexpialidocious-integration-and-handover-workstream", "Hardening, Training and Handover"]
    ms = [PricingMilestoneEstimate(milestone=n, scope="s", hours=10000 if i == 0 else 80, estimate=12000) for i, n in enumerate(names)]
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=12,
                             total_hours=10160, total_budget=36000, milestones=ms)
    spec = getattr(data, f"{kind}_spec")(from_pricing_model(model, None))
    image = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / f"{kind}-words")
    printed = [t for t in re.findall(r'<text class="label"[^>]*text-anchor="end"[^>]*>([^<]*)</text>', image.svg)
               if t != "Weeks from kickoff"]   # phases.js:12-13 draws its axis caption as an end-anchored label too
    assert len(printed) == 3 and all(_word_prefix(p, n) for p, n in zip(printed, names)), printed
    assert printed[0].endswith("…") and printed[1].endswith("…") and printed[2] == names[2]
    assert ">10000 h</text>" in image.svg


@needs_chromium
@pytest.mark.parametrize("height", [300, design_tokens.GLANCE_CHART_HEIGHT_PX, design_tokens.GLANCE_CHART_FIT_HEIGHT_PX])
def test_payment_labels_stay_apart_and_inside(height) -> None:
    """§3.9 items 4-5: one bar per invoice, the holdback bar in series[1], the table's amounts ($7,350, never $7.3k) and the total
    label, no two label boxes overlapping, all inside the SVG, at the Pricing height and both glance heights."""
    from app.services.charts import data
    from app.services.design_tokens import chart_theme
    from tests.test_charts_data import _invoiced

    s = _invoiced([("Deposit", 0.0, 7350.0), ("Month 1", 4.345, 22811.25), ("Final", 12.0, 6588.75)], 36750.0)
    spec = data.investment_spec(s, height=height)
    image = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / f"payments-{height}")
    fills = re.findall(r'<rect[^>]*fill="(#[0-9A-Fa-f]{6})"[^>]*class="bar"', image.svg)
    series = [c.lower() for c in chart_theme()["series"]]
    assert len(fills) == 3 and [f.lower() for f in fills] == [series[0], series[0], series[1]]
    assert ">$7,350<" in image.svg and ">$22,811.25<" in image.svg and ">Total $36,750<" in image.svg
    assert not [t for t in _texts_outside_axis(image.svg) if re.search(r"\$\d+(\.\d)?k$", t.strip())]
    boxes = [tuple(map(float, m.split(","))) for m in re.findall(r'data-bbox="([^"]+)"', image.svg)]
    assert len(boxes) == 4   # three amount labels and the total label
    assert all(0 <= b[0] and b[2] <= spec["width"] and 0 <= b[1] and b[3] <= height for b in boxes), boxes
    assert not any(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3] for i, a in enumerate(boxes) for b in boxes[i + 1:])


def test_fit_and_timeline_shorten_by_whole_words() -> None:
    common, timeline = (STATIC / "common.js").read_text(), (STATIC / "timeline.js").read_text()
    assert 'split(" ")' in common and "slice(0, -2)" not in common       # words first; characters only for a single word
    assert "b.label.length > 34" not in timeline and ".call(fit" in timeline
    assert "hoyackFit" in (STATIC / "pricing_bar.js").read_text() and "tspan" in (STATIC / "pricing_bar.js").read_text()
    investment = (STATIC / "investment.js").read_text()
    assert "p.amount_label" in investment and "s.total_label" in investment and "getComputedTextLength" in investment
    assert 'class", "steps"' not in investment and "curveStepAfter" not in investment   # the step line is gone


def test_wrapped_title_second_line_ends_at_a_word() -> None:
    title = "Stakeholder coordination " * 16
    lines = render._title_lines(title.strip())
    remainder = title.strip()[len(lines[0]):].strip()
    assert len(lines) == 2 and _word_prefix(lines[1], remainder)


@needs_chromium
@pytest.mark.parametrize("months", [8, 10])
@pytest.mark.parametrize("final", [500.0, 8000.0])
def test_many_payment_amounts_stay_inside_and_keep_the_table_strings(months, final) -> None:
    from app.services.charts import data
    from tests.test_charts_data import _invoiced

    rows = [("Deposit", 0.0, 2000.0), *[(f"Month {m}", 4.345 * m, 1000.0) for m in range(1, months + 1)],
            ("Final", 48.0, final)]
    spec = data.investment_spec(_invoiced(rows, 2000.0 + final + months * 1000), height=design_tokens.GLANCE_CHART_FIT_HEIGHT_PX)
    image = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / f"payments-many-{months}-{final}")
    assert image.svg.count('class="bar"') == len(spec["points"])
    boxes = [tuple(map(float, m.split(","))) for m in re.findall(r'data-bbox="([^"]+)"', image.svg)]
    assert len(boxes) == len(spec["points"]) + 1
    assert all(0 <= b[0] and b[2] <= spec["width"] and 0 <= b[1] and b[3] <= image.height for b in boxes), boxes
    assert not any(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]
                   for i, a in enumerate(boxes) for b in boxes[i + 1:])
    for point in spec["points"]:
        assert f'>{point["amount_label"]}<' in image.svg


@needs_chromium
def test_phases_draws_ramp_durations_diamonds_and_the_band_behind_the_bars() -> None:
    from app.services.charts import data
    from app.services.engagement import from_pricing_model
    from tests.test_engagement_schedule import BLACKOUT, START, alder

    spec = data.phases_spec(from_pricing_model(alder(start_date=START, blackouts=[BLACKOUT]), None))
    svg = render.render_chart(spec, cache_dir=Path.home() / ".cache" / "proposer-chart-tests" / "phases-planned").svg
    fills = re.findall(r'class="bar"[^>]*? fill="([^"]+)"', svg)
    assert fills == list(design_tokens.BLUE_RAMP) and len(set(fills)) == 5  # bar i takes ramp q(i+1)
    assert svg.count('class="band"') == 1 and svg.index('class="band"') < svg.index('class="bar"')  # behind the bars
    x, width = (float(v) for v in re.search(r'class="band" x="([\d.]+)" y="[\d.]+" width="([\d.]+)"', svg).groups())
    assert 230 < x and x + width <= spec["width"] - 84  # inside the plot, inside the SVG
    assert ">Blackout</text>" in svg
    assert all(f">{label}</text>" in svg for label in ("1w", "5w", "10w", "13w", "7w"))
    assert svg.count('class="diamond') == 5 and svg.count('class="diamond final"') == 1


# --- FB-32 (12-03): SVG-only preview, PNG fill-in for exports, bounded parallel rendering ---------------------------

READY_DOM = b'<html><body data-ready="1"><div id="chart"><svg class="hoyack-chart"><title>t</title></svg></div></body></html>'


def _modes(calls: list) -> list[str]:
    return ["dom" if "--dump-dom" in args else "shot" for args in calls]


def test_svg_only_miss_launches_once_and_caches_only_the_svg(monkeypatch, tmp_path, caplog) -> None:
    import logging

    view, _ = build()
    spec = timeline_spec(view)
    seen: list = []
    _dom_fake(monkeypatch, READY_DOM, seen)
    with caplog.at_level(logging.INFO, logger="app.services.charts.render"), render.svg_only():
        image = render.render_chart(spec, cache_dir=tmp_path)
        assert _modes(seen) == ["dom"] and image.svg.startswith("<svg")
        assert len(list(tmp_path.glob("*.svg"))) == 1 and not list(tmp_path.glob("*.png"))
        seen.clear()
        assert render.render_chart(spec, cache_dir=tmp_path).svg.startswith("<svg")
        assert seen == []  # an SVG-only entry is a hit when no PNG is wanted
    lines = [m for m in caplog.messages if m.startswith("charts.render kind=")]
    assert [re.fullmatch(r"charts\.render kind=\w+ cache=(\w+) ms=\d+ png=(\d)", m).groups() for m in lines] == [("miss", "0"), ("hit", "0")]


def test_export_after_svg_only_fills_in_the_png_with_one_screenshot(monkeypatch, tmp_path, caplog) -> None:
    import logging

    view, _ = build()
    spec = timeline_spec(view)
    seen: list = []
    _dom_fake(monkeypatch, READY_DOM, seen)
    render.render_chart(spec, cache_dir=tmp_path, png=False)
    seen.clear()
    with caplog.at_level(logging.INFO, logger="app.services.charts.render"):
        image = render.render_chart(spec, cache_dir=tmp_path)  # outside svg_only(): an export wants the PNG
    assert _modes(seen) == ["shot"] and image.png_path.exists() and image.svg.startswith("<svg")
    assert len(list(tmp_path.glob("*.svg"))) == 1 and len(list(tmp_path.glob("*.png"))) == 1
    assert any(re.fullmatch(r"charts\.render kind=\w+ cache=fill ms=\d+ png=1", m) for m in caplog.messages)
    seen.clear()
    render.render_chart(spec, cache_dir=tmp_path)
    assert seen == []  # both files now: a full hit
    other = cone_spec(*build())
    render.render_chart(other, cache_dir=tmp_path, png=True)
    assert _modes(seen) == ["dom", "shot"]  # a full miss with the PNG wanted still launches twice
    seen.clear()
    with render.svg_only():
        render.render_chart(other, cache_dir=tmp_path, png=True)  # an explicit png wins over the mode
    assert seen == []


def test_lone_svg_entries_are_evicted_like_pairs(tmp_path) -> None:
    import os
    import time

    now = time.time()
    for stem, age in (("old", 31), ("new", 1)):
        path = tmp_path / f"{stem}.svg"
        path.write_bytes(b"x")
        os.utime(path, (now - age * 86400,) * 2)
    assert render._evict(tmp_path, now=now) == 1
    assert [p.stem for p in tmp_path.glob("*.svg")] == ["new"]


def _slow_chromium(monkeypatch, state: dict, fail_kind: str | None = None) -> None:
    import threading
    import time

    lock = threading.Lock()

    def run(args):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            state["calls"] += 1
        try:
            time.sleep(0.05)
            page = Path(args[-1].removeprefix("file://")).read_text()
            if fail_kind and f'"kind": "{fail_kind}"' in page:
                raise ChartOmitted("the chart renderer failed (TimeoutExpired)")
            if "--dump-dom" in args:
                return subprocess.CompletedProcess(args, 0, READY_DOM, b"")
            Path(next(a for a in args if a.startswith("--screenshot=")).split("=", 1)[1]).write_bytes(b"png")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        finally:
            with lock:
                state["now"] -= 1

    monkeypatch.setattr(render, "_chromium", run)


def _limits(monkeypatch, workers: int, slots: int) -> None:
    from types import SimpleNamespace

    real = render.get_settings()
    fake = SimpleNamespace(**{**real.model_dump(), "chart_render_workers": workers, "chart_chromium_slots": slots})
    monkeypatch.setattr(render, "get_settings", lambda: fake)


def _specs(n: int) -> list[dict]:
    view, run = build()
    base = timeline_spec(view)
    return [{**base, "title": f"Chart number {i}"} for i in range(n)]


def test_render_many_keeps_order_and_caps_workers(monkeypatch, tmp_path) -> None:
    state = {"now": 0, "peak": 0, "calls": 0}
    _slow_chromium(monkeypatch, state)
    _limits(monkeypatch, workers=2, slots=8)
    specs = _specs(5)
    with render.svg_only():
        results = render.render_many(specs, cache_dir=tmp_path)
    assert [r.title for r in results] == [s["title"] for s in specs]
    assert state["calls"] == 5 and state["peak"] == 2  # never more than chart_render_workers at once
    assert not list(tmp_path.glob("*.png"))  # the mode was read in the caller and reached the workers


def test_render_many_respects_the_process_wide_chromium_slots(monkeypatch, tmp_path) -> None:
    import threading

    state = {"now": 0, "peak": 0, "calls": 0}
    _slow_chromium(monkeypatch, state)
    _limits(monkeypatch, workers=3, slots=3)
    results: dict = {}

    def caller(name, specs):
        results[name] = render.render_many(specs, cache_dir=tmp_path / name, png=True)

    specs = _specs(6)
    threads = [threading.Thread(target=caller, args=("a", specs[:3])), threading.Thread(target=caller, args=("b", specs[3:]))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert state["calls"] == 12 and state["peak"] == 3  # two callers x three workers, but three Chromium processes at most
    assert all(isinstance(r, render.ChartImage) for rs in results.values() for r in rs)


def test_render_many_turns_one_failure_into_an_omission(monkeypatch, tmp_path) -> None:
    state = {"now": 0, "peak": 0, "calls": 0}
    _slow_chromium(monkeypatch, state, fail_kind="cone")
    _limits(monkeypatch, workers=2, slots=3)
    view, run = build()
    specs = [timeline_spec(view), cone_spec(view, run), heatmap_spec(view, run)]
    results = render.render_many(specs, cache_dir=tmp_path, png=False)
    assert isinstance(results[0], render.ChartImage) and isinstance(results[2], render.ChartImage)
    assert isinstance(results[1], ChartOmitted) and "renderer failed" in str(results[1])
    assert render.render_many([], cache_dir=tmp_path) == []


def test_resolve_renders_through_render_many_and_keeps_omission_reasons(monkeypatch, tmp_path) -> None:
    from app.services import charts

    view, run = build()
    calls: list = []
    real = render.render_many

    def spy(specs, cache_dir=None, *, png=None):
        calls.append([s["kind"] for s in specs])
        return real(specs, cache_dir=tmp_path, png=png)

    state = {"now": 0, "peak": 0, "calls": 0}
    _slow_chromium(monkeypatch, state, fail_kind="cone")
    _limits(monkeypatch, workers=2, slots=3)
    monkeypatch.setattr(render, "render_many", spy)
    out = charts.resolve(view, run, kinds=("heatmap", "timeline", "cone", "phases"))
    assert calls == [["heatmap", "timeline", "cone"]]  # specs built first; phases has no schedule and never reaches the pool
    assert list(out["images"]) == ["heatmap", "timeline"]
    assert out["omitted"] == [("cone", "the chart renderer failed (TimeoutExpired)"), ("phases", "the engagement schedule is unavailable")]


def test_preview_is_svg_only_and_logs_its_duration(offered, monkeypatch, tmp_path, caplog) -> None:
    import logging

    from fastapi.testclient import TestClient

    import app.services.document_service as docs
    from app.main import app

    s, proposal, run, _ = offered
    seen: list = []
    _dom_fake(monkeypatch, READY_DOM, seen)
    monkeypatch.setattr(render, "_default_dir", lambda: tmp_path / "charts")
    docs.render_preview_html(s, proposal.id)
    assert "dom" in _modes(seen) and "shot" not in _modes(seen)  # the preview never takes a screenshot
    seen.clear()
    with caplog.at_level(logging.INFO, logger="app.api.routes.documents"):
        response = TestClient(app).get(f"/api/v1/proposals/{proposal.id}/documents/preview")
    assert response.status_code == 200 and "<svg" in response.text
    lines = [m for m in caplog.messages if m.startswith("documents.preview ")]
    assert len(lines) == 1 and re.fullmatch(r"documents\.preview cache=(?:hit|miss|stale) fonts=url ms=\d+", lines[0])
    assert "shot" not in _modes(seen)
