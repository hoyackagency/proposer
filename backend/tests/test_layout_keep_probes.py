"""Chromium probes for the rc.3 keep rules (spec §3.6, §3.7): real print-to-PDF renders through the production printer, read
back with pypdf (what the export check reads). Each probe first finds, with the rule taken out, a document where the rule
matters, then checks the shipped CSS on that same document."""
import re
from pathlib import Path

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
