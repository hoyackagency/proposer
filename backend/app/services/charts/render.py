"""Draw a chart spec with vendored D3 in headless Chromium: SVG via --dump-dom, PNG via --screenshot (WS4)."""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.core.config import get_settings
from app.services.charts.data import ChartOmitted
from app.services.design_tokens import chart_theme, font_face_css

LOGGER = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parents[2] / "charts_static"
STATIC_VERSION = (STATIC / "VERSION").read_text(encoding="utf-8").split()[2]
SCRIPTS = ("d3.min.js", "common.js", "catalog.js")
TIMEOUT = 20
SVG_RE = re.compile(r"<svg[\s\S]*?</svg>")


@dataclass(frozen=True)
class ChartImage:
    kind: str
    svg: str
    png_path: Path
    title: str
    caption: str
    alt: str


def cache_dir() -> Path:
    return Path(get_settings().client_assets_dir) / "charts"


def find_chromium() -> str | None:
    """Same lookup order as document_service._render_html_to_pdf."""
    return shutil.which("chromium") or shutil.which("google-chrome") or shutil.which("chromium-browser")


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def _key(spec: dict) -> str:
    blob = (json.dumps(spec, sort_keys=True, separators=(",", ":")) + STATIC_VERSION
            + _read("common.js") + _read("catalog.js") + _read(f"{spec['kind']}.js") + _read("chart.css")
            + json.dumps(chart_theme(), sort_keys=True))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _page(spec: dict) -> str:
    js = "\n".join(_read(name) for name in (*SCRIPTS, f"{spec['kind']}.js"))
    data = json.dumps(spec).replace("<", "\\u003c")  # no </script> or <!-- can survive in the spec
    theme = json.dumps(chart_theme()).replace("<", "\\u003c")
    return (f"<!doctype html><html><head><meta charset='utf-8'><style>{font_face_css('data')}{_read('chart.css')}</style></head>"
            f"<body><div id='chart'></div><script>window.CHART_THEME={theme};</script><script>window.CHART_SPEC={data};</script><script>{js}</script></body></html>")


def _chromium(args: list[str]) -> subprocess.CompletedProcess:
    exe = find_chromium()
    if not exe:
        raise ChartOmitted("Chromium is not available")
    base = [exe, "--headless", "--disable-gpu", "--disable-dev-shm-usage", "--no-sandbox", "--hide-scrollbars", "--virtual-time-budget=5000"]
    try:
        return subprocess.run(base + args, check=True, capture_output=True, timeout=TIMEOUT)
    except (subprocess.SubprocessError, OSError) as exc:
        raise ChartOmitted(f"the chart renderer failed ({type(exc).__name__})") from exc


_default_dir = cache_dir


def render_chart(spec: dict, cache_dir: Path | None = None) -> ChartImage:
    try:
        return _render(spec, cache_dir)
    except OSError as exc:  # static files, cache writes or reads: never block an export
        raise ChartOmitted(f"the chart cache failed ({type(exc).__name__})") from exc


def _render(spec: dict, cache_dir: Path | None) -> ChartImage:
    # Absolute paths throughout: snap Chromium cannot read /tmp and resolves a relative --screenshot against its own cwd.
    root = (cache_dir if cache_dir is not None else _default_dir()).absolute()
    started = time.perf_counter()
    key = _key(spec)
    svg_path, png_path = root / f"{key}.svg", root / f"{key}.png"
    hit = svg_path.exists() and png_path.exists()
    if not hit:
        stem = f"{key}.{os.getpid()}.{uuid.uuid4().hex}"  # unique per render: concurrent same-key renders never collide
        page, shot = root / "work" / f"{stem}.html", root / "work" / f"{stem}.png"
        _write_atomic(page, _page(spec).encode("utf-8"))
        try:
            uri = page.as_uri()
            dom = _chromium(["--dump-dom", uri]).stdout.decode("utf-8", "replace")
            match = SVG_RE.search(dom)
            if not match:
                raise ChartOmitted("the chart did not draw")
            _chromium(["--force-device-scale-factor=2", f"--window-size={spec['width']},{spec['height']}",
                       f"--screenshot={shot}", uri])
            if not shot.exists() or shot.stat().st_size == 0:
                raise ChartOmitted("the chart image is empty")
            _write_atomic(png_path, shot.read_bytes())
            _write_atomic(svg_path, match.group(0).encode("utf-8"))
        finally:
            shot.unlink(missing_ok=True)
            page.unlink(missing_ok=True)
    image = ChartImage(kind=spec["kind"], svg=svg_path.read_text(encoding="utf-8"), png_path=png_path, title=spec["title"],
                       caption=spec["caption"], alt=spec["alt"])
    LOGGER.info("charts.render kind=%s cache=%s ms=%d", spec["kind"], "hit" if hit else "miss", round((time.perf_counter() - started) * 1000))
    return image
