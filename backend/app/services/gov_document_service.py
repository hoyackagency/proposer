"""All Gov exports share the saved ordered sections and pricing snapshot."""
from __future__ import annotations

import html
import re
from pathlib import Path
from uuid import uuid4

from docx import Document
from docx.enum.text import WD_TAB_ALIGNMENT, WD_TAB_LEADER
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt
from pypdf import PdfReader

from app.core.config import get_settings
from app.models import Client, GeneratedDocument
from app.services.commercial import (earliest_open_day, last_day_there, printed_valid_until, stamp_valid_until,
                                     unstamped_on_failure, workspace_today)
from app.services.charts import choices as chart_choices
from app.services.layout.repair import TEXT_RULE
from app.services.offers import export_guard
from app.services.document_profiles import GOV_SECTIONS, GOV_BY_ID

GOV_SECTION_ID_RE = re.compile(r"\b(?:" + "|".join(re.escape(s.id) for s in GOV_SECTIONS if "_" in s.id) + r")\b")
QA_SOURCE_ID_RE = re.compile(r"\bQA:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)


def _incomplete(draft):
    return any(not r.resolved for r in draft.review_items) or any("[input needed:" in s.content.lower() for s in draft.sections if s.applicable)


def _parts(draft):
    included = [s for s in draft.sections if s.applicable]
    labels = {s.id: f"{i}. {s.title}" for i, s in enumerate(included, 1)}
    return [(s.id, labels[s.id], _body(s, labels)) for s in included]


def _body(section, labels=None):
    body = GOV_SECTION_ID_RE.sub(lambda m: (labels or {}).get(m.group(0)) or GOV_BY_ID[m.group(0)].title, section.content.strip())
    if section.table and section.table.rows:
        def cell(value):
            return str(value).replace("|", " / ").replace("\n", " ")
        columns = [c for c in section.table.columns if c not in {"Evaluation factor", "Reference"} or any(row[c].strip() for row in section.table.rows)]
        table = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
        def value(row, column):
            if column == "Response section":
                return "; ".join((labels or {}).get(ref.strip(), "Response needs review") for ref in row[column].split(";") if ref.strip())
            return row[column]
        table += ["| " + " | ".join(cell(value(row, c)) for c in columns) + " |" for row in section.table.rows]
        body += "\n\n" + "\n".join(table)
    # Older saved drafts may cite discovery IDs in prose or any table cell,
    # not only the matrix's Source column. All export formats share this body.
    return QA_SOURCE_ID_RE.sub("Discovery notes", body).strip()


def _cover(draft, proposal):
    """The cover lines. "Prepared by" is the company profile's name, read now: a name an older draft froze into its cover
    is not printed. A proposal stamped with a validity date prints it, unless the bid states its own offer validity. The
    date is the day the bid was written (`open_day`: the earliest day it was anywhere then; a bid from before has none)."""
    from app.services.company_profile import prepared_by

    c, ctx = draft.cover, draft.bid_context
    dated = (None if ctx.validity_period else last_day_there(proposal, c["date"], c.get("open_day", c["date"]))) or c["date"]
    lines = [c["title"], f"Prepared for: {c['buyer']}", f"Prepared by: {prepared_by(proposal)}", f"Date: {dated} | Version: {c['version']}"]
    if _incomplete(draft):
        lines.append("DRAFT — information or tailoring remains to be reviewed")
    valid_until = printed_valid_until(proposal)
    validity = ("Offer validity", ctx.validity_period) if ctx.validity_period or valid_until is None \
        else ("Valid until", f"{valid_until:%B %-d, %Y}")
    for label, value in [("Reference", ctx.reference), ("Due", ctx.due_date), validity, ("Offeror", ctx.offeror)]:
        if value:
            lines.append(f"{label}: {value}")
    if ctx.authorized_legend:
        lines.append(ctx.authorized_legend)
    return lines


def _export_parts(draft):
    parts = _parts(draft)
    if draft.attach_msa and draft.contract_attachments:
        parts.extend((f"contract_attachment_{index}", f"Contract Attachment: {item.title}", item.text)
                     for index, item in enumerate(draft.contract_attachments, 1))
    elif draft.attach_msa:
        parts.append(("contract_attachment", "Contract Attachment", draft.msa_text))
    return parts


def _safe(text, proposal, client):
    from app.services.document_service import _upwork_safe_text
    return _upwork_safe_text(text, proposal, client)


def markdown(draft, proposal, client):
    cover = _cover(draft, proposal)
    lines = ["# " + cover[0], *cover[1:], "", "## Table of Contents", ""]
    parts = _export_parts(draft)
    # Explicit anchors keep links stable when sections are omitted or renumbered.
    lines.extend(f"- [{title}](#{key})" for key, title, _ in parts)
    for key, title, body in parts:
        lines.extend(["", f'<a id="{key}"></a>', f"## {title}", "", body])
    return _safe("\n\n".join(lines) + "\n", proposal, client)


def _charts(draft):
    """The rendered charts a bound draft carries (WS4), or None."""
    return getattr(draft, "engine_charts", None)


def _body_html(text, charts=None):
    """Small safe renderer for generated paragraphs, lists, headings and tables. A chart marker line becomes an inline
    SVG figure when the draft carries that chart, and nothing otherwise."""
    from app.services.document_service import CHART_MARKER_RE, _chart_figure_html, _chart_image

    result, table = [], []

    def flush():
        if not table:
            return
        rows = [r for r in table if not all(re.fullmatch(r":?-{3,}:?", c.strip()) for c in r)]
        widths = {"Requirement ID": 10, "Source": 9, "Requirement": 25, "Evaluation factor": 12, "Response section": 21, "Evidence / deliverable": 25, "Coverage": 10}
        weights = [widths.get(c, 15) for c in rows[0]]
        cols = "".join(f'<col style="width:{w / sum(weights) * 100:.2f}%">' for w in weights)
        result.append("<table><colgroup>" + cols + "</colgroup><thead><tr>" + "".join("<th>" + html.escape(c) + "</th>" for c in rows[0]) + "</tr></thead><tbody>")
        for row in rows[1:]:
            result.append("<tr>" + "".join("<td>" + html.escape(c) + "</td>" for c in row) + "</tr>")
        result.append("</tbody></table>")
        table.clear()

    for line in text.splitlines():
        line = line.strip()
        if line.startswith("|") and line.endswith("|"):
            table.append([c.strip() for c in line.strip("|").split("|")])
        else:
            flush()
            if CHART_MARKER_RE.match(line):
                image = _chart_image(charts, line)
                if image is not None:
                    result.append(_chart_figure_html(image))
                continue
            if line:
                tag = "h3" if line.startswith("#") else "p"
                result.append(f"<{tag}>" + html.escape(line.lstrip("# ")) + f"</{tag}>")
    flush()
    return "\n".join(result)


def preview(draft, proposal, client, pages=None):
    cover = [_safe(v, proposal, client) for v in _cover(draft, proposal)]
    parts = [(k, t, _safe(b, proposal, client)) for k, t, b in _export_parts(draft)]
    toc = "".join(f'<li><a href="#{k}">{html.escape(t)}</a><span>{(pages or {}).get(k, "")}</span></li>' for k, t, _ in parts)
    charts = _charts(draft)
    sections = "".join(f'<section><h2 id="{k}">{html.escape(t)}</h2>{_body_html(b, charts)}</section>' for k, t, b in parts)
    from app.services.design_tokens import break_rules_css
    from app.services.document_service import CHART_FIGURE_CSS
    chart_css = CHART_FIGURE_CSS if charts and charts.get("images") else ""
    identity = html.escape(re.sub(r"[^\w .-]", "", cover[0])[:75])
    stamp = "DRAFT · " if _incomplete(draft) else ""
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(cover[0])}</title>
<style>
@page {{ size: Letter; margin: 1in; @bottom-center {{ content: "{stamp}{identity} · Page " counter(page); font: 9pt Arial; }} }}
* {{ box-sizing: border-box; }} body {{ font: 11pt Arial,sans-serif; color:#18212b; line-height:1.4; margin:0 auto; max-width:8.5in; }}
h1 {{ font-size:22pt; }} h2 {{ font-size:15pt; break-after:avoid; margin-top:22pt; }} h3 {{ font-size:12pt; break-after:avoid; }}
p {{ white-space:pre-wrap; overflow-wrap:anywhere; }} table {{ width:100%; border-collapse:collapse; margin:12pt 0; table-layout:fixed; font-size:9pt; }}
th,td {{ border:1px solid #aab2bc; padding:5pt; vertical-align:top; overflow-wrap:anywhere; }} th {{ background:#edf0f3; text-align:left; }}
thead {{ display:table-header-group; }} tr {{ break-inside:avoid; }} .cover,.toc {{ break-after:page; }}
.cover {{ padding-top:1in; }} .toc li {{ margin:8pt 0; }} .toc span {{ float:right; }} a {{ color:inherit; text-decoration:none; }}
@media screen {{ body {{ padding:36px; }} .cover,.toc {{ margin-bottom:40px; }} }}
{break_rules_css()}
{chart_css}</style></head><body><div class="cover"><h1>{html.escape(cover[0])}</h1>{''.join('<p>' + html.escape(v) + '</p>' for v in cover[1:])}</div>
<nav class="toc"><h2>Table of Contents</h2><ul>{toc}</ul></nav>{sections}</body></html>'''


def _docx(draft, proposal, client, path):
    from app.services.design_tokens import PLAIN
    from app.services.document_service import _add_multiline_text, _add_field, _add_complex_field
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.top_margin = section.bottom_margin = section.left_margin = section.right_margin = Inches(1)
    for name in ("Normal", "Heading 1", "Heading 2", "Heading 3"):
        doc.styles[name].font.name = "Arial"
    doc.styles["Normal"].font.size = Pt(11)
    cover = [_safe(v, proposal, client) for v in _cover(draft, proposal)]
    doc.add_heading(cover[0], 0)
    for value in cover[1:]:
        doc.add_paragraph(value)
    footer = section.footer.paragraphs[0]
    footer.text = ("DRAFT · " if _incomplete(draft) else "") + cover[0] + " · Page "
    _add_field(footer, "PAGE")
    doc.add_page_break()
    doc.add_heading("Table of Contents", 0)
    for i, (key, title, _) in enumerate(_export_parts(draft), 1):
        paragraph = doc.add_paragraph(title + "\t")
        paragraph.paragraph_format.tab_stops.add_tab_stop(Inches(6.5), WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS)
        # Actual Word pagination is resolved on open; never cache a fabricated page 1.
        _add_complex_field(paragraph, f"PAGEREF gov_{key} \\h", "")
    doc.add_page_break()
    for i, (key, title, body) in enumerate(_export_parts(draft), 1):
        heading = doc.add_heading(title, 1)
        start = OxmlElement("w:bookmarkStart")
        start.set(qn("w:id"), str(i)); start.set(qn("w:name"), "gov_" + key)
        end = OxmlElement("w:bookmarkEnd"); end.set(qn("w:id"), str(i))
        heading._p.insert(0, start); heading._p.append(end)
        _add_multiline_text(doc, _safe(body, proposal, client), charts=_charts(draft), theme=PLAIN)  # RFP formatting, not Hoyack's
    for table in doc.tables:
        flag = OxmlElement("w:tblHeader")
        table.rows[0]._tr.get_or_add_trPr().append(flag)
    update = OxmlElement("w:updateFields"); update.set(qn("w:val"), "true")
    doc.settings.element.append(update)
    doc.save(path)


def _pdf_toc_pages(path, parts):
    pages = {}
    for number, page in enumerate(PdfReader(path).pages, 1):
        headings = []
        def collect(text, cm, tm, font, size):
            # Chromium emits the 15pt H2 as a 20-unit text run (scaled by 0.75).
            # Match heading text only: matrix cross-references contain the same titles.
            if size >= 19.5:
                headings.append(text)
        page.extract_text(visitor_text=collect)
        text = " ".join(" ".join(headings).split())
        for key, title, _ in parts:
            if number > 2 and key not in pages and " ".join(title.split()) in text:
                pages[key] = number
    return pages


@unstamped_on_failure
def export(session, proposal, draft, format, *, force=False, output_dir=None, persist=True):
    from app.services.document_service import _render_html_to_pdf
    from app.services.document_storage import artifact_name, claim, discarded_on_failure, proposal_directory
    own_validity = bool(draft.bid_context.validity_period)  # printed instead of our date, which is then not set either
    if persist and not own_validity:
        export_guard(proposal, open_day=earliest_open_day(session, proposal))
        stamp_valid_until(session, proposal, today=workspace_today(session, proposal))
    client = session.get(Client, proposal.client_id)
    directory = proposal_directory(Path(output_dir or get_settings().generated_documents_dir).resolve(), proposal)
    directory.mkdir(parents=True, exist_ok=True)
    # Named by its row, and claimed: an export never writes over an earlier one.
    document_id = uuid4()
    filename = artifact_name(draft.cover["title"], draft.cover["version"], document_id, format, kind="gov")
    path = claim(directory / filename)
    html_path = claim(path.with_suffix(".html")) if format == "pdf" else None
    # A failure before the row is saved leaves nothing behind (finish() handles its own outcomes).
    with discarded_on_failure(path, *((html_path,) if html_path else ())):
        if format == "md":
            from app.services.document_service import _chart_markdown_links
            path.write_text(_chart_markdown_links(markdown(draft, proposal, client), _charts(draft), directory), encoding="utf-8")
        elif format == "docx":
            _docx(draft, proposal, client, path)
        elif format == "pdf":
            pages = {}
            # Iterate because adding TOC page numbers can affect pagination.
            for _ in range(3):
                last_html = preview(draft, proposal, client, pages)
                html_path.write_text(last_html, encoding="utf-8")
                _render_html_to_pdf(html_path, path)
                found = _pdf_toc_pages(path, _export_parts(draft))
                if found == pages:
                    break
                pages = found
            if len(pages) != len(_export_parts(draft)):
                raise RuntimeError("Could not locate every Gov heading in the rendered PDF")
        else:
            raise ValueError("Unknown Gov export format")
        from app.services.export_check import extract
        from app.services.company_profile import get_profile
        from app.services.engine_pricing import draft_run_mismatch, engine_offer_view, offer_applies, stale_reason
        from app.services.export_check.facts import resolve_terms
        from app.services.export_check.facts import gov_facts, priced_delivery_block_facts
        from app.services.export_check.gate import finish

        if format == "md":
            text = extract.from_markdown(path.read_text(encoding="utf-8"))
        elif format == "docx":
            text = extract.from_docx(path)
        else:
            text = extract.from_print_html(last_html)
        cleanup = (html_path,) if html_path else ()
        engine_stale = stale_reason(session, proposal, draft)
        # On the engine path the price section prints authored payment text beside a structured advance table:
        # hand the check the structured terms so a conflicting percentage or net-days wording is flagged.
        on_engine = offer_applies(session, proposal, draft) and engine_offer_view(session, proposal) is not None
        terms = resolve_terms(proposal, get_profile(session, proposal.organization_id)) if on_engine else None
        engine_fee = float(draft.pricing_snapshot["engine_fee"]) if draft.pricing_snapshot.get("engine_fee") else None
        # The gaps frozen with the printed text (a draft that predates the field has none).
        msa_placeholders = list(draft.msa_placeholders) if draft.attach_msa else []
        return finish(session, proposal_id=proposal.id, document_id=document_id, fmt=format, path=path, filename=filename, version=draft.cover["version"],
                      text=text, facts=gov_facts(proposal, client, format, pricing_total=engine_fee, engine_stale=engine_stale,
                                        payment_terms=terms, engine_run_changed=draft_run_mismatch(session, proposal, draft),
                                        chart_omissions=chart_choices.export_notes(proposal, (_charts(draft) or {}).get("omitted", []), TEXT_RULE),
                                        msa_placeholders=msa_placeholders,
                                        attachments=draft.contract_attachments if draft.attach_msa else (),
                                        own_validity=own_validity,
                                        **priced_delivery_block_facts(session, proposal, draft)),
                      force=force, persist=persist, cleanup=cleanup)
