import html
import base64
import logging
import mimetypes
import os
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4
from datetime import datetime

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_ROW_HEIGHT_RULE, WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from docx.text.paragraph import Paragraph
from pypdf import PdfReader
from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import Client, GeneratedDocument, PricingModel, Proposal, QARecord
from app.schemas.proposal_writer import ProposalDraft
from app.services import design_tokens, engagement_binding
from app.services import engagement
from app.services.engagement import GLANCE_HEADING, glance_markdown
from app.services import exhibits as exhibits_service
from app.services.company_profile import get_profile
from app.services.export_check import extract
from app.services.engine_pricing import bind_standard, draft_run_mismatch, stale_reason
from app.services.engine_pricing_render import MARKER_RE as CHART_MARKER_RE
from app.services.export_check.facts import standard_facts
from app.services.export_check.gate import finish
from app.services.document_storage import _slug, artifact_name, claim, discarded_on_failure
from app.services.visuals import placement as visual_placement
from app.services.export_check.patterns import CALENDLY_RE, EMAIL_RE, HOYACK_ADDRESSES, OFFICES_RE, PHONE_RE, URL_RE, UPWORK_PLACEHOLDER
from app.services.msa_template_service import DEFAULT_MSA_FILENAME, read_msa_template, resolve_msa_path
from app.services.proposal_writer_service import EXECUTIVE_SIGNATURE_BLOCK
from app.services.proposal_writer_service import latest_proposal_draft

REPO_ROOT = Path(__file__).resolve().parents[3]
LOGO_PATH = REPO_ROOT / "assets" / "logo-light.png"
BRAND_BLUE = RGBColor(68, 99, 244)
TOC_ITEMS = [
    "Document Version History",
    GLANCE_HEADING,
    "Overview & Objectives",
    "Issues You Face",
    "Solutions That Define Success",
    "Relevant Experience",
    "Scope Limitations (Phase 1)",
    "Pricing",
    "Appendices",
    "Executive Summary",
    "Master Services Agreement",
]
PACKABLE_EXPORT_SECTIONS = [
    "Overview & Objectives",
    "Issues You Face",
    "Solutions That Define Success",
    "Relevant Experience",
    "Scope Limitations (Phase 1)",
    "Pricing",
    "Appendices",
    "Executive Summary",
]
PAGE_UNIT_CAPACITY = 3300
SECTION_HEADING_UNITS = 240
SCOPE_SECTION_HEADING = "Scope Limitations (Phase 1)"
EXPERIENCE_SECTION_HEADING = "Relevant Experience"
EXHIBITS_SECTION_HEADING = "Appendices"
# A chart figure (about 3 in tall with its caption) counts as roughly a third of a printed page.
CHART_PRINT_UNITS = 1100
# The tile strip above the glance summary (about 1.3 in tall); the renderer's estimate only, never the Markdown ladder.
TILES_PRINT_UNITS = 350
# A table with more body rows than this may break across pages (its header row repeats).
LONG_TABLE_ROWS = 12
CHART_FIGURE_CSS = design_tokens.CHART_FIGURE_CSS  # Gov imports it from here
VISUAL_CSS = design_tokens.VISUAL_CSS
FOOTER_LEFT = "Hoyack, LLC · Confidential"


def _scope_hidden(proposal: Proposal | None) -> bool:
    """True when this proposal suppresses the Scope Limitations section from exports."""
    return bool(proposal is not None and getattr(proposal, "hide_scope_limitations", False))


MSA_SECTION_HEADING = "Master Services Agreement"


def _msa_hidden(proposal: Proposal | None) -> bool:
    """True when this proposal opts out of the MSA (msa_template blank or 'none')."""
    if proposal is None:
        return False
    return (proposal.msa_template or "").strip().lower() in {"", "none"}


def _glance_schedule(proposal: Proposal | None, draft, *, always: bool = False):
    """The bound engagement schedule when this render prints the glance page (WS12), else None. `always` ignores the
    include_glance switch (the review packet: reviewers see the full page, the switch only governs exports)."""
    if proposal is None or not (always or getattr(proposal, "include_glance", True)):
        return None
    return (getattr(draft, "engagement", None) or {}).get("schedule")


def _glance_body(proposal: Proposal | None, draft, *, always: bool = False) -> str | None:
    """The "Engagement at a Glance" section body (no heading line), or None when the switch is off or there is no
    schedule (Gov, Planning, Thunderstaff and degenerate drafts). The terms caption is the one Pricing prints, followed
    by the support sentence Pricing appends; the chart marker appears only when the investment chart was rendered."""
    from app.services.support_pricing import pricing_paragraph, support_terms

    schedule = _glance_schedule(proposal, draft, always=always)
    if schedule is None:
        return None
    support = support_terms(proposal, draft)
    images = (_draft_charts(draft) or {}).get("images") or {}
    return glance_markdown(schedule, draft, terms_text=draft.engagement.get("terms_text"),
                           support_text=pricing_paragraph(support) if support else None,
                           scope_hidden=_scope_hidden(proposal), chart="investment" in images)


def _toc_items(proposal: Proposal | None, draft: ProposalDraft | None = None, *, glance_always: bool = False) -> list[str]:
    items = list(TOC_ITEMS)
    if _glance_schedule(proposal, draft, always=glance_always) is None:
        items = [item for item in items if item != GLANCE_HEADING]
    if _scope_hidden(proposal):
        items = [item for item in items if item != SCOPE_SECTION_HEADING]
    if _msa_hidden(proposal):
        items = [item for item in items if item != MSA_SECTION_HEADING]
    if not getattr(draft, "relevant_experience", None):
        items = [item for item in items if item != EXPERIENCE_SECTION_HEADING]
    if not _body_exhibits(proposal, draft):
        items = [item for item in items if item != EXHIBITS_SECTION_HEADING]
    return items


def _gov_export_context(session: Session, proposal_id: UUID):
    from app.schemas.gov import GovProposalDraft
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    draft = latest_proposal_draft(session, proposal_id)
    if isinstance(draft, GovProposalDraft):
        from app.services.engine_pricing import bind_gov
        return proposal, bind_gov(session, proposal, draft, charts=True)
    if draft is None and proposal.proposal_template == "gov":
        raise ValueError("Generate a valid Gov draft before preview or export")
    return None


def generate_docx(session: Session, proposal_id: UUID, *, force: bool = False, output_dir: Path | None = None, persist: bool = True) -> GeneratedDocument:
    gov = _gov_export_context(session, proposal_id)
    if gov:
        from app.services.gov_document_service import export
        return export(session, *gov, "docx", force=force, output_dir=output_dir, persist=persist)
    settings = get_settings()
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    client = session.get(Client, proposal.client_id)
    qa = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all()
    pricing = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal_id)).first()
    draft = bind_standard(session, proposal, latest_proposal_draft(session, proposal_id), charts=True)
    draft = engagement_binding.bind(session, proposal, draft, charts=True)
    visuals = _export_visuals(session, proposal, client, draft)

    output_dir = Path(output_dir or settings.generated_documents_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    document_id = uuid4()
    filename = artifact_name(proposal.title, proposal.version, document_id, "docx")
    path = claim(output_dir / filename)
    with discarded_on_failure(path):
        toc_pages = _build_toc_pages_from_pdf_layout(proposal, client, qa, pricing, draft, output_dir, path.stem, visuals=visuals)
        charts = _draft_charts(draft)

        doc = Document()
        _set_document_defaults(doc)
        _add_docx_footer(doc)
        _add_cover_page(doc, proposal, client, cover=visuals.placed.get("cover") if visuals else None)
        _add_table_of_contents(doc, toc_pages, toc_items=_toc_items(proposal, draft))
        _add_version_history(doc, proposal)
        glance = _glance_body(proposal, draft)
        if glance is not None:
            _add_section_heading(doc, GLANCE_HEADING, page_break_before=True)
            _add_multiline_text(doc, _upwork_safe_text(glance, proposal, client), charts=charts, bold_labels=True)

        docx_sections = _docx_export_sections(proposal, qa, pricing, draft, visuals=visuals)
        compact_headings = _compact_headings_for_sections(docx_sections)

        heading = _add_section_heading(doc, "Overview & Objectives", page_break_before=True)
        _add_banner(doc, heading, visuals, "banner_overview")
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(draft.overview_objectives, proposal, client))
        else:
            _add_answer(doc, qa, "what_need_to_accomplish")
            _add_answer(doc, qa, "what_using_today")
            _add_answer(doc, qa, "why_need_this")

        heading = _add_section_heading(doc, "Issues You Face", page_break_before="Issues You Face" not in compact_headings)
        _add_banner(doc, heading, visuals, "banner_issues")
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(draft.issues_you_face, proposal, client))
        else:
            _add_answer(doc, qa, "what_is_your_pain")
            _add_answer(doc, qa, "where_are_the_problems")

        heading = _add_section_heading(doc, "Solutions That Define Success", page_break_before="Solutions That Define Success" not in compact_headings)
        _add_banner(doc, heading, visuals, "banner_solutions")
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(draft.solutions_that_define_success, proposal, client))
        else:
            _add_answer(doc, qa, "what_will_it_take")
            _add_answer(doc, qa, "how_will_this_solve")
            _add_answer(doc, qa, "alternatives_tradeoffs")
        _add_concepts(doc, visuals)

        experience_text = _experience_markdown(draft)
        if experience_text:
            _add_section_heading(doc, EXPERIENCE_SECTION_HEADING, page_break_before=EXPERIENCE_SECTION_HEADING not in compact_headings)
            _add_multiline_text(doc, _upwork_safe_text(experience_text, proposal, client))
        if not _scope_hidden(proposal):
            _add_section_heading(doc, SCOPE_SECTION_HEADING, page_break_before=SCOPE_SECTION_HEADING not in compact_headings)
            doc.add_paragraph(_default_scope_intro(proposal))
            scope_items = draft.scope_limitations if draft else _default_scope_items(proposal)
            for item in scope_items:
                doc.add_paragraph(item, style="List Bullet")

        _add_section_heading(doc, "Pricing", page_break_before="Pricing" not in compact_headings)
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(_pricing_text(proposal, draft), proposal, client), charts=charts)
        elif pricing:
            table = doc.add_table(rows=1, cols=2)
            table.style = "Table Grid"
            table.rows[0].cells[0].text = "Item"
            table.rows[0].cells[1].text = "Amount"
            for label, value in [
                ("Recommended model", pricing.model_type),
                ("Total project budget", f"${pricing.total_project_budget:,.2f}"),
                ("Project deposit", f"${pricing.deposit_amount:,.2f}"),
                ("Weekly burn", f"${pricing.weekly_burn:,.2f}"),
                ("Timeline", f"{pricing.timeline_weeks} weeks"),
            ]:
                row = table.add_row().cells
                row[0].text = label
                row[1].text = value
            _format_docx_table(table)
            doc.add_paragraph(pricing.pricing_rationale)
        else:
            doc.add_paragraph("Pricing should be finalized after the value model and delivery phase are confirmed.")

        body_exhibits = _body_exhibits(proposal, draft)
        if body_exhibits:
            _add_section_heading(doc, EXHIBITS_SECTION_HEADING, page_break_before=EXHIBITS_SECTION_HEADING not in compact_headings)
            for index, item in enumerate(body_exhibits):
                _add_section_heading(doc, _upwork_safe_text(exhibits_service.exhibit_heading(index, item), proposal, client), level=2)
                if item.intro.strip():
                    doc.add_paragraph(_upwork_safe_text(item.intro.strip(), proposal, client))
                _add_multiline_text(doc, _upwork_safe_text(exhibits_service.exhibit_table_markdown(item), proposal, client))

        _add_section_heading(doc, "Executive Summary", page_break_before="Executive Summary" not in compact_headings)
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(draft.executive_summary, proposal, client))
        else:
            _add_deterministic_executive_summary(doc, client, qa)

        if not _msa_hidden(proposal):
            doc.add_page_break()
            _append_msa(doc, proposal.msa_template, client, proposal, draft)
        doc.save(path)

        facts = standard_facts(proposal, client, pricing, draft, "docx", get_profile(session), engine_stale=stale_reason(session, proposal, draft),
                              engine_run_changed=draft_run_mismatch(session, proposal, draft),
                              chart_omissions=(_draft_charts(draft) or {}).get("omitted", []),
                              visual_pending=visuals.pending if visuals else ())
        return finish(session, proposal_id=proposal_id, document_id=document_id, fmt="docx", path=path, filename=filename,
                      version=proposal.version, text=extract.from_docx(path), facts=facts, force=force, persist=persist)


