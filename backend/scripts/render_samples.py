"""Render one proposal to PDF, DOCX and the preview HTML for a visual check, without the UI (dev-only, WS13).

    python backend/scripts/render_samples.py <proposal_id> --out <dir> [--pdf] [--docx] [--preview] [--raster]
                                             [--break-rules on|off] [--layout on|off] [--layout-report] [--chart-specs]

No format flag means all three. Every export is a dry run (persist=False): no GeneratedDocument row is written, and the
session is opened read-only on Postgres (default_transaction_read_only), so nothing can reach the database. The files go
to --out (GENERATED_DOCUMENTS_DIR is pointed there). --raster writes one PNG per PDF page with pypdfium2 when it is
importable. --layout-report (implies --pdf) writes the PDF's layout report to <out>/layout.json and prints it on stderr
(kit state, renders, every page's fill, the repairs and the pages left; a Gov export, or --layout off, carries none and says
so). --break-rules off drops the keep rules (the CSS of design_tokens.break_rules_css) from the print stylesheet and --layout
off turns the layout pass off (document_service.LAYOUT_PASS_ENABLED: today's two renders, no sentinels, no repairs); both
default on. The "before" of a before/after render is --break-rules off --layout off. The API never turns either off.
--chart-specs records only the final kept print render specs to chart_specs.json. --print-html preserves that exact HTML.
Preview and discarded render specs are excluded; inline SVG proof does not certify PNG labels.
Settings come from the environment as for the app: DATABASE_URL, and
CLIENT_ASSETS_DIR for the visuals and the chart cache (the chart cache is written to, so point it at a copy when the folder
belongs to a running system).
Snap Chromium reads only files under the home directory: keep --out and CLIENT_ASSETS_DIR there, not in /tmp.
The MSA templates and the Hoyack logos are git-ignored, so a worktree has neither: pass --docs and --logos with the
main checkout's docs/ and assets/ (the container mounts them at /docs and /assets).
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from uuid import UUID

BACKEND = Path(__file__).resolve().parents[1]


def _rasterise(pdf: Path, scale: float) -> list[Path]:
    try:
        import pypdfium2
    except ImportError:
        print("pypdfium2 is not importable; no rasters written", file=sys.stderr)
        return []
    document = pypdfium2.PdfDocument(str(pdf))
    written = []
    try:
        for index in range(len(document)):
            target = pdf.with_name(f"{pdf.stem}-p{index + 1:02d}.png")
            document[index].render(scale=scale).to_pil().save(target)
            written.append(target)
    finally:
        document.close()
    return written


def _layout_report(record) -> dict | None:
    return json.loads(record.check_report_json or "{}").get("layout")


def _print_layout(report: dict | None) -> None:
    if report is None:
        print("layout: none (layout pass off, or a Gov export)", file=sys.stderr)
        return
    print(f"layout: kit_state={report['kit_state']} renders={report['renders']} pages={len(report['pages'])} "
          f"repairs={len(report['repairs'])} left={len(report['left'])} kinds={','.join(report['kinds_used']) or '-'}", file=sys.stderr)
    for p in report["pages"]:
        print(f"  page {p['page']:>2} fill {p['fill']:.2f}  {' / '.join(p['sections']) or '-'}", file=sys.stderr)
    for r in report["repairs"]:
        print(f"  repair p{r['page']} {r['section']} {r['rung']}: {r['detail']}", file=sys.stderr)
    for left in report["left"]:
        print(f"  left   p{left['page']} fill {left['fill']:.2f}: {left['reason']}", file=sys.stderr)
    for w in report["wording"]:
        print(f"  wording {w['rung']} {w['section']}: {w['text']}", file=sys.stderr)


def _summary(record) -> str:
    report = json.loads(record.check_report_json or "{}")
    findings = report.get("findings", [])
    return f"{len(findings)} check findings" + (": " + ", ".join(f"{f.get('id')} ({f.get('severity')})" for f in findings) if findings else "")


class PrintCapture:
    """Attach capture-local IDs to rendered SVGs; retain only IDs in the final kept print HTML."""

    def __init__(self, out: Path):
        self.out = out
        self.specs: dict[str, dict] = {}
        self.captured = False

    def render(self, renderer, spec, *args, **kwargs):
        key = str(len(self.specs))
        self.specs[key] = copy.deepcopy(spec)
        image = renderer(spec, *args, **kwargs)
        return replace(image, svg=image.svg.replace("<svg", f'<svg data-proof-chart="{key}"', 1))

    def keep(self, html: str):
        keys = list(dict.fromkeys(re.findall(r'data-proof-chart="(\d+)"', html)))
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "kept-print.html").write_text(html, encoding="utf-8")
        (self.out / "chart_specs.json").write_text(json.dumps([self.specs[key] for key in keys], indent=2), encoding="utf-8")
        self.captured = True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("proposal_id", type=UUID)
    parser.add_argument("--out", required=True, type=Path, help="folder for the files (created)")
    parser.add_argument("--pdf", action="store_true")
    parser.add_argument("--docx", action="store_true")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--raster", action="store_true", help="one PNG per PDF page (needs --pdf and pypdfium2)")
    parser.add_argument("--print-html", action="store_true", help="preserve final kept print HTML (implies --pdf and --chart-specs)")
    parser.add_argument("--chart-specs", action="store_true", help="write kept print chart specs and HTML for rc3_scan.label_cuts (implies --pdf)")
    parser.add_argument("--layout-report", action="store_true", help="print the PDF's layout report and write <out>/layout.json (implies --pdf)")
    parser.add_argument("--layout", choices=("on", "off"), default="on", help="off: no layout pass, today's two renders (document_service.LAYOUT_PASS_ENABLED)")
    parser.add_argument("--break-rules", choices=("on", "off"), default="on", help="off: no keep rules in the print CSS (design_tokens.BREAK_RULES_ENABLED)")
    parser.add_argument("--scale", type=float, default=1.5, help="raster scale; 1.0 is 72 dpi")
    parser.add_argument("--docs", type=Path, help="folder with the MSA templates (default: <repo>/docs)")
    parser.add_argument("--logos", type=Path, help="folder with logo-light.png and logo-dark.png (default: <repo>/assets)")
    args = parser.parse_args(argv)
    if args.print_html:
        args.chart_specs = True
    if args.chart_specs:
        args.pdf = True
    if args.layout_report:
        args.pdf = True
    if not (args.pdf or args.docx or args.preview):
        args.pdf = args.docx = args.preview = True
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    os.environ["GENERATED_DOCUMENTS_DIR"] = str(out)  # before the app reads its settings

    sys.path.insert(0, str(BACKEND))
    from sqlalchemy.engine import make_url
    from sqlmodel import Session

    from app.core.config import get_settings
    from app.core.db import make_engine
    from app.services import design_tokens, document_service, msa_template_service

    design_tokens.BREAK_RULES_ENABLED = args.break_rules == "on"
    document_service.LAYOUT_PASS_ENABLED = args.layout == "on"
    if args.docs:
        msa_template_service.DOCS_DIR = args.docs.resolve()
    if args.logos:
        document_service.LOGO_PATH = args.logos.resolve() / "logo-light.png"

    url = get_settings().database_url
    connect_args = {"options": "-c default_transaction_read_only=on"} if make_url(url).get_backend_name() == "postgresql" else {}
    engine = make_engine(url, connect_args=connect_args)
    written: list[Path] = []
    from app.services.charts import render as chart_render

    capture = PrintCapture(out)
    original = chart_render.render_chart

    def record_chart(spec, *a, **kw):
        return capture.render(original, spec, *a, **kw)

    if args.chart_specs:
        chart_render.render_chart = record_chart
    try:
        with Session(engine) as session:
            if args.pdf:
                record = document_service.generate_pdf(session, args.proposal_id, output_dir=out, persist=False, **({"capture_print": capture.keep} if args.chart_specs else {}))
                if args.chart_specs and not capture.captured:
                    raise RuntimeError("Missing required kept print HTML capture")
                pdf = out / record.storage_key
                written.append(pdf)
                print(f"pdf: {_summary(record)}", file=sys.stderr)
                if args.layout_report:
                    layout = _layout_report(record)
                    _print_layout(layout)
                    if layout is not None:
                        target = out / "layout.json"
                        target.write_text(json.dumps(layout, indent=2), encoding="utf-8")
                        written.append(target)
                if args.raster:
                    written += _rasterise(pdf, args.scale)
            if args.docx:
                record = document_service.generate_docx(session, args.proposal_id, output_dir=out, persist=False)
                written.append(out / record.storage_key)
                print(f"docx: {_summary(record)}", file=sys.stderr)
            if args.preview:
                html = document_service.render_preview_html(session, args.proposal_id)
                target = out / f"{args.proposal_id}-preview.html"
                target.write_text(html, encoding="utf-8")
                written.append(target)
            session.rollback()
    finally:
        if args.chart_specs:
            chart_render.render_chart = original
    if args.chart_specs:
        written += [out / "chart_specs.json", out / "kept-print.html"]
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
