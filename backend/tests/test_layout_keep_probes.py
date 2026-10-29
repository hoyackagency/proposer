"""Chromium probes for the rc.3 keep rules (spec §3.6, §3.7): real print-to-PDF renders through the production printer, read
back with pypdf (what the export check reads). Each probe first finds, with the rule taken out, a document where the rule
matters, then checks the shipped CSS on that same document."""
import re
from pathlib import Path

import pytest
from pypdf import PdfReader

import app.services.design_tokens as dt
import app.services.document_service as docs
from app.models import Client
from app.services import engagement_binding
from app.services.engine_pricing import bind_standard
from tests.layout.test_measure import needs_chromium, pdf_dir  # noqa: F401
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

PREVIOUS_RULE = ".keep-with-previous { break-before: avoid; page-break-before: avoid; }\n"
TABLE_RULE = ".keep-with-next + table { break-before: avoid; page-break-before: avoid; }\n"
SCHEDULE_ROWS = "\n".join(f"| Row {i} | ${i},000 |" for i in range(1, 9))


def _pages(markdown: str, directory: Path, name: str) -> list[str]:
    html = docs._markdown_text_to_print_html(markdown, directory, "t")
    (directory / f"{name}.html").write_text(html, encoding="utf-8")
    docs._render_html_to_pdf(directory / f"{name}.html", directory / f"{name}.pdf")
    return [page.extract_text() or "" for page in PdfReader(str(directory / f"{name}.pdf")).pages]


def _page_of(pages: list[str], text: str) -> int:
    return next(i for i, page in enumerate(pages) if text in page)


def _clauses(n: int) -> str:
    return "# T\n\n# Master Services Agreement\n\n" + "\n\n".join(f"Clause {i} applies." for i in range(1, n + 1))


def _first_page_clauses(directory: Path) -> int:
    """How many one-line clauses the contract's first page holds."""
    pages = _pages(_clauses(120), directory, "calibrate")
    first = _page_of(pages, "Clause 1 applies.")
    return max(int(n) for n in re.findall(r"Clause (\d+) applies\.", pages[first]))


@needs_chromium
def test_approval_is_never_alone_on_its_page(pdf_dir, monkeypatch) -> None:
    approval = "\n\n## Approval\n\nClient signature: ____ Date: ____\n\nHoyack signature: ____ Date: ____\n"
    k = _first_page_clauses(pdf_dir)
    shipped = dt.KEEP_RULES_CSS
    monkeypatch.setattr(dt, "KEEP_RULES_CSS", shipped.replace(PREVIOUS_RULE, ""))
    bare = _pages(_clauses(k) + approval, pdf_dir, "bare")
    assert "Clause" not in bare[_page_of(bare, "Approval")]  # without the rule the Approval block opens a page alone
    monkeypatch.setattr(dt, "KEEP_RULES_CSS", shipped)
    kept = _pages(_clauses(k) + approval, pdf_dir, "kept")
    page = kept[_page_of(kept, "Approval")]
    assert f"Clause {k} applies." in page and page.index(f"Clause {k} applies.") < page.index("Approval")


@needs_chromium
def test_schedule_heading_lands_with_its_first_table_row(pdf_dir, monkeypatch) -> None:
    k = _first_page_clauses(pdf_dir)
    schedule = f"\n\n### Schedule A-2 — Fees\n\nThe fees below.\n\n| Item | Amount |\n| --- | ---: |\n{SCHEDULE_ROWS}\n"
    shipped = dt.KEEP_RULES_CSS
    monkeypatch.setattr(dt, "KEEP_RULES_CSS", shipped.replace(TABLE_RULE, ""))
    for n in range(k - 1, k - 12, -1):  # the heading and intro at the page foot, the table pushed whole to the next page
        bare = _pages(_clauses(n) + schedule, pdf_dir, f"bare-{n}")
        if _page_of(bare, "Schedule A-2") != _page_of(bare, "Row 1"):
            break
    else:
        raise AssertionError("no clause count put the schedule heading at a page foot")
    monkeypatch.setattr(dt, "KEEP_RULES_CSS", shipped)
    kept = _pages(_clauses(n) + schedule, pdf_dir, f"kept-{n}")
    assert _page_of(kept, "Schedule A-2") == _page_of(kept, "Row 1")


