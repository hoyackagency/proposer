"""Render one proposal to PDF, DOCX and the preview HTML for a visual check, without the UI (dev-only, WS13).

    python backend/scripts/render_samples.py <proposal_id> --out <dir> [--pdf] [--docx] [--preview] [--raster]
                                             [--layout-report] [--layout on|off]

No format flag means all three. Every export is a dry run (persist=False): no GeneratedDocument row is written, and the
session is opened read-only on Postgres (default_transaction_read_only), so nothing can reach the database. The files go
to --out (GENERATED_DOCUMENTS_DIR is pointed there). --raster writes one PNG per PDF page with pypdfium2 when it is
importable. --layout-report writes the PDF's layout report to <out>/layout.json and summarises it on stderr (a Gov export
carries none). --layout off renders the PDF without the layout pass's repairs, one measured render and the final one; the
report still lists every page's fill and every hole. Settings come from the environment as for the app: DATABASE_URL, and
CLIENT_ASSETS_DIR for the visuals and the chart cache (the chart cache is written to, so point it at a copy when the folder
belongs to a running system).
Snap Chromium reads only files under the home directory: keep --out and CLIENT_ASSETS_DIR there, not in /tmp.
The MSA templates and the Hoyack logos are git-ignored, so a worktree has neither: pass --docs and --logos with the
main checkout's docs/ and assets/ (the container mounts them at /docs and /assets).
"""

from __future__ import annotations

import argparse
import json
import os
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


def _layout_summary(layout: dict) -> str:
    """Two lines for stderr: the kit state and the counts, then the pages the pass left under 75% full."""
    left = layout.get("left", [])
    pages = ", ".join(f"p{page['page']} {round(page['fill'] * 100)}%" for page in left)
    return (f"layout: kit {layout.get('kit_state')}, {layout.get('renders')} renders, {len(layout.get('pages', []))} pages, "
            f"{len(layout.get('repairs', []))} repairs\nlayout: {len(left)} pages left under 75%" + (f": {pages}" if pages else ""))


def _summary(record) -> str:
    report = json.loads(record.check_report_json or "{}")
    findings = report.get("findings", [])
    return f"{len(findings)} check findings" + (": " + ", ".join(f"{f.get('id')} ({f.get('severity')})" for f in findings) if findings else "")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("proposal_id", type=UUID)
    parser.add_argument("--out", required=True, type=Path, help="folder for the files (created)")
    parser.add_argument("--pdf", action="store_true")
    parser.add_argument("--docx", action="store_true")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--raster", action="store_true", help="one PNG per PDF page (needs --pdf and pypdfium2)")
    parser.add_argument("--layout-report", action="store_true", help="write the PDF's layout report to <out>/layout.json (needs --pdf)")
    parser.add_argument("--layout", choices=("on", "off"), default="on",
                        help="off: the PDF is rendered once measured and once final, with no repairs (the before of a before/after)")
    parser.add_argument("--scale", type=float, default=1.5, help="raster scale; 1.0 is 72 dpi")
    parser.add_argument("--docs", type=Path, help="folder with the MSA templates (default: <repo>/docs)")
    parser.add_argument("--logos", type=Path, help="folder with logo-light.png and logo-dark.png (default: <repo>/assets)")
    args = parser.parse_args(argv)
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
    from app.services import document_service, msa_template_service
    from app.services.layout.holes import LIMITS

    if args.docs:
        msa_template_service.DOCS_DIR = args.docs.resolve()
    if args.logos:
        document_service.LOGO_PATH = args.logos.resolve() / "logo-light.png"

    url = get_settings().database_url
    connect_args = {"options": "-c default_transaction_read_only=on"} if make_url(url).get_backend_name() == "postgresql" else {}
    engine = make_engine(url, connect_args=connect_args)
    written: list[Path] = []
    with Session(engine) as session:
        if args.pdf:
            limits = replace(LIMITS, max_renders=2) if args.layout == "off" else LIMITS
            record = document_service.generate_pdf(session, args.proposal_id, output_dir=out, persist=False, limits=limits)
            pdf = out / record.storage_key
            written.append(pdf)
            print(f"pdf: {_summary(record)}", file=sys.stderr)
            if args.layout_report:
                layout = json.loads(record.check_report_json or "{}").get("layout")
                if layout is None:
                    print("layout: this export carries no layout report", file=sys.stderr)
                else:
                    target = out / "layout.json"
                    target.write_text(json.dumps(layout, indent=2), encoding="utf-8")
                    written.append(target)
                    print(_layout_summary(layout), file=sys.stderr)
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
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
