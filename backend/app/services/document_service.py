import html
import base64
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, Literal
from uuid import UUID, uuid4
from datetime import datetime

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from docx.text.paragraph import Paragraph
from pypdf import PdfReader
from sqlmodel import Session, select

from app.core import auth
from app.core.config import get_settings
from app.models import Client, GeneratedDocument, PricingModel, Proposal, QARecord
from app.schemas.proposal_writer import ProposalDraft
from app.services import client_assets, file_store
from app.services import charts as chart_service
from app.services.charts import choices as chart_choices
from app.services import design_tokens, docx_theme, engagement_binding
from app.schemas.defaults_snapshot import MsaFieldDefaults
from app.services.design_tokens import HOYACK, PLAIN, Theme
from app.services import engagement, greeting
from app.services.engagement import GLANCE_HEADING, OUT_OF_SCOPE_POINTER, glance_markdown
from app.services import exhibits as exhibits_service
from app.services.estimates.store import prices, types_prices
from app.services.commercial import (PRICES_NOT_SHOWN, SUPPORT_PRICE_NOT_SHOWN, TYPED_PRICES_LINE, draft_hides_prices, earliest_open_day,
                                     estimate_hides_prices, stamp_valid_until, unstamped_on_failure, validity_sentence, workspace_now,
                                     workspace_today)
from app.services.offers import export_guard
from app.services.company_profile import get_profile, prepared_by
from app.services.export_check import extract
from app.services.engine_pricing import bind_standard, draft_run_mismatch, stale_reason
from app.services.engine_pricing_render import MARKER_RE as CHART_MARKER_RE
from app.services.export_check.facts import priced_delivery_block_facts, standard_facts
from app.services.export_check.gate import finish
from app.services.document_storage import _slug, artifact_name, claim, discarded_on_failure, proposal_directory
from app.services.visuals import placement as visual_placement
from app.services.export_check.patterns import CONTACT_PATTERNS, OFFICES_RE, address_pattern
from app.services.identity import (cover_lines, cover_url, current_identity, export_name, in_export_voice, known_signatures,
                                   logo_paths, render_signature, render_upwork_signature, scrub_addresses,
                                   with_export_identity)
from app.services.org_settings_seed import HOYACK_SIGNATURE
from app.services.layout import editor
from app.services.layout.holes import LIMITS, Limits
from app.services.layout.measure import LayoutMeasure, PageFill, measure_pdf, sentinel_html
from app.services.layout.overrides import (LayoutOverrides, SectionInsert, SectionReplace, is_signature_end,
                                           is_signature_start, survives_replacement)
from app.services.layout.kit import LayoutKit, _cells, _text_rule_hits
from app.services.layout.registry import variety_seed
from app.services.layout.repair import REPAGINATED_NOTE, TEXT_RULE, Redraw, filler_candidates, run_layout_pass, table_figures
from app.services.layout.table_measure import measure_tables
from app.services.layout.report import KitState
from app.services.msa_template_service import (
    DEFAULT_MSA_FILENAME, library_session, library_text, read_msa_template, resolve_msa_path,
)
from app.services import proposal_contracts
from app.services.proposal_writer_service import executive_signature
from app.services.proposal_writer_service import _latest_writer_run, latest_proposal_draft

REPO_ROOT = Path(__file__).resolve().parents[3]
LOGO_PATH = REPO_ROOT / "assets" / "logo-light.png"
# Dev switch (scripts/render_samples.py --layout off, the "before" of the before/after render): off is today's two renders,
# no sentinels and no layout pass. The API never turns it off.
LAYOUT_PASS_ENABLED: bool = True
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
# The renderer's page-unit model for compact packing (rendering only; the Markdown's glance trim ladder keeps its own
# frozen copy in engagement.py). Recalibrated 2026-10-22 for the WS13 type (Open Sans 10.5/1.45 body, Teko 26 pt
# headings, 0.75/0.85 in margins) on six PDFs rendered before (e65facd) and after: the WS10 pipeline standard scenario,
# LMI v2 (18f8d1b0, live DB, read-only), a two-milestone model-basis draft, the three-milestone `standard_bound` draft
# and the engine `offered` draft (real and fake charts). Measured, pages per section (last-page fill), before -> after:
#   pipeline   18 -> 18 pages; nothing packs before or after; glance 1 (0.93 -> 0.86), Overview 2 (0.24 -> 0.22),
#              Issues 1 (0.72 -> 0.88), Solutions 2 (0.87 -> 0.90), Scope 1 (0.15 -> 0.18), Pricing 1 (0.97 -> 0.99),
#              Executive Summary 2 (0.18 -> 0.14).
#   LMI v2     16 -> 16 pages; Experience+Scope pack before and after (0.54 -> 0.65); glance 2 pages before and after
#              (the 5-milestone, 10-invoice body plus its chart never fit one page); Pricing 4 (0.81 -> 0.46).
#   two-ms      8 -> 8 pages; Overview+Issues+Solutions+Scope pack (0.53 -> 0.59); glance 1 (0.93 -> 0.87); Pricing 1.
#   model3      8 -> 8 pages; same four pack (0.35 -> 0.40); glance 1 (0.96 -> 0.91); Pricing 1 (0.98 -> 0.99).
#   offered    11 -> 9 pages (real charts): glance 2 (spilled 0.04) -> 1 (0.98); Pricing 3 (0.46) -> 2 (0.96);
#              with the fake chart renderer 10 -> 9: Pricing 3 (spilled 0.02) -> 2 (0.79).
# Packing decisions are identical on every fixture. No section gained a page and three lost one. The spec's "no
# section's last page emptier than before" is read as "no new near-empty trailing page" (controller ruling R11): a fill
# that drops because the type sets shorter while the page count stays equal or falls (pipeline Overview, Executive
# Summary; LMI Pricing, Appendices) is accepted. The fit itself came from spacing in design_tokens (glance chart capped at 1.9 in, tighter table cells,
# callouts and chart margins), not from these constants.
# Unit figures here are at the old 240 heading weight (the same sections score 20 more at 260: 4,184 -> 4,204).
# Prose runs about 3,400 units a page in both types (pipeline Overview 4,184 units = 1.22 pages, Issues 3,074 = 0.88),
# so the capacity stays. A heading-only packed section costs 0.10 page now against 0.0875 before: the Teko heading with
# its rule and the compact gap is about 255 units (it was about 220), hence 240 -> 260. Table rows print at ~19 pt
# (~95 units) and list items carry ~55 units of overhead, below the 150 / 70 weights, which stay as the conservative
# side. The capped glance chart is ~0.22 page and the engine Pricing charts 0.2-0.3 page, under CHART_PRINT_UNITS, which
# stays too: a lower figure could pack a Pricing section that then overflows its page.
PAGE_UNIT_CAPACITY = 3300
SECTION_HEADING_UNITS = 260
TABLE_ROW_PRINT_UNITS = 150
LIST_ROW_PRINT_UNITS = 70
SCOPE_SECTION_HEADING = "Scope Limitations (Phase 1)"
EXPERIENCE_SECTION_HEADING = "Relevant Experience"
EXHIBITS_SECTION_HEADING = "Appendices"
# A chart figure (at most about 3 in tall with its caption) counts as roughly a third of a printed page.
CHART_PRINT_UNITS = 1100
# The tile strip above the glance summary (62-72 pt with its margins, measured 2026-10-22: 300-350 units); the
# renderer's estimate only, never the Markdown ladder. Informational: the glance owns its page (ruling R10).
TILES_PRINT_UNITS = 350
# A table with more body rows than this may break across pages (its header row repeats).
LONG_TABLE_ROWS = 12
# Blocks that print as one unit (spec §5.2): heading text -> (the level whose next heading closes the block, whether the block
# also keeps with the block before it). The MSA's Signatures article; the Statement of Work's Approval block, which pulls the
# block before it onto its page so it never prints alone (rc.3 §3.6, D4). The glance tail starts at its first run-in label.
KEPT_BLOCK_HEADINGS: dict[str, tuple[int, bool]] = {"Signatures": (1, False), "Approval": (2, True)}
GLANCE_TAIL_LABELS = ("Assumptions", "Out of scope")
SCOPE_INTRO = "Phase 1 covers the smallest useful version of the work:"
NEUTRAL_SCOPE_INTRO = "This proposal covers the work described here, within these limits:"
CHART_FIGURE_CSS = design_tokens.CHART_FIGURE_CSS  # Gov imports it from here
VISUAL_CSS = design_tokens.VISUAL_CSS


def footer_left() -> str:
    """The running footer's left text: the export identity's footer ("" leaves the footer's left cell empty)."""
    return current_identity().settings.footer


def _logo_files() -> tuple[Path | None, Path | None]:
    """The export identity's (light, dark) logos (identity.logo_paths: an uploaded file, else the bundled Hoyack file
    under Hoyack's legal name only), an uploaded one fetched from the bucket first and left out when it is not there.
    The bundled light logo is named as today even when the checkout lacks the file."""
    from app.services.image_guard import export_logo

    light, dark = logo_paths(current_identity())

    def present(path: Path | None) -> Path | None:
        if path is None or path == Path(LOGO_PATH):
            return path
        return export_logo(path) if file_store.materialize(path) else None

    return present(light), present(dark)


def _scope_hidden(proposal: Proposal | None) -> bool:
    """True when this proposal suppresses the Scope Limitations section from exports."""
    return bool(proposal is not None and getattr(proposal, "hide_scope_limitations", False))


MSA_SECTION_HEADING = "Master Services Agreement"


def _msa_hidden(proposal: Proposal | None) -> bool:
    """True when this proposal opts out of the MSA (msa_template blank or 'none')."""
    if proposal is None:
        return False
    return (proposal.msa_template or "").strip().lower() in {"", "none"}


def _included(proposal):
    session = library_session(proposal)
    return proposal_contracts.listed_contracts(session, proposal) if session is not None else []


def _contract_headings(proposal):
    entries = _included(proposal)
    if entries:
        return tuple(_clean_markdown(entry.title) for entry in entries)
    return () if _msa_hidden(proposal) else (MSA_SECTION_HEADING,)


def _contract_sections(proposal, client, draft):
    """Yield each library section with its canonical heading and the filled body, without the heading."""
    from app.services.msa_fields import binds_schedules

    first_binding = None
    for entry in _included(proposal):
        title = _clean_markdown(entry.title)
        body = entry.body.lstrip()
        first, _, rest = body.partition("\n")
        if first.startswith("# ") and _clean_markdown(first[2:]).casefold() == title.casefold():
            body = rest.lstrip()
        binds = binds_schedules(body)
        filled = _fill_msa_template(body, proposal, client, draft, schedules_in=first_binding if binds else None)
        if binds and first_binding is None:
            first_binding = title
        yield title, _upwork_safe_text(_populate_msa_customer_fields(filled, client), proposal, client)


def glance_wanted(proposal, draft) -> bool:
    return bool(getattr(proposal, "include_glance", True)) and not getattr(draft, "short_bid", False)


def _glance_schedule(proposal: Proposal | None, draft, *, always: bool = False):
    """The bound engagement schedule when this render prints the glance page (WS12), else None. `always` ignores the
    include_glance and short-bid switches (the review packet always includes the full page)."""
    if proposal is None or not (always or glance_wanted(proposal, draft)):
        return None
    return (getattr(draft, "engagement", None) or {}).get("schedule")


def _typed_glance(proposal: Proposal | None, draft, *, always: bool = False) -> str | None:
    """The simple page of a proposal whose prices a person typed: the items, the totals, the start date, what is left out."""
    if proposal is None or not (always or glance_wanted(proposal, draft)):
        return None
    listed = (getattr(draft, "engagement", None) or {}).get("typed")
    if listed is None:
        return None
    left_out = "" if _scope_hidden(proposal) else engagement.out_of_scope(draft, None)
    return "\n\n".join(part for part in (listed, left_out) if part)


def _glance_body(proposal: Proposal | None, draft, *, always: bool = False) -> str | None:
    """The "Engagement at a Glance" section body (no heading line), or None when the switch is off or there is no
    schedule (Gov, Planning, retired-variant and degenerate drafts). The glance prints the payment table and chart;
    payment terms and support sentences print once, in Pricing."""
    schedule = _glance_schedule(proposal, draft, always=always)
    if schedule is None:
        return _typed_glance(proposal, draft, always=always)
    from app.services import quote

    images = (_draft_charts(draft) or {}).get("images") or {}
    whole = quote.whole_price(proposal, draft)
    body = glance_markdown(schedule, draft, terms_text=draft.engagement.get("terms_text"),
                           scope_hidden=_scope_hidden(proposal), chart="investment" in images, whole=whole)
    before_offer = _states_discount(proposal, draft) or (whole is not None and whole.before_offer)
    return f"{body.rstrip()}\n\n{BEFORE_OFFER}" if before_offer else body


BEFORE_OFFER = "Before the offer in Pricing."  # the glance page keeps the regular price


def _states_discount(proposal: Proposal | None, draft) -> bool:
    from app.services import quote

    return (proposal is not None and quote.discount_percent(proposal, draft) is not None
            and quote.summary(proposal, draft).project_price is not None)


def _toc_items(proposal: Proposal | None, draft: ProposalDraft | None = None, *, glance_always: bool = False) -> list[str]:
    items = list(TOC_ITEMS)
    if _glance_schedule(proposal, draft, always=glance_always) is None and _typed_glance(proposal, draft, always=glance_always) is None:
        items = [item for item in items if item != GLANCE_HEADING]
    if _scope_hidden(proposal):
        items = [item for item in items if item != SCOPE_SECTION_HEADING]
    items = [item for item in items if item != MSA_SECTION_HEADING]
    items.extend(_contract_headings(proposal))
    if not getattr(draft, "relevant_experience", None):
        items = [item for item in items if item != EXPERIENCE_SECTION_HEADING]
    if not _body_exhibits(proposal, draft):
        items = [item for item in items if item != EXHIBITS_SECTION_HEADING]
    return items


class DraftUnavailable(ValueError):
    """An attempted generation has not produced a usable draft for delivery."""