@needs_chromium
@pytest.mark.parametrize(("row_count", "intro"), [(1, False), (4, True), (40, True)])
def test_approval_keeps_complete_signatures_with_final_schedule_row(pdf_dir, row_count, intro) -> None:
    """R0 Ironbridge: a fitting table followed by Approval split off the last date.

    A whole-table keep wrapper also fails for longer schedules. Keep the actual
    final row with every signature line, without losing/repeating data or the
    schedule heading's first row. Four rows/22 clauses orphan Approval before
    this repair; 40 rows proves the table is still allowed to paginate.
    """
    clauses = "\n\n".join(
        f"Clause {i} applies. Several details explain the agreement and both parties confirm them."
        for i in range(22)
    )
    heading = "\n\n### Schedule A-1 — Deliverables\n\n"
    if intro:
        heading += "The schedule below defines the complete delivery scope.\n\n"
    table = "| Item | Scope |\n| --- | --- |\n" + "\n".join(
        f"| DELIVERABLE_{i:03d} | Evidence includes access approval, delivery records, final validation and a signed confirmation. |"
        for i in range(1, row_count + 1)
    )
    approval = ("\n\n## Approval\n\nClient signature: CLIENT_SIGN  \nDate: CLIENT_DATE  \n"
                "Hoyack signature: HOYACK_SIGN  \nDate: HOYACK_DATE\n")
    pages = _pages("# T\n\n# Master Services Agreement\n\n" + clauses + heading + table + approval,
                   pdf_dir, f"approval-tail-{row_count}-{intro}")
    first = _page_of(pages, "DELIVERABLE_001")
    last = _page_of(pages, f"DELIVERABLE_{row_count:03d}")
    assert _page_of(pages, "Schedule A-1") == first
    if intro:
        assert _page_of(pages, "The schedule below") == first
    for text in ("Approval", "CLIENT_SIGN", "CLIENT_DATE", "HOYACK_SIGN", "HOYACK_DATE"):
        assert _page_of(pages, text) == last
        assert "\n".join(pages).count(text) == 1
    assert pages[last].index(f"DELIVERABLE_{row_count:03d}") < pages[last].index("Approval")
    for i in range(1, row_count + 1):
        assert "\n".join(pages).count(f"DELIVERABLE_{i:03d}") == 1
    if row_count == 40:
        assert last > first


@needs_chromium
def test_heading_number_reads_with_a_space(standard_bound, fake_render, pdf_dir) -> None:
    s, p, base_dir = standard_bound
    client = s.get(Client, p.client_id)
    draft = engagement_binding.bind(s, p, bind_standard(s, p, docs.latest_proposal_draft(s, p.id), charts=True), charts=True)
    markdown = docs._render_markdown(p, client, [], None, draft, base_dir, visuals=None)
    body = "\n".join(_pages(markdown, pdf_dir, "doc")[2:])  # past the cover and the contents page (its rows have their own gap)
    assert re.search(r"(^|\n)3[^\S\r\n]+Issues You Face", body) and "3Issues" not in body


def test_heading_gap_accepts_pdf_spacing_but_rejects_joined_tokens():
    pattern = r"(^|\n)3[^\S\r\n]+Issues You Face"
    assert re.search(pattern, "3 Issues You Face")
    assert re.search(pattern, "3  Issues You Face")
    assert not re.search(pattern, "3Issues You Face")
    assert not re.search(pattern, "3\nIssues You Face")