def render_preview_html(session: Session, proposal_id: UUID) -> str:
    gov = _gov_export_context(session, proposal_id)
    if gov:
        from app.services.gov_document_service import preview
        proposal, draft = gov
        return preview(draft, proposal, session.get(Client, proposal.client_id))
    settings = get_settings()
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    client = session.get(Client, proposal.client_id)
    qa = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all()
    pricing = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal_id)).first()
    draft = bind_standard(session, proposal, latest_proposal_draft(session, proposal_id), charts=True)
    draft = engagement_binding.bind(session, proposal, draft, charts=True)
    visuals = _export_visuals(session, proposal, client, draft)
    output_dir = Path(settings.generated_documents_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    markdown = _render_markdown(proposal, client, qa, pricing, draft, output_dir, visuals=visuals)
    return _markdown_text_to_print_html(markdown, output_dir, f"{_slug(proposal.title)}-{proposal.version}", preview=True,
                                        charts=_draft_charts(draft), visuals=visuals, header=_print_header(proposal, client),
                                        fonts=design_tokens.font_face_css("url"), tiles=_print_tiles(proposal, client, draft))


def _markdown_export_path(proposal: Proposal, output_dir: Path, document_id: UUID) -> Path:
    """Where the Markdown of the export whose row has document_id goes; claimed, so it is never an existing file."""
    return claim(output_dir / artifact_name(proposal.title, proposal.version, document_id, "md"))


def _write_markdown_file(session: Session, proposal_id: UUID, output_dir: Path, document_id: UUID, *, chart_links: bool = False) -> tuple[Proposal, Client | None, PricingModel | None, ProposalDraft | None, Path, object]:
    """Write the proposal markdown. chart_links=True (the markdown export) turns chart markers into PNG image links;
    otherwise markers stay for the print HTML builder (PDF), which swaps them for inline SVG.
    It also returns the export's approved visuals (None when they do not apply), for the print HTML builder."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    client = session.get(Client, proposal.client_id)
    qa = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all()
    pricing = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal_id)).first()
    draft = bind_standard(session, proposal, latest_proposal_draft(session, proposal_id), charts=True)
    draft = engagement_binding.bind(session, proposal, draft, charts=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = _markdown_export_path(proposal, output_dir, document_id)
    visuals = _export_visuals(session, proposal, client, draft)
    markdown = _render_markdown(proposal, client, qa, pricing, draft, output_dir, visuals=visuals)
    if chart_links:
        markdown = _chart_markdown_links(markdown, _draft_charts(draft), output_dir)
        markdown = visual_placement.markdown_export_lines(markdown, visuals)
    path.write_text(markdown, encoding="utf-8")
    return proposal, client, pricing, draft, path, visuals


def generate_markdown(session: Session, proposal_id: UUID, *, force: bool = False, output_dir: Path | None = None, persist: bool = True) -> GeneratedDocument:
    gov = _gov_export_context(session, proposal_id)
    if gov:
        from app.services.gov_document_service import export
        return export(session, *gov, "md", force=force, output_dir=output_dir, persist=persist)
    directory = Path(output_dir or get_settings().generated_documents_dir)
    document_id = uuid4()
    proposal, client, pricing, draft, path, visuals = _write_markdown_file(session, proposal_id, directory, document_id, chart_links=True)
    with discarded_on_failure(path):
        facts = standard_facts(proposal, client, pricing, draft, "md", get_profile(session), engine_stale=stale_reason(session, proposal, draft),
                               engine_run_changed=draft_run_mismatch(session, proposal, draft),
                               chart_omissions=(_draft_charts(draft) or {}).get("omitted", []),
                               visual_pending=visuals.pending if visuals else ())
        return finish(session, proposal_id=proposal_id, document_id=document_id, fmt="md", path=path, filename=path.name,
                      version=proposal.version, text=extract.from_markdown(path.read_text(encoding="utf-8")), facts=facts,
                      force=force, persist=persist)


def generate_pdf(session: Session, proposal_id: UUID, *, force: bool = False, output_dir: Path | None = None, persist: bool = True) -> GeneratedDocument:
    gov = _gov_export_context(session, proposal_id)
    if gov:
        from app.services.gov_document_service import export
        return export(session, *gov, "pdf", force=force, output_dir=output_dir, persist=persist)
    directory = Path(output_dir or get_settings().generated_documents_dir)
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    document_id = uuid4()
    # The PDF and its intermediates share the Markdown's stem. All of them are claimed before anything is written, so
    # none replaces an existing file and a collision leaves nothing behind. Only the PDF stays: finish() removes the
    # Markdown and the print HTML, the draft PDF goes once its TOC is read, and a failure removes them all.
    stem = Path(artifact_name(proposal.title, proposal.version, document_id, "md")).stem
    markdown_target, pdf_path, html_path, draft_pdf_path = (
        claim(directory / f"{stem}{suffix}") for suffix in (".md", ".pdf", ".print.html", ".draft.pdf"))
    # The print HTML's <title> (the PDF's Title) is the one the preview uses, without the row's id.
    title = f"{_slug(proposal.title)}-{proposal.version}"
    with discarded_on_failure(markdown_target, pdf_path, html_path, draft_pdf_path):
        proposal, client, pricing, draft, markdown_path, visuals = _write_markdown_file(session, proposal_id, directory, document_id)
        charts = _draft_charts(draft)
        header, fonts = _print_header(proposal, client), design_tokens.font_face_css("data")
        tiles = _print_tiles(proposal, client, draft)
        html_path.write_text(_markdown_to_print_html(markdown_path, charts=charts, visuals=visuals, title=title, header=header,
                                                     fonts=fonts, tiles=tiles), encoding="utf-8")
        _render_html_to_pdf(html_path, draft_pdf_path)
        toc_pages = _extract_pdf_toc_pages(draft_pdf_path)
        draft_pdf_path.unlink(missing_ok=True)
        print_html = _markdown_to_print_html(markdown_path, toc_pages=toc_pages, charts=charts, visuals=visuals, title=title,
                                             header=header, fonts=fonts, tiles=tiles)
        html_path.write_text(print_html, encoding="utf-8")
        _render_html_to_pdf(html_path, pdf_path)

        facts = standard_facts(proposal, client, pricing, draft, "pdf", get_profile(session), engine_stale=stale_reason(session, proposal, draft),
                              engine_run_changed=draft_run_mismatch(session, proposal, draft),
                              chart_omissions=(_draft_charts(draft) or {}).get("omitted", []),
                              visual_pending=visuals.pending if visuals else ())
        text = extract.from_print_html(print_html, pdf_pages=_pdf_page_text(pdf_path))
        return finish(session, proposal_id=proposal_id, document_id=document_id, fmt="pdf", path=pdf_path, filename=pdf_path.name,
                      version=proposal.version, text=text, facts=facts, force=force, persist=persist,
                      cleanup=(markdown_path, html_path))


def _render_markdown(
    proposal: Proposal,
    client: Client | None,
    qa: list[QARecord],
    pricing: PricingModel | None,
    draft: ProposalDraft | None,
    output_dir: Path,
    prepared_at: datetime | None = None,
    visuals=None,
    glance_always: bool = False,
) -> str:
    # glance_always prints the glance page whatever include_glance says (the review packet, so the switch is review-neutral).
    # prepared_at pins the cover and version-history date (the review packet uses the draft's
    # creation time so its content hash never changes when the calendar day changes).
    stamp = prepared_at or datetime.now()
    client_name = client.company_name if client else "Client"
    logo_ref = _markdown_asset_ref(LOGO_PATH, output_dir)
    client_logo_ref = _markdown_asset_ref(client.logo_path, output_dir) if client and client.logo_path else None
    lines = []
    if client_logo_ref:
        lines.extend([f'<p align="center"><img src="{client_logo_ref}" alt="Client Logo" width="260" /></p>', ""])
    lines.extend([
        f'<p align="center"><img src="{logo_ref}" alt="Hoyack" width="520" /></p>',
        "",
        *visual_placement.cover_lines(visuals),
        f"# {proposal.title}",
        "",
        "Proposal For:  ",
        f"**{client_name}**",
        "",
        '<p class="cover-prepared"><strong>Prepared by: Brandon Cross</strong></p>',
        '<p class="cover-contact">Hoyack, LLC</p>',
        f'<p class="cover-contact">{_upwork_safe_value("118 Broadway", proposal)}</p>',
        f'<p class="cover-contact">{_upwork_safe_value("Suite 221", proposal)}</p>',
        f'<p class="cover-contact">{_upwork_safe_value("San Antonio, Texas 78205", proposal)}</p>',
        _cover_url_line(proposal),
        "",
        f"Prepared {stamp.strftime('%B %-d, %Y')}",
        "",
        "# Table of Contents",
        "",
        *[f"- [{item}](#{_anchor_for_heading(item)})" for item in _toc_items(proposal, draft, glance_always=glance_always)],
        "",
        "# Document Version History",
        "",
        "| Date | Version | Author | Description |",
        "| --- | --- | --- | --- |",
        f"| {stamp.strftime('%-m/%-d/%Y')} | {proposal.version} | Brandon Cross | Initial Draft |",
        "",
        *_glance_lines(proposal, draft, always=glance_always),
        "# Overview & Objectives",
        "",
        visual_placement.section_with_visuals("Overview & Objectives", _markdown_section_text(
            draft.overview_objectives if draft else None,
            [_answer_text(qa, "what_need_to_accomplish"), _answer_text(qa, "what_using_today"), _answer_text(qa, "why_need_this")],
        ), visuals),
        "",
        "# Issues You Face",
        "",
        visual_placement.section_with_visuals("Issues You Face", _markdown_section_text(
            draft.issues_you_face if draft else None,
            [_answer_text(qa, "what_is_your_pain"), _answer_text(qa, "where_are_the_problems")],
        ), visuals),
        "",
        "# Solutions That Define Success",
        "",
        visual_placement.section_with_visuals("Solutions That Define Success", _markdown_section_text(
            draft.solutions_that_define_success if draft else None,
            [_answer_text(qa, "what_will_it_take"), _answer_text(qa, "how_will_this_solve"), _answer_text(qa, "alternatives_tradeoffs")],
        ), visuals),
        "",
    ])
    experience_text = _experience_markdown(draft)
    if experience_text:
        lines.extend([f"# {EXPERIENCE_SECTION_HEADING}", "", experience_text, ""])
    if not _scope_hidden(proposal):
        lines.extend([f"# {SCOPE_SECTION_HEADING}", "", _default_scope_intro(proposal), ""])
        scope_items = draft.scope_limitations if draft else _default_scope_items(proposal)
        lines.extend([f"- {item}" for item in scope_items])
    lines.extend(["", "# Pricing", ""])
    if draft:
        lines.append(_pricing_text(proposal, draft))
    elif pricing:
        lines.extend(
            [
                "| Item | Amount |",
                "| --- | --- |",
                f"| Recommended model | {pricing.model_type} |",
                f"| Total project budget | ${pricing.total_project_budget:,.2f} |",
                f"| Project deposit | ${pricing.deposit_amount:,.2f} |",
                f"| Weekly burn | ${pricing.weekly_burn:,.2f} |",
                f"| Timeline | {pricing.timeline_weeks} weeks |",
                "",
                pricing.pricing_rationale,
            ]
        )
    else:
        lines.append("Pricing should be finalized after the value model and delivery phase are confirmed.")

    body_exhibits = _body_exhibits(proposal, draft)
    if body_exhibits:
        lines.extend(["", f"# {EXHIBITS_SECTION_HEADING}", "", exhibits_service.exhibits_markdown(body_exhibits)])

    lines.extend(["", "# Executive Summary", ""])
    if draft:
        lines.append(_upwork_safe_text(draft.executive_summary, proposal, client))
    else:
        lines.append(_upwork_safe_text(_deterministic_executive_summary_markdown(client, qa), proposal, client))

    if not _msa_hidden(proposal):
        lines.extend(["", "---", ""])
        lines.append(_msa_markdown(proposal.msa_template, client, proposal, draft))
    rendered = "\n".join(_rstrip_lines(lines)).strip() + "\n"
    return _upwork_safe_text(rendered, proposal, client)


def _glance_lines(proposal: Proposal | None, draft, *, always: bool = False) -> list[str]:
    body = _glance_body(proposal, draft, always=always)
    return [] if body is None else [f"# {GLANCE_HEADING}", "", body, ""]


def _anchor_for_heading(value: str) -> str:
    anchor = value.lower()
    anchor = re.sub(r"[^\w\s-]", "", anchor)
    return re.sub(r"\s+", "-", anchor).strip("-")


def _docx_export_sections(proposal: Proposal | None, qa: list[QARecord], pricing: PricingModel | None, draft: ProposalDraft | None,
                          visuals=None) -> list[tuple[str, str]]:
    if draft:
        pricing_text = _pricing_text(proposal, draft)
    elif pricing:
        pricing_text = "\n".join(
            [
                "| Item | Amount |",
                "| --- | --- |",
                f"| Recommended model | {pricing.model_type} |",
                f"| Total project budget | ${pricing.total_project_budget:,.2f} |",
                f"| Project deposit | ${pricing.deposit_amount:,.2f} |",
                f"| Weekly burn | ${pricing.weekly_burn:,.2f} |",
                f"| Timeline | {pricing.timeline_weeks} weeks |",
                pricing.pricing_rationale,
            ]
        )
    else:
        pricing_text = "Pricing should be finalized after the value model and delivery phase are confirmed."

    scope_items = draft.scope_limitations if draft else _default_scope_items(proposal)
    scope_text = _default_scope_intro(proposal) + "\n" + "\n".join(f"- {item}" for item in scope_items)

    sections = [
        (
            "Overview & Objectives",
            visual_placement.section_with_visuals(
                "Overview & Objectives",
                draft.overview_objectives if draft else "\n".join(filter(None, [_answer_text(qa, "what_need_to_accomplish"), _answer_text(qa, "what_using_today"), _answer_text(qa, "why_need_this")])),
                visuals),
        ),
        (
            "Issues You Face",
            visual_placement.section_with_visuals(
                "Issues You Face",
                draft.issues_you_face if draft else "\n".join(filter(None, [_answer_text(qa, "what_is_your_pain"), _answer_text(qa, "where_are_the_problems")])),
                visuals),
        ),
        (
            "Solutions That Define Success",
            visual_placement.section_with_visuals(
                "Solutions That Define Success",
                draft.solutions_that_define_success if draft else "\n".join(filter(None, [_answer_text(qa, "what_will_it_take"), _answer_text(qa, "how_will_this_solve"), _answer_text(qa, "alternatives_tradeoffs")])),
                visuals),
        ),
        *([(EXPERIENCE_SECTION_HEADING, _experience_markdown(draft))] if _experience_markdown(draft) else []),
        (SCOPE_SECTION_HEADING, scope_text),
        ("Pricing", pricing_text),
        ("Executive Summary", draft.executive_summary if draft else ""),
    ]
    body_exhibits = _body_exhibits(proposal, draft)
    if body_exhibits:
        sections.insert(sections.index(("Pricing", pricing_text)) + 1, (EXHIBITS_SECTION_HEADING, exhibits_service.exhibits_markdown(body_exhibits)))
    if _scope_hidden(proposal):
        return [entry for entry in sections if entry[0] != SCOPE_SECTION_HEADING]
    return sections


def _compact_headings_for_markdown(markdown: str, *, tiles: bool = False) -> set[str]:
    sections = _extract_markdown_sections(markdown)
    # Only score headings the document actually contains; a suppressed section must not
    # consume phantom page units and push its neighbours onto the wrong page.
    present = [heading for heading in PACKABLE_EXPORT_SECTIONS if heading in sections]
    glance = [GLANCE_HEADING] if GLANCE_HEADING in sections else []
    return _compact_headings_for_sections([(heading, sections[heading]) for heading in glance + present], tiles=tiles)


def _extract_markdown_sections(markdown: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in markdown.splitlines():
        match = re.match(r"^#\s+(.+?)\s*$", line)
        if match:
            heading = _clean_markdown(match.group(1))
            current = heading if heading in PACKABLE_EXPORT_SECTIONS or heading == GLANCE_HEADING else None
            if current:
                sections.setdefault(current, [])
            continue
        if current:
            sections[current].append(line)
    return {heading: "\n".join(lines).strip() for heading, lines in sections.items()}


def _compact_headings_for_sections(sections: list[tuple[str, str]], *, tiles: bool = False) -> set[str]:
    compact: set[str] = set()
    used_units = 0
    for index, (heading, body) in enumerate(sections):
        units = _estimate_print_units(heading, body, tiles=tiles)
        if heading == GLANCE_HEADING:
            # The glance owns its page(s) and Overview starts the next one, so nothing packs onto it.
            used_units = PAGE_UNIT_CAPACITY + 1
            continue
        if index == 0:
            used_units = units
            continue
        if used_units and used_units + units <= PAGE_UNIT_CAPACITY:
            compact.add(heading)
            used_units += units
        else:
            used_units = units
    return compact


def _estimate_print_units(heading: str, body: str, *, tiles: bool = False) -> int:
    table_rows = sum(1 for line in body.splitlines() if line.strip().startswith("|") and line.strip().endswith("|"))
    list_rows = sum(1 for line in body.splitlines() if re.match(r"^\s*[-*]\s+", line))
    paragraph_text = _plain_text_for_layout(body)
    chart_rows = sum(1 for line in body.splitlines() if CHART_MARKER_RE.match(line.strip()))
    return (SECTION_HEADING_UNITS + len(paragraph_text) + (table_rows * 150) + (list_rows * 70) + (120 if heading == "Pricing" else 0)
            + chart_rows * CHART_PRINT_UNITS + visual_placement.marker_units(body)
            + (TILES_PRINT_UNITS if tiles and heading == GLANCE_HEADING else 0))


def _extract_pdf_toc_pages(pdf_path: Path) -> dict[str, int]:
    reader = PdfReader(str(pdf_path))
    pages = [page.extract_text() or "" for page in reader.pages]
    toc_pages: dict[str, int] = {}
    for item in TOC_ITEMS:
        page_number = _first_heading_page(pages, item)
        if page_number is not None:
            toc_pages[item] = page_number
    return toc_pages


def _first_heading_page(pages: list[str], marker: str) -> int | None:
    pattern = re.compile(rf"(^|\n)\s*(\d+\s*)?{re.escape(marker)}\s*(\n|$)")
    start_page = 2 if marker == "Document Version History" else 3
    for index, raw_text in enumerate(pages[start_page - 1 :], start=start_page):
        text = raw_text.replace("\ufb01", "fi").replace("\ufb02", "fl")
        if pattern.search(text):
            return index
    for index, raw_text in enumerate(pages[start_page - 1 :], start=start_page):
        text = raw_text.replace("\ufb01", "fi").replace("\ufb02", "fl")
        if marker in text:
            return index
    return None


def _build_toc_pages_from_pdf_layout(
    proposal: Proposal,
    client: Client | None,
    qa: list[QARecord],
    pricing: PricingModel | None,
    draft: ProposalDraft | None,
    output_dir: Path,
    stem: str,
    visuals=None,
) -> dict[str, int]:
    markdown_path = output_dir / f"{stem}.docx-toc.md"
    html_path = output_dir / f"{stem}.docx-toc.html"
    pdf_path = output_dir / f"{stem}.docx-toc.pdf"
    try:
        markdown_path.write_text(_render_markdown(proposal, client, qa, pricing, draft, output_dir, visuals=visuals), encoding="utf-8")
        # Measured in the same fonts and header as the real PDF, so the page numbers do not drift.
        html_path.write_text(_markdown_to_print_html(markdown_path, charts=_draft_charts(draft), visuals=visuals,
                                                     header=_print_header(proposal, client),
                                                     fonts=design_tokens.font_face_css("data"),
                                                     tiles=_print_tiles(proposal, client, draft)), encoding="utf-8")
        _render_html_to_pdf(html_path, pdf_path)
        return _extract_pdf_toc_pages(pdf_path)
    except Exception:
        return {}
    finally:
        markdown_path.unlink(missing_ok=True)
        html_path.unlink(missing_ok=True)
        pdf_path.unlink(missing_ok=True)


def _markdown_to_print_html(markdown_path: Path, toc_pages: dict[str, int] | None = None, charts: dict | None = None,
                            visuals=None, title: str | None = None, *, header: tuple[str, str] | None = None,
                            fonts: str = "", tiles: list[tuple[str, str]] | None = None) -> str:
    """The print HTML for a Markdown file; its <title> is title, or the file's stem."""
    markdown = markdown_path.read_text(encoding="utf-8")
    return _markdown_text_to_print_html(markdown, markdown_path.parent, title or markdown_path.stem, toc_pages=toc_pages,
                                        charts=charts, visuals=visuals, header=header, fonts=fonts,
                                        tiles=tiles)


def _print_header(proposal: Proposal, client: Client | None) -> tuple[str, str]:
    """The running header's (proposal title, client name), Upwork-safe like every other client string."""
    return (_upwork_safe_text(proposal.title, proposal, client),
            _upwork_safe_text(client.company_name if client else "Client", proposal, client))


def _print_tiles(proposal: Proposal | None, client: Client | None, draft) -> list[tuple[str, str]] | None:
    """The glance tiles when this render prints the glance page, else None. Values are Upwork-safe like every client string."""
    schedule = _glance_schedule(proposal, draft)
    if schedule is None:
        return None
    return [(label, _upwork_safe_text(value, proposal, client)) for label, value in engagement.glance_tiles(schedule)]


def _tiles_html(tiles: list[tuple[str, str]]) -> str:
    cells = "".join(f'<div class="tile"><div class="tile-value">{html.escape(value)}</div>'
                    f'<div class="tile-label">{html.escape(label)}</div></div>' for label, value in tiles)
    return f'<div class="tiles">{cells}</div>'


def _draft_charts(draft) -> dict | None:
    """The rendered charts a bound draft carries (WS4 engine charts and WS12 schedule charts), or None."""
    return getattr(draft, "engine_charts", None)


def _export_visuals(session: Session, proposal: Proposal, client: Client | None, draft):
    """Approved visuals for this export with Upwork-safe captions (WS5), or None when visuals do not apply."""
    visuals = visual_placement.for_export(session, proposal, draft)
    if visuals is None:
        return None
    placed = {key: replace(item, caption=_upwork_safe_text(item.caption, proposal, client) if item.caption else None)
              for key, item in visuals.placed.items()}
    return replace(visuals, placed=placed)


def _is_concept_visual(placed) -> bool:
    """A captioned concept figure (numbered); the cover art and the banners are decorative and unnumbered."""
    return placed.slot != "cover" and not placed.slot.startswith("banner_")


def _numbered(figure: str | None) -> str:
    """The figcaption class of a numbered figure (italic type.small, from the tokens)."""
    return ' class="numbered"' if figure else ""


def _figure_number_html(figure: str | None) -> str:
    return f'<span class="fig-num">Figure {figure}</span> — ' if figure else ""


def _visual_html(placed, base_dir: Path, figure: str | None = None) -> str:
    """An approved visual (WS5): the cover band, a decorative banner, or a captioned concept figure (numbered per
    section when figure is given, e.g. "3.1")."""
    src = _asset_uri(str(placed.print_path), base_dir)
    if placed.slot == "cover":
        return f'<img class="cover-art" src="{src}" alt="">'
    if placed.slot.startswith("banner_"):
        return f'<figure class="visual visual-banner"><img src="{src}" alt="" role="presentation"></figure>'
    caption = html.escape(placed.caption or "")
    text = f"Concept: {caption}" if placed.caption else ""
    figcaption = f"<figcaption{_numbered(figure)}>{_figure_number_html(figure)}{text}</figcaption>" if text or figure else ""
    return f'<figure class="visual visual-concept"><img src="{src}" alt="{caption}">{figcaption}</figure>'


def _chart_image(charts: dict | None, line: str):
    """The ChartImage for a chart marker line, or None (not a marker, or that chart is absent)."""
    match = CHART_MARKER_RE.match(line.strip())
    if not match or not charts:
        return None
    return (charts.get("images") or {}).get(match.group(1))


def _chart_figure_html(image, figure: str | None = None) -> str:
    return (f'<figure class="chart">{image.svg}<figcaption{_numbered(figure)}>{_figure_number_html(figure)}'
            f"{html.escape(image.caption)}</figcaption></figure>")


def _chart_markdown_links(markdown: str, charts: dict | None, output_dir: Path | None = None) -> str:
    """Markdown export: a marker becomes one self-contained text line, `*Figure: <title>. <alt>*` (the download is the
    .md alone, so no image links); an absent chart's marker is dropped. Text without markers is returned unchanged."""
    if "<!-- chart:" not in markdown:
        return markdown
    lines = []
    for line in markdown.split("\n"):
        if not CHART_MARKER_RE.match(line.strip()):
            lines.append(line)
            continue
        image = _chart_image(charts, line)
        if image is None:
            continue
        text = " ".join(f"{image.title.rstrip('. ')}. {image.alt}".replace("*", "").split())
        lines.append(f"*Figure: {text}*")
    return "\n".join(lines)


def _markdown_text_to_print_html(
    markdown: str,
    base_dir: Path,
    title: str,
    toc_pages: dict[str, int] | None = None,
    preview: bool = False,
    charts: dict | None = None,
    visuals=None,
    *,
    header: tuple[str, str] | None = None,
    fonts: str = "",
    tiles: list[tuple[str, str]] | None = None,
) -> str:
    """The print HTML (and, with preview=True, the in-app preview). header=(proposal title, client name), both already
    Upwork-safe, fills the running header; fonts is the @font-face CSS (data URIs to print, route URLs to preview)."""
    header_left, header_right = (header[0], f"Confidential · Prepared for {header[1]}") if header else ("", "")
    compact_headings = _compact_headings_for_markdown(markdown, tiles=bool(tiles))
    preview_band = " · ".join(part for part in (header_left, header_right) if part) if preview else None
    body = _parse_markdown(markdown, base_dir, toc_pages=toc_pages, compact_headings=compact_headings, charts=charts,
                           visuals=visuals, preview_band=preview_band, tiles=tiles)
    css = design_tokens.print_css(preview=preview, charts=bool(charts and charts.get("images")),
                                  visuals=bool(visuals and visuals.placed), header_left=header_left,
                                  header_right=header_right, footer_left=FOOTER_LEFT, fonts=fonts)
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>{html.escape(title)}</title>
<style>
{css}
</style>
</head>
<body>
{body}
</body>
</html>
"""


def _parse_markdown(
    markdown: str,
    base_dir: Path,
    toc_pages: dict[str, int] | None = None,
    compact_headings: set[str] | None = None,
    charts: dict | None = None,
    visuals=None,
    *,
    preview_band: str | None = None,
    tiles: list[tuple[str, str]] | None = None,
) -> str:
    lines = markdown.splitlines()
    # Build the printed TOC from the headings this document actually contains, so a
    # suppressed section (e.g. Scope Limitations) never leaves an orphan TOC row.
    top_level_headings = [
        _clean_markdown(match.group(1))
        for match in (re.match(r"^#\s+(.+?)\s*$", line) for line in lines)
        if match
    ]
    present_headings = set(top_level_headings)
    toc_items = [item for item in TOC_ITEMS if item in present_headings]
    # Section numbers are rendered here, never written into the Markdown (WS13).
    numbers = design_tokens.section_number_rules(top_level_headings, glance_heading=GLANCE_HEADING,
                                                 msa_heading=MSA_SECTION_HEADING)
    version = _version_history_version(lines)
    output: list[str] = []
    paragraph: list[str] = []
    list_type: str | None = None
    table_rows: list[list[str]] = []
    in_msa = False
    section_open = False
    cover_open = False
    signature_open = False
    in_toc = False
    tiles_written = False
    in_glance = False
    toc_written = False
    top_level_heading_index = 0
    figure_section: int | None = None  # the number of the section figures are counted in (None: not numbered)
    figure_count = 0

    def next_figure() -> str | None:
        nonlocal figure_count
        if figure_section is None:
            return None
        figure_count += 1
        return f"{figure_section}.{figure_count}"

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            text = " ".join(paragraph).rstrip()
            callout = None if in_msa else design_tokens.classify_paragraph(text)  # the contract stays plain (R7)
            output.append(_callout_html(callout, base_dir) if callout else f"<p>{_inline_markdown(text, base_dir)}</p>")
            paragraph = []

    def flush_list() -> None:
        nonlocal list_type
        if list_type:
            output.append(f"</{list_type}>")
            list_type = None

    def flush_table() -> None:
        nonlocal table_rows
        if not table_rows:
            return
        rows = table_rows
        table_rows = []
        if len(rows) >= 2 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in rows[1]):
            header, body_rows = rows[0], rows[2:]
            # `---:` right-aligns a column (numbers); `:---` and `:---:` keep the default.
            right = [cell.strip().endswith(":") and not cell.strip().startswith(":") for cell in rows[1]]
        else:
            header, body_rows, right = None, rows, []

        def cell(tag: str, index: int, value: str) -> str:
            align = ' class="r"' if index < len(right) and right[index] else ""
            return f"<{tag}{align}>{_inline_markdown(value, base_dir)}</{tag}>"

        # A long table (the milestone table can run a page) may break across pages; its header row repeats.
        output.append('<table class="long">' if len(body_rows) > LONG_TABLE_ROWS else "<table>")
        if header:
            output.append("<thead><tr>" + "".join(cell("th", index, value) for index, value in enumerate(header)) + "</tr></thead>")
        output.append("<tbody>")
        for row in body_rows:
            row_class = ' class="total"' if row and row[0] == "Total" else ""
            output.append(f"<tr{row_class}>" + "".join(cell("td", index, value) for index, value in enumerate(row)) + "</tr>")
        output.append("</tbody></table>")

    def flush_all() -> None:
        flush_paragraph()
        flush_list()
        flush_table()

    def close_section() -> None:
        nonlocal section_open, cover_open
        if cover_open:
            # Everything emitted so far is the cover (the logo and art lines come before its title heading).
            output[:] = [_cover_html(output, version)]
            cover_open = False
        if section_open:
            output.append("</section>")
            section_open = False

    def close_signature() -> None:
        nonlocal signature_open
        if signature_open:
            output.append("</div>")
            signature_open = False

    def write_toc() -> None:
        nonlocal toc_written
        if toc_written:
            return
        output.append('<table class="toc-table">')
        for item in toc_items:
            page = toc_pages.get(item, "") if toc_pages else ""
            number = numbers.get(item)
            label = f"{number}  {item}" if number else item
            output.append(f"<tr><td>{html.escape(label)}</td><td>{html.escape(str(page))}</td></tr>")
        output.append("</table>")
        toc_written = True

    for raw_line in lines:
        line = raw_line.rstrip()
        if signature_open and (line.strip() == "---" or re.match(r"^#{1,6}\s", line)):
            # The signature normally ends at the Calendly link; Upwork-safe mode masks that link, so a rule or a
            # heading (the MSA after the executive summary) also ends it and is then rendered normally.
            close_signature()
        if signature_open:
            if line.strip():
                output.append(f"<p>{_inline_markdown(line.strip(), base_dir)}</p>")
                if line.strip() == "https://calendly.com/hoyack":
                    close_signature()
            else:
                output.append('<div class="signature-spacer"></div>')
            continue

        if line.strip().startswith("|") and line.strip().endswith("|"):
            flush_paragraph()
            flush_list()
            table_rows.append([cell.strip() for cell in line.strip().strip("|").split("|")])
            continue
        flush_table()

        if not line.strip():
            flush_paragraph()
            flush_list()
            continue

        image_match = re.fullmatch(r'<p align="center"><img src="([^"]+)" alt="([^"]*)" width="([^"]+)" /></p>', line.strip())
        if image_match:
            flush_all()
            src, alt, _width = image_match.groups()
            logo_class = "client-logo" if "client" in alt.lower() else "logo"
            if logo_class == "logo":
                src = _band_logo_src(src, base_dir)
            output.append(f'<img class="{logo_class}" src="{_asset_uri(src, base_dir)}" alt="{html.escape(alt)}">')
            continue

        if line.strip().startswith("<!--"):
            placed = visual_placement.placed_for_line(visuals, line)
            if placed is not None:
                flush_all()
                output.append(_visual_html(placed, base_dir, figure=next_figure() if _is_concept_visual(placed) else None))
                continue
            image = _chart_image(charts, line)
            if image is not None:
                flush_all()
                output.append(_chart_figure_html(image, figure=next_figure()))
            continue

        raw_paragraph = re.fullmatch(r'<p class="([a-z0-9-]+)">(.+)</p>', line.strip())
        if raw_paragraph:
            flush_all()
            class_name, content = raw_paragraph.groups()
            output.append(f'<p class="{html.escape(class_name)}">{content}</p>')
            continue

        brand_match = re.fullmatch(r"\*\*(.+?)\*\*", line.strip())
        if brand_match and in_glance:
            # The glance page's bold sub-headings (Assumptions, Out of scope) are run-in labels, not cover brand lines.
            flush_all()
            output.append(f"<p><strong>{html.escape(brand_match.group(1))}</strong></p>")
            continue
        if brand_match:
            flush_all()
            output.append(f'<p class="brand-line">{html.escape(brand_match.group(1))}</p>')
            continue

        if line.startswith("#"):
            flush_all()
            level = min(len(line) - len(line.lstrip("#")), 3)
            if level == 1:
                top_level_heading_index += 1
            text = _clean_markdown(line[level:].strip())
            if in_toc and text != "Table of Contents":
                write_toc()
                in_toc = False
            class_name = _section_class(text, in_msa, top_level_heading_index, compact_headings or set())
            if level == 1:
                in_glance = text == GLANCE_HEADING and not in_msa
            if text == "Master Services Agreement":
                in_msa = True
                class_name = "msa"
            number = numbers.get(text) if level == 1 and not in_msa else None
            if level == 1:
                figure_section, figure_count = number, 0
            if level == 1 and class_name == "cover":
                close_section()
                cover_open = True
                output.append(f'<h1 class="proposal-title">{html.escape(text)}</h1>')
            elif level == 1 and class_name:
                close_section()
                output.append(f'<section class="{class_name}{_density_class(class_name)}">')
                if preview_band is not None:
                    # @page margin boxes do not exist on screen; the preview shows the running header in the page.
                    output.append(f'<div class="preview-band">{html.escape(preview_band)}</div>')
                section_open = True
                output.append(_h1_html(text, number))
            elif level == 1:
                output.append(_h1_html(text, number))
            else:
                output.append(f"<h{level}>{html.escape(text)}</h{level}>")
            if level == 1 and text == GLANCE_HEADING and not in_msa and tiles and not tiles_written:
                output.append(_tiles_html(tiles))
                tiles_written = True
            if text == "Table of Contents":
                in_toc = True
            continue

        bullet = re.match(r"^[-*]\s+(.*)$", line.strip())
        numbered = re.match(r"^\d+\.\s+(.*)$", line.strip())
        if in_toc and (bullet or numbered):
            continue
        if bullet or numbered:
            flush_paragraph()
            item = bullet.group(1) if bullet else numbered.group(1)
            callout = None if in_msa else design_tokens.classify_paragraph(item)
            if callout:
                # The callout card replaces the bullet (the engine Pricing emits `- Payment terms: ...`).
                flush_list()
                output.append(_callout_html(callout, base_dir))
                continue
            tag = "ul" if bullet else "ol"
            if list_type != tag:
                flush_list()
                output.append(f"<{tag}>")
                list_type = tag
            output.append(f"<li>{_inline_markdown(item, base_dir)}</li>")
            continue

        if line.strip() == "---":
            flush_all()
            output.append("<hr>")
            continue

        if line.strip() == "-Brandon Cross":
            flush_all()
            output.append('<div class="signature-block">')
            output.append("<p>-Brandon Cross</p>")
            signature_open = True
            continue

        # A trailing double space is a markdown hard line break; keep it so _inline_markdown emits <br>.
        paragraph.append(line.strip() + ("  " if raw_line.endswith("  ") else ""))

    flush_all()
    if in_toc:
        write_toc()
    close_signature()
    close_section()
    return "\n".join(output)


def _h1_html(text: str, number: int | None) -> str:
    """A top-level heading; a numbered section's number sits in its own span, with no space before the text."""
    prefix = f'<span class="num">{number}</span>' if number is not None else ""
    return f"<h1>{prefix}{html.escape(text)}</h1>"


def _density_class(class_name: str) -> str:
    """The type density of a section: legal for the MSA, dense for the glance, Appendices and Scope, body for the rest."""
    classes = set(class_name.split())
    if "msa" in classes:
        return " density-legal"
    if "section" not in classes:
        return ""
    return " density-dense" if classes & {"glance", "appendices", "scope"} else " density-body"


def _callout_html(callout, base_dir: Path) -> str:
    """A callout card; its text reads exactly as the paragraph did ("Payment terms: ..."), so extract sees no change."""
    return (f'<div class="callout"><p><span class="callout-label">{html.escape(callout.label)}</span> '
            f"{_inline_markdown(callout.body, base_dir)}</p></div>")


def _version_history_version(lines: list[str]) -> str | None:
    """The version in the first body row of the version-history table (the cover's sub-line), or None."""
    for index, line in enumerate(lines[:-2]):
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")] if line.strip().startswith("|") else []
        row = lines[index + 2].strip()
        if "Version" in cells and row.startswith("|"):
            values = [cell.strip() for cell in row.strip("|").split("|")]
            position = cells.index("Version")
            return values[position] if position < len(values) and values[position] else None
    return None


def _band_logo_src(src: str, base_dir: Path) -> str:
    """The cover band is navy, so it takes the white-text logo (logo-dark.png) when it sits beside the light one."""
    dark = Path(src).with_name("logo-dark.png")
    if Path(src).name == "logo-light.png" and (base_dir / dark).exists():
        return dark.as_posix()
    return src


def _cover_html(parts: list[str], version: str | None) -> str:
    """Re-arrange the cover's rendered lines (logo, art, title, "Proposal For:", brand line, prepared-by block, date)
    into the navy band, the prepared-for block and the foot. The Markdown lines themselves are unchanged."""
    logo = client_logo = art = title = date = url = client = ""
    body: list[str] = []
    for part in parts:
        if part.startswith('<img class="logo"'):
            logo = part
        elif part.startswith('<img class="client-logo"'):
            client_logo = part
        elif part.startswith('<img class="cover-art"'):
            art = part
        elif part.startswith('<h1 class="proposal-title">'):
            title = part
        elif part == "<p>Proposal For:</p>":
            continue  # it becomes the band's eyebrow
        elif part.startswith("<p>Prepared "):
            date = '<p class="cover-date">' + part[len("<p>"):]
        else:
            body.append(part)
            if part.startswith('<p class="cover-url">'):
                url = re.sub(r"<[^>]+>", "", part)
            elif part.startswith('<p class="brand-line">'):
                client = re.sub(r"<[^>]+>", "", part)
    band_class = "cover-band with-art" if art else "cover-band"
    sub = f'<p class="cover-sub">Version {html.escape(version)}</p>' if version else ""
    band = (f'<div class="{band_class}">{logo}<p class="eyebrow">Proposal for</p><div class="accent"></div>'
            f"{title}{sub}</div>")
    prepared_for = (f'<div class="cover-body"><p class="eyebrow muted">Prepared for</p>{client_logo}{"".join(body)}'
                    f"{date}</div>")
    confidential = f"Confidential · Prepared for {client}" if client else "Confidential"
    foot = f'<div class="cover-foot"><span>{url}</span><span>{confidential}</span></div>'
    return f'<section class="cover">{band}{art}{prepared_for}{foot}</section>'


def _section_class(text: str, in_msa: bool, heading_index: int, compact_headings: set[str]) -> str:
    if in_msa:
        return ""
    if text == "Document Version History":
        return "version-history"
    if text == "Table of Contents":
        return "toc"
    if text == GLANCE_HEADING:
        return "section glance"  # never packable: it starts its own page and Overview starts the next one
    if text == "Scope Limitations (Phase 1)":
        return _section_class_with_compact("section scope", text, compact_headings)
    if text == "Pricing":
        return _section_class_with_compact("section pricing", text, compact_headings)
    if text == "Issues You Face":
        return _section_class_with_compact("section issues", text, compact_headings)
    if text == EXPERIENCE_SECTION_HEADING:
        return _section_class_with_compact("section", text, compact_headings)
    if text == EXHIBITS_SECTION_HEADING:
        return _section_class_with_compact("section appendices", text, compact_headings)
    if text in {"Overview & Objectives", "Solutions That Define Success", "Executive Summary"}:
        return _section_class_with_compact("section", text, compact_headings)
    if heading_index == 1:
        return "cover"
    return ""


def _section_class_with_compact(class_name: str, heading: str, compact_headings: set[str]) -> str:
    return f"{class_name} compact" if heading in compact_headings else class_name


def _inline_markdown(value: str, base_dir: Path) -> str:
    escaped = html.escape(_unescape_markdown_literals(value))
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\[(.+?)\]\((.+?)\)", lambda match: f'<a href="{html.escape(match.group(2))}">{match.group(1)}</a>', escaped)
    escaped = escaped.replace("  ", "<br>")
    return escaped


def _unescape_markdown_literals(value: str) -> str:
    return value.replace("\\_", "_").replace("\\#", "#")


def _asset_uri(src: str, base_dir: Path) -> str:
    path = (base_dir / src).resolve()
    if not path.exists():
        return html.escape(src)
    mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _markdown_asset_ref(asset_path: str | Path | None, output_dir: Path) -> str:
    if not asset_path:
        return ""
    path = Path(asset_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    try:
        return Path(os.path.relpath(path.resolve(), output_dir.resolve())).as_posix()
    except OSError:
        return str(asset_path)


def _layout_validation_warnings(draft: ProposalDraft | None) -> list[str]:
    if not draft:
        return ["no writer draft available"]
    warnings: list[str] = []
    section_limits = {
        "Overview & Objectives": (draft.overview_objectives, 3100),
        "Issues You Face": (draft.issues_you_face, 3000),
        "Solutions That Define Success": (draft.solutions_that_define_success, 4300),
        "Executive Summary": (draft.executive_summary, 2900),
    }
    for label, (value, limit) in section_limits.items():
        length = len(_plain_text_for_layout(value))
        if length > limit:
            warnings.append(f"{label} estimated overflow: {length} chars over {limit} char target")
    return warnings or ["proposal sections within print layout targets"]


def _plain_text_for_layout(value: str) -> str:
    text = re.sub(r"\|.*\|", " ", value)
    text = re.sub(r"[*_#`>\-]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _pdf_page_text(pdf_path: Path) -> list[str]:
    return [_normalize_pdf_text(page.extract_text() or "") for page in PdfReader(str(pdf_path)).pages]


def _normalize_pdf_text(value: str) -> str:
    return value.replace("\ufb01", "fi").replace("\ufb02", "fl").replace("\n", " ")


def _render_html_to_pdf(html_path: Path, pdf_path: Path) -> None:
    chromium = shutil.which("chromium") or shutil.which("google-chrome") or shutil.which("chromium-browser")
    if not chromium:
        raise RuntimeError("Chromium was not found; PDF rendering requires chromium or google-chrome.")
    subprocess.run(
        [
            chromium,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            "--print-to-pdf-no-header",
            "--no-pdf-header-footer",
            f"--print-to-pdf={pdf_path.resolve()}",
            html_path.resolve().as_uri(),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def _default_scope_intro(proposal: Proposal | None) -> str:
    project = proposal.title if proposal and proposal.title else "this engagement"
    return f"Phase 1 should focus on the smallest useful version of {project}:"


def _default_scope_items(proposal: Proposal | None) -> list[str]:
    project = proposal.title if proposal and proposal.title else "the proposed work"
    return [
        f"Confirm the business objective, target users, inputs, outputs, and approval criteria for {project}.",
        "Document the current workflow, data sources, handoffs, and constraints before implementation begins.",
        "Deliver only the first approved implementation increment unless a broader scope is explicitly authorized.",
        "Keep integrations limited to systems, credentials, and data sources confirmed during kickoff.",
        "Defer downstream automation, reporting, data migration, and third-party integrations that are not specifically approved for this phase.",
        "Use written change approval before adding new workflows, systems, users, or deliverables.",
    ]


def _markdown_section_text(primary: str | None, fallback_parts: list[str | None]) -> str:
    if primary:
        return primary.strip()
    return "\n\n".join(part.strip() for part in fallback_parts if part and part.strip())


def _deterministic_executive_summary_markdown(client: Client | None, qa: list[QARecord]) -> str:
    contact = client.contact_name.split()[0] if client and client.contact_name else "Client"
    pain = _executive_pain_summary(_answer_text(qa, "what_is_your_pain"))
    solution = _executive_solution_summary(_answer_text(qa, "how_will_this_solve"))
    outcome = _executive_outcome_summary(_answer_text(qa, "why_should_you_do_this"))
    return (
        f"{contact},\n\n"
        "Thank you for the opportunity to provide this proposal.\n\n"
        f"Based on the information available in this workspace, the core issue appears to be {pain}. "
        "The first step should be a controlled phase that confirms the workflow, defines the deliverables, and avoids "
        "adding scope that has not been validated with your team.\n\n"
        f"To solve this, I recommend {solution}. This gives us a practical first phase with clear boundaries, a reviewable "
        "delivery path, and room to expand only after the initial work is approved.\n\n"
        f"The reason to do this now is straightforward: {outcome}. Once the first phase is accepted, we can evaluate "
        "additional automation, integration, reporting, or product work as separate approved scope.\n\n"
        "To get started, we should confirm the kickoff date, required access, source materials, and acceptance criteria. "
        "After that, Hoyack can begin execution against the approved first-phase scope.\n\n"
        f"{EXECUTIVE_SIGNATURE_BLOCK}"
    )


def _msa_markdown(msa_template: str | None = DEFAULT_MSA_FILENAME, client: Client | None = None, proposal: Proposal | None = None, draft: ProposalDraft | None = None) -> str:
    filled = _fill_msa_template(read_msa_template(msa_template), proposal, client, draft)
    return _upwork_safe_text(_populate_msa_customer_fields(filled, client), proposal, client)


def _experience_markdown(draft) -> str:
    """Relevant Experience bullets, written from the company library snapshot (never by the model)."""
    entries = getattr(draft, "relevant_experience", None) or []
    return "\n".join(f"- **{entry.title}**: {entry.text}" for entry in entries)


def _pricing_text(proposal: Proposal | None, draft: ProposalDraft) -> str:
    """The draft's Pricing section plus the optional ongoing-support offer, computed from its total."""
    from app.services.support_pricing import pricing_paragraph, support_terms

    terms = support_terms(proposal, draft)
    return f"{draft.pricing.rstrip()}\n\n{pricing_paragraph(terms)}" if terms else draft.pricing


def _fill_msa_template(text: str, proposal: Proposal | None, client: Client | None, draft: ProposalDraft | None) -> str:
    """Fill {{placeholder}} templates (MSA-2026); templates without placeholders (MSA-2024) pass through unchanged."""
    if "{{" not in text:
        return text
    from app.services.msa_fields import fill_msa, msa_field_values

    return fill_msa(text, msa_field_values(proposal, client, draft if isinstance(draft, ProposalDraft) else None))[0]


def _schedules_bound(proposal: Proposal | None) -> bool:
    """True when the attached MSA has a Statement of Work that takes the exhibit tables as schedules."""
    if proposal is None or _msa_hidden(proposal):
        return False
    if not resolve_msa_path(proposal.msa_template).exists():
        return False
    from app.services.msa_fields import binds_schedules

    return binds_schedules(read_msa_template(proposal.msa_template))


def _body_exhibits(proposal: Proposal | None, draft) -> list:
    """Tables printed in the proposal body as Appendices: none when they bind into the MSA SOW."""
    exhibits = getattr(draft, "exhibits", None) or []
    return [] if not exhibits or _schedules_bound(proposal) else exhibits


def _populate_msa_customer_fields(msa_text: str, client: Client | None) -> str:
    if not client:
        return msa_text
    customer_name = _escape_msa_value(client.company_name)
    customer_address = _escape_msa_value(client.address)
    if customer_name:
        msa_text = re.sub(
            r"and\s+\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_",
            f"and {customer_name}",
            msa_text,
            count=1,
        )
        msa_text = msa_text.replace("| Customer | Hoyack LLC |", f"| {customer_name} | Hoyack LLC |")
    if customer_address:
        msa_text = re.sub(
            r"with offices located at\s+\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_",
            f"with offices located at {customer_address}",
            msa_text,
            count=1,
        )
    return msa_text


def _escape_msa_value(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.replace("\\", "").strip())




def _cover_url_line(proposal: Proposal) -> str:
    if proposal.upwork_safe:
        return f'<p class="cover-url">{UPWORK_PLACEHOLDER}</p>'
    return '<p class="cover-url"><a href="http://www.hoyack.com/">www.hoyack.com</a></p>'


def _upwork_safe_value(value: str, proposal: Proposal | None) -> str:
    return UPWORK_PLACEHOLDER if proposal and proposal.upwork_safe else value


def _upwork_safe_text(value: str, proposal: Proposal | None, client: Client | None = None) -> str:
    if not proposal or not proposal.upwork_safe:
        return value
    sanitized = value
    for address in (*HOYACK_ADDRESSES, client.address if client else None):
        if address:
            sanitized = sanitized.replace(address, UPWORK_PLACEHOLDER)
            sanitized = sanitized.replace(_escape_msa_value(address), UPWORK_PLACEHOLDER)
    for pattern in (EMAIL_RE, CALENDLY_RE, URL_RE, PHONE_RE):
        sanitized = pattern.sub(UPWORK_PLACEHOLDER, sanitized)
    return OFFICES_RE.sub(f"with offices located at {UPWORK_PLACEHOLDER} ", sanitized)


def _rstrip_lines(lines: list[str]) -> list[str]:
    return [line.rstrip() if isinstance(line, str) else line for line in lines]


def _set_document_defaults(doc: Document) -> None:
    section = doc.sections[0]
    section.different_first_page_header_footer = True
    section.top_margin = Inches(0.75)
    section.bottom_margin = Inches(0.75)
    section.left_margin = Inches(0.8)
    section.right_margin = Inches(0.8)
    style = doc.styles["Normal"]
    style.font.name = "Aptos"
    style.font.size = Pt(10.5)


def _add_docx_footer(doc: Document) -> None:
    footer = doc.sections[0].footer
    paragraph = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.add_run("- page ")
    _add_field(paragraph, "PAGE")
    paragraph.add_run(" of ")
    _add_field(paragraph, "NUMPAGES")
    paragraph.add_run(" -")
    for run in paragraph.runs:
        run.font.size = Pt(9)
        run.font.color.rgb = RGBColor(107, 114, 128)


def _add_field(paragraph, field_name: str) -> None:
    run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = field_name
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    text = OxmlElement("w:t")
    text.text = "1"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.extend([begin, instr, separate, text, end])


def _add_complex_field(paragraph, instruction: str, placeholder: str) -> None:
    run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = instruction
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    text = OxmlElement("w:t")
    text.text = placeholder
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.extend([begin, instr, separate, text, end])


LOGGER = logging.getLogger("app.document_service")

# python-docx embeds only these. Browsers render far more, which is why a WEBP
# logo previews fine in HTML and PDF but blows up the DOCX export.
DOCX_NATIVE_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}


def _docx_safe_image(path: Path) -> Path | None:
    """Return an image python-docx can embed, converting when necessary.

    Returns None when the file cannot be read at all, so the caller can skip it
    rather than fail the whole export.
    """
    if path.suffix.lower() in DOCX_NATIVE_IMAGE_SUFFIXES:
        return path
    converted = path.with_suffix(".docx.png")
    if converted.exists() and converted.stat().st_mtime >= path.stat().st_mtime:
        return converted
    try:
        from PIL import Image

        with Image.open(path) as image:
            image.convert("RGBA").save(converted, format="PNG")
        return converted
    except Exception as exc:
        LOGGER.warning("could not convert %s for DOCX embedding: %s", path, exc)
        return None


def _add_picture_safely(doc: Document, path: Path, **size: object):
    """Embed an image, skipping it if it cannot be embedded.

    A logo that python-docx rejects previously raised UnrecognizedImageError and
    returned a 500 for the whole export. A missing logo is a cosmetic problem;
    an unexportable proposal is not.
    """
    usable = _docx_safe_image(path)
    if usable is None:
        return None
    try:
        return _add_centered_paragraph(doc).add_run().add_picture(str(usable), **size)
    except Exception as exc:
        LOGGER.warning("skipping unembeddable image %s: %s", usable, exc)
        return None


def _add_cover_page(doc: Document, proposal: Proposal, client: Client | None, cover=None) -> None:
    client_name = client.company_name if client else "Client"
    client_logo = Path(client.logo_path) if client and client.logo_path else None
    if client_logo and client_logo.exists():
        _add_picture_safely(doc, client_logo, height=Inches(1.0))
    if LOGO_PATH.exists():
        _add_picture_safely(doc, LOGO_PATH, width=Inches(3.4 if cover is not None else 4.9))
    if cover is not None:
        _add_visual_picture(doc, cover, DECORATIVE)
    gap = 3 if cover is not None else 6
    _add_cover_spacer(doc, gap)
    title = _add_centered_paragraph(doc, after=4)
    run = title.add_run(proposal.title)
    run.bold = True
    run.font.size = Pt(24)
    run.font.color.rgb = RGBColor(34, 34, 34)
    _add_cover_spacer(doc, 3)
    proposal_for = _add_centered_paragraph(doc, after=1)
    proposal_for.add_run("Proposal For:").bold = True
    _add_brand_text(doc, client_name)
    _add_cover_spacer(doc, gap)
    prepared = _add_centered_paragraph(doc, after=6)
    prepared.add_run("Prepared by: Brandon Cross").bold = True
    company = _add_centered_paragraph(doc, after=0)
    company.add_run("Hoyack, LLC\n")
    company.add_run(f"{_upwork_safe_value('118 Broadway', proposal)}\n")
    company.add_run(f"{_upwork_safe_value('Suite 221', proposal)}\n")
    company.add_run(_upwork_safe_value("San Antonio, Texas 78205", proposal))
    _add_cover_spacer(doc, gap)
    website = _add_centered_paragraph(doc, after=6)
    website.add_run(_upwork_safe_value("www.hoyack.com", proposal))
    version = _add_centered_paragraph(doc, after=0)
    version.add_run(f"Prepared {datetime.now().strftime('%B %-d, %Y')}").bold = True
    doc.add_page_break()


def _add_centered_paragraph(doc: Document, after: int = 0):
    paragraph = doc.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.paragraph_format.space_before = Pt(0)
    paragraph.paragraph_format.space_after = Pt(after)
    return paragraph


def _add_cover_spacer(doc: Document, points: int) -> None:
    paragraph = _add_centered_paragraph(doc, after=points)
    run = paragraph.add_run("")
    run.font.size = Pt(1)


def _add_brand_text(doc: Document, text: str) -> None:
    paragraph = _add_centered_paragraph(doc, after=0)
    run = paragraph.add_run(text)
    run.bold = True
    run.font.size = Pt(18)
    run.font.color.rgb = BRAND_BLUE


def _add_table_of_contents(
    doc: Document,
    toc_pages: dict[str, int] | None = None,
    toc_items: list[str] | None = None,
) -> None:
    _add_section_heading(doc, "Table of Contents")
    table = doc.add_table(rows=0, cols=2)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True
    for item in toc_items if toc_items is not None else TOC_ITEMS:
        row = table.add_row().cells
        row[0].text = item
        row[1].text = str(toc_pages.get(item, "")) if toc_pages else ""
        for paragraph in row[1].paragraphs:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_after = Pt(12)


def _add_version_history(doc: Document, proposal: Proposal) -> None:
    _add_section_heading(doc, "Document Version History")
    table = doc.add_table(rows=1, cols=4)
    table.style = "Table Grid"
    for cell, value in zip(table.rows[0].cells, ["Date", "Version", "Author", "Description"], strict=True):
        cell.text = value
    row = table.add_row().cells
    row[0].text = datetime.now().strftime("%-m/%-d/%Y")
    row[1].text = proposal.version
    row[2].text = "Brandon Cross"
    row[3].text = "Initial Draft"
    _format_docx_table(table)
    doc.add_paragraph()


def _add_section_heading(doc: Document, text: str, level: int = 1, page_break_before: bool = False) -> Paragraph:
    if page_break_before:
        doc.add_page_break()
    heading = doc.add_heading(text, level=level)
    for run in heading.runs:
        run.font.color.rgb = BRAND_BLUE if level == 1 else RGBColor(34, 34, 34)
    return heading


def _append_msa(doc: Document, msa_template: str | None = DEFAULT_MSA_FILENAME, client: Client | None = None, proposal: Proposal | None = None, draft: ProposalDraft | None = None) -> None:
    _add_section_heading(doc, "Master Services Agreement")
    seen_msa_heading = False
    pending_table: list[list[str]] = []

    def flush_table() -> None:
        nonlocal pending_table
        if not pending_table:
            return
        rows = pending_table
        pending_table = []
        if len(rows) >= 2 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in rows[1]):
            rows = [rows[0], *rows[2:]]
        if not rows:
            return
        table = doc.add_table(rows=1, cols=len(rows[0]))
        table.style = "Table Grid"
        for index, value in enumerate(rows[0]):
            _set_cell_markdown_text(table.rows[0].cells[index], value)
        for row_values in rows[1:]:
            row = table.add_row().cells
            for index, value in enumerate(row_values[: len(row)]):
                _set_cell_markdown_text(row[index], value)
        _format_docx_table(table)
        _format_msa_table(table)

    msa_path = resolve_msa_path(msa_template)
    if not msa_path.exists():
        doc.add_paragraph("MSA template not found.")
        return
    filled = _fill_msa_template(msa_path.read_text(encoding="utf-8"), proposal, client, draft)
    msa_text = _upwork_safe_text(_populate_msa_customer_fields(filled, client), proposal, client)
    for raw_line in msa_text.splitlines():
        line = _clean_markdown(raw_line)
        if not line or line == "#":
            flush_table()
            continue
        if line.startswith("|") and line.endswith("|"):
            pending_table.append([cell.strip() for cell in line.strip("|").split("|")])
            continue
        flush_table()
        if line.startswith("# "):
            heading = _clean_markdown(line[2:])
            if heading == "Master Services Agreement" and not seen_msa_heading:
                seen_msa_heading = True
                continue
            _add_section_heading(doc, heading, level=1)
        elif line.startswith("## "):
            _add_section_heading(doc, _clean_markdown(line[3:]), level=2)
        elif line.startswith("### "):
            _add_section_heading(doc, _clean_markdown(line[4:]), level=3)
        elif line.lstrip().startswith(("- ", "* ")):
            doc.add_paragraph(_clean_markdown(line.lstrip()[2:]), style="List Bullet")
        elif line.lstrip()[:2].replace(".", "").isdigit() and "." in line.lstrip()[:4]:
            doc.add_paragraph(line.lstrip(), style="List Number")
        else:
            doc.add_paragraph(line)
    flush_table()


def _format_docx_table(table, header: bool = True) -> None:
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True
    for row_index, row in enumerate(table.rows):
        row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
        row.height = Inches(0.28)
        for cell in row.cells:
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
            _set_cell_margins(cell, top=90, bottom=90, start=110, end=110)
            if header and row_index == 0:
                _shade_cell(cell, "EEF2FF")
            for paragraph in cell.paragraphs:
                paragraph.paragraph_format.space_before = Pt(0)
                paragraph.paragraph_format.space_after = Pt(2)
                for run in paragraph.runs:
                    run.font.size = Pt(9)
                    if header and row_index == 0:
                        run.bold = True
                        run.font.color.rgb = RGBColor(31, 41, 55)

    _apply_pricing_column_widths(table)


def _apply_pricing_column_widths(table) -> None:
    if not table.rows or len(table.rows[0].cells) != 5:
        return
    headings = [cell.text.strip().lower() for cell in table.rows[0].cells]
    if headings != ["milestone", "scope", "hours", "estimate", "notes"]:
        return
    widths = [1.15, 2.45, 0.58, 0.82, 1.35]
    for row in table.rows:
        for cell, width in zip(row.cells, widths, strict=True):
            cell.width = Inches(width)
            tc_w = cell._tc.get_or_add_tcPr().first_child_found_in("w:tcW")
            if tc_w is None:
                tc_w = OxmlElement("w:tcW")
                cell._tc.get_or_add_tcPr().append(tc_w)
            tc_w.set(qn("w:w"), str(int(width * 1440)))
            tc_w.set(qn("w:type"), "dxa")


def _shade_cell(cell, fill: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shading = tc_pr.find(qn("w:shd"))
    if shading is None:
        shading = OxmlElement("w:shd")
        tc_pr.append(shading)
    shading.set(qn("w:fill"), fill)


def _format_msa_table(table) -> None:
    if len(table.rows[0].cells) < 2 or table.rows[0].cells[1].text != "Hoyack LLC":
        return
    _format_docx_table(table, header=False)
    for row in table.rows:
        row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
        row.height = Inches(0.36)
        for cell in row.cells:
            _set_cell_margins(cell, top=140, bottom=140, start=120, end=120)
    for row in table.rows:
        if not any(cell.text.strip() for cell in row.cells):
            row.height = Inches(0.72)


def _set_cell_markdown_text(cell, value: str) -> None:
    paragraph = cell.paragraphs[0]
    paragraph.clear()
    text = value.strip()
    while text:
        match = re.search(r"\*\*(.+?)\*\*", text)
        if not match:
            paragraph.add_run(_clean_markdown(text))
            break
        if match.start():
            paragraph.add_run(_clean_markdown(text[: match.start()]))
        bold_run = paragraph.add_run(_clean_markdown(match.group(1)))
        bold_run.bold = True
        text = text[match.end() :]


def _set_cell_margins(cell, top: int, bottom: int, start: int, end: int) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = tc_pr.first_child_found_in("w:tcMar")
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for margin_name, value in {"top": top, "bottom": bottom, "start": start, "end": end}.items():
        node = tc_mar.find(qn(f"w:{margin_name}"))
        if node is None:
            node = OxmlElement(f"w:{margin_name}")
            tc_mar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def _clean_markdown(value: str) -> str:
    return (
        value.replace("**", "")
        .replace("\\_", "_")
        .replace("\\#", "#")
        .replace("\\", "")
        .strip()
    )


def _answer_text(records: list[QARecord], key: str) -> str | None:
    record = next((item for item in records if item.question_key == key), None)
    return record.answer if record else None


def _add_answer(doc: Document, records: list[QARecord], key: str) -> None:
    answer = _answer_text(records, key)
    if answer:
        doc.add_paragraph(answer)


def _add_chart_picture(doc: Document, image) -> None:
    """A chart as a 6.5 in PNG picture described by its alt text, then a small grey caption (WS4)."""
    picture = _add_picture_safely(doc, Path(image.png_path), width=Inches(6.5))
    if picture is None:
        return
    picture._inline.docPr.set("descr", image.alt)
    caption = doc.add_paragraph()
    run = caption.add_run(image.caption)
    run.font.size = Pt(9)
    run.font.color.rgb = RGBColor(107, 114, 128)


DECORATIVE = "Decorative illustration"


def _add_visual_picture(doc: Document, placed, description: str):
    """A 6.5 in visual (WS5) described for screen readers; None when the file cannot be embedded."""
    picture = _add_picture_safely(doc, Path(placed.print_path), width=Inches(6.5))
    if picture is not None:
        picture._inline.docPr.set("descr", description)
    return picture


def _add_banner(doc: Document, heading, visuals, key: str) -> None:
    placed = visuals.placed.get(key) if visuals else None
    if placed is None:
        return
    heading.paragraph_format.keep_with_next = True
    _add_visual_picture(doc, placed, DECORATIVE)


def _add_concepts(doc: Document, visuals) -> None:
    from app.services.visuals.slots import CONCEPT_KEYS

    for key in CONCEPT_KEYS:
        placed = visuals.placed.get(key) if visuals else None
        if placed is None:
            continue
        picture = _add_visual_picture(doc, placed, placed.caption or DECORATIVE)
        if picture is None or not placed.caption:
            continue
        doc.paragraphs[-1].paragraph_format.keep_with_next = True
        caption = doc.add_paragraph()
        run = caption.add_run(f"Concept: {placed.caption}")
        run.font.size = Pt(9)
        run.font.color.rgb = RGBColor(107, 114, 128)


def _add_multiline_text(doc: Document, text: str, charts: dict | None = None, bold_labels: bool = False) -> None:
    """bold_labels (the glance page): a line that is only **bold** text becomes a bold run, as the print HTML shows it."""
    pending_table: list[list[str]] = []
    in_signature = False

    def flush_table() -> None:
        nonlocal pending_table
        if not pending_table:
            return
        rows = pending_table
        pending_table = []
        if len(rows) >= 2 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in rows[1]):
            rows = [rows[0], *rows[2:]]
        if not rows:
            return
        table = doc.add_table(rows=1, cols=len(rows[0]))
        table.style = "Table Grid"
        for index, value in enumerate(rows[0]):
            table.rows[0].cells[index].text = _clean_markdown(value)
        for row_values in rows[1:]:
            row = table.add_row().cells
            for index, value in enumerate(row_values[: len(row)]):
                row[index].text = _clean_markdown(value)
        _format_docx_table(table)

    for line in text.splitlines():
        stripped = line.strip()
        if in_signature:
            if stripped:
                doc.add_paragraph(_clean_markdown(stripped))
            else:
                doc.add_paragraph()
            continue
        if stripped == "-Brandon Cross":
            flush_table()
            doc.add_paragraph(stripped)
            in_signature = True
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            pending_table.append([cell.strip() for cell in stripped.strip("|").split("|")])
            continue
        flush_table()
        if CHART_MARKER_RE.match(stripped):
            image = _chart_image(charts, stripped)
            if image is not None:
                _add_chart_picture(doc, image)
            continue
        bullet = re.match(r"^[-*]\s+(.*)$", stripped)
        numbered = re.match(r"^\d+\.\s+(.*)$", stripped)
        # Markdown # / ## / ### lines become Word headings in every body this renders (standard section bodies and the
        # Gov MSA attachment alike), so authored sub-headings are not exported as raw markdown.
        heading = re.match(r"^(#{1,3})\s+(.*)$", stripped)
        if heading:
            _add_section_heading(doc, _clean_markdown(heading.group(2)), level=len(heading.group(1)))
        elif bullet:
            doc.add_paragraph(_clean_markdown(bullet.group(1)), style="List Bullet")
        elif numbered:
            doc.add_paragraph(_clean_markdown(numbered.group(1)), style="List Number")
        elif bold_labels and re.fullmatch(r"\*\*(.+?)\*\*", stripped):
            doc.add_paragraph().add_run(_clean_markdown(stripped)).bold = True
        elif stripped:
            doc.add_paragraph(_clean_markdown(stripped))
    flush_table()


def _add_deterministic_executive_summary(doc: Document, client: Client | None, qa: list[QARecord]) -> None:
    contact = client.contact_name.split()[0] if client and client.contact_name else "Client"
    pain = _executive_pain_summary(_answer_text(qa, "what_is_your_pain"))
    solution = _executive_solution_summary(_answer_text(qa, "how_will_this_solve"))
    outcome = _executive_outcome_summary(_answer_text(qa, "why_should_you_do_this"))
    doc.add_paragraph(f"{contact},")
    doc.add_paragraph("Thank you for the opportunity to provide this proposal.")
    doc.add_paragraph(
        f"Based on the information available in this workspace, the core issue appears to be {pain}. "
        "The first step should be a controlled phase that confirms the workflow, defines the deliverables, and avoids "
        "adding scope that has not been validated with your team."
    )
    doc.add_paragraph(
        f"To solve this, I recommend {solution}. This gives us a practical first phase with clear boundaries, a reviewable "
        "delivery path, and room to expand only after the initial work is approved."
    )
    doc.add_paragraph(
        f"The reason to do this now is straightforward: {outcome}. "
        "Once the first phase is accepted, we can evaluate additional automation, integration, reporting, or product work "
        "as separate approved scope."
    )
    doc.add_paragraph(
        "To get started, we should confirm the kickoff date, required access, source materials, and acceptance criteria. "
        "After that, Hoyack can begin execution against the approved first-phase scope."
    )
    signature = doc.add_paragraph()
    for line in EXECUTIVE_SIGNATURE_BLOCK.splitlines():
        signature.add_run(f"{line}\n")


def _executive_pain_summary(answer: str | None) -> str:
    if not answer:
        return "the business problem that still needs to be fully documented"
    if "Pencil Copies" in answer:
        return (
            "that the Pencil Copies process depends on manual catalog research, repeated data entry, "
            "vendor-specific ordering steps, QuickBooks entry, purchase tracking, and follow-up documentation"
        )
    return answer.rstrip(".")


def _executive_solution_summary(answer: str | None) -> str:
    if not answer:
        return "a practical first phase around the confirmed requirements and workflow"
    if "researcher assistant" in answer or "Pencil Copy" in answer:
        return (
            "an agentic AI harness that gives designers a researcher assistant, captures structured product information, "
            "and uses that output to help create the Pencil Copy/BOM from a template"
        )
    return answer.rstrip(".")


def _executive_outcome_summary(answer: str | None) -> str:
    if not answer:
        return "it gives the project a clear start, measurable acceptance criteria, and controlled scope"
    if "Finishing Touches" in answer and "protects the creative design process" in answer:
        return (
            "it protects the creative design process while reducing operational drag around research, data entry, "
            "ordering, and tracking"
        )
    return answer.rstrip(".")
