"""layout_before_after.py: the page metrics on a fake PDF with text at known positions, the table and the gate."""
from pypdf import PdfWriter
from pypdf.generic import ContentStream, DictionaryObject, NameObject

from scripts import layout_before_after as lba

PT, LETTER = 72.0, (612, 792)
BODY, H2, TABLE = 10.5, 15, 9  # design_tokens.TYPE: body 10.5 pt, h2 15 pt, table 9 pt
CM = "q 0.75 0 0 -0.75 0 792 cm"  # Chromium's page transform: the text matrix is in CSS px from the page top


def fake_pdf(path, pages):
    """One page per entry; an entry lists (x_in, y_in_from_top, size_pt, bold, text) runs, or a ("cm", runs) pair whose
    runs are drawn the way Chromium draws them: under a 0.75 / -0.75 cm, the text matrix in CSS px from the page top,
    the font size in px. Each run gets its own text matrix with a translation (never the identity matrix, which the
    measure visitor ignores); in pypdf 6.11 the second and third runs of a line still arrive with an identity tm, which
    the metrics tolerate because the first run of a line carries its position."""
    writer = PdfWriter()
    for entry in pages:
        page = writer.add_blank_page(width=LETTER[0], height=LETTER[1])
        fonts = DictionaryObject()
        for name, base in (("/F1", "/Helvetica"), ("/F2", "/Helvetica-Bold")):
            fonts[NameObject(name)] = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                                        NameObject("/Subtype"): NameObject("/Type1"),
                                                        NameObject("/BaseFont"): NameObject(base)})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        drawn_under_cm = isinstance(entry, tuple) and entry[0] == "cm"
        runs = entry[1] if drawn_under_cm else entry
        ops = []
        for x, y, size, bold, text in runs:
            font = "F2" if bold else "F1"
            if drawn_under_cm:  # inches and points in, px out
                ops.append(f"{CM} BT /{font} {size / 0.75:.2f} Tf 1 0 0 1 {x * PT / 0.75:.2f} {y * PT / 0.75:.2f} Tm ({text}) Tj ET Q")
            else:
                ops.append(f"BT /{font} {size} Tf 1 0 0 1 {x * PT:.2f} {LETTER[1] - y * PT:.2f} Tm ({text}) Tj ET")
        content = ContentStream(None, writer)
        content.set_data("\n".join(ops).encode("latin-1"))
        page.replace_contents(content)
    with open(path, "wb") as handle:
        writer.write(handle)


def test_metrics_find_orphan_heading_one_line_page_split_row_and_holes(tmp_path):
    pdf = tmp_path / "x.pdf"
    fake_pdf(pdf, [
        [(0.75, 1.0, BODY, False, "Cover")],                                                   # p1 the cover: skipped
        [(0.75, 1.0, BODY, False, "Body line"), (0.75, 9.9, H2, False, "3. Issues You Face")],  # p2 a heading is lowest
        [(0.75, 1.0, BODY, False, "Issues body")],                                              # p3 one line only
        [(0.75, 8.0, TABLE, False, "M3"), (2.6, 8.0, TABLE, False, "Build the API"), (5.5, 8.0, TABLE, False, "$7,000"),
         (2.6, 8.2, TABLE, False, "and the worker, with")],                                     # p4 ends inside a row
        [(2.6, 1.0, TABLE, False, "its tests."), (0.75, 1.4, BODY, False, "Prose resumes.")],  # p5 the cell continues
    ])
    m = lba.page_metrics(pdf)
    assert m.pages == 5
    assert m.orphan_headings == [(2, "3. Issues You Face")]
    assert m.one_line_pages == [3]
    assert m.split_rows == [(4, 5)]
    assert m.holes == {"small": 0, "medium": 0, "large": 2}  # p3 and p5; p2 is 97% full, p4 79% (free 0.21 < 0.25)


def test_metrics_compose_cm_with_tm_as_chromium_draws(tmp_path):
    """A dropped cm would put every run outside the body band and the gate would pass on nothing (ruling P47)."""
    pdf = tmp_path / "chromium.pdf"
    fake_pdf(pdf, [
        ("cm", [(0.75, 1.0, BODY, False, "Cover")]),
        ("cm", [(0.75, 1.0, BODY, False, "Body line"), (0.75, 9.9, 26, False, "8 Executive Summary")]),  # a heading alone on the page's last line
        ("cm", [(0.75, 1.0, BODY, False, "Only line")]),
        ("cm", [(0.75, 1.0, BODY, False, "Body"), (0.75, 5.0, BODY, False, "More body"), (0.75, 9.0, BODY, False, "Last body line")]),
    ])
    m = lba.page_metrics(pdf)
    assert m.pages == 4
    assert m.orphan_headings == [(2, "8 Executive Summary")]
    assert m.one_line_pages == [3]
    assert m.holes == {"small": 0, "medium": 0, "large": 1}  # p3 only: p2 is 97% full, p4 is 88% full