@needs_chromium
def test_section_heading_ink_stays_on_its_page(pdf_dir) -> None:
    """P21-05: Teko parentheses leaked through the previous page's body clip.

    Seven forced section starts exercise Chromium's fractional page offsets,
    including the page 7 -> 8 boundary seen in Coldstream and Ironbridge.
    Read every text run: the stray glyphs have a baseline below the body band
    and would be hidden by the layout measurement's body-only filter.
    """
    css = dt.print_css(preview=False, charts=False, visuals=False, header_left="Ink probe",
                       header_right="", footer_left="", fonts=dt.font_face_css("data"))
    body = '<section class="cover"><div class="cover-band"><h1>Heading ink probe</h1></div></section>'
    for number in range(1, 8):
        details = "<br>".join(f"DETAIL_{number}_{line}: The delivery scope stays on this page." for line in range(20))
        rows = "".join(f"<tr><td>ROW_{number}_{row}</td><td>Delivery evidence.</td></tr>" for row in range(10))
        body += ('<section class="section scope density-dense"><div class="keep-with-next">'
                 + docs._h1_html(f"Scope Limitations (Phase {number})", number)
                 + f'<p>INTRO_{number}: Phase {number} covers the smallest useful version of the work.</p>'
                 + f'</div><p>{details}</p><table><tbody>{rows}</tbody></table></section>')

    def render(name, extra_css=""):
        html_path, pdf_path = pdf_dir / f"{name}.html", pdf_dir / f"{name}.pdf"
        html_path.write_text(f'<!doctype html><meta charset="utf-8"><style>{css}{extra_css}</style><body>{body}</body>',
                             encoding="utf-8")
        docs._render_html_to_pdf(html_path, pdf_path)
        return PdfReader(pdf_path)

    bare = render("heading-ink-bare", ".section h1 { padding-top: 0; padding-bottom: 3pt; }")
    assert (bare.pages[6].extract_text() or "").count("(") == 2  # the actual p7 -> p8 fragmentation defect
    reader = render("heading-ink")
    pages = [page.extract_text() or "" for page in reader.pages]
    assert len(pages) == 8
    for number, page in enumerate(pages[1:], 1):
        assert f"Scope Limitations (Phase {number})" in page
        assert f"INTRO_{number}:" in page
        assert page.count("(") == page.count(")") == 1, (number + 1, page)

    def text_runs(page):
        runs = []
        def visit(text, cm, tm, font_dict, font_size):
            if text.strip():
                runs.append((text, str(font_dict.get("/BaseFont", "")) if font_dict else "", cm, tm, font_size))
        page.extract_text(visitor_text=visit)
        return runs

    assert len(bare.pages) == len(reader.pages)
    # The section on p2 also leaks a pair onto this deliberately short cover;
    # its own title must keep exactly the same position and font.
    assert [r for r in text_runs(bare.pages[0]) if r[0].strip() != "( )"] == text_runs(reader.pages[0])
    for number, page in enumerate(reader.pages[1:], 2):
        fixed_runs, bare_runs = text_runs(page), text_runs(bare.pages[number - 1])
        # Exact positions matter: a 1pt/2pt split rounds each fraction separately
        # in Chromium and shifts some downstream lines despite the same total.
        assert [r for r in fixed_runs if "Teko" not in r[1]] == [r for r in bare_runs if "Teko" not in r[1]]
        heading_runs = [r for r in fixed_runs if "Teko" in r[1]]
        assert heading_runs
        for text, _, cm, tm, font_size in heading_runs:
            baseline = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            size = font_size * abs(cm[3])
            assert baseline >= dt.PAGE.bottom_in * 72, (number, text, baseline)
            if "(" in text or ")" in text:
                # Bundled Teko-Medium: paren glyph yMax=797, unitsPerEm=1000.
                # Its ink must be inside the new page too, not merely absent
                # from the old page's extracted text after clipping.
                ink_top = baseline + size * 797 / 1000
                body_top = float(page.mediabox.height) - dt.PAGE.top_in * 72
                assert ink_top <= body_top + 0.01, (number, text, ink_top, body_top)
