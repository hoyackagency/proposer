"""Draw a chart spec with vendored D3 in headless Chromium: SVG via --dump-dom, PNG via --screenshot (WS4)."""

import hashlib
import html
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
from app.services.charts.data import SOURCE, ChartOmitted, _short
from app.services.identity import current_identity, export_name
from app.services.design_tokens import chart_theme, font_face_css

LOGGER = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parents[2] / "charts_static"
STATIC_VERSION = (STATIC / "VERSION").read_text(encoding="utf-8").split()[2]
# Wrapper changes affect measured SVG geometry even when the kind scripts stay the same.
RENDER_VERSION = "font-ready-1"
SCRIPTS = ("d3.min.js", "common.js", "catalog.js")
TIMEOUT = 20
SVG_RE = re.compile(r"<svg[\s\S]*?</svg>")
TITLE_MAX_CHARS, TITLE_LINE_PX = 90, 15   # a 13 px bold title fits about 90 characters (recon charts.md §4.7)
CACHE_MAX_ENTRIES, CACHE_MAX_AGE_DAYS = 2000, 30


@dataclass(frozen=True)
class ChartImage:
    kind: str
    svg: str
    png_path: Path
    title: str
    caption: str
    alt: str
    width: int | None = None
    height: int | None = None


def cache_dir() -> Path:
    return Path(get_settings().client_assets_dir) / "charts"


def find_chromium() -> str | None:
    """Same lookup order as document_service._render_html_to_pdf."""
    return shutil.which("chromium") or shutil.which("google-chrome") or shutil.which("chromium-browser")


def _title_lines(title: str) -> list[str]:
    """One line when the title fits, else two: break at the last space at or before the limit (a hard cut when there is none); a
    second line over the limit is cut with an ellipsis. Never a third line."""
    if len(title) <= TITLE_MAX_CHARS:
        return [title]
    cut = title.rfind(" ", 0, TITLE_MAX_CHARS + 1)
    cut = cut if cut > 0 else TITLE_MAX_CHARS
    first, rest = title[:cut].rstrip(), title[cut:].strip()
    return [first, _short(rest, TITLE_MAX_CHARS)]


def _prepare(spec: dict) -> dict:
    """A copy of the spec with its title wrapped and the height grown by the extra title line (the key and the page see this one)."""
    if spec.get("source") == SOURCE:
        provider = export_name(current_identity()) or "Proposal"
        spec = {**spec, "source": f"{provider} estimate"}
    lines = _title_lines(spec["title"])
    return {**spec, "title_lines": lines, "height": spec["height"] + TITLE_LINE_PX * (len(lines) - 1)}


def _touch(*paths: Path) -> None:
    for path in paths:
        try:
            os.utime(path)
        except OSError:
            pass


def _evict(root: Path, *, now: float | None = None) -> int:
    """Bound the cache: drop the pairs unused for CACHE_MAX_AGE_DAYS, then the oldest beyond CACHE_MAX_ENTRIES (the work/ directory is
    left alone). Returns how many pairs went; filesystem errors are ignored."""
    now = time.time() if now is None else now
    pairs: dict[str, list[Path]] = {}
    for path in (*root.glob("*.svg"), *root.glob("*.png")):
        pairs.setdefault(path.stem, []).append(path)
    aged = []
    for files in pairs.values():
        try:
            aged.append((max(f.stat().st_mtime for f in files), files))
        except OSError:
            continue
    aged.sort(key=lambda entry: entry[0])   # oldest first
    expired = [entry for entry in aged if now - entry[0] > CACHE_MAX_AGE_DAYS * 86400]
    fresh = aged[len(expired):]
    doomed = expired + fresh[:max(0, len(fresh) - CACHE_MAX_ENTRIES)]
    for _, files in doomed:
        for f in files:
            f.unlink(missing_ok=True)
    return len(doomed)


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def _key(spec: dict) -> str:
    blob = (json.dumps(spec, sort_keys=True, separators=(",", ":")) + STATIC_VERSION + RENDER_VERSION
            + _read("common.js") + _read("catalog.js") + _read(f"{spec['kind']}.js") + _read("chart.css")
            + json.dumps(chart_theme(), sort_keys=True))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _page(spec: dict) -> str:
    js = "\n".join(_read(name) for name in (*SCRIPTS, f"{spec['kind']}.js"))
    data = json.dumps(spec).replace("<", "\\u003c")  # no </script> or <!-- can survive in the spec
    theme = json.dumps(chart_theme()).replace("<", "\\u003c")
    # @font-face declarations alone do not load a font. Fit/axis code must measure the
    # same regular/bold faces that the PNG and the exported inline SVG will display.
    draw = ("(async () => { const font = window.CHART_THEME.font; "
            "await Promise.all([document.fonts.load('400 10px ' + font), "
            "document.fonts.load('700 13px ' + font)]); await document.fonts.ready;\n"
            + js + "\n})();")
    return (f"<!doctype html><html><head><meta charset='utf-8'><style>{font_face_css('data')}{_read('chart.css')}</style></head>"
            f"<body><div id='chart'></div><script>window.CHART_THEME={theme};</script><script>window.CHART_SPEC={data};</script><script>{draw}</script></body></html>")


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


def _with_alt(svg: str, alt: str) -> str:
    return svg.replace("<svg", f'<svg role="img" aria-label="{html.escape(alt, quote=True)}"', 1)


def _render(spec: dict, cache_dir: Path | None) -> ChartImage:
    # Absolute paths throughout: snap Chromium cannot read /tmp and resolves a relative --screenshot against its own cwd.
    spec = _prepare(spec)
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
            if 'data-ready="1"' not in dom:   # a script that threw part way leaves a half chart: never ship or cache it
                raise ChartOmitted("the chart did not finish drawing")
            _chromium(["--force-device-scale-factor=2", f"--window-size={spec['width']},{spec['height']}",
                       f"--screenshot={shot}", uri])
            if not shot.exists() or shot.stat().st_size == 0:
                raise ChartOmitted("the chart image is empty")
            _write_atomic(png_path, shot.read_bytes())
            _write_atomic(svg_path, match.group(0).encode("utf-8"))
        finally:
            shot.unlink(missing_ok=True)
            page.unlink(missing_ok=True)
        _evict(root)
    else:
        _touch(svg_path, png_path)   # age means "unused for 30 days"
    image = ChartImage(kind=spec["kind"], svg=_with_alt(svg_path.read_text(encoding="utf-8"), spec["alt"] or spec["title"]), png_path=png_path, title=spec["title"],
                       caption=spec["caption"], alt=spec["alt"], width=spec["width"], height=spec["height"])
    LOGGER.info("charts.render kind=%s cache=%s ms=%d", spec["kind"], "hit" if hit else "miss", round((time.perf_counter() - started) * 1000))
    return image
