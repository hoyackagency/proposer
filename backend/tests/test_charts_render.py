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