def _gov_export_context(session: Session, proposal_id: UUID):
    from app.schemas.gov import GovProposalDraft
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    draft = latest_proposal_draft(session, proposal_id)
    if isinstance(draft, GovProposalDraft):
        from app.services.engine_pricing import bind_gov
        mask = _chart_mask(proposal, session.get(Client, proposal.client_id))
        return proposal, bind_gov(session, proposal, draft, charts=True, mask=mask)
    if draft is None and proposal.proposal_template == "gov":
        raise ValueError("Generate a valid Gov draft before preview or export")
    if draft is None and _latest_writer_run(session, proposal_id) is not None:
        raise DraftUnavailable("No usable writer draft is available. Check the writer run before previewing or exporting.")
    return None


def _date_export(session: Session, proposal: Proposal) -> None:
    """Before a saved export is written: refuse a chosen date that has passed, then stamp the workspace's default."""
    today = workspace_today(session, proposal)
    export_guard(proposal, open_day=earliest_open_day(session, proposal), session=session)
    stamp_valid_until(session, proposal, today=today)


@with_export_identity
@proposal_contracts.with_render_contracts
@unstamped_on_failure
def generate_docx(session: Session, proposal_id: UUID, *, force: bool = False, output_dir: Path | None = None, persist: bool = True) -> GeneratedDocument:
    gov = _gov_export_context(session, proposal_id)
    if gov:
        from app.services.gov_document_service import export
        return export(session, *gov, "docx", force=force, output_dir=output_dir, persist=persist)
    settings = get_settings()
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    if persist:
        _date_export(session, proposal)
    client = session.get(Client, proposal.client_id)
    qa = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all()
    pricing = session.exec(prices(select(PricingModel).where(PricingModel.proposal_id == proposal_id))).first()
    mask = _chart_mask(proposal, client)
    draft = bind_standard(session, proposal, latest_proposal_draft(session, proposal_id), charts=True, mask=mask)
    draft = engagement_binding.bind(session, proposal, draft, charts=True, mask=mask)
    visuals = _export_visuals(session, proposal, client, draft)

    output_dir = proposal_directory(Path(output_dir or settings.generated_documents_dir), proposal)
    output_dir.mkdir(parents=True, exist_ok=True)
    document_id = uuid4()
    filename = artifact_name(proposal.title, proposal.version, document_id, "docx")
    path = claim(output_dir / filename)
    with discarded_on_failure(path):
        # The same export-text-rule guard the PDF runs (ruling P37), after masking, so both formats carry the same charts (F7).
        charts = _guard_chart_text(_draft_charts(draft))
        title, client_label = _print_header(proposal, client)
        toc_items = _toc_items(proposal, draft)
        # The same numbering the print HTML gives its <h1>s: the TOC sections, through the one shared helper.
        numbers = design_tokens.numbered_sections(
            toc_items, msa_heading=MSA_SECTION_HEADING, contract_headings=_contract_headings(proposal))

        def heading(text: str, page_break_before: bool = True) -> Paragraph:
            return _add_section_heading(doc, text, page_break_before=page_break_before, number=numbers.get(text))

        def figures(text: str) -> "FigureCounter | None":
            number = numbers.get(text)
            return FigureCounter(number) if number is not None else None

        doc = Document()
        docx_theme.apply_styles(doc, HOYACK)
        docx_theme.declare_fonts(doc)
        docx_theme.set_update_fields(doc)
        docx_theme.add_header_footer(doc, header_left=title, header_right=f"Confidential · Prepared for {client_label}",
                                     footer_left=footer_left())
        _add_cover_page(doc, proposal, client, cover=visuals.placed.get("cover") if visuals else None)
        _add_table_of_contents(doc, [(numbers.get(item), item) for item in toc_items])
        _add_version_history(doc, proposal)
        glance = _glance_body(proposal, draft)
        if glance is not None:
            heading(GLANCE_HEADING)
            tiles = _print_tiles(proposal, client, draft)
            if tiles:
                docx_theme.add_tiles(doc, tiles)
            _add_multiline_text(doc, _upwork_safe_text(glance, proposal, client), charts=charts, bold_labels=True,
                                figures=figures(GLANCE_HEADING), dense=True)

        docx_sections = _docx_export_sections(proposal, qa, pricing, draft, visuals=visuals)
        compact_headings = _compact_headings_for_sections(docx_sections)

        heading("Overview & Objectives")
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(draft.overview_objectives, proposal, client),
                                figures=figures("Overview & Objectives"))
        else:
            _add_answer(doc, qa, "what_need_to_accomplish")
            _add_answer(doc, qa, "what_using_today")
            _add_answer(doc, qa, "why_need_this")

        heading("Issues You Face", "Issues You Face" not in compact_headings)
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(draft.issues_you_face, proposal, client), figures=figures("Issues You Face"))
        else:
            _add_answer(doc, qa, "what_is_your_pain")
            _add_answer(doc, qa, "where_are_the_problems")

        heading("Solutions That Define Success", "Solutions That Define Success" not in compact_headings)
        solution_figures = figures("Solutions That Define Success")
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(draft.solutions_that_define_success, proposal, client),
                                figures=solution_figures)
        else:
            _add_answer(doc, qa, "what_will_it_take")
            _add_answer(doc, qa, "how_will_this_solve")
            _add_answer(doc, qa, "alternatives_tradeoffs")

        experience_text = _experience_markdown(draft)
        if experience_text:
            heading(EXPERIENCE_SECTION_HEADING, EXPERIENCE_SECTION_HEADING not in compact_headings)
            _add_multiline_text(doc, _upwork_safe_text(experience_text, proposal, client), figures=figures(EXPERIENCE_SECTION_HEADING))
        if not _scope_hidden(proposal):
            heading(SCOPE_SECTION_HEADING, SCOPE_SECTION_HEADING not in compact_headings)
            doc.add_paragraph(_default_scope_intro(proposal), style=docx_theme.DENSE_STYLE)
            scope_items = draft.scope_limitations if draft else _default_scope_items(proposal)
            for item in scope_items:
                _dense_item(doc.add_paragraph(item, style="List Bullet"), True)

        heading("Pricing", "Pricing" not in compact_headings)
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(_pricing_text(proposal, draft), proposal, client), charts=charts,
                                figures=figures("Pricing"))
        elif hidden_estimate := _hidden_estimate(proposal, pricing):
            _add_multiline_text(doc, _upwork_safe_text(hidden_estimate, proposal, client), figures=figures("Pricing"))
        elif pricing:
            table = doc.add_table(rows=1, cols=2)
            table.style = "Table Grid"
            table.rows[0].cells[0].text = "Item"
            table.rows[0].cells[1].text = "Amount"
            for label, value in [
                ("Recommended model", pricing.model_type),
                ("Total project budget", f"${pricing.total_project_budget:,.2f}"),
                ("Project deposit", f"${pricing.deposit_amount:,.2f}"),
                ("Work each week", f"${pricing.weekly_burn:,.2f}"),
                ("Timeline", engagement.weeks_text(pricing.timeline_weeks)),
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
            heading(EXHIBITS_SECTION_HEADING, EXHIBITS_SECTION_HEADING not in compact_headings)
            exhibit_figures = figures(EXHIBITS_SECTION_HEADING)
            for index, item in enumerate(body_exhibits):
                _add_section_heading(doc, _upwork_safe_text(exhibits_service.exhibit_heading(index, item), proposal, client), level=2)
                if item.intro.strip():
                    doc.add_paragraph(_upwork_safe_text(item.intro.strip(), proposal, client), style=docx_theme.DENSE_STYLE)
                _add_multiline_text(doc, _upwork_safe_text(exhibits_service.exhibit_table_markdown(item), proposal, client),
                                    figures=exhibit_figures, dense=True)

        heading("Executive Summary", "Executive Summary" not in compact_headings)
        if draft:
            _add_multiline_text(doc, _upwork_safe_text(_letter(draft), proposal, client), figures=figures("Executive Summary"))
        else:
            _add_deterministic_executive_summary(doc, client, qa, proposal)

        for name, body in _contract_sections(proposal, client, draft):
            doc.add_page_break()
            _append_contract(doc, name, body)
        if not _included(proposal) and not _msa_hidden(proposal):
            doc.add_page_break()
            _append_msa(doc, proposal.msa_template, client, proposal, draft)
        doc.save(path)

        facts = standard_facts(proposal, client, pricing, draft, "docx", get_profile(session, proposal.organization_id), engine_stale=stale_reason(session, proposal, draft),
                              engine_run_changed=draft_run_mismatch(session, proposal, draft),
                              chart_omissions=chart_choices.export_notes(proposal, (charts or {}).get("omitted", []), TEXT_RULE),
                              visual_pending=visuals.pending if visuals else (), visual_ready=visuals.ready if visuals else None,
                              **priced_delivery_block_facts(session, proposal, draft))
        return finish(session, proposal_id=proposal_id, document_id=document_id, fmt="docx", path=path, filename=filename,
                      version=proposal.version, text=extract.from_docx(path), facts=facts, force=force, persist=persist)


@with_export_identity
@proposal_contracts.with_render_contracts
def render_preview_html(session: Session, proposal_id: UUID, fonts: Literal["url", "data"] = "url") -> str:
    """The print HTML of the preview (web, MCP get_document_preview, sales funnel). Its charts are inline SVG, so they are
    drawn SVG only (FB-32): one Chromium launch per missing chart, and no PNG an export would fill in later.
    fonts="url" (the default: MCP and the sales funnel) links the fonts route; "data" embeds the five font files as data
    URIs (about a megabyte), for the web preview's sandboxed frame, whose CSP allows no font URL. The Gov preview has its
    own font rules and ignores it. Callers that want the cache use app.services.preview_cache.preview_html."""
    with chart_service.render.svg_only():
        return _render_preview_html(session, proposal_id, fonts)


def _client_logo_uri(client: Client | None) -> str | None:
    """Only the client record can supply the image. Never resolve a path from the draft or contract."""
    from app.services.image_guard import LOGO_MAX_BYTES, ImageRejected, logo_png

    path = client_assets.logo_path(client) if client else None
    if not path or not file_store.materialize(path):
        return None
    try:
        with path.open("rb") as stream:
            png = logo_png(stream.read(LOGO_MAX_BYTES))
    except (ImageRejected, OSError):
        return None
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _render_preview_html(session: Session, proposal_id: UUID, fonts: Literal["url", "data"] = "url") -> str:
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
    pricing = session.exec(prices(select(PricingModel).where(PricingModel.proposal_id == proposal_id))).first()
    mask = _chart_mask(proposal, session.get(Client, proposal.client_id))  # the two filters of the files, so the three agree
    draft = bind_standard(session, proposal, latest_proposal_draft(session, proposal_id), charts=True, mask=mask)
    draft = engagement_binding.bind(session, proposal, draft, charts=True, mask=mask)
    if getattr(draft, "engine_charts", None):
        draft = draft.model_copy(update={"engine_charts": _guard_chart_text(draft.engine_charts)})
    visuals = _export_visuals(session, proposal, client, draft)
    output_dir = Path(settings.generated_documents_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    markdown = _render_markdown(proposal, client, qa, pricing, draft, output_dir, visuals=visuals)
    return _markdown_text_to_print_html(markdown, output_dir, f"{_slug(proposal.title)}-{proposal.version}", preview=True,
                                        client_logo_uri=_client_logo_uri(client), charts=_draft_charts(draft), visuals=visuals, header=_print_header(proposal, client),
                                        contract_headings=_contract_headings(proposal),
                                        fonts=design_tokens.font_face_css(fonts), tiles=_print_tiles(proposal, client, draft))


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
    pricing = session.exec(prices(select(PricingModel).where(PricingModel.proposal_id == proposal_id))).first()
    mask = _chart_mask(proposal, client)
    draft = bind_standard(session, proposal, latest_proposal_draft(session, proposal_id), charts=True, mask=mask)
    draft = engagement_binding.bind(session, proposal, draft, charts=True, mask=mask)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = _markdown_export_path(proposal, output_dir, document_id)
    visuals = _export_visuals(session, proposal, client, draft)
    markdown = _render_markdown(proposal, client, qa, pricing, draft, output_dir, visuals=visuals)
    if chart_links:
        # The export text rules guard these charts as they guard the PDF's and the DOCX's (OI-LC2): the same charts drop.
        markdown = _chart_markdown_links(markdown, _guard_chart_text(_draft_charts(draft)), output_dir)
        markdown = visual_placement.markdown_export_lines(markdown, visuals)
    path.write_text(markdown, encoding="utf-8")
    return proposal, client, pricing, draft, path, visuals


@with_export_identity
@proposal_contracts.with_render_contracts
@unstamped_on_failure
def generate_markdown(session: Session, proposal_id: UUID, *, force: bool = False, output_dir: Path | None = None, persist: bool = True) -> GeneratedDocument:
    gov = _gov_export_context(session, proposal_id)
    if gov:
        from app.services.gov_document_service import export
        return export(session, *gov, "md", force=force, output_dir=output_dir, persist=persist)
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    if persist:
        _date_export(session, proposal)
    directory = proposal_directory(Path(output_dir or get_settings().generated_documents_dir), proposal)
    document_id = uuid4()
    proposal, client, pricing, draft, path, visuals = _write_markdown_file(session, proposal_id, directory, document_id, chart_links=True)
    with discarded_on_failure(path):
        facts = standard_facts(proposal, client, pricing, draft, "md", get_profile(session, proposal.organization_id), engine_stale=stale_reason(session, proposal, draft),
                               engine_run_changed=draft_run_mismatch(session, proposal, draft),
                               chart_omissions=chart_choices.export_notes(
                                   proposal, (_guard_chart_text(_draft_charts(draft)) or {}).get("omitted", []), TEXT_RULE),
                               visual_pending=visuals.pending if visuals else (), visual_ready=visuals.ready if visuals else None,
                               **priced_delivery_block_facts(session, proposal, draft))
        return finish(session, proposal_id=proposal_id, document_id=document_id, fmt="md", path=path, filename=path.name,
                      version=proposal.version, text=extract.from_markdown(path.read_text(encoding="utf-8")), facts=facts,
                      force=force, persist=persist)


@with_export_identity
@proposal_contracts.with_render_contracts
@unstamped_on_failure
def generate_pdf(session: Session, proposal_id: UUID, *, force: bool = False, output_dir: Path | None = None, persist: bool = True,
                 limits: Limits = LIMITS, capture_print: Callable[[str], None] | None = None) -> GeneratedDocument:
    gov = _gov_export_context(session, proposal_id)
    if gov:
        from app.services.gov_document_service import export
        return export(session, *gov, "pdf", force=force, output_dir=output_dir, persist=persist)
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    if persist:
        _date_export(session, proposal)
    directory = proposal_directory(Path(output_dir or get_settings().generated_documents_dir), proposal)
    directory.mkdir(parents=True, exist_ok=True)
    document_id = uuid4()
    # The PDF and its intermediates share the Markdown's stem. All of them are claimed before anything is written, so
    # none replaces an existing file and a collision leaves nothing behind. Only the PDF stays: finish() removes the
    # Markdown and the print HTML, the draft PDF goes once the layout pass is done, and a failure removes them all.
    stem = Path(artifact_name(proposal.title, proposal.version, document_id, "md")).stem
    markdown_target, pdf_path, html_path, draft_pdf_path = (
        claim(directory / f"{stem}{suffix}") for suffix in (".md", ".pdf", ".print.html", ".draft.pdf"))
    # The print HTML's <title> (the PDF's Title) is the one the preview uses, without the row's id.
    title = f"{_slug(proposal.title)}-{proposal.version}"
    with discarded_on_failure(markdown_target, pdf_path, html_path, draft_pdf_path):
        proposal, client, pricing, draft, markdown_path, visuals = _write_markdown_file(session, proposal_id, directory, document_id)
        mask = _chart_mask(proposal, client)
        # Today's charts pass the export text rules before anything counts them (ruling P37): a chart dropped here has no marker line in
        # the section texts and takes no part of the chart budget.
        charts = _guard_chart_text(_draft_charts(draft))
        header, fonts = _print_header(proposal, client), design_tokens.font_face_css("data")
        tiles = _print_tiles(proposal, client, draft)
        markdown = markdown_path.read_text(encoding="utf-8")
        contract_headings = _contract_headings(proposal)
        # The TOC digits come from a render of the same layout: toc_cache holds those read from the last render of a layout
        # (by _layout_key), printed those its last render printed. The first render of a layout prints none; its final render
        # prints the ones read from the measuring render; the check below compares the final's own with what it printed.
        toc_cache: dict[str, dict[str, int]] = {}
        printed: dict[str, dict[str, int]] = {}
        cover_fit = CoverFit()
        client_logo_uri = _client_logo_uri(client)

        def render(overrides: LayoutOverrides) -> tuple[Path, LayoutMeasure]:
            """Print the document with these overrides, answering the PDF and its measure. A measuring render (sentinels)
            goes to the draft PDF and is measured with every section's sentinel; the final render, which ships, has none."""
            target = draft_pdf_path if overrides.sentinels else pdf_path
            key = _layout_key(overrides)
            printed[key] = toc_cache.get(key, {})
            # The cover fit pass prints the HTML, stepping the cover title down until the cover stays on page 1.
            cover_fit.render(_markdown_to_print_html(
                markdown_path, toc_pages=printed[key], charts=_glance_fit_charts(charts, draft, overrides.glance_fit_level, mask=mask),
                visuals=visuals, title=title, header=header, fonts=fonts, tiles=tiles, layout=overrides,
                contract_headings=contract_headings, client_logo_uri=client_logo_uri), html_path, target)
            digits = _extract_pdf_toc_pages(target, _toc_items(proposal, draft))
            if not overrides.sentinels:
                toc_cache[key] = digits
                return target, measure_pdf(target, {})
            repaired = _layout_sentinels(markdown, overrides)
            # Measured with the whole section map: the glance's first page then carries the glance, whatever comes before it,
            # and a spill reads as a spill. The measure is narrowed to the sections the pass repairs afterwards.
            measure = measure_pdf(target, _sentinel_map(markdown) | repaired)
            # The digits count the physical pages of this render, the empty page a sentinel adds included; the final render has none.
            toc_cache[key] = {heading: page - sum(1 for dropped in measure.dropped_pages if dropped < page) for heading, page in digits.items()}
            return target, _narrow_measure(measure, set(repaired.values()))

        if not LAYOUT_PASS_ENABLED:
            # Dev switch off: today's two renders (the first prints no table-of-contents digits and yields them, the final prints them),
            # no sentinels, no kit, no layout pass and no layout block, whatever `limits` says.
            plain = LayoutOverrides()
            render(plain)
            render(plain)
            layout_report = None
        else:
            run = _latest_writer_run(session, proposal_id)
            draft_raw = json.loads(run.output_json) if run is not None else {}  # no writer run (a draft held in memory): nothing to hash
            kit, kit_state = _layout_kit(session, proposal_id, draft_raw)
            include_charts = chart_service.wanted(session, proposal, draft)
            if kit is not None:
                kit = chart_choices.chosen_kit(proposal, _upwork_safe_kit(kit, proposal, client))
                if include_charts:
                    # The numeric kinds' rows are computed by registry code and arrive only here: without them registry.choose would
                    # validate empty rows and drop every numeric candidate for want of density.
                    resolved = chart_service.resolve_kit([*kit.candidates, *filler_candidates(kit)], (draft.engagement or {}).get("schedule"),
                                                         cache_dir=chart_service.render.cache_dir(), mask=mask)
                    kit = kit.model_copy(update={"images": resolved["images"], "omitted": dict(resolved["omitted"]), "candidates": [
                        c if c.rows is not None or c.kind not in resolved["rows"] else c.model_copy(update={"rows": resolved["rows"][c.kind]})
                        for c in kit.candidates]})
            section_texts = _section_texts(markdown, set((charts or {}).get("images") or {}), contract_headings)
            table_heights = measure_tables(table_figures(kit), directory) if kit is not None and include_charts else {}
            result = run_layout_pass(render, kit=kit, kit_state=kit_state, draft_raw=draft_raw, section_texts=section_texts,
                                     include_charts=include_charts, page_count_hint=0, limits=limits, seed=variety_seed(proposal.id),
                                     short_bid=getattr(draft, "short_bid", False),
                                     redraw=_kit_redraw((draft.engagement or {}).get("schedule"), mask)
                                     if kit is not None and include_charts else None, table_heights=table_heights)
            key = _layout_key(result.overrides)
            if toc_cache[key] != printed[key]:
                result.report.repaginated = True
                result.report.note = REPAGINATED_NOTE
                # The final render paginated differently from the measuring render it took its digits from: print its own.
                if result.renders < limits.max_renders:
                    render(result.overrides)
                    result.renders += 1
                    result.report.renders = result.renders
                else:
                    LOGGER.warning("export %s: the table of contents prints page numbers that differ from the final render's, and the render cap is spent", document_id)
            layout_report = result.report
            if cover_fit.size:
                # Recorded only when the cover title printed below the display size (the length ladder's or the fit pass's).
                layout_report.cover_title, layout_report.cover_overflow = cover_fit.size, cover_fit.overflow
        draft_pdf_path.unlink(missing_ok=True)
        print_html = html_path.read_text(encoding="utf-8")  # the last HTML written: the one the shipped PDF was printed from

        if capture_print is not None:
            capture_print(print_html)

        facts = standard_facts(proposal, client, pricing, draft, "pdf", get_profile(session, proposal.organization_id), engine_stale=stale_reason(session, proposal, draft),
                              engine_run_changed=draft_run_mismatch(session, proposal, draft),
                              chart_omissions=chart_choices.export_notes(proposal, (charts or {}).get("omitted", []), TEXT_RULE),
                              visual_pending=visuals.pending if visuals else (), visual_ready=visuals.ready if visuals else None,
                              **priced_delivery_block_facts(session, proposal, draft))
        text = extract.from_print_html(print_html, pdf_pages=_pdf_page_text(pdf_path))
        return finish(session, proposal_id=proposal_id, document_id=document_id, fmt="pdf", path=pdf_path, filename=pdf_path.name,
                      version=proposal.version, text=text, facts=facts, force=force, persist=persist,
                      cleanup=(markdown_path, html_path), layout=layout_report)


def _chart_mask(proposal: Proposal, client: Client | None) -> Callable[[str], str] | None:
    """Omit any chart whose text would change under the Upwork-safe scrubber."""
    if not getattr(proposal, "upwork_safe", False):
        return None

    def mask(text: str) -> str:
        if _upwork_safe_text(text, proposal, client) != text:
            raise chart_service.data.ChartOmitted(TEXT_RULE)
        return text

    return mask


def _guard_chart_text(charts: dict | None) -> dict | None:
    """The charts with every image whose printed text fails the export text rules taken out and named in the omissions with
    TEXT_RULE (spec §5.6, A6): the marker then prints nothing, rather than text the checks would refuse. The glance chart is
    read under the glance heading, every other one under Pricing (stray dollar amounts are allowed in both)."""
    if not charts or not charts.get("images"):
        return charts
    images, omitted = {}, list(charts.get("omitted", []))
    for kind, image in charts["images"].items():
        texts = [image.title, image.caption, image.alt, *re.findall(r">([^<]+)</(?:text|tspan)>", image.svg)]
        if _text_rule_hits(GLANCE_HEADING if kind == "investment" else "Pricing", "\n".join(texts)):
            omitted.append((kind, TEXT_RULE))
        else:
            images[kind] = image
    return {**charts, "images": images, "omitted": omitted}


def _layout_kit(session: Session, proposal_id: UUID, draft_raw: dict) -> tuple[LayoutKit | None, KitState]:
    """The layout kit the pass may use and its state: the newest completed kit bound to this very draft (layout.editor.latest_kit).
    A stale, failed, running or absent kit reaches the pass as None with its state, and the pass repairs with rung 1 alone."""
    kit, state = editor.latest_kit(session, proposal_id, draft_raw)
    if kit is not None:
        from app.services.charts.advisory import specs as advisory_specs

        if advisory_specs(ProposalDraft.model_validate(draft_raw)) is not None:
            # A block's flexible agenda does not substantiate added cadence/risk
            # commitments. Preserve the approved prose when adding its graphs.
            kit = kit.model_copy(update={'tightened': [], 'fillers': [], 'pull_lines': []})
    return kit, state


def _upwork_safe_kit(kit: LayoutKit, proposal: Proposal, client: Client | None) -> LayoutKit:
    """Second contact guard: drop changed kit items, never mask them.

    Source quotes and replaced spans remain provenance, not printed text.
    Numbers and None pass through unchanged.
    """
    if not proposal.upwork_safe:
        return kit

    def unchanged(*texts):
        return all(_upwork_safe_text(t, proposal, client) == t for t in texts if isinstance(t, str))

    return kit.model_copy(update={
        "candidates": [c for c in kit.candidates if unchanged(c.title, c.assumption, *_cells(c.rows))],
        "tightened": [t for t in kit.tightened if unchanged(t.text, *t.must_keep)],
        "fillers": [f for f in kit.fillers if unchanged(f.heading, f.text, *_cells(f.rows), *_cells([r.model_dump() for r in f.risks]))],
        "pull_lines": [p for p in kit.pull_lines if unchanged(p.text)]})


def _section_texts(markdown: str, image_kinds: set[str], contract_headings=(MSA_SECTION_HEADING,)) -> dict[str, str]:
    """The bound Markdown per top-level section (the TOC sections before the contract), chart marker lines kept except those of a
    chart that has no image: its marker prints nothing (_parse_markdown), so it counts for nothing. The pass reads this to seed its
    budget and to measure, and to match a replaced span exactly."""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in markdown.splitlines():
        match = re.match(r"^#\s+(.+?)\s*$", line)
        if match:
            heading = _clean_markdown(match.group(1))
            if heading in contract_headings:
                break
            current = heading if heading in TOC_ITEMS else None
            if current:
                sections.setdefault(current, [])
            continue
        if current:
            marker = CHART_MARKER_RE.match(line.strip())
            if marker is None or marker.group(1) in image_kinds:
                sections[current].append(line)
    return {heading: "\n".join(lines).strip() for heading, lines in sections.items()}


def _layout_key(overrides: LayoutOverrides) -> str:
    """The layout a render prints, as one canonical string: every lever of the overrides but the measuring marks. A measuring
    render and the final render of the same layout share a key, so the final can print the TOC digits the first one read."""
    return json.dumps(asdict(replace(overrides, sentinels=False)), sort_keys=True, separators=(",", ":"), default=sorted)


def _layout_sentinels(markdown: str, overrides: LayoutOverrides) -> dict[str, str]:
    """slug -> heading of the sections the layout pass repairs: the glance, the packable sections this Markdown has, and the
    filler section the overrides add. Front matter and the contract are left out, so they never hold holes."""
    repaired = {GLANCE_HEADING, *PACKABLE_EXPORT_SECTIONS}
    sentinels = {slug: heading for slug, heading in _sentinel_map(markdown).items() if heading in repaired}
    if overrides.filler is not None:
        sentinels[_section_slug(overrides.filler.heading)] = overrides.filler.heading
    return sentinels


def _narrow_measure(measure: LayoutMeasure, headings: set[str]) -> LayoutMeasure:
    """The measure with every section outside `headings` taken off its pages and its section ends. Every page stays, with its
    fill, so the report lists the whole document; the cover, the contents and the contract simply carry no section."""
    pages = tuple(PageFill(page.page, page.fill, tuple(section for section in page.sections if section in headings)) for page in measure.pages)
    return LayoutMeasure(measure.page_count, pages, tuple(end for end in measure.sections if end.heading in headings), measure.dropped_pages)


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
    stamp = prepared_at or workspace_now(proposal)
    author = prepared_by(proposal)
    client_name = client.company_name if client else "Client"
    identity = current_identity()
    logo, _dark = _logo_files()
    logo_ref = _markdown_asset_ref(logo, output_dir) if logo is not None else ""
    # The bundled file keeps today's alt text; an uploaded logo is named by the legal name.
    logo_alt = "Hoyack" if logo == Path(LOGO_PATH) else html.escape(identity.settings.legal_name)
    website, link = identity.settings.website or "", cover_url(identity)
    client_logo = client_assets.logo_path(client) if client else None
    from app.services.image_guard import export_logo

    client_logo = export_logo(client_logo) if client_logo and file_store.materialize(client_logo) else None
    client_logo_ref = _markdown_asset_ref(client_logo, output_dir) if client_logo else None
    lines = []
    if client_logo_ref:
        lines.extend([f'<p align="center"><img src="{client_logo_ref}" alt="Client Logo" width="260" /></p>', ""])
    if logo_ref:
        lines.extend([f'<p align="center"><img src="{logo_ref}" alt="{logo_alt}" width="520" /></p>', ""])
    lines.extend([
        *visual_placement.cover_lines(visuals),
        f"# {proposal.title}",
        "",
        "Proposal For:  ",
        f"**{client_name}**",
        "",
        *([f'<p class="cover-contact">Attention: {html.escape(client.contact_name)}</p>']
          if client and client.contact_name else []),
        f'<p class="cover-prepared"><strong>Prepared by: {html.escape(author)}</strong></p>',
        *[f'<p class="cover-contact">{html.escape(line)}</p>'
          for line in cover_lines(identity, upwork_safe=proposal.upwork_safe)],
        *([] if proposal.upwork_safe or not link else [
            f'<p class="cover-url"><a href="{html.escape(link)}">{html.escape(website)}</a></p>']),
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
        f"| {stamp.strftime('%-m/%-d/%Y')} | {proposal.version} | {author} | Initial Draft |",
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
    elif hidden_estimate := _hidden_estimate(proposal, pricing):
        lines.append(hidden_estimate)
    elif pricing:
        lines.extend(
            [
                "| Item | Amount |",
                "| --- | --- |",
                f"| Recommended model | {pricing.model_type} |",
                f"| Total project budget | ${pricing.total_project_budget:,.2f} |",
                f"| Project deposit | ${pricing.deposit_amount:,.2f} |",
                f"| Work each week | ${pricing.weekly_burn:,.2f} |",
                f"| Timeline | {engagement.weeks_text(pricing.timeline_weeks)} |",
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
        lines.append(_upwork_safe_text(_letter(draft), proposal, client))
    else:
        lines.append(_upwork_safe_text(_deterministic_executive_summary_markdown(client, qa, proposal), proposal, client))

    for name, body in _contract_sections(proposal, client, draft):
        lines.extend(["", "---", "", f"# {name}", "", body])
    if not _included(proposal) and not _msa_hidden(proposal):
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


def _section_slug(heading: str) -> str:
    """The slug a section's layout sentinel carries: the heading's TOC anchor ("Overview & Objectives" -> overview-objectives)."""
    return _anchor_for_heading(heading)


def _sentinel_map(markdown: str) -> dict[str, str]:
    """slug -> heading for every section the pass-1 render ends with a sentinel: the Table of Contents and each TOC item
    that is a `# ` heading of this Markdown (read as _parse_markdown reads them). The cover gets none."""
    present = {_clean_markdown(match.group(1)) for match in (re.match(r"^#\s+(.+?)\s*$", line) for line in markdown.splitlines()) if match}
    return {_section_slug(heading): heading for heading in ("Table of Contents", *TOC_ITEMS) if heading in present}


def _docx_export_sections(proposal: Proposal | None, qa: list[QARecord], pricing: PricingModel | None, draft: ProposalDraft | None,
                          visuals=None) -> list[tuple[str, str]]:
    if draft:
        pricing_text = _pricing_text(proposal, draft)
    elif hidden_estimate := _hidden_estimate(proposal, pricing):
        pricing_text = hidden_estimate
    elif pricing:
        pricing_text = "\n".join(
            [
                "| Item | Amount |",
                "| --- | --- |",
                f"| Recommended model | {pricing.model_type} |",
                f"| Total project budget | ${pricing.total_project_budget:,.2f} |",
                f"| Project deposit | ${pricing.deposit_amount:,.2f} |",
                f"| Work each week | ${pricing.weekly_burn:,.2f} |",
                f"| Timeline | {engagement.weeks_text(pricing.timeline_weeks)} |",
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
        ("Executive Summary", _letter(draft) if draft else ""),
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
    return (SECTION_HEADING_UNITS + len(paragraph_text) + table_rows * TABLE_ROW_PRINT_UNITS + list_rows * LIST_ROW_PRINT_UNITS
            + (120 if heading == "Pricing" else 0) + chart_rows * CHART_PRINT_UNITS + visual_placement.marker_units(body)
            + (TILES_PRINT_UNITS if tiles and heading == GLANCE_HEADING else 0))


def _extract_pdf_toc_pages(pdf_path: Path, headings: list[str] | None = None) -> dict[str, int]:
    """The page each TOC heading first prints on (TOC_ITEMS, or `headings`)."""
    reader = PdfReader(str(pdf_path))
    pages = [page.extract_text() or "" for page in reader.pages]
    toc_pages: dict[str, int] = {}
    for item in headings or TOC_ITEMS:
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


def _markdown_to_print_html(markdown_path: Path, toc_pages: dict[str, int] | None = None, charts: dict | None = None,
                            visuals=None, title: str | None = None, *, header: tuple[str, str] | None = None,
                            fonts: str | None = None, tiles: list[tuple[str, str]] | None = None,
                            layout: LayoutOverrides | None = None, contract_headings=(MSA_SECTION_HEADING,),
                            client_logo_uri: str | None = None) -> str:
    """The print HTML for a Markdown file; its <title> is title, or the file's stem."""
    markdown = markdown_path.read_text(encoding="utf-8")
    return _markdown_text_to_print_html(markdown, markdown_path.parent, title or markdown_path.stem, toc_pages=toc_pages,
                                        charts=charts, visuals=visuals, header=header, fonts=fonts,
                                        tiles=tiles, layout=layout, contract_headings=contract_headings, client_logo_uri=client_logo_uri)


def _print_header(proposal: Proposal, client: Client | None) -> tuple[str, str]:
    """The running header's (proposal title, client name), Upwork-safe like every other client string."""
    return (_upwork_safe_text(proposal.title, proposal, client),
            _upwork_safe_text(client.company_name if client else "Client", proposal, client))


def _print_tiles(proposal: Proposal | None, client: Client | None, draft) -> list[tuple[str, str]] | None:
    """The glance tiles when this render prints the glance page, else None. Values are Upwork-safe like every client string."""
    schedule = _glance_schedule(proposal, draft)
    if schedule is None:
        return None
    from app.services import quote

    tiles = engagement.glance_tiles(schedule, quote.whole_price(proposal, draft))
    return [(label, _upwork_safe_text(value, proposal, client)) for label, value in tiles]


TILE_LONG_VALUE = design_tokens.TILE_LONG_VALUE  # a longer tile value sets smaller in a wider tile (both renderers)


def _tiles_html(tiles: list[tuple[str, str]]) -> str:
    cells = "".join(f'<div class="tile"><div class="tile-value{" long" if len(value) > TILE_LONG_VALUE else ""}">'
                    f'{html.escape(value)}</div><div class="tile-label">{html.escape(label)}</div></div>'
                    for label, value in tiles)
    return f'<div class="tiles">{cells}</div>'


def _draft_charts(draft) -> dict | None:
    """The rendered charts a bound draft carries (WS4 engine charts and WS12 schedule charts), or None."""
    return getattr(draft, "engine_charts", None)


def _kit_redraw(schedule, mask) -> Redraw:
    """Memoise each requested kind/height for this export, through the chart cache and export mask."""
    from app.services import charts as chart_service

    images = {}

    def redraw(kind: str, px: int):
        key = (kind, px)
        if key not in images:
            images[key] = chart_service.redraw_kit(kind, schedule, height=px,
                                                  cache_dir=chart_service.render.cache_dir(), mask=mask)
        return images[key]

    return redraw


def _glance_fit_charts(charts: dict | None, draft, level: int, mask=None) -> dict | None:
    """The charts for a render at glance-fit `level` (spec §5.3a). Below level 3 the charts as they are. At level 3 the
    glance investment chart is drawn again at design_tokens.GLANCE_CHART_FIT_HEIGHT_PX (a chart-cache render, not one of the
    export's Chromium renders) and replaces the taller one; every other chart and the omissions are carried over. Without an
    investment chart or a schedule there is nothing to redraw. A redraw that fails (the renderer refuses, or anything else
    goes wrong) answers the charts it was given, never an exception and never fewer charts: the level-3 render then equals
    the level-2 render and the layout pass reports the glance page left. Only a call without charts answers None."""
    schedule = (getattr(draft, "engagement", None) or {}).get("schedule")
    if level < 3 or not charts or "investment" not in (charts.get("images") or {}) or schedule is None:
        return charts
    try:
        spec = chart_service.data.investment_spec(schedule, height=design_tokens.GLANCE_CHART_FIT_HEIGHT_PX)
        image = chart_service.render.render_chart(chart_service.masked_spec(spec, mask))
    except chart_service.data.ChartOmitted:
        return charts
    except Exception:
        LOGGER.warning("the glance chart could not be redrawn at %d px", design_tokens.GLANCE_CHART_FIT_HEIGHT_PX, exc_info=True)
        return charts
    return {"images": {**charts["images"], "investment": image}, "omitted": charts["omitted"]}


def _export_visuals(session: Session, proposal: Proposal, client: Client | None, draft):
    """Approved visuals for this export with Upwork-safe captions (WS5), or None when visuals do not apply."""
    visuals = visual_placement.for_export(session, proposal, draft)
    if visuals is None:
        return None
    placed = {key: replace(item, caption=_upwork_safe_text(item.caption, proposal, client) if item.caption else None)
              for key, item in visuals.placed.items()}
    return replace(visuals, placed=placed)


def _numbered(figure: str | None) -> str:
    """The figcaption class of a numbered figure (italic type.small, from the tokens)."""
    return ' class="numbered"' if figure else ""


def _figure_number_html(figure: str | None) -> str:
    return f'<span class="fig-num">Figure {figure}</span> — ' if figure else ""


def _visual_html(placed, base_dir: Path) -> str:
    """The approved cover picture (WS5), the one visual a document carries; it is decorative, so it has no alt text."""
    return f'<img class="cover-art" src="{_asset_uri(str(placed.print_path), base_dir)}" alt="">'


def _chart_image(charts: dict | None, line: str):
    """The ChartImage for a chart marker line, or None (not a marker, or that chart is absent)."""
    match = CHART_MARKER_RE.match(line.strip())
    if not match or not charts:
        return None
    return (charts.get("images") or {}).get(match.group(1))


def _figure_html(body: str, caption: str, figure: str | None = None, sentinel: str = "", css_class: str = "chart") -> str:
    """A numbered figure: its body (a chart's SVG, a table) and caption. sentinel (pass 1) is the figure's last child,
    never a sibling after it."""
    return (f'<figure class="{css_class}">{body}<figcaption{_numbered(figure)}>{_figure_number_html(figure)}'
            f"{html.escape(caption)}</figcaption>{sentinel}</figure>")


def _chart_figure_html(image, figure: str | None = None, sentinel: str = "") -> str:
    """The numbered chart figure; sentinel (pass 1) is the figure's last child, never a sibling after it."""
    return _figure_html(image.svg, image.caption, figure, sentinel)


def _chart_markdown_links(markdown: str, charts: dict | None, output_dir: Path | None = None) -> str:
    """Markdown export: a marker becomes one self-contained text line, `*Figure: <title>. <alt>*` (the download is the
    .md alone, so no image links); an absent chart's marker is dropped. Text without markers is returned unchanged."""
    if "<!-- chart:" not in markdown:
        return markdown
    lines = []
    described: set[int] = set()
    for line in markdown.split("\n"):
        if not CHART_MARKER_RE.match(line.strip()):
            lines.append(line)
            continue
        image = _chart_image(charts, line)
        if image is None or id(image) in described:
            continue
        described.add(id(image))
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
    fonts: str | None = None,
    tiles: list[tuple[str, str]] | None = None,
    layout: LayoutOverrides | None = None,
    contract_headings=(MSA_SECTION_HEADING,),
    client_logo_uri: str | None = None,
) -> str:
    """The print HTML (and, with preview=True, the in-app preview). header=(proposal title, client name), both already
    Upwork-safe, fills the running header; fonts is the @font-face CSS: the embedded data URIs unless the caller passes
    another (the preview passes the route URLs), so a print never falls back to Arial silently. layout carries the layout
    pass's changes to this render: the invisible page-measurement marks of pass 1 (never in a final HTML) and the levers
    (packed sections, glance fit, figures and wording added, a section replaced, a filler section, prose spans removed)."""
    if fonts is None:
        fonts = design_tokens.font_face_css("data")
    header_left, header_right = (header[0], f"Confidential · Prepared for {header[1]}") if header else ("", "")
    if layout is not None and layout.compact_headings is not None:
        compact_headings = layout.compact_headings  # the pass's own decision wins over the renderer's page-unit estimate
    else:
        compact_headings = _compact_headings_for_markdown(markdown, tiles=bool(tiles))
    preview_band = " · ".join(part for part in (header_left, header_right) if part) if preview else None
    body = _parse_markdown(markdown, base_dir, toc_pages=toc_pages, compact_headings=compact_headings, charts=charts,
                           visuals=visuals, preview_band=preview_band, tiles=tiles, layout=layout, contract_headings=contract_headings, client_logo_uri=client_logo_uri)
    # A figure the layout pass adds is a chart figure too: it brings the chart CSS even when the document drew no chart.
    figures = bool(charts and charts.get("images")) or bool(layout is not None and any(insert.kind for insert in layout.inserts))
    css = design_tokens.print_css(preview=preview, charts=figures,
                                  visuals=bool(visuals and visuals.placed), header_left=header_left,
                                  header_right=header_right, footer_left=footer_left(), fonts=fonts)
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


_EMPTY_LIST_ITEM = re.compile(r"\s*(?:[-*]|\d+\.)\s*")


def _without_spans(body: list[str], spans: list[str]) -> list[str]:
    """One section's lines with each span's first occurrence taken out of the section's text, when it is still there.
    The space that joined the span to its neighbour goes with it (the one after it, else the one before): two spaces in a
    row would print as a forced line break. Lines are not right-stripped, since a trailing double space is an authored hard
    break; a line left blank is empty, and a list item left with its marker alone goes."""
    text = "\n".join(body)
    changed = False
    for span in spans:
        start = text.find(span) if span.strip() else -1
        if start < 0:
            continue
        end = start + len(span)
        if text[end:end + 1] == " ":
            end += 1
        elif start > 0 and text[start - 1] == " ":
            start -= 1
        text = text[:start] + text[end:]
        changed = True
    if not changed:
        return body
    kept = [line for line in text.split("\n") if not _EMPTY_LIST_ITEM.fullmatch(line)]
    return ["" if not line.strip() else line for line in kept]


def _apply_remove_spans(markdown: str, remove_spans: dict[str, list[str]]) -> str:
    """The Markdown with each listed section's prose spans taken out, for one render only (the stored Markdown is never
    rewritten). A section's text runs from its heading line to the next top-level heading, as _extract_markdown_sections
    reads it; a span goes only while it still occurs in that text exactly, so a stale list can never half-edit a section."""
    sections: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in markdown.splitlines():
        match = re.match(r"^#\s+(.+?)\s*$", line)
        if match:
            sections.append((_clean_markdown(match.group(1)), [line]))
        else:
            sections[-1][1].append(line)
    lines: list[str] = []
    for heading, chunk in sections:
        spans = remove_spans.get(heading) if heading is not None else None
        if spans:
            chunk = chunk[:1] + _without_spans(chunk[1:], spans)  # the heading line stays as it is
        lines.extend(chunk)
    return "\n".join(lines)


_FIRST_BLOCK = re.compile(r"\s*(<p[\s>].*?</p>|<(ul|ol)[\s>].*?</\2>)", re.S)
_PLAIN_PARAGRAPH = re.compile(r"<p>([^<]*)</p>")


def _split_first_block(markup: str) -> tuple[str, str]:
    """A replacement's or a filler's html as (its first block, the rest). The first block is a paragraph, or a list through
    its closing tag; the heading and that block are one keep-with-next unit (spec §5.2) and the rest flows after the unit.
    html that starts with anything else is one block."""
    match = _FIRST_BLOCK.match(markup)
    if match is None:
        return markup, ""
    return match.group(1), markup[match.end():].lstrip()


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
    layout: LayoutOverrides | None = None,
    contract_headings=(MSA_SECTION_HEADING,),
    client_logo_uri: str | None = None,
) -> str:
    if layout is not None and layout.remove_spans:
        markdown = _apply_remove_spans(markdown, layout.remove_spans)
    lines = markdown.splitlines()
    # Build the printed TOC from the headings this document actually contains, so a
    # suppressed section (e.g. Scope Limitations) never leaves an orphan TOC row.
    top_level_headings = [
        _clean_markdown(match.group(1))
        for match in (re.match(r"^#\s+(.+?)\s*$", line) for line in lines)
        if match
    ]
    present_headings = set(top_level_headings)
    toc_items = [item for item in TOC_ITEMS if item in present_headings and item != MSA_SECTION_HEADING]
    toc_items.extend(title for title in contract_headings if title in present_headings)
    # Section numbers are rendered here, never written into the Markdown (WS13): only the TOC sections, as Word numbers
    # them, so an authored `# ` line in a draft body or an MSA article never takes (or shifts) a number.
    numbers = design_tokens.numbered_sections(toc_items, msa_heading=MSA_SECTION_HEADING, contract_headings=contract_headings)
    # The layout pass's filler is an unnumbered sub-section of the section it follows (rc.3 §3.13): no number, no TOC row,
    # so later sections keep the numbers the DOCX gives them. It is ignored when that section is not a numbered one of
    # this document, or when the document already has a heading of that name.
    filler = layout.filler if layout is not None else None
    if filler is not None and (numbers.get(filler.after_heading) is None or filler.heading in present_headings):
        filler = None
    inserts: dict[str, list[SectionInsert]] = {}
    replacements: dict[str, SectionReplace] = {}
    if layout is not None:
        for insert in layout.inserts:
            inserts.setdefault(insert.heading, []).append(insert)
        replacements = {swap.heading: swap for swap in layout.replaces}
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
    # Always-on break rules (spec §5.2): a heading and its first block share a keep-with-next wrapper ("next": waiting for
    # that block), and the kept blocks (KEPT_BLOCK_HEADINGS, the glance tail) a keep-together one ("block"). A kept block
    # closes at the next heading of keep_level or higher (level 0: only with its section). Wrappers exist only inside the
    # standard sections and the MSA: the cover is rebuilt from the raw output and the TOC shares page 2 with the history.
    keep_open: str | None = None
    keep_level = 0
    wrappers_allowed = False
    # Pass-1 page measurement (layout.sentinels): an invisible sentinel closes every <section> but the cover (after any open
    # wrapper has closed) and ends every figure, numbered per section; the final render never carries them.
    sentinels_on = bool(layout and layout.sentinels)
    section_heading = ""  # the open <section>'s heading
    section_figures = 0  # the figures it has printed so far
    # Glance fit (spec §5.3a): from level 1 the Out of scope bullets give way to the pointer line. glance_block is "out"
    # from the **Out of scope** label to the next label, heading or the end; pointer_written says the glance ladder's own
    # pointer paragraph came through inside it.
    glance_fit = layout.glance_fit_level if layout is not None else 0
    glance_block: str | None = None
    pointer_written = False
    # The open section's prose was replaced (SectionReplace): its lines are dropped, and what the template put in the section
    # stays, printing after the replacement in its original order: the <!-- markers, the signature block, a kept block and
    # the rule that ends the Executive Summary.
    skip_body = False
    # Where the template's own blocks sit in the output (a signature block, a kept block, a rule): (start, end) of each. What
    # the layout pass adds to a section goes above the run of them that ends it, never below the signatures.
    template_spans: list[tuple[int, int]] = []
    signature_start = block_start = 0
    # The last emitted table can lend its final row to Approval's keep group. A
    # break-before rule alone makes Chromium split the signatures when that
    # table fits the remaining page but the signatures do not.
    last_table: tuple[int, int, int, int, int, bool] | None = None
    approval_table_closers: list[str] | None = None

    def keep_table_tail() -> None:
        nonlocal last_table, approval_table_closers
        if not in_msa or last_table is None or last_table[3] != len(output):
            return
        start, last_row, close, _, columns, even = last_table
        # Earlier rows remain splittable, with the original repeating header.
        # Only the final data row and the full-width signature row stay together.
        output[start] = '<table class="long approval-table">'
        row = output[last_row]
        classes = "approval-final-row" + (" even" if even else "")
        row = (row.replace('class="', f'class="{classes} ', 1) if row.startswith('<tr class="')
               else row.replace("<tr>", f'<tr class="{classes}">', 1))
        approval_table_closers = ["</td></tr></tbody></table>", *output[close + 1:]]
        output[last_row:] = ["</tbody>", '<tbody class="approval-tail keep-together">', row,
                             f'<tr class="approval-row"><td colspan="{columns}">']
        last_table = None

    def next_figure() -> str | None:
        nonlocal figure_count
        if figure_section is None:
            return None
        figure_count += 1
        return f"{figure_section}.{figure_count}"

    def open_keep(kind: str, with_previous: bool = False) -> None:
        nonlocal keep_open, block_start
        if kind == "block" and with_previous:
            keep_table_tail()
        if kind == "block":
            block_start = len(output)
        if kind == "next":
            output.append('<div class="keep-with-next">')
        else:
            output.append('<div class="keep-together keep-with-previous">' if with_previous else '<div class="keep-together">')
        keep_open = kind

    def close_keep() -> None:
        nonlocal keep_open, approval_table_closers
        if keep_open is not None:
            output.append("</div>")
            if keep_open == "block":
                if approval_table_closers is not None:
                    output.extend(approval_table_closers)
                    approval_table_closers = None
                template_spans.append((block_start, len(output)))
            keep_open = None

    def block_landed() -> None:
        """A block (paragraph, list, table, callout, figure, tiles, rule) has landed: the heading's unit is complete."""
        if keep_open == "next":
            close_keep()

    def keep_heading(text: str, level: int) -> None:
        nonlocal keep_level
        if not wrappers_allowed:
            return
        kept = KEPT_BLOCK_HEADINGS.get(text)
        if kept is not None and kept[0] == level:
            close_keep()
            open_keep("block", with_previous=kept[1])
            keep_level = level
        elif keep_open == "block" and level <= keep_level:
            close_keep()
            open_keep("next")
        elif keep_open is None:
            open_keep("next")
        # otherwise a "next" wrapper or a kept block is open: a sub-heading stays inside its parent's unit

    def opens_letter(text: str) -> bool:
        """True for the greeting line of the Executive Summary's letter (greeting.py), as plain text."""
        return section_heading == "Executive Summary" and greeting.is_greeting_line(text)

    def flush_paragraph() -> None:
        nonlocal paragraph, pointer_written
        if paragraph:
            text = " ".join(paragraph).rstrip()
            if glance_block == "out" and text == OUT_OF_SCOPE_POINTER:
                pointer_written = True
            callout = None if in_msa else design_tokens.classify_paragraph(text)  # the contract stays plain (R7)
            output.append(_callout_html(callout, base_dir) if callout else f"<p>{_inline_markdown(text, base_dir)}</p>")
            paragraph = []
            # A line after list items with no blank line is emitted inside the open list: the list lands the block. Nor does
            # the letter's greeting line ("James,") right under its heading: the paragraph after it joins the unit.
            if list_type is None and not (keep_open == "next" and opens_letter(text)):
                block_landed()

    def flush_list() -> None:
        nonlocal list_type
        if list_type:
            output.append(f"</{list_type}>")
            list_type = None
            block_landed()

    def flush_table() -> None:
        nonlocal table_rows, last_table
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
        table_start = len(output)
        output.append('<table class="long">' if len(body_rows) > LONG_TABLE_ROWS else "<table>")
        if header:
            output.append("<thead><tr>" + "".join(cell("th", index, value) for index, value in enumerate(header)) + "</tr></thead>")
        output.append("<tbody>")
        for row in body_rows:
            row_class = ' class="total"' if row and row[0] == "Total" else ""
            output.append(f"<tr{row_class}>" + "".join(cell("td", index, value) for index, value in enumerate(row)) + "</tr>")
        table_close = len(output)
        output.append("</tbody></table>")
        block_landed()
        last_table = ((table_start, table_close - 1, table_close, len(output),
                       max(map(len, [header or [], *body_rows])), len(body_rows) % 2 == 0)
                      if body_rows else None)

    def flush_all() -> None:
        flush_paragraph()
        flush_list()
        flush_table()

    def end_glance_block() -> None:
        """The Out of scope block ends (the caller has flushed what it held). At glance-fit level 1 its bullets are not
        printed; when the ladder's own pointer line did not come through, the pointer takes their place, but only if the
        document prints Scope Limitations: with that section hidden the pointer would point nowhere."""
        nonlocal glance_block, pointer_written
        if glance_block == "out" and glance_fit >= 1 and not pointer_written and SCOPE_SECTION_HEADING in present_headings:
            output.append(f"<p>{html.escape(OUT_OF_SCOPE_POINTER)}</p>")
        glance_block, pointer_written = None, False

    def figure_sentinel() -> str:
        """The sentinel (`<section slug>-fig<k>`) that ends the figure being printed in the open section: ink for the
        measurement, not a section end. It goes inside the figure, as its last child: a figure is kept whole across a page
        break, so the mark and the figure it ends never part."""
        nonlocal section_figures
        if not (sentinels_on and section_open):
            return ""
        section_figures += 1
        return "\n" + sentinel_html(f"{_section_slug(section_heading)}-fig{section_figures}")

    def trailing_blocks_start() -> int:
        """Where the run of template blocks that ends the open section begins in the output (its signature block, a kept
        block, the rule that closes it), or the output's end when it has none. A block the template put there earlier in the
        section, with prose after it, does not count."""
        starts: dict[int, int] = {}
        for start, end in template_spans:
            starts[end] = min(start, starts.get(end, start))
        at = len(output)
        while at in starts:
            at = starts[at]
        return at

    def emit_inserts(heading: str) -> None:
        """What the layout pass adds at the end of a section's content: a figure, numbered with the section's other
        figures (the section still holds the count), or, with no kind, a block that prints as it is and takes no number.
        It goes after the last prose and above the section's trailing template blocks, never below the signatures."""
        added: list[str] = []
        for insert in inserts.get(heading, ()):
            if insert.kind is None:
                added.append(insert.html)
            else:
                added.append(_figure_html(insert.html, insert.wording, next_figure(), figure_sentinel(),
                                          "chart table-figure" if "<table" in insert.html else "chart"))
        if added:
            at = trailing_blocks_start()
            output[at:at] = added

    def emit_after_heading(markup: str) -> None:
        """A replacement's or a filler's html, printed right after the heading that opened a keep-with-next unit: the first
        block joins the heading in the unit, which closes after it, and the rest flows after the unit (spec §5.2)."""
        first, rest = _split_first_block(markup)
        if first:
            output.append(first)
        plain = _PLAIN_PARAGRAPH.fullmatch(first)
        if rest and plain and opens_letter(html.unescape(plain.group(1))):
            first, rest = _split_first_block(rest)  # the greeting line is not the unit's block: the one after it is
            output.append(first)
        block_landed()
        if rest:
            output.append(rest)

    def close_section() -> None:
        nonlocal section_open, cover_open
        if cover_open:
            # Everything emitted so far is the cover (the logo and art lines come before its title heading).
            output[:] = [_cover_html(output, version)]
            cover_open = False
            template_spans.clear()
        if section_open:
            close_keep()
            emit_inserts(section_heading)
            if sentinels_on:
                output.append(sentinel_html(_section_slug(section_heading)))
            output.append("</section>")
            section_open = False
            template_spans.clear()
            if filler is not None and section_heading == filler.after_heading:
                write_filler()

    def write_filler() -> None:
        """The layout pass's filler section, printed where the section it follows ends. `compact` takes away the page
        break, so it starts on that section's last page when it fits there: an unnumbered <h2> sub-section of that section,
        whose figures number on from the section's own. Its heading and its first block (the label line) are one
        keep-with-next unit, like every heading's, and the rest of its html follows the unit. Measuring renders still
        end it with its own sentinel, so the pass reads its last page."""
        nonlocal section_open, section_heading, section_figures
        output.append('<section class="section filler compact density-body">')
        section_open = True
        section_heading, section_figures = filler.heading, 0
        open_keep("next")
        output.append(f"<h2>{html.escape(filler.heading)}</h2>")
        emit_after_heading(filler.html)
        emit_inserts(filler.heading)
        if sentinels_on:
            output.append(sentinel_html(_section_slug(filler.heading)))
        output.append("</section>")
        section_open = False

    def close_signature() -> None:
        nonlocal signature_open
        if signature_open:
            output.append("</div>")
            template_spans.append((signature_start, len(output)))
            signature_open = False
            block_landed()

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

    embedded_assets: set[int] = set()
    logo_prefix = True
    for raw_line in lines:
        line = raw_line.rstrip()
        if in_msa and line.strip() == '#':
            flush_all()
            continue
        if signature_open and (line.strip() == "---" or re.match(r"^#{1,6}\s", line)):
            # The signature normally ends at the Calendly link; Upwork-safe mode masks that link, so a rule or a
            # heading (the MSA after the executive summary) also ends it and is then rendered normally.
            close_signature()
        if signature_open:
            if line.strip():
                output.append(f"<p>{_inline_markdown(line.strip(), base_dir)}</p>")
                if is_signature_end(line):
                    close_signature()
            else:
                output.append('<div class="signature-spacer"></div>')
            continue

        if skip_body:
            tail_label = re.fullmatch(r"\*\*(.+?)\*\*", line.strip())
            if in_glance and tail_label and tail_label.group(1) in GLANCE_TAIL_LABELS:
                skip_body = False  # the glance tail is a kept block that runs to the section's end: it stays whole
            elif not survives_replacement(line):
                continue  # replaced prose; a marker, a heading (judged below), the signature block's first line or a rule goes on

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

        # The renderer puts its own logo markers before the first title. A marker never supplies a path.
        image_match = re.fullmatch(r'<p align="center"><img src="[^"]+" alt="([^"]*)" width="(260|520)" /></p>', line.strip())
        if logo_prefix and image_match:
            flush_all()
            alt, width = image_match.groups()
            if width == "260":
                logo_class, uri = "client-logo", client_logo_uri
            else:
                src = _band_logo_src()
                logo_class, uri = "logo", _asset_uri(src, base_dir) if src else None
            if uri:
                output.append(f'<img class="{logo_class}" src="{uri}" alt="{html.escape(html.unescape(alt))}">')
            continue
        logo_prefix = False

        if line.strip().startswith("<!--"):
            placed = visual_placement.placed_for_line(visuals, line)
            if placed is not None and id(placed) not in embedded_assets:
                embedded_assets.add(id(placed))
                flush_all()
                output.append(_visual_html(placed, base_dir))
                block_landed()
                continue
            image = _chart_image(charts, line)
            if image is not None and id(image) not in embedded_assets:
                embedded_assets.add(id(image))
                flush_all()
                output.append(_chart_figure_html(image, figure=next_figure(), sentinel=figure_sentinel()))
                block_landed()
            continue

        # Permit only the three cover forms generated above. User text anywhere else takes the escaped prose path.
        if cover_open and re.fullmatch(
            r'<p class="cover-contact">[^<>]*</p>|'
            r'<p class="cover-prepared"><strong>[^<>]*</strong></p>|'
            r'<p class="cover-url"><a href="(?i:https?)://[^"<>]+">[^<>]*</a></p>', line.strip()
        ):
            flush_all()
            output.append(line.strip())
            block_landed()
            continue

        brand_match = re.fullmatch(r"\*\*(.+?)\*\*", line.strip())
        if brand_match and in_glance:
            # The glance page's bold sub-headings (Assumptions, Out of scope) are run-in labels, not cover brand lines.
            # The first tail label opens the kept block that runs to the end of the section.
            flush_all()
            end_glance_block()
            if brand_match.group(1) in GLANCE_TAIL_LABELS and keep_open != "block":
                close_keep()
                open_keep("block")
                keep_level = 0
            output.append(f"<p><strong>{html.escape(brand_match.group(1))}</strong></p>")
            block_landed()
            if brand_match.group(1) == "Out of scope":
                glance_block = "out"
            continue
        if brand_match:
            flush_all()
            output.append(f'<p class="brand-line">{html.escape(brand_match.group(1))}</p>')
            block_landed()
            continue

        if line.startswith("#"):
            flush_all()
            end_glance_block()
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
            if level == 1 and text in contract_headings:
                in_msa = True
                class_name = "msa"
            if skip_body:
                if (in_msa and KEPT_BLOCK_HEADINGS.get(text, (0, False))[0] == level) or (level == 1 and class_name):
                    skip_body = False  # the contract's Signatures or Approval block starts and stays; or the next section opens
                else:
                    continue  # a sub-heading, or an authored heading, inside the replaced prose
            if glance_fit >= 2 and level == 1 and class_name == "section glance":
                class_name += " glance-compact"  # the fit's second step: tighter spacing (design_tokens.layout_css)
            number = numbers.get(text) if level == 1 and not in_msa else None
            if level == 1 and class_name:
                # A section (or the cover) opens: the one closing is finished first, so the figures the layout pass adds to
                # it are numbered in it, and only then do figures count afresh.
                close_section()
            if level == 1 and (text in numbers or in_msa):
                # A section of the TOC (numbered or front matter) or the MSA opens: figures count afresh in it. An
                # authored heading inside a section keeps that section's figure numbers running.
                figure_section, figure_count = number, 0
            if level == 1 and class_name == "cover":
                cover_open = True
                wrappers_allowed = False
                output.append(f'<h1 class="proposal-title">{html.escape(text)}</h1>')
            elif level == 1 and class_name:
                output.append(f'<section class="{class_name}{_density_class(class_name)}">')
                if preview_band is not None:
                    # @page margin boxes do not exist on screen; the preview shows the running header in the page.
                    output.append(f'<div class="preview-band">{html.escape(preview_band)}</div>')
                section_open = True
                section_heading, section_figures = text, 0
                wrappers_allowed = bool({"section", "msa"} & set(class_name.split()))
                keep_heading(text, level)
                output.append(_h1_html(text, number))
                swap = replacements.get(text)
                if swap is not None:
                    emit_after_heading(swap.html)
                    skip_body = True
            elif level == 1:
                keep_heading(text, level)
                output.append(_h1_html(text, number))
            else:
                keep_heading(text, level)
                output.append(f"<h{level}>{html.escape(text)}</h{level}>")
            if level == 1 and text == GLANCE_HEADING and not in_msa and tiles and not tiles_written:
                output.append(_tiles_html(tiles))
                tiles_written = True
                block_landed()
            if text == "Table of Contents":
                in_toc = True
            continue

        bullet = re.match(r"^[-*]\s+(.*)$", line.strip())
        numbered = re.match(r"^\d+\.\s+(.*)$", line.strip())
        if in_toc and (bullet or numbered):
            continue
        if (bullet or numbered) and glance_block == "out" and glance_fit >= 1:
            continue  # the fit's first step: the exclusions print in full in Scope Limitations, here only the pointer
        if bullet or numbered:
            flush_paragraph()
            item = bullet.group(1) if bullet else numbered.group(1)
            callout = None if in_msa else design_tokens.classify_paragraph(item)
            if callout:
                # The callout card replaces the bullet (the engine Pricing emits `- Payment terms: ...`).
                flush_list()
                output.append(_callout_html(callout, base_dir))
                block_landed()
                continue
            tag = "ul" if bullet else "ol"
            if list_type != tag:
                flush_list()
                # Legacy contracts use separated Markdown lists for numbered
                # articles. Preserve their explicit numbers across paragraphs.
                start = int(re.match(r'^(\d+)\.', line.strip())[1]) if numbered and in_msa else 1
                output.append(f'<ol start="{start}">' if tag == 'ol' and start != 1 else f"<{tag}>")
                list_type = tag
            output.append(f"<li>{_inline_markdown(item, base_dir)}</li>")
            continue

        if line.strip() == "---":
            flush_all()
            output.append("<hr>")
            template_spans.append((len(output) - 1, len(output)))
            block_landed()
            continue

        if is_signature_start(line):
            flush_all()
            signature_start = len(output)
            output.append('<div class="signature-block keep-together">')
            output.append(f"<p>{html.escape(line.strip())}</p>")
            signature_open = True
            continue

        # A trailing double space is a markdown hard line break; keep it so _inline_markdown emits <br>.
        paragraph.append(line.strip() + ("  " if raw_line.endswith("  ") else ""))

    flush_all()
    end_glance_block()
    if in_toc:
        write_toc()
    close_signature()
    close_section()
    return "\n".join(output)


def _h1_html(text: str, number: int | None) -> str:
    """A top-level heading; a numbered section's number sits in its own span, then one space, so text extraction reads
    "3 Issues You Face" (rc.3 §3.13); the CSS margin after the number is the rest of the gap."""
    prefix = f'<span class="num">{number}</span> ' if number is not None else ""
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
    """A callout card per recognised label (a paragraph joining two labels becomes two cards); each reads exactly as
    its part of the paragraph did ("Payment terms: ..."), so extract sees the same text."""
    return "\n".join(f'<div class="callout"><p><span class="callout-label">{html.escape(part.label)}</span> '
                     f"{_inline_markdown(part.body, base_dir)}</p></div>"
                     for part in design_tokens.split_callout(callout))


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


def _band_logo_src() -> str | None:
    """The cover band is navy, so the cover's logo line takes the export identity's dark (white-text) logo
    (identity.logo_paths). Without one the band carries no logo (None), as in Word, rather than dark text on navy."""
    _light, dark = _logo_files()
    return str(dark) if dark is not None else None


# The cover title is 40pt capitals: about 30 characters a line in the band. Past these lengths it steps down a size
# (title-long 28pt, title-xlong 22pt) so the band, art, prepared-for block and foot stay on page 1.
COVER_TITLE_LONG_CHARS = 52
COVER_TITLE_XLONG_CHARS = 86


def _cover_title_size(title_html: str) -> str:
    """The extra class for a cover title of this length ("", "title-long" or "title-xlong")."""
    text = html.unescape(re.sub(r"<[^>]+>", "", title_html)).strip()
    if len(text) > COVER_TITLE_XLONG_CHARS:
        return "title-xlong"
    if len(text) > COVER_TITLE_LONG_CHARS:
        return "title-long"
    return ""


# The rungs a PDF cover title can print at, largest first: "" is the 40pt display size, title-long 28pt, title-fit-24 24pt,
# title-xlong 22pt, title-fit-20 20pt, title-fit-18 18pt. The length ladder above picks the first rung; the fit pass
# (CoverFit) measures the printed PDF and steps down from there only while the cover's foot is not on page 1. The length
# guess alone failed on covers with art and a client logo, which leave the band almost no spare height.
COVER_TITLE_LADDER = ("", "title-long", "title-fit-24", "title-xlong", "title-fit-20", "title-fit-18")
_COVER_TITLE_TAG = re.compile(r'<h1 class="proposal-title(?: (title-[\w-]+))?">')
_COVER_FOOT = re.compile(r'<div class="cover-foot"><div>.*?</div><div>(.*?)</div></div>', re.S)


def _with_cover_title_size(print_html: str, size: str) -> str:
    """The print HTML with the cover title (the first proposal-title heading) at this rung of COVER_TITLE_LADDER."""
    tag = f'<h1 class="proposal-title {size}">' if size else '<h1 class="proposal-title">'
    return _COVER_TITLE_TAG.sub(tag, print_html, count=1)


def _cover_foot_text(print_html: str) -> str | None:
    """The cover foot's last line ("Confidential · Prepared for ..."), or None when the HTML has no cover."""
    if '<section class="cover">' not in print_html:
        return None
    match = _COVER_FOOT.search(print_html)
    return html.unescape(re.sub(r"<[^>]+>", "", match.group(1))) if match else None


def _cover_fits(pdf_path: Path, foot: str) -> bool:
    """True when the cover's foot (its last element) printed on page 1. Page 1 carries no running header or footer, so
    the foot's line on it can only be the cover's own."""
    pages = PdfReader(str(pdf_path)).pages
    if not pages:
        return False
    squash = lambda text: "".join(_normalize_pdf_text(text).split())  # noqa: E731
    first = squash(pages[0].extract_text() or "")
    # A page 1 with no text layer cannot be measured: it is not read as a spill (no smaller title would change it).
    # The foot is not looked for on page 2, whose running header prints the same "Prepared for" line.
    return not first or squash(foot) in first


@dataclass
class CoverFit:
    """Prints the PDF so its cover stays on page 1: a render whose cover foot is not on page 1 is printed again with the
    title one rung down COVER_TITLE_LADDER, stopping at the first rung that fits. The settled rung carries to the next
    render of the same export (the layout pass changes the body, never the cover). If even the smallest rung spills,
    the smallest stays and overflow records it; nothing loops."""
    size: str | None = None
    overflow: bool = False

    def render(self, print_html: str, html_path: Path, pdf_path: Path) -> None:
        foot = _cover_foot_text(print_html)
        match = _COVER_TITLE_TAG.search(print_html)
        if foot is None or match is None:
            html_path.write_text(print_html, encoding="utf-8")
            _render_html_to_pdf(html_path, pdf_path)
            return
        rungs = COVER_TITLE_LADDER[COVER_TITLE_LADDER.index(match.group(1) or ""):]
        if self.size in rungs:
            rungs = rungs[rungs.index(self.size):]
        for size in rungs:
            html_path.write_text(print_html if size == (match.group(1) or "") else _with_cover_title_size(print_html, size),
                                 encoding="utf-8")
            _render_html_to_pdf(html_path, pdf_path)
            if _cover_fits(pdf_path, foot):
                self.size, self.overflow = size, False
                return
        self.size, self.overflow = rungs[-1], True
        LOGGER.warning("cover spills onto page 2 even with the title at its smallest size (%s)", rungs[-1])

    def report(self) -> dict:
        """The layout report's cover fields."""
        return {"cover_title": self.size, "cover_overflow": self.overflow}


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
    size = _cover_title_size(title)
    if size:
        title = title.replace('<h1 class="proposal-title">', f'<h1 class="proposal-title {size}">', 1)
    band_class = "cover-band with-art" if art else "cover-band"
    sub = f'<p class="cover-sub">Version {html.escape(version)}</p>' if version else ""
    band = (f'<div class="{band_class}">{logo}<p class="eyebrow">Proposal for</p><div class="accent"></div>'
            f"{title}{sub}</div>")
    prepared_for = (f'<div class="cover-body"><p class="eyebrow muted">Prepared for</p>{client_logo}{"".join(body)}'
                    f"{date}</div>")
    confidential = f"Confidential · Prepared for {client}" if client else "Confidential"
    # Divs, not spans: the text layer reads the two ends of the foot as separate lines.
    foot = f'<div class="cover-foot"><div>{url}</div><div>{confidential}</div></div>'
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
    def link(match):
        destination = html.unescape(match.group(2))
        if not re.fullmatch(r"(?:https?://|mailto:|tel:|#)[^\s<>]+", destination, re.IGNORECASE):
            return match.group(1)
        return f'<a href="{html.escape(destination)}">{match.group(1)}</a>'

    escaped = re.sub(r"\[(.+?)\]\((.+?)\)", link, escaped)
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
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=120,
    )


def _own_words(proposal: Proposal | None) -> bool:
    """Whether the app's own text here is the internal workspace's; a client workspace's names no kind of work."""
    return auth.is_internal(proposal.organization_id if proposal is not None else None)


def _default_scope_intro(proposal: Proposal | None) -> str:
    """The scope lead-in: never the proposal title, which read as pasted into the sentence (rc.3 §3.13)."""
    return SCOPE_INTRO if _own_words(proposal) else NEUTRAL_SCOPE_INTRO


def _default_scope_items(proposal: Proposal | None) -> list[str]:
    if not _own_words(proposal):
        return ["Only the work described in this proposal is included.", "Work outside it needs written approval before it starts."]
    return [
        "Confirm the business objective, target users, inputs, outputs, and approval criteria for the proposed work.",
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


def _executor() -> str:
    """Who begins execution in the fallback executive summary: the export identity's name, else "we"."""
    return export_name(current_identity()) or "we"


def _summary_paragraphs(client: Client | None, qa: list[QARecord], proposal: Proposal | None) -> list[str]:
    """The letter of a proposal that has no draft yet, for the Markdown and the Word document alike."""
    contact = client.contact_name.split()[0] if client and client.contact_name else "Client"
    opening = [f"{contact},", "Thank you for the opportunity to provide this proposal."]
    answers = [_answer_text(qa, key) for key in ("what_is_your_pain", "how_will_this_solve", "why_should_you_do_this")]
    if not _own_words(proposal):
        said = [f"{lead}: {answer.strip().rstrip('.')}." for lead, answer in
                zip(("The need behind this work", "The proposed approach", "Why it matters"), answers) if answer and answer.strip()]
        return [*opening, *(said or ["This document describes the proposed work and its limits."]),
                "To get started, please confirm the start date, the people involved and any access the work needs."]
    pain, solution, outcome = answers
    return [
        *opening,
        f"Based on the information available in this workspace, the core issue appears to be {_executive_pain_summary(pain)}. "
        "The first step should be a controlled phase that confirms the workflow, defines the deliverables, and avoids "
        "adding scope that has not been validated with your team.",
        f"To solve this, I recommend {_executive_solution_summary(solution)}. This gives us a practical first phase with clear boundaries, a reviewable "
        "delivery path, and room to expand only after the initial work is approved.",
        f"The reason to do this now is straightforward: {_executive_outcome_summary(outcome)}. Once the first phase is accepted, we can evaluate "
        "additional automation, integration, reporting, or product work as separate approved scope.",
        "To get started, we should confirm the kickoff date, required access, source materials, and acceptance criteria. "
        f"After that, {_executor()} can begin execution against the approved first-phase scope.",
    ]


def _deterministic_executive_summary_markdown(client: Client | None, qa: list[QARecord], proposal: Proposal | None = None) -> str:
    return "\n\n".join([*_summary_paragraphs(client, qa, proposal), *filter(None, [executive_signature()])])


def _msa_markdown(msa_template: str | None = DEFAULT_MSA_FILENAME, client: Client | None = None, proposal: Proposal | None = None, draft: ProposalDraft | None = None) -> str:
    template = read_msa_template(msa_template, proposal.organization_id if proposal else None,
                                 session=library_session(proposal))
    filled = _fill_msa_template(template, proposal, client, draft)
    return _upwork_safe_text(_populate_msa_customer_fields(filled, client), proposal, client)


def _experience_markdown(draft) -> str:
    """Relevant Experience bullets, written from the company library snapshot (never by the model)."""
    entries = getattr(draft, "relevant_experience", None) or []
    return "\n".join(f"- **{entry.title}**: {entry.text}" for entry in entries)


def _letter(draft: ProposalDraft) -> str:
    """The Executive Summary. An older draft's sentence about the monthly budget names the figure Pricing names."""
    return engagement.with_plan_pace(draft.executive_summary, getattr(draft, "pricing_model", None))


def _pricing_text(proposal: Proposal | None, draft: ProposalDraft) -> str:
    """The draft's Pricing section, the quote tables, the optional ongoing-support offer (computed from the draft's
    total, or without a price when the draft hides its prices), and last the validity sentence of a proposal stamped
    with a validity date."""
    from app.services.quote import quote_markdown
    from app.services.support_pricing import pricing_paragraph, support_terms

    support = None
    if draft_hides_prices(draft):
        if proposal is not None and proposal.support_annual_percent and SUPPORT_PRICE_NOT_SHOWN not in draft.pricing:
            support = SUPPORT_PRICE_NOT_SHOWN
    elif (terms := support_terms(proposal, draft)) and "Ongoing support (optional):" not in draft.pricing:
        support = pricing_paragraph(terms)
    added = [part for part in (quote_markdown(proposal, draft), support, validity_sentence(proposal)) if part]
    pricing = engagement.with_plan_pace(draft.pricing, getattr(draft, "pricing_model", None))
    return "\n\n".join([pricing.rstrip(), *added]) if added else pricing


def _hidden_estimate(proposal: Proposal | None, pricing: PricingModel | None) -> str | None:
    """The Pricing of a proposal with no draft while its settings hide prices: the sentence, the estimate's timeline and
    the validity date, in place of every figure. None when prices show. No draft means no saved choice, so the live one
    decides; but an estimate saved at a rate of 0 holds no price, and printing its $0 would read as free work."""
    from app.services.quote_view import hide_source

    session = library_session(proposal)
    if session is not None and types_prices(proposal, session):
        return "\n\n".join(part for part in (TYPED_PRICES_LINE, validity_sentence(proposal)) if part)
    if not estimate_hides_prices(pricing):
        if session is None or hide_source(session, proposal) is None:
            return None
    weeks = pricing.timeline_weeks if pricing is not None else 0
    timeline = f"Timeline: {weeks} week{'' if weeks == 1 else 's'}." if weeks else None
    return "\n\n".join(part for part in (PRICES_NOT_SHOWN, timeline, validity_sentence(proposal)) if part)


def _fill_msa_template(text: str, proposal: Proposal | None, client: Client | None, draft: ProposalDraft | None, *,
                       defaults: MsaFieldDefaults | None = None, schedules_in: str | None = None) -> str:
    """Fill {{placeholder}} templates (MSA-2026); templates without placeholders (MSA-2024) pass through unchanged."""
    if "{{" not in text:
        return text
    from app.services.msa_fields import SOW_KEYS, drop_unknown_address, fill_msa, msa_values_and_gaps

    values, gaps = msa_values_and_gaps(proposal, client, draft if isinstance(draft, ProposalDraft) else None, defaults=defaults)
    if schedules_in:
        values[SOW_KEYS["schedule"]] = f"The schedules are set out in {schedules_in}."
        if isinstance(draft, ProposalDraft) and draft.exhibits:
            # Exhibits also bind into fees, scope and other sections.
            without = draft.model_copy(update={"exhibits": []})
            plain, _ = msa_values_and_gaps(proposal, client, without, defaults=defaults)
            for part, key in SOW_KEYS.items():
                if part != "schedule" and key in plain:
                    values[key] = plain[key]
    return fill_msa(drop_unknown_address(text, gaps), values)[0]


def _schedules_bound(proposal: Proposal | None) -> bool:
    """True when the attached MSA has a Statement of Work that takes the exhibit tables as schedules."""
    from app.services.msa_fields import binds_schedules

    if entries := _included(proposal):
        return any(binds_schedules(entry.body) for entry in entries)
    if proposal is None or _msa_hidden(proposal):
        return False

    library = library_text(proposal.msa_template, proposal.organization_id, library_session(proposal))
    if library is not None:
        return binds_schedules(library.strip())
    if not file_store.materialize(resolve_msa_path(proposal.msa_template, proposal.organization_id)):
        return False
    return binds_schedules(read_msa_template(proposal.msa_template, proposal.organization_id))


def _body_exhibits(proposal: Proposal | None, draft) -> list:
    """Tables printed in the proposal body as Appendices: none when they bind into the MSA SOW."""
    exhibits = getattr(draft, "exhibits", None) or []
    return [] if not exhibits or _schedules_bound(proposal) else exhibits


def _populate_msa_customer_fields(msa_text: str, client: Client | None) -> str:
    if not client:
        return msa_text
    customer_name = _escape_msa_value(client.legal_name or client.company_name)
    customer_address = _escape_msa_value(client.address)
    if customer_name:
        msa_text = re.sub(
            r"and\s+\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_",
            f"and {customer_name}",
            msa_text,
            count=1,
        )
        msa_text = msa_text.replace("| Customer | Hoyack LLC |", f"| {customer_name} | Hoyack LLC |")
    if client.formation_jurisdiction and client.entity_type:
        entity = f'{_escape_msa_value(client.formation_jurisdiction)} {_escape_msa_value(client.entity_type)}'
        msa_text = re.sub(
            r',\s+a\s+(?:\\_)+\s+(?:\\_)+\s+with offices located at',
            lambda _: f', a {entity} with offices located at', msa_text, count=1,
        )
    if customer_address:
        msa_text = re.sub(
            r"with offices located at\s+\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_",
            f"with offices located at {customer_address}",
            msa_text,
            count=1,
        )
    for label, value in (('Name', client.contact_name), ('Title', client.contact_title)):
        if value:
            msa_text = msa_text.replace(f'| **{label}:** |', f'| **{label}:** {_escape_msa_value(value)} |', 1)
    return msa_text


def _escape_msa_value(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.replace("\\", "").strip())




LABEL_LINE_RE = re.compile(r"^\s*[^\s:|][^:|]{0,58}:\s*$")


def _tidy_line(line: str) -> str:
    lead = line[:len(line) - len(line.lstrip())]
    rest = re.sub(r"[ \t]+(?=[,.;:!?)])", "", re.sub(r"[ \t]{2,}", " ", line[len(lead):]))
    return (lead + rest).rstrip()


_WARM_REGARDS_RE = re.compile(r"(?i)^\s*warm regards,?\s*$")


def _without_unsigned_blocks(value: str) -> str:
    """An identity with no signature block of its own signs nothing: every known block (an earlier one, or the legacy
    Hoyack block of a draft written before identity was a setting) leaves the text, from its first line through its
    closing line, or up to a rule or heading as the parser ends it, with a "Warm regards" line just above it. An identity
    with a block of its own signs with it: the legacy Hoyack block, when it is neither that block nor an earlier one of
    this identity (a client organization's draft written before 0028), is replaced by the current block."""
    settings = current_identity().settings
    if settings.signature is not None:
        if HOYACK_SIGNATURE == settings.signature or HOYACK_SIGNATURE in settings.signature_history:
            return value
        return value.replace(render_signature(HOYACK_SIGNATURE), render_signature(settings.signature))
    lines = value.split("\n")
    if not any(is_signature_start(line) for line in lines):
        return value
    kept: list[str] = []
    in_signature = False
    for line in lines:
        if in_signature:
            if line.strip() == "---" or re.match(r"^#{1,6}\s", line):
                in_signature = False  # the block ended without its closing line: this line is judged afresh
            else:
                in_signature = not is_signature_end(line)
                continue
        if is_signature_start(line):
            while kept and not kept[-1].strip():
                kept.pop()
            if kept and _WARM_REGARDS_RE.match(kept[-1]):
                kept.pop()
            in_signature = True
            continue
        kept.append(line)
    return "\n".join(kept)


def _upwork_safe_text(value: str, proposal: Proposal | None, client: Client | None = None) -> str:
    """Omit contacts, tidying only touched lines; preserve all other bytes.

    Match spans before splitting lines so reformatted multiline addresses and
    whitespace-separated client IDs obey the same rules as the leak check.
    """
    value = in_export_voice(_without_unsigned_blocks(value))  # a stored draft's template sentences, in today's voice
    if not proposal or not proposal.upwork_safe:
        return value
    identity = current_identity()
    text = value
    for block in known_signatures(identity):  # each known block to its own short form, the current one and any earlier
        text = text.replace(render_signature(block), render_upwork_signature(block))
    patterns = [OFFICES_RE, *(address_pattern(a) for a in (*scrub_addresses(identity), client.address if client else None) if a),
                *(pattern for _, pattern in CONTACT_PATTERNS)]
    spans = sorted((m.start(), m.end()) for pattern in patterns for m in pattern.finditer(text))
    if not spans:
        return text
    merged = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    # Each record is a surviving line and whether a removed span touched it.
    lines = [["", False]]

    def append(fragment):
        parts = fragment.split("\n")
        lines[-1][0] += parts[0]
        lines.extend([part, False] for part in parts[1:])

    offset = 0
    for start, end in merged:
        append(text[offset:start])
        lines[-1][1] = True
        offset = end
    append(text[offset:])
    keep = [not touched or bool(re.search(r"\w", line)) for line, touched in lines]
    for i, (line, touched) in enumerate(lines):
        if touched and keep[i]:
            # Preserve CRLF on surviving lines as well as untouched lines.
            lines[i][0] = _tidy_line(line) + ("\r" if line.endswith("\r") else "")
    for i in range(len(lines) - 1):
        if keep[i] and not lines[i][1] and not keep[i + 1] and LABEL_LINE_RE.match(lines[i][0]):
            keep[i] = False
    return "\n".join(line for (line, _), kept in zip(lines, keep) if kept)


def _rstrip_lines(lines: list[str]) -> list[str]:
    return [line.rstrip() if isinstance(line, str) else line for line in lines]


_add_field = docx_theme.add_field  # Gov imports it from here
_shade_cell = docx_theme.shade_cell
_set_cell_margins = docx_theme.set_cell_margins
_apply_pricing_column_widths = docx_theme.apply_pricing_column_widths


@dataclass
class FigureCounter:
    """Numbers the figures (charts and concept visuals) of one numbered section: "3.1", "3.2", ... (banners are not
    figures). One counter per section, so the numbering restarts at each section heading as in the print HTML."""
    section: int
    k: int = 0

    def next(self) -> str:
        self.k += 1
        return f"{self.section}.{self.k}"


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
    from app.services.image_guard import export_logo

    return export_logo(path)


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
    """The cover: the navy band, the WS5 cover art under it when approved, the prepared-for block and the foot. The
    prepared-by lines and the URL go through the same Upwork-safe helpers as the Markdown cover."""
    title, client_name = _print_header(proposal, client)
    # The band is navy: only the identity's dark (white-text) logo goes on it (identity.logo_paths). Without it the band
    # carries no logo rather than dark text on navy; Word cannot embed an SVG, so an SVG one is left out (logged).
    _light, dark = _logo_files()
    logo = dark  # _logo_files normalized uploaded images
    docx_theme.add_cover_band(doc, logo=logo, title=title,
                              version=proposal.version, with_art=cover is not None)
    if cover is not None:
        _add_visual_picture(doc, cover, DECORATIVE)
    client_logo = client_assets.logo_path(client) if client else None
    from app.services.image_guard import export_logo

    if client_logo is not None:
        file_store.materialize(client_logo)  # a logo stored by another container
    identity = current_identity()
    url = "" if proposal.upwork_safe else (identity.settings.website or "")
    docx_theme.add_cover_body(doc, client_name=client_name,
                              client_logo=export_logo(client_logo) if client_logo and client_logo.exists() else None,
                              lines=[f"Prepared by: {prepared_by(proposal)}",
                                     *cover_lines(identity, upwork_safe=proposal.upwork_safe)], url_line=url,
                              date_line=f"Prepared {workspace_now(proposal).strftime('%B %-d, %Y')}",
                              attention=client.contact_name if client else None)
    docx_theme.add_cover_foot(doc, left=url, right=f"Confidential · Prepared for {client_name}")
    doc.add_page_break()


def _add_centered_paragraph(doc: Document, after: int = 0):
    paragraph = doc.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.paragraph_format.space_before = Pt(0)
    paragraph.paragraph_format.space_after = Pt(after)
    return paragraph


def _add_table_of_contents(doc: Document, items: list[tuple[int | None, str]]) -> None:
    """"Table of Contents" over Word's own TOC field (filled in when Word updates fields on open)."""
    doc.add_paragraph("Table of Contents", style="TOC Heading")
    docx_theme.add_toc_field(doc, items)
    docx_theme.gap(doc, 24)


def _add_version_history(doc: Document, proposal: Proposal) -> None:
    _add_section_heading(doc, "Document Version History")
    table = doc.add_table(rows=1, cols=4)
    table.style = "Table Grid"
    for cell, value in zip(table.rows[0].cells, ["Date", "Version", "Author", "Description"], strict=True):
        cell.text = value
    row = table.add_row().cells
    row[0].text = workspace_now(proposal).strftime("%-m/%-d/%Y")
    row[1].text = proposal.version
    row[2].text = prepared_by(proposal)
    row[3].text = "Initial Draft"
    _format_docx_table(table)
    doc.add_paragraph()


def _add_section_heading(doc: Document, text: str, level: int = 1, page_break_before: bool = False, *,
                         theme: Theme = HOYACK, number: int | None = None, toc: bool = True) -> Paragraph:
    """A heading (docx_theme.add_section_heading): toc=False keeps a level-1 heading out of the TOC field (MSA
    articles and authored # lines inside a section body)."""
    return docx_theme.add_section_heading(doc, text, number=number, theme=theme, level=level,
                                          page_break_before=page_break_before, toc=toc)


def _append_msa(doc: Document, msa_template: str | None = DEFAULT_MSA_FILENAME, client: Client | None = None, proposal: Proposal | None = None, draft: ProposalDraft | None = None) -> None:
    _add_section_heading(doc, MSA_SECTION_HEADING)
    organization_id = proposal.organization_id if proposal else None
    template = library_text(msa_template, organization_id, library_session(proposal))  # a library contract
    if template is None:
        msa_path = resolve_msa_path(msa_template, organization_id)
        if not file_store.materialize(msa_path):
            doc.add_paragraph("MSA template not found.")
            return
        template = msa_path.read_text(encoding="utf-8")
    filled = _fill_msa_template(template, proposal, client, draft)
    msa_text = _upwork_safe_text(_populate_msa_customer_fields(filled, client), proposal, client)
    _append_contract(doc, MSA_SECTION_HEADING, msa_text, legacy=True)


def _append_contract(doc: Document, title: str, msa_text: str, *, legacy: bool = False) -> None:
    if not legacy:
        _add_section_heading(doc, title)
    seen_msa_heading = False
    pending_table: list[list[str]] = []
    kept_start: int | None = None  # the paragraph count where the open kept block (KEPT_BLOCK_HEADINGS) began
    kept_level = 0

    def flush_table() -> None:
        nonlocal pending_table
        if not pending_table:
            return
        rows = pending_table
        pending_table = []
        right: frozenset[int] = frozenset()
        if len(rows) >= 2 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in rows[1]):
            right = _right_columns(rows[1])
            rows = [rows[0], *rows[2:]]
        if not rows:
            return
        if doc.paragraphs and doc.paragraphs[-1].text.strip():
            doc.paragraphs[-1].paragraph_format.keep_with_next = True  # a schedule's intro stays with its table (rc.3 §3.7)
        table = doc.add_table(rows=1, cols=len(rows[0]))
        table.style = "Table Grid"
        for index, value in enumerate(rows[0]):
            _set_cell_markdown_text(table.rows[0].cells[index], value)
        for row_values in rows[1:]:
            row = table.add_row().cells
            for index, value in enumerate(row_values[: len(row)]):
                _set_cell_markdown_text(row[index], value)
        if _is_signature_table(table):
            _format_msa_table(table)  # no header row: the parties' names are not column titles
        else:
            _format_docx_table(table, right_columns=right)
        docx_theme.gap(doc)

    def close_kept() -> None:
        nonlocal kept_start
        if kept_start is not None:
            docx_theme.keep_block(doc.paragraphs[kept_start:])
            kept_start = None

    def add_heading(text: str, level: int, *, toc: bool = True) -> None:
        """The Signatures and Approval blocks keep together: one opens at its heading and closes at the next heading of
        its level or higher (or of another kept block)."""
        nonlocal kept_start, kept_level
        kept = KEPT_BLOCK_HEADINGS.get(text, (0, False))
        opens = kept[0] == level
        if kept_start is not None and (opens or level <= kept_level):
            close_kept()
        if opens and kept[1]:
            # Approval pulls the preceding content onto its page, through any spacing paragraphs after a table.
            for block in reversed(list(doc.iter_inner_content())):
                if isinstance(block, Paragraph):
                    block.paragraph_format.keep_with_next = True
                    if block.text.strip():
                        break
                else:  # a table's final row joins the spacer/heading; earlier rows can still paginate normally
                    for cell in block.rows[-1].cells:
                        for paragraph in cell.paragraphs:
                            paragraph.paragraph_format.keep_with_next = True
                    break
        if opens:
            kept_start, kept_level = len(doc.paragraphs), level
        _add_section_heading(doc, text, level=level, toc=toc)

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
            if legacy and heading == MSA_SECTION_HEADING and not seen_msa_heading:
                seen_msa_heading = True
                continue
            add_heading(heading, 1, toc=False)  # articles keep "Heading 1" and their own numbers
        elif line.startswith("## "):
            add_heading(_clean_markdown(line[3:]), 2)
        elif line.startswith("### "):
            add_heading(_clean_markdown(line[4:]), 3)
        elif line.lstrip().startswith(("- ", "* ")):
            docx_theme.set_density(doc.add_paragraph(_clean_markdown(line.lstrip()[2:]), style="List Bullet"), "legal")
        elif line.lstrip()[:2].replace(".", "").isdigit() and "." in line.lstrip()[:4]:
            # The contract already supplies its legal numbering. Word's list
            # counter would add another number and renumber the articles.
            doc.add_paragraph(line.lstrip(), style=docx_theme.LEGAL_STYLE)
        else:
            doc.add_paragraph(line, style=docx_theme.LEGAL_STYLE)  # the contract is set in type.legal
    flush_table()
    close_kept()


def _format_docx_table(table, header: bool = True, *, theme: Theme = HOYACK,
                       right_columns: frozenset[int] = frozenset()) -> None:
    """Token tables (HOYACK: every body row whose first cell is exactly "Total" is a totals row, as the print HTML styles
    it) or the Gov PLAIN look (which has no totals styling)."""
    totals = frozenset(index for index, row in enumerate(table.rows) if index > 0 and row.cells[0].text.strip() == "Total")
    docx_theme.format_table(table, theme=theme, header=header, total_rows=totals, right_columns=right_columns)


def _right_columns(alignment_row: list[str]) -> frozenset[int]:
    """The columns a Markdown alignment row right-aligns (`---:`; `:---:` and `:---` keep the default), as the print
    HTML's parser reads them."""
    return frozenset(index for index, cell in enumerate(alignment_row)
                     if cell.strip().endswith(":") and not cell.strip().startswith(":"))


def _is_signature_table(table) -> bool:
    return len(table.rows[0].cells) >= 2 and table.rows[0].cells[1].text == "Hoyack LLC"


def _format_msa_table(table) -> None:
    if not _is_signature_table(table):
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


def _add_chart_picture(doc: Document, image, *, theme: Theme = HOYACK, figure: str | None = None) -> None:
    """A chart as a 6.5 in PNG picture described by its alt text, then its caption (WS4): "Figure 3.1 — ..." in the
    Caption style (HOYACK), or the small grey run Gov has always printed (PLAIN)."""
    picture = _add_picture_safely(doc, Path(image.png_path), width=Inches(6.5))
    if picture is None:
        return
    picture._inline.docPr.set("descr", image.alt)
    if theme == HOYACK:
        doc.paragraphs[-1].paragraph_format.keep_with_next = True
        docx_theme.caption(doc, image.caption, number=figure)
        return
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


def _add_multiline_text(doc: Document, text: str, charts: dict | None = None, bold_labels: bool = False, *,
                        theme: Theme = HOYACK, figures: FigureCounter | None = None, dense: bool = False) -> None:
    """bold_labels (the glance page): a line that is only **bold** text becomes a bold run, as the print HTML shows it.
    dense (HOYACK: glance, Appendices, Scope Limitations) sets paragraphs and list items in type.dense.
    HOYACK turns "Payment terms: ..." paragraphs and bullets into callout cards and numbers the charts with figures;
    PLAIN (Gov) renders exactly as before WS13."""
    pending_table: list[list[str]] = []
    in_signature = False
    # HOYACK keeps two blocks on one page (spec §5.2): the glance tail from its first run-in label to the end of the
    # body, and a known signature block from its first line to its last. Each start is the paragraph count at that point.
    tail_start: int | None = None
    signature_start: int | None = None
    # A letter's greeting line ("James,") that opens the text stays on the page of the paragraph under it (HOYACK).
    lines = text.splitlines()
    opening = next((index for index, line in enumerate(lines) if line.strip()), None)

    def flush_table() -> None:
        nonlocal pending_table
        if not pending_table:
            return
        rows = pending_table
        pending_table = []
        right: frozenset[int] = frozenset()
        if len(rows) >= 2 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in rows[1]):
            right = _right_columns(rows[1]) if theme == HOYACK else frozenset()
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
        _format_docx_table(table, theme=theme, right_columns=right)
        if theme == HOYACK:
            docx_theme.gap(doc)

    embedded_charts: set[int] = set()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if in_signature:
            if stripped:
                doc.add_paragraph(_clean_markdown(stripped))
            else:
                doc.add_paragraph()
            continue
        if is_signature_start(stripped):
            flush_table()
            if theme == HOYACK:
                signature_start = len(doc.paragraphs)
            doc.add_paragraph(stripped)
            in_signature = True
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            pending_table.append([cell.strip() for cell in stripped.strip("|").split("|")])
            continue
        flush_table()
        if CHART_MARKER_RE.match(stripped):
            image = _chart_image(charts, stripped)
            if image is not None and id(image) not in embedded_charts:
                embedded_charts.add(id(image))
                _add_chart_picture(doc, image, theme=theme, figure=figures.next() if figures else None)
            continue
        bullet = re.match(r"^[-*]\s+(.*)$", stripped)
        numbered = re.match(r"^\d+\.\s+(.*)$", stripped)
        # Markdown # / ## / ### lines become Word headings in every body this renders (standard section bodies and the
        # Gov MSA attachment alike), so authored sub-headings are not exported as raw markdown.
        heading = re.match(r"^(#{1,3})\s+(.*)$", stripped)
        item = bullet.group(1) if bullet else numbered.group(1) if numbered else stripped
        callout = design_tokens.classify_paragraph(item) if theme == HOYACK and item and not heading else None
        if heading:
            _add_section_heading(doc, _clean_markdown(heading.group(2)), level=len(heading.group(1)), theme=theme,
                                 toc=False)
        elif callout:
            # A callout card replaces the paragraph or the bullet (the engine Pricing emits "- Payment terms: ...").
            docx_theme.add_callout(doc, callout.label, _clean_markdown(callout.body))
        elif bullet:
            _dense_item(doc.add_paragraph(_clean_markdown(bullet.group(1)), style="List Bullet"), dense)
        elif numbered:
            _dense_item(doc.add_paragraph(_clean_markdown(numbered.group(1)), style="List Number"), dense)
        elif bold_labels and re.fullmatch(r"\*\*(.+?)\*\*", stripped):
            if theme == HOYACK and tail_start is None and _clean_markdown(stripped) in GLANCE_TAIL_LABELS:
                tail_start = len(doc.paragraphs)
            paragraph = doc.add_paragraph(style=docx_theme.DENSE_STYLE if dense else None)
            paragraph.add_run(_clean_markdown(stripped)).bold = True
        elif stripped:
            paragraph = doc.add_paragraph(_clean_markdown(stripped), style=docx_theme.DENSE_STYLE if dense else None)
            if theme == HOYACK and index == opening and greeting.is_greeting_line(stripped):
                paragraph.paragraph_format.keep_with_next = True
    flush_table()
    for start in (tail_start, signature_start):
        if start is not None:
            docx_theme.keep_block(doc.paragraphs[start:])


def _dense_item(paragraph: Paragraph, dense: bool) -> None:
    if dense:
        docx_theme.set_density(paragraph, "dense")


def _add_deterministic_executive_summary(doc: Document, client: Client | None, qa: list[QARecord], proposal: Proposal | None = None) -> None:
    for paragraph in _summary_paragraphs(client, qa, proposal):
        doc.add_paragraph(paragraph)
    if executive_signature():
        signature = doc.add_paragraph()
        for line in executive_signature().splitlines():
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