def test_split_row_skips_the_repeated_table_header(tmp_path):
    """Both CSS paths repeat the table header on the next page: the leading all-bold table-size lines are not the continuation (P48)."""
    pdf = tmp_path / "header.pdf"
    fake_pdf(pdf, [
        [(0.75, 1.0, BODY, False, "Cover")],
        [(0.75, 1.0, BODY, False, "Body"), (0.75, 9.0, TABLE, False, "M3"), (2.6, 9.0, TABLE, False, "Build"), (2.6, 9.9, TABLE, False, "and wrap")],
        [(0.75, 1.0, TABLE, True, "Milestone"), (2.6, 1.0, TABLE, True, "Scope"), (2.6, 1.3, TABLE, False, "to finish.")],
    ])
    assert lba.page_metrics(pdf).split_rows == [(2, 3)]


def test_table_gate_and_left_pages(tmp_path):
    before = lba.Metrics(pages=28, orphan_headings=[(14, "Schedule A")], one_line_pages=[28], split_rows=[],
                         holes={"small": 2, "medium": 3, "large": 1})
    after = lba.Metrics(pages=27, orphan_headings=[], one_line_pages=[], split_rows=[],
                        holes={"small": 1, "medium": 2, "large": 2})
    report = {"kit_state": "absent", "renders": 3, "pages": [{"page": n, "fill": 0.9, "sections": []} for n in range(1, 28)],
              "repairs": [{"page": 4, "section": "Issues You Face", "rung": "move_up", "detail": "d", "kind": None}],
              "declined": [], "kinds_used": [], "wording": [],
              "left": [{"page": 9, "fill": 0.55, "reason": "medium hole; kit absent"}]}
    rows = [lba.Row("12-parcelmind-observability", "7f49bcff", before, after, report)]
    md = lba.render_report(rows, commit="abc1234", when="2026-10-26T10:00Z")
    assert ("| 12-parcelmind-observability | 28 → 27 | 1 → 0 | 0 → 0 | 1 → 0 | 2/3/1 → 1/2/2 "
            "| absent, 3 renders, 1 repair, 1 left |") in md
    assert "- 12-parcelmind-observability p9 fill 0.55: medium hole; kit absent" in md
    assert "Gate: PASS" in md and lba.gate(rows) == []

    short = {**report, "pages": report["pages"][:-1]}  # one page not measured
    failing = [lba.Row("x", "p", before, before, short)]
    assert lba.gate(failing) == ["x: 1 orphan heading(s) after (p14 Schedule A)",
                                 "x: 1 one-line page(s) after (p28)",
                                 "x: 26 of 28 pages measured by the layout report"]
    assert "Gate: FAIL" in lba.render_report(failing, commit="abc1234", when="t")


def test_gate_fails_on_split_rows_only_when_after_has_more_than_before():
    """Under tr break-avoid a row taller than a page body still splits (design A2): those are listed, not failed (P48)."""
    base = dict(pages=10, orphan_headings=[], one_line_pages=[], holes={"small": 0, "medium": 0, "large": 0})
    tall = lba.Metrics(**base, split_rows=[(4, 5)])
    none = lba.Metrics(**base, split_rows=[])
    assert lba.gate([lba.Row("a", "p", tall, tall, None)]) == []
    assert lba.gate([lba.Row("a", "p", none, tall, None)]) == ["a: 1 split row(s) after (p4→5)"]
    md = lba.render_report([lba.Row("a", "p", tall, tall, None)], commit="c", when="t")
    assert "## Split rows (after)" in md and "- a p4→5" in md and "| a | 10 → 10 | 0 → 0 | 1 → 1 | 0 → 0 | 0/0/0 → 0/0/0 | — |" in md


