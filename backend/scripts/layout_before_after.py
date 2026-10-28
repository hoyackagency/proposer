"""Before/after render of the twelve round-2 proposals with the layout gate (dev-only, no model call; spec §5.10, A8).

    python backend/scripts/layout_before_after.py [--results <results.json>] [--out <dir>] [--report <path>] [--only ID ...]
                                                  [--docs <dir>] [--logos <dir>]
    python backend/scripts/layout_before_after.py --set rc3 --before-tree PATH [--budget ID=AMOUNT]

With --before-tree, "before" runs that checkout's render_samples.py with its defaults.
--set rc3 selects the 14 distinct stored proof IDs; --budget ID=AMOUNT adds per-bid figure scans.
Without --before-tree, each proposal is exported twice against DATABASE_URL (read-only): "before" with
`--break-rules off --layout off` (main with the pictures off: no keep rules, today's two renders) and "after" with the
defaults (the branch, no kit unless the proposal has one). The page metrics are read from both PDFs with pypdf: pages,
orphan headings, split rows (a text-layer proxy), one-line pages and holes by class. The after render's layout report, when it
has one (a Gov export carries none), is the table's last column. The report goes to docs/ops/2026-10-26-layout-before-after.md
(git-ignored: written, never committed); exit 1 when the gate fails.

Run it from a worktree with the main checkout's absolute paths for --results, --report, --docs and --logos; keep --out and
CLIENT_ASSETS_DIR under $HOME (the host's snap Chromium cannot see /tmp)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
sys.path.insert(0, str(BACKEND))

from pypdf import PdfReader  # noqa: E402

from scripts import rc3_scan  # noqa: E402

from app.services.design_tokens import TYPE  # noqa: E402
from app.services.layout.holes import classify  # noqa: E402
from app.services.layout.measure import PAGE_BODY_BOTTOM_IN, PAGE_BODY_TOP_IN, measure_pdf, y_from_top_in  # noqa: E402

# The twelve round-2 proposals: run_round2.PASS_IDS + NEW_IDS (run_round2.py lives under the git-ignored docs/, not importable here).
ROUND2_IDS = ("01-permitting-portal", "02-county-data-warehouse", "11-city-cloud-migration", "12-parcelmind-observability",
              "13-harbor-pine-field-app", "14-kestrel-customer-portal", "15-brightwater-ledger-takeover", "16-silverline-quoting-portal",
              "17-nimbus-habit-rescue", "18-tanager-crew-tool-audit", "19-meridian-rowe-ai-coaching", "20-alder-peak-ai-governance")
R0_IDS = ("12-parcelmind-observability-r3", "17-nimbus-habit-rescue-r3", "20-alder-peak-ai-governance-r3",
          "21-coldstream-cold-chain-rollout", "22-saltmarsh-hotels-direct-booking", "23-larkfield-archive-migration",
          "24-ironbridge-rental-digital-roadmap", "25-spokehouse-inventory-sync", "lmi-v2-layout",
          "07-crm-migration-rerun", "08-voice-audit-rerun", "09-territory-map-rerun", "10-app-fixes-rerun",
          "16-silverline-quoting-portal")
HEADING_PT, BOLD_HEADING_PT, TABLE_PT, COLUMN_X_IN = 13.0, 11.0, TYPE["table"].size_pt + 0.5, 1.5
_PT_PER_IN = 72.0
_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_LINE_IN = 0.05  # runs whose baselines round to the same 0.05 in belong to one line
CLASSES = ("small", "medium", "large")


@dataclass(frozen=True)
class Run:
    x: float  # inches from the left edge
    y: float  # inches from the top edge
    size: float  # effective size in points
    font: str
    text: str


@dataclass
class Metrics:
    pages: int
    orphan_headings: list[tuple[int, str]]
    one_line_pages: list[int]
    split_rows: list[tuple[int, int]]
    holes: dict[str, int]


@dataclass
class Row:
    id: str
    proposal_id: str
    before: Metrics
    after: Metrics
    report: dict | None
    scan: dict[str, int] | None = None
    cuts: list[str] = field(default_factory=list)


def is_heading(run: Run) -> bool:
    """An h1 / h2 (26 / 15 pt), or an h3 (11.5 pt bold) against the 10.5 pt body."""
    return run.size >= HEADING_PT or (run.size >= BOLD_HEADING_PT and "Bold" in run.font)


def is_cell_continuation(line: list[Run]) -> bool:
    """A wrapped table-cell line: starts in a later column, in table-size type."""
    return line[0].x >= COLUMN_X_IN and line[0].size <= TABLE_PT and not is_heading(line[0])


def is_table_line(line: list[Run]) -> bool:
    return len(line) >= 2 or is_cell_continuation(line)


def is_table_header_line(line: list[Run]) -> bool:
    """Every run bold at table size or smaller: the header row both CSS paths repeat on the next page (ruling P48)."""
    return all("Bold" in run.font and run.size <= TABLE_PT for run in line)


def _page_runs(page) -> list[Run]:
    """The body-band text runs of one page with their position composed from cm and tm exactly as layout.measure does
    (Chromium: cm = [0.75 0 0 -0.75 x0 y0], tm = [1 0 0 1 x y]; ruling P47): blank and identity-tm runs are left out."""
    height = float(page.mediabox.height)
    runs: list[Run] = []

    def visit(text, cm, tm, font_dict, font_size) -> None:
        if not text.strip() or tuple(tm) == _IDENTITY:
            return
        y_in = y_from_top_in(height, cm, tm)
        if not PAGE_BODY_TOP_IN <= y_in <= PAGE_BODY_BOTTOM_IN:
            return
        x_in = (tm[4] * cm[0] + tm[5] * cm[2] + cm[4]) / _PT_PER_IN
        size = font_size * abs(tm[0] * cm[0]) or font_size
        font = str((font_dict or {}).get("/BaseFont", ""))
        runs.append(Run(x_in, y_in, size, font, text.strip()))

    page.extract_text(visitor_text=visit)
    return runs


def _lines(runs: list[Run]) -> list[list[Run]]:
    """The runs grouped into lines, top to bottom, each left to right."""
    grouped: dict[int, list[Run]] = {}
    for run in runs:
        grouped.setdefault(round(run.y / _LINE_IN), []).append(run)
    return [sorted(grouped[key], key=lambda r: r.x) for key in sorted(grouped)]


def page_metrics(pdf: Path) -> Metrics:
    """Pages, orphan headings, one-line pages, split rows and holes of one PDF; page 1 (the cover) is skipped by every metric."""
    reader = PdfReader(str(pdf))
    page_lines = {number: _lines(_page_runs(page)) for number, page in enumerate(reader.pages, start=1)}
    orphans: list[tuple[int, str]] = []
    one_line: list[int] = []
    splits: list[tuple[int, int]] = []
    for number in range(2, len(reader.pages) + 1):
        lines = page_lines[number]
        if not lines:
            continue
        if all(is_heading(run) for run in lines[-1]):  # nothing of the section follows its heading on the page
            orphans.append((number, " ".join(run.text for run in lines[-1])))
        if len(lines) == 1:
            one_line.append(number)
        if number < len(reader.pages) and is_table_line(lines[-1]):
            following = list(page_lines[number + 1])
            while following and is_table_header_line(following[0]):
                following.pop(0)
            if following and is_cell_continuation(following[0]):
                splits.append((number, number + 1))
    holes = {name: 0 for name in CLASSES}
    for page in measure_pdf(pdf, {}).pages[1:]:
        cls = classify(1 - page.fill)
        if cls:
            holes[cls] += 1
    return Metrics(len(reader.pages), orphans, one_line, splits, holes)


def gate(rows: list[Row]) -> list[str]:
    """One line per failure of the §5.10 gate on the after render; holes are reported, never gated. Split rows fail only when
    the after render has more than the before (under tr break-avoid a row taller than a page body still splits: design A2)."""
    failures: list[str] = []
    for row in rows:
        after = row.after
        if after.orphan_headings:
            failures.append(f"{row.id}: {len(after.orphan_headings)} orphan heading(s) after "
                            f"({', '.join(f'p{p} {t}' for p, t in after.orphan_headings)})")
        if len(after.split_rows) > len(row.before.split_rows):
            failures.append(f"{row.id}: {len(after.split_rows)} split row(s) after ({', '.join(f'p{a}→{b}' for a, b in after.split_rows)})")
        if after.one_line_pages:
            failures.append(f"{row.id}: {len(after.one_line_pages)} one-line page(s) after ({', '.join(f'p{p}' for p in after.one_line_pages)})")
        if row.report is not None and len(row.report["pages"]) != after.pages:
            failures.append(f"{row.id}: {len(row.report['pages'])} of {after.pages} pages measured by the layout report")
        for key in rc3_scan.ZERO_KEYS:
            if (n := (row.scan or {}).get(key, 0)) > 0:
                failures.append(f"{row.id}: {n} × {key!r} after")
        if row.cuts:
            failures.append(f"{row.id}: {len(row.cuts)} chart label cut(s) after ({'; '.join(row.cuts[:3])})")
    return failures


def _holes(metrics: Metrics) -> str:
    return "/".join(str(metrics.holes[name]) for name in CLASSES)


def _layout_cell(report: dict | None) -> str:
    if report is None:
        return "—"
    repairs = len(report["repairs"])
    return f"{report['kit_state']}, {report['renders']} renders, {repairs} repair{'' if repairs == 1 else 's'}, {len(report['left'])} left"


def render_report(rows: list[Row], *, commit: str, when: str, before_tree: str | None = None, set_name: str = "round2") -> str:
    failures = gate(rows)
    title = "rc.3 proof set" if set_name == "rc3" else "the twelve round-2 proposals"
    before = (f"- **before** = `{before_tree}` with that checkout's defaults." if before_tree else
              "- **before** = `render_samples.py --break-rules off --layout off`: main with the pictures off (no keep rules, today's two renders).")
    out = [f"# Layout before/after: {title}", "", f"Commit {commit}, run {when}. No model call.", "",
           before,
           "- **after** = the branch's defaults, using a stored kit when present. "
           "A Gov export gets the break rules only, so it has no layout report (—).",
           "- Metrics are read from the PDFs' text layer with pypdf; the cover is skipped. Split rows are a text-layer proxy.", "",
           "| id | pages | orphan headings | split rows | one-line pages | holes S/M/L | layout report |",
           "|---|---|---|---|---|---|---|"]
    for row in rows:
        b, a = row.before, row.after
        out.append(f"| {row.id} | {b.pages} → {a.pages} | {len(b.orphan_headings)} → {len(a.orphan_headings)} "
                   f"| {len(b.split_rows)} → {len(a.split_rows)} | {len(b.one_line_pages)} → {len(a.one_line_pages)} "
                   f"| {_holes(b)} → {_holes(a)} | {_layout_cell(row.report)} |")
    out += ["", f"Gate: {'FAIL' if failures else 'PASS'}"] + [f"- {line}" for line in failures]
    out += ["", "## Left pages (after)", ""]
    out += [f"- {row.id} p{left['page']} fill {left['fill']:.2f}: {left['reason']}" for row in rows if row.report for left in row.report["left"]] or ["- none"]
    out += ["", "## Split rows (after)", "", "Pairs of pages where a table row appears to continue on the next page; a row taller than a page body is "
            "exempt (design A2), the owner confirms each.", ""]
    out += [f"- {row.id} p{a}→{b}" for row in rows for a, b in row.after.split_rows] or ["- none"]
    out += ["", "## New holes", ""]
    new = []
    for row in rows:
        for name in CLASSES:
            if row.after.holes[name] > row.before.holes[name]:
                reasons = "; ".join(f"p{left['page']} {left['reason']}" for left in row.report["left"]) if row.report else "no layout report"
                new.append(f"- {row.id} {name}: {row.before.holes[name]} → {row.after.holes[name]} ({reasons})")
    out += new or ["- none"]
    out += ["", "## Scans (after)", ""]
    out += [f"- {row.id}: " + (", ".join(f"{key}={n}" for key, n in row.scan.items() if n) or "none")
            for row in rows if row.scan is not None] or ["- none"]
    out += ["", "## Label cuts (after)", "",
            "Inline SVG text only. PNG chart labels require the separate PDF/image visual read; zero cuts cannot certify raster labels.", ""]
    out += [f"- {row.id}: {cut}" for row in rows for cut in row.cuts] or ["- none"]
    return "\n".join(out) + "\n"


def _render(proposal_id: str, target: Path, mode: str, log: Path, docs: Path | None, logos: Path | None, before_tree: Path | None = None) -> tuple[Path, dict | None]:
    tree = before_tree if mode == "before" and before_tree else REPO
    command = [sys.executable, str(tree / "backend" / "scripts" / "render_samples.py"), proposal_id, "--out", str(target), "--pdf", "--layout-report"]
    if mode == "after":
        command += ["--print-html", "--chart-specs"]
    if mode == "before" and before_tree is None:
        command += ["--break-rules", "off", "--layout", "off"]
    if docs:
        command += ["--docs", str(docs)]
    if logos:
        command += ["--logos", str(logos)]
    done = subprocess.run(command, capture_output=True, text=True, cwd=tree)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(f"render {target.parent.name} {mode}: exit {done.returncode}\n{done.stderr}\n")
    if done.returncode != 0:
        raise RuntimeError(f"render {target.parent.name} {mode} failed (exit {done.returncode}): {done.stderr.strip().splitlines()[-1:]}")
    pdf = next(Path(line) for line in done.stdout.splitlines() if line.endswith(".pdf"))
    layout = target / "layout.json"
    return pdf, (json.loads(layout.read_text(encoding="utf-8")) if layout.exists() else None)


def kept_label_cuts(directory: Path) -> list[str]:
    html, specs = directory / "kept-print.html", directory / "chart_specs.json"
    if not html.is_file() or not specs.is_file():
        raise RuntimeError(f"Missing required kept print HTML/spec artifacts in {directory}")
    return rc3_scan.label_cuts(html.read_text(encoding="utf-8"), json.loads(specs.read_text(encoding="utf-8")))


def revision() -> str:
    try:
        result = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except OSError:
        pass
    return "unavailable (git or checkout metadata missing)"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--set", choices=("round2", "rc3"), default="round2")
    parser.add_argument("--before-tree", type=Path, help="render before with defaults from this checkout")
    parser.add_argument("--budget", action="append", default=[], metavar="ID=AMOUNT", help="budget figure to count for a pool id (repeatable)")
    parser.add_argument("--results", type=Path, default=REPO / "docs" / "ws16-test-pool" / "results.json")
    parser.add_argument("--out", type=Path, default=Path.home() / "layout-before-after")
    parser.add_argument("--report", type=Path, default=REPO / "docs" / "ops" / "2026-10-26-layout-before-after.md")
    parser.add_argument("--only", nargs="+", help="proposal ids (default: the twelve)")
    parser.add_argument("--docs", type=Path, help="passed to render_samples.py")
    parser.add_argument("--logos", type=Path, help="passed to render_samples.py")
    args = parser.parse_args(argv)
    budgets: dict[str, list[float]] = {}
    for item in args.budget:
        try:
            sid, amount = item.rsplit("=", 1)
            if not sid:
                raise ValueError
            budgets.setdefault(sid, []).append(float(amount))
        except ValueError:
            parser.error("--budget must be ID=AMOUNT")
    before_tree = args.before_tree.expanduser().resolve() if args.before_tree else None
    if before_tree and not (before_tree / "backend" / "scripts" / "render_samples.py").is_file():
        parser.error("--before-tree must contain backend/scripts/render_samples.py")
    results = json.loads(args.results.read_text(encoding="utf-8"))
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    log = out / "render.log"
    rows = []
    for sid in dict.fromkeys(args.only or (R0_IDS if args.set == "rc3" else ROUND2_IDS)):
        pid = results[sid]["proposal_id"]
        before_pdf, _ = _render(pid, out / sid / "before", "before", log, args.docs, args.logos, before_tree)
        after_pdf, report = _render(pid, out / sid / "after", "after", log, args.docs, args.logos)
        cuts = kept_label_cuts(out / sid / "after")
        rows.append(Row(sid, pid[:8], page_metrics(before_pdf), page_metrics(after_pdf), report,
                        scan=rc3_scan.scan_pdf(after_pdf, budgets=budgets.get(sid, ())), cuts=cuts))
        print(f"measured {sid}", file=sys.stderr)
    commit = revision()
    markdown = render_report(rows, commit=commit, when=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
                             before_tree=str(before_tree) if before_tree else None, set_name=args.set)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(markdown, encoding="utf-8")
    print(f"wrote {args.report}")
    failures = gate(rows)
    print("\n".join(failures) if failures else "Gate: PASS")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
