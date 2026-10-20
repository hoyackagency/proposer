import hashlib
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from app.services.charts import render
from app.services.charts.data import ChartOmitted, cone_spec, heatmap_spec, timeline_spec
from tests.test_charts_data import build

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
        assert "svg.hoyack-chart .grid line{stroke:#D1D5DB" in svg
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
        assert image.svg.count('class="point"') == len(spec["points"])
    else:
        assert image.svg.count('class="bar"') == len(spec["bars"])
