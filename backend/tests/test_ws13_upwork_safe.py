"""WS13 Task 4: the Upwork-safe PDF carries no contact details in its running header, footer or cover foot."""

import json
import re
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.document_service as docs
from app.services.export_check import patterns
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

# Captured on main (e65facd, before WS13) with upwork_safe=True on the standard_bound fixture, as id:section:message, sorted.
GOLDEN_HITS = [
    "msa_placeholder:Master Services Agreement:MSA field 'client_entity_type' is printed as the generic 'company'; fill it on the client record before signature.",
    "payment_conflict:Fees and Payment:Invoice-and-pay terms contradict Upwork escrow",
    "payment_conflict:Pricing:Invoice-and-pay terms contradict Upwork escrow",
]


def _upwork_safe(standard_bound):
    s, proposal, directory = standard_bound
    proposal.upwork_safe = True
    s.add(proposal)
    s.commit()
    return s, proposal, directory


def test_first_heading_page_accepts_a_leading_number() -> None:
    assert docs._first_heading_page(["cover", "toc", "3 Pricing\nTotal"], "Pricing") == 3
    assert docs._first_heading_page(["cover", "toc", "3Pricing\nTotal"], "Pricing") == 3


def test_upwork_safe_html_has_no_contact_details_anywhere(standard_bound) -> None:
    s, proposal, directory = _upwork_safe(standard_bound)
    proposal, client, _pricing, draft, markdown_path, visuals = docs._write_markdown_file(s, proposal.id, directory, proposal.id)
    html = docs._markdown_to_print_html(markdown_path, charts=docs._draft_charts(draft), visuals=visuals, title="t",
                                        header=docs._print_header(proposal, client), fonts=docs.design_tokens.font_face_css("data"))
    scanned = re.sub(r"data:[^\"')]+", "", html)
    # An inline chart SVG is scanned for its text only: its markup (the xmlns URL, coordinates such as
    # "translate(151.8333333") is never printed and would read as a URL or a phone number. It appears only where the
    # chart renderer really draws (the Docker gate); where it cannot, the export has no chart.
    # The scan covers the SVG's text nodes, not its attributes.
    scanned = re.sub(r"<svg\b.*?</svg>", lambda m: re.sub(r"<[^>]+>", " ", m.group(0)), scanned, flags=re.S)
    for pattern in (patterns.URL_RE, patterns.EMAIL_RE, patterns.PHONE_RE, patterns.OFFICES_RE):
        assert not pattern.search(scanned), pattern.pattern
    foot = html[html.index('class="cover-foot"'):]
    assert "##########" not in html and foot.startswith('class="cover-foot"><div></div>')


def test_upwork_safe_export_check_hits_unchanged(fake_render, standard_bound, monkeypatch, request) -> None:
    s, proposal, _ = _upwork_safe(standard_bound)
    # Snap Chromium cannot see pytest's private /tmp, so the PDF renders under tests/ and is removed afterwards.
    directory = Path(tempfile.mkdtemp(prefix="pdf-out-", dir=Path(__file__).resolve().parent))
    request.addfinalizer(lambda: shutil.rmtree(directory, ignore_errors=True))
    monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    record = docs.generate_pdf(s, proposal.id, force=True, persist=False)
    report = json.loads(record.check_report_json)
    hits = sorted(f"{f['id']}:{f['section']}:{f['message']}" for f in report["findings"])
    assert hits == GOLDEN_HITS