def test_gate_fails_on_zero_keys_and_label_cuts_after():
    base = dict(pages=10, orphan_headings=[], one_line_pages=[], split_rows=[], holes={"small": 0, "medium": 0, "large": 0})
    m = lba.Metrics(**base)
    scan = {"##########": 1, "Unknown address": 0, "orphan Schedule a meeting:": 2, "not established": 3}
    row = lba.Row("23-larkfield-archive-migration", "fb0c67a7", m, m, None, scan=scan, cuts=["'launc': cut without an ellipsis (label 'launch')"])
    assert lba.gate([row]) == ["23-larkfield-archive-migration: 1 × '##########' after",
                               "23-larkfield-archive-migration: 2 × 'orphan Schedule a meeting:' after",
                               "23-larkfield-archive-migration: 1 chart label cut(s) after ('launc': cut without an ellipsis (label 'launch'))"]
    md = lba.render_report([row], commit="c", when="t")
    assert "## Scans (after)" in md and "- 23-larkfield-archive-migration: ##########=1, orphan Schedule a meeting:=2, not established=3" in md
    assert "## Label cuts (after)" in md and "- 23-larkfield-archive-migration: 'launc'" in md
    assert lba.R0_IDS[-6:] == ("lmi-v2-layout", "07-crm-migration-rerun", "08-voice-audit-rerun", "09-territory-map-rerun",
                               "10-app-fixes-rerun", "16-silverline-quoting-portal")


def test_render_uses_before_checkout_defaults_and_after_collects_evidence(tmp_path, monkeypatch):
    from types import SimpleNamespace

    seen = []

    def run(command, **kw):
        seen.append((command, kw))
        return SimpleNamespace(returncode=0, stdout=str(tmp_path / "x.pdf") + "\n", stderr="")

    monkeypatch.setattr(lba.subprocess, "run", run)
    old = tmp_path / "old"
    lba._render("pid", tmp_path, "before", tmp_path / "log", None, None, old)
    command, kw = seen[-1]
    assert command[1] == str(old / "backend/scripts/render_samples.py") and kw["cwd"] == old
    assert "--layout" not in command and "--chart-specs" not in command
    lba._render("pid", tmp_path, "after", tmp_path / "log", None, None)
    assert "--print-html" in seen[-1][0] and "--chart-specs" in seen[-1][0]
    lba._render("pid", tmp_path, "before", tmp_path / "log", None, None)
    assert seen[-1][0][-4:] == ["--break-rules", "off", "--layout", "off"]


def test_rc3_report_describes_actual_before_tree():
    md = lba.render_report([], commit="abc", when="now", before_tree="/old", set_name="rc3")
    assert "# Layout before/after: rc.3 proof set" in md
    assert "`/old` with that checkout's defaults" in md
    assert "main with the pictures off" not in md and "stored proposals have none" not in md


def test_main_deduplicates_ids_scans_pdf_budget_and_inline_labels(tmp_path, monkeypatch):
    import json

    pid = "0f1e2d3c-4b5a-4978-8d6e-5f4a3b2c1d0e"
    results, report = tmp_path / "results.json", tmp_path / "report.md"
    results.write_text(json.dumps({"bid": {"proposal_id": pid}}))
    renders = []

    def render(proposal_id, target, mode, log, docs, logos, before_tree=None):
        renders.append((mode, before_tree))
        target.mkdir(parents=True)
        pdf = target / "x.pdf"
        fake_pdf(pdf, [[(0.75, 1.0, BODY, False, "Cover")],
                       [(0.75, 1.0, BODY, False, "Budget $55,000"), (0.75, 5.0, BODY, False, "Body")]])
        if mode == "after":
            (target / "kept-print.html").write_text('<svg><text>launc</text></svg>')
            (target / "chart_specs.json").write_text(json.dumps([{"title": "launch readiness"}]))
        return pdf, None

    monkeypatch.setattr(lba, "_render", render)
    assert lba.main(["--set", "rc3", "--only", "bid", "bid", "--results", str(results),
                     "--out", str(tmp_path / "out"), "--report", str(report), "--budget", "bid=55000"]) == 1
    assert renders == [("before", None), ("after", None)]
    md = report.read_text()
    assert "bid: budget $55,000=1" in md and "1 chart label cut(s)" in md
    assert "PNG chart labels require the separate PDF/image visual read" in md


def test_missing_kept_artifacts_fail_proof(tmp_path):
    import pytest
    with pytest.raises(RuntimeError, match="Missing required kept"):
        lba.kept_label_cuts(tmp_path)


def test_unavailable_revision_is_honest(monkeypatch):
    def absent(*args, **kwargs):
        raise FileNotFoundError("git")
    monkeypatch.setattr(lba.subprocess, "run", absent)
    assert lba.revision() == "unavailable (git or checkout metadata missing)"
