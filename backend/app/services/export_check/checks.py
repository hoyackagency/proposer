# backend/app/services/export_check/checks.py
"""The export checks: pure functions over the shipped text and the structured facts."""

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Callable, Literal

from app.services.document_profiles import GOV_SECTIONS
from app.services.exhibits import THIRD_PARTY_TITLE_RE
from app.services.export_check.model import ExportFacts, ExportText, Hit, Section, excerpt
from app.services.export_check.patterns import CONTACT_PATTERNS, address_pattern
from app.services.quote import GLANCE_HEADER, OFFER_HEADER, SUMMARY_LABEL
from app.services.price_text import FREE_WORDING_RE, amount_number, amounts, is_client_budget, our_amounts

ALL_FORMATS = frozenset({"md", "docx", "pdf"})
RENDERED_FORMATS = frozenset({"docx", "pdf"})


def _finditer(sections, patterns, message):
    hits = []
    for section in sections:
        for pattern in patterns:
            for match in pattern.finditer(section.text):
                hits.append(Hit(section.heading, message(match), excerpt(section.text, match.start(), match.end())))
    return hits


def _authored(text: ExportText) -> list[Section]:
    return [section for section in text.sections if section.authored]


PLACEHOLDER_RES = (
    re.compile(r"\{\{[^{}\n]{0,80}\}\}"),
    re.compile(r"\[\[[^\[\]\n]{0,80}\]\]"),
    re.compile(r"\b(?:TBD|TODO|XXX)\b"),
    re.compile(r"<\s*insert\b[^>\n]{0,80}>", re.IGNORECASE),
    re.compile(r"\[input needed:[^\]\n]{0,120}\]?", re.IGNORECASE),
)


def check_placeholder(text: ExportText, facts: ExportFacts) -> list[Hit]:
    return _finditer(text.sections, PLACEHOLDER_RES, lambda m: f"Unfilled placeholder {m.group(0)[:40]!r}")


def check_msa_missing(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if facts.contract_gaps:
        return [Hit(title, f"{title}: field '{key}' has no value", key)
                for title, missing, _ in facts.contract_gaps for key in missing]
    return [Hit("Master Services Agreement", f"MSA field '{key}' has no value", key) for key in facts.msa_missing]


def check_msa_placeholder(text: ExportText, facts: ExportFacts) -> list[Hit]:
    from app.services.msa_fields import CLIENT_GENERICS

    if facts.contract_gaps:
        return [Hit(title, f"{title}: field '{key}' is printed as the generic '{CLIENT_GENERICS.get(key, '')}'. "
                    "Fill it on the client record before signature.", key)
                for title, _, generic in facts.contract_gaps for key in generic]
    return [Hit("Master Services Agreement",
                f"MSA field '{key}' is printed as the generic '{CLIENT_GENERICS.get(key, '')}'; fill it on the client record before signature.", key)
            for key in facts.msa_placeholders]


def check_proposal_expired(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if facts.expired_on is None:
        return []
    day = f"{facts.expired_on:%B %-d, %Y}"
    return [Hit("Proposal", f"This proposal expired on {day}. Choose a new date or remove it before you send.", day)]


def check_upwork_leak(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if not facts.upwork_safe:
        return []
    from app.services.identity import current_identity, scrub_addresses  # settings_store reaches this module

    hits = []
    needles = [address for address in (*scrub_addresses(current_identity()), facts.client_address) if address]
    for section in text.sections:
        for needle in needles:
            match = address_pattern(needle).search(section.text)
            if match:
                hits.append(Hit(section.heading, "Address visible in an Upwork-safe export", excerpt(section.text, match.start(), match.end())))
                break
        for label, pattern in CONTACT_PATTERNS:
            for match in pattern.finditer(section.text):
                hits.append(Hit(section.heading, f"{label.capitalize()} visible in an Upwork-safe export", excerpt(section.text, match.start(), match.end())))
    return hits


RAW_MARKDOWN_RES = (
    ("bold markers", re.compile(r"\*\*[^*\n]{1,200}\*\*")),
    ("heading marker", re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S")),
    ("code span", re.compile(r"`[^`\n]{1,200}`")),
    ("pipe-table row", re.compile(r"(?m)^[ \t]*\|.*\|[ \t]*$")),
    ("escaped markdown", re.compile(r"\\[_*#|`]")),
)


def check_raw_markdown(text: ExportText, facts: ExportFacts) -> list[Hit]:
    hits = []
    for label, pattern in RAW_MARKDOWN_RES:
        hits += _finditer(text.sections, [pattern], lambda m, label=label: f"Unrendered markdown ({label})")
    return hits


PRICING_SECTION_RE = re.compile(r"(?i)pric|cost|fee|budget|invest|payment|^engagement at a glance$")
TOTAL_RE = re.compile(
    r"(?im)(\btotal\s+(?:estimated\s+)?(?:project\s+)?(?:price|cost|fees?|budget|investment|amount)\b|\bproject\s+price\b"
    r"|\bcontract\s+value\b|^[ \t]*\|?[ \t]*\**total\**[ \t]*(?=\|))"
    r"([^$\n]{0,40})\$\s?(\d[\d,]*(?:\.\d{1,2})?)"
)
RECURRING_RE = re.compile(r"(?i)\b(per|each|annual|annually|year|yearly|month|monthly|week|weekly|hour|hourly|support)\b")
LINE_ITEM_RE = re.compile(r"(?i)\b(milestone|phase|sub-?total)\b")


def _pricing_sections(text: ExportText) -> list[Section]:
    """Where prices and payment terms are stated: Pricing-like sections and the MSA Statement of Work."""
    return [s for s in _authored(text) if s.in_sow or PRICING_SECTION_RE.search(s.heading) or PRICING_SECTION_RE.search(s.top)]


def _amount(value: str) -> float:
    return float(value.replace(",", ""))


QUOTE_LINE_TABLE_FIRST_CELL = "Item"


def _pipe_cells(line: str) -> list[str] | None:
    """The cells of a table row from any export (markdown with outer pipes, Word or print HTML joined with " | "); None for a non-row."""
    if "|" not in line:
        return None
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _is_separator(cells: list[str]) -> bool:
    return all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _is_summary_header(cells: list[str]) -> bool:
    """One money column, or two while the client still has an offer to take."""
    return cells[0] == SUMMARY_LABEL and len(cells) in (2, 3)


def _is_quote_header(cells: list[str] | None) -> bool:
    return cells is not None and (_is_summary_header(cells) or cells in (OFFER_HEADER, GLANCE_HEADER) or (cells[0] == QUOTE_LINE_TABLE_FIRST_CELL and "Unit price" in cells))


def _quote_tables(text: str) -> list[tuple[list[str], list[list[str]], tuple[int, int]]]:
    """The quote block's tables in `text`: (header cells, body rows, (first line, last line + 1)).

    A table is the Quote Summary, the offer table, the at-a-glance page's list of items, or one of the three line tables (and the
    options table), which all open with an "Item" header cell and a "Unit price" cell; it runs until the first line that is not a row of the same width, or the next quote table's header.
    """
    lines = text.split("\n")
    tables, index = [], 0
    while index < len(lines):
        header = _pipe_cells(lines[index])
        if not _is_quote_header(header):
            index += 1
            continue
        end, rows = index + 1, []
        while end < len(lines):
            cells = _pipe_cells(lines[end])
            # Word and print-HTML text has no blank line between tables: a new header, or a row of another width, ends this one.
            if cells is None or _is_quote_header(cells) or (not _is_separator(cells) and len(cells) != len(header)):
                break
            if not _is_separator(cells):
                rows.append(cells)
            end += 1
        tables.append((header, rows, (index, end)))
        index = end
    return tables


def _without_quote_tables(text: str) -> str:
    """`text` with the quote block's tables blanked: their amounts are line, period and contract figures, never the hours total."""
    tables = _quote_tables(text)
    if not tables:
        return text
    lines = text.split("\n")
    for _header, _rows, (start, end) in tables:
        lines[start:end] = [""] * (end - start)
    return "\n".join(lines)


def check_total_mismatch(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if facts.pricing_total is None:
        return []
    # With items a person added, the whole price is the quote's: the at-a-glance page states it beside the hours total.
    whole = [float(getattr(facts.quote_totals, name)) for name in ("one_time_total", "contract_value")] if facts.quote_totals is not None else []
    hits = []
    for section in _pricing_sections(text):
        body = _without_quote_tables(section.text) if facts.quote_totals is not None else section.text
        for match in TOTAL_RE.finditer(body):
            line_start = body.rfind("\n", 0, match.start()) + 1
            prefix = body[line_start:match.start()]
            if RECURRING_RE.search(match.group(2)) or LINE_ITEM_RE.search(prefix) or LINE_ITEM_RE.search(match.group(2)):
                continue
            if all(abs(_amount(match.group(3)) - total) > 1 for total in (facts.pricing_total, *whole)):
                hits.append(Hit(section.heading, f"Total ${match.group(3)} differs from the priced total ${facts.pricing_total:,.0f}",
                                excerpt(body, match.start(), match.end())))
    for section in text.sections:
        if GLANCE_HEADING_RE.search(section.heading):
            for label, value, snippet in _glance_totals(section.text):
                if abs(_amount(value) - facts.pricing_total) > 1:
                    hits.append(Hit(section.heading, f"Glance {label} ${value} differs from the priced total ${facts.pricing_total:,.0f}", snippet))
    return hits


QUOTE_TOLERANCE = Decimal("0.01")
QUOTE_CONTRACT_ROW_RE = re.compile(r"^Contract value over (\d+) months?$")
QUOTE_AMOUNT_RE = re.compile(r"^\$\s?(\d[\d,]*(?:\.\d{1,2})?)$")


def _quote_expected(totals) -> dict[str, Decimal]:
    return {"Services (hours-based, above)": totals.labor_total, "Products and one-time fees": totals.one_time_lines,
            "Total price": totals.one_time_total, "Total paid once": totals.one_time_total,
            "Monthly recurring": totals.monthly_recurring, "Annual recurring": totals.annual_recurring,
            "First-year amount": totals.first_year_total, "Due at signing": totals.due_at_signing}


def _summary_hits(section: Section, rows: list[list[str]], totals, where: str) -> list[Hit]:
    expected = _quote_expected(totals)
    hits = []
    for cells in rows:
        if len(cells) != 2:
            continue
        label, shown = cells
        contract = QUOTE_CONTRACT_ROW_RE.match(label)
        if contract:
            if int(contract.group(1)) != totals.term_months:
                hits.append(Hit(section.heading, f"Quote Summary row '{label}' in {where} shows a {contract.group(1)}-month term; the quote lines compute {totals.term_months} months", label))
                continue
            want = totals.contract_value
        elif label in expected:
            want = expected[label]
        else:
            continue
        amount = QUOTE_AMOUNT_RE.match(shown)
        if amount is None or abs(Decimal(amount.group(1).replace(",", "")) - want) > QUOTE_TOLERANCE:
            hits.append(Hit(section.heading, f"Quote Summary row '{label}' in {where} shows {shown}; the quote lines compute ${want:,.2f}", f"{label} | {shown}"))
    return hits


def _where_summary(sections: list[Section], totals, where: str, missing: str) -> list[Hit]:
    """Check the Quote Summary found in `sections`; one finding when there is none."""
    found = [(section, rows) for section in sections for header, rows, _span in _quote_tables(section.text) if _is_summary_header(header)]
    if not found:
        if where == "Pricing":  # the first authored section is usually the Executive Summary; the gap belongs to Pricing
            return [Hit(next((s.heading for s in sections if PRICING_SECTION_RE.search(s.heading)), "Pricing"), missing)]
        return [Hit(sections[0].heading, missing)]
    return [hit for section, rows in found for hit in _summary_hits(section, rows, totals, where)]


# The app's own sentence on the client's budget. It follows a sentence on the milestones, so total_mismatch leaves it alone.
OFFER_PRICE_RE = re.compile(r"With this offer, the project price is \$(\d[\d,]*\.\d{2})")


def _offer_hits(sections: list[Section], want, where: str) -> list[Hit]:
    """With an offer every printed figure is checked: both money columns, "Free", and what each offer saves."""
    tables = [(section, header, rows) for section in sections for header, rows, _span in _quote_tables(section.text)]
    pricing = next((s.heading for s in sections if PRICING_SECTION_RE.search(s.heading)), sections[0].heading if sections else "Pricing")
    hits = []
    summaries = [(section, header, rows) for section, header, rows in tables if _is_summary_header(header)]
    if want.rows and not summaries:
        hits.append(Hit(pricing, f"The Quote Summary table is missing in {where}"))
    for section, header, rows in summaries:
        if header != want.header:
            hits.append(Hit(section.heading, f"Quote Summary in {where} has the columns {', '.join(header[1:])}; the offer needs {', '.join(want.header[1:])}"))
            continue
        shown = {cells[0]: cells[1:] for cells in rows}
        for label, *cells in want.rows:
            if shown.get(label) != cells:
                hits.append(Hit(section.heading, f"Quote Summary row '{label}' in {where} shows {' and '.join(shown.get(label) or ['nothing'])}; "
                                f"the offer computes {' and '.join(cells)}", label))
        hits += [Hit(section.heading, f"Quote Summary row '{label}' in {where} is not part of the quote", label)
                 for label in shown if label not in {row[0] for row in want.rows}]
    saved = [[row[-1] for row in rows] for _section, header, rows in tables if header == OFFER_HEADER]
    if any(rows != [row[-1] for row in want.offers] for rows in saved) or bool(saved) != bool(want.offers):
        hits.append(Hit(pricing, f"The offer table in {where} does not match the offer on the proposal"))
    for section in sections:
        for match in OFFER_PRICE_RE.finditer(section.text):
            if want.project_price is None or Decimal(match.group(1).replace(",", "")) != want.project_price:
                hits.append(Hit(section.heading, f"The price with the offer, ${match.group(1)}, is not the one the offer computes",
                                excerpt(section.text, match.start(), match.end())))
    return hits


def check_quote_total_mismatch(text: ExportText, facts: ExportFacts) -> list[Hit]:
    """The Quote Summary rows must equal the computed quote totals (within a cent), in Pricing and, when the Statement of Work is part of the export, there too."""
    totals = facts.quote_totals
    if totals is None:
        return []
    if facts.quote_summary is not None:
        authored = _authored(text)
        hits = _offer_hits([s for s in authored if not s.in_contract], facts.quote_summary, "Pricing")
        sow = [s for s in authored if s.in_sow]
        return hits + (_offer_hits(sow, facts.quote_summary, "the Statement of Work") if sow else [])
    shown = any((totals.labor_total, totals.one_time_lines, totals.annual_recurring, totals.due_at_signing))
    if not shown:  # nothing but usage lines or options: the block prints no summary
        return []
    authored = _authored(text)
    pricing = [s for s in authored if not s.in_contract]
    sow = [s for s in authored if s.in_sow]
    hits = _where_summary(pricing, totals, "Pricing", "Quote lines are not shown in Pricing: the Quote Summary table is missing")
    if sow:
        hits += _where_summary(sow, totals, "the Statement of Work",
                               "Quote lines are not shown in the Statement of Work: the Quote Summary table is missing")
    return hits


GLANCE_HEADING_RE = re.compile(r"(?i)^engagement at a glance$")
GLANCE_SUMMARY_RE = re.compile(r"(?i)\bmilestones?, about .{0,160}?\bfor \$(\d[\d,]*(?:\.\d{1,2})?)")
GLANCE_SCHEDULE_HEADER = ["when", "invoice", "amount", "cumulative"]


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _glance_totals(body: str) -> list[tuple[str, str, str]]:
    """The glance page's whole-engagement figures: the one-line summary's total and the payment schedule's final
    cumulative amount, read from any export's text (markdown rows, or Word/HTML cells joined with " | ")."""
    found = []
    if match := GLANCE_SUMMARY_RE.search(body):
        found.append(("summary total", match.group(1), excerpt(body, match.start(), match.end())))
    lines = body.splitlines()
    start = next((i for i, line in enumerate(lines) if [c.lower() for c in _cells(line)] == GLANCE_SCHEDULE_HEADER), None)
    if start is not None:
        last = None
        for line in lines[start + 1:]:
            cells = _cells(line)
            if len(cells) != 4:
                break
            if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                last = line
        amount = re.search(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)", _cells(last)[3]) if last else None
        if amount:
            found.append(("final cumulative", amount.group(1), last.strip()))
    return found


NET_RE = re.compile(r"(?i)\bnet[\s-]*(\d{1,3})\b")
DUE_DAYS_RE = re.compile(r"(?i)\bdue\s+(?:within\s+)?(\d{1,3})\s+days\b")
OFF_PLATFORM_RE = re.compile(r"(?i)\b(wire transfer|bank transfer|ACH|paid directly to Hoyack|pay Hoyack directly|check payable)\b")
ESCROW_RE = re.compile(r"(?i)\bescrow\b")
PAYMENT_WORD_RE = re.compile(r"(?i)\b(pay|pays|paid|payment|payments|payable|invoice[sd]?|invoicing|deposit|escrow|fund(?:s|ed|ing)?|billed|billing)\b")


def _sentence(text: str, start: int, end: int) -> str:
    left = max(text.rfind(".", 0, start), text.rfind("\n", 0, start)) + 1
    stops = [i for i in (text.find(".", end), text.find("\n", end)) if i >= 0]
    return text[left:min(stops) if stops else len(text)]


ADVANCE_RE = re.compile(r"(?i)\b(\d{1,3})\s*%\s*(?:of\s+[^.;%\n]{0,40}?)?\s*(?:up\s*front|upfront|deposit|advance)\b")
# Gov engine-path prose states the advance as "N% of the fixed price as an advance"; only used when facts.advance_wording_wide.
ADVANCE_WIDE_RE = re.compile(r"(?i)\b(\d{1,3})\s*%\s*(?:of\s+[^.;%\n]{0,40}?)?\s*(?:(?:as|is|paid|due)\s+)+(?:an?\s+)?(?:up\s*front|upfront|deposit|advance)\b")


def check_payment_conflict(text: ExportText, facts: ExportFacts) -> list[Hit]:
    terms = facts.payment_terms
    hourly = terms is not None and terms.type == "upwork_hourly"
    escrow = not hourly and (facts.upwork_safe or (terms is not None and terms.type == "upwork_escrow"))
    upwork = escrow or hourly
    upwork_name = "weekly Upwork hourly billing" if hourly else "Upwork escrow"
    if terms is None and not escrow:
        return []
    expected_days = None
    if terms is not None and not upwork:
        expected_days = terms.net_days or (30 if terms.type in ("net", "substantial_completion") else None)
    hits = []

    def add(section, match, message):
        hits.append(Hit(section.heading, message, excerpt(section.text, match.start(), match.end())))

    for section in _pricing_sections(text):
        def about_payment(match):
            return PAYMENT_WORD_RE.search(_sentence(section.text, match.start(), match.end()))

        for pattern in (NET_RE, DUE_DAYS_RE):
            for match in pattern.finditer(section.text):
                if not about_payment(match):
                    continue
                days = int(match.group(1))
                if upwork:
                    add(section, match, f"Invoice-and-pay terms contradict {upwork_name}")
                elif expected_days is not None and days != expected_days:
                    add(section, match, f"{days}-day payment terms contradict the structured {expected_days} days")
        if upwork:
            for match in OFF_PLATFORM_RE.finditer(section.text):
                add(section, match, f"Payment outside Upwork contradicts {upwork_name}")
        if hourly:
            for match in ESCROW_RE.finditer(section.text):
                if not NEGATION_RE.search(section.text[max(0, match.start() - 60):match.start()]):
                    add(section, match, "Escrow language contradicts weekly Upwork hourly billing")
        elif not escrow and ESCROW_RE.search(section.text):
            match = ESCROW_RE.search(section.text)
            add(section, match, "Escrow language contradicts the structured payment terms")
        if terms is not None:
            handled = []
            for pattern in (ADVANCE_RE, ADVANCE_WIDE_RE) if facts.advance_wording_wide else (ADVANCE_RE,):
                for match in pattern.finditer(section.text):
                    if pattern is ADVANCE_WIDE_RE and any(match.start() < end and start < match.end() for start, end in handled):
                        continue  # the standard pattern already covered this sentence
                    handled.append(match.span())
                    if about_payment(match) and float(match.group(1)) != float(terms.advance_percent):
                        add(section, match, f"{match.group(1)}% advance contradicts the structured {terms.advance_percent:g}%")
    return hits


WARRANTY_RE = re.compile(r"(?i)\b(?:SLA guarantee|warrant(?:y|ies)|(?:we|hoyack|it)\s+warrant(?:s|ed)?|warrants? that"
                         r"|warranted (?:to|that)|guarantee[sd]?|guaranteeing)\b")
# A negation within three words before the match, inside its clause (a word never carries . ; or :).
NEGATION_RE = re.compile(r"(?i)\b(?:no|not|without|never|neither|nor|cannot|\w+n't)\s+(?:[^\s.;:]+\s+){0,3}$")
NON_GUARANTEED_PREFIX_RE = re.compile(r"(?i)(?<![\w-])non-$")
_HIGH_PERCENT = r"\b(?:9\d(?:[.,]\d+)?|100(?:\.0+)?)\s?(?:%|percent\b)"
UPTIME_RE = re.compile(rf"(?i){_HIGH_PERCENT}\s+(?:(?:[\w-]+\s+){{0,2}}?(?:uptime|up-time|availability|SLA)|available)\b"
                       rf"|\b(?:uptime|up-time|availability)\b:?\s+(?:[\w-]+\s+){{0,4}}?{_HIGH_PERCENT}"
                       rf"|\b(?:available|up|online)\s+(?:(?:for|at|least|over|about|up|to)\s+){{0,2}}{_HIGH_PERCENT}")
NO_IMPACT_RE = re.compile(r"(?i)\bzero[- ](?:[\w-]+\s+){0,2}?(?:impact|downtime|disruptions?|interruptions?|outages?)\b"
                          r"|\bno\s+(?:[\w-]+\s+)?(?:downtime|disruptions?|interruptions?|outages?)\b"
                          r"|\bwithout\s+(?:any\s+)?(?:downtime|disruptions?|interruptions?|outages?|interrupting|disrupting)\b"
                          r"|\bdowntime-free\b|\bnever\s+(?:be|go|goes|is)\s+(?:offline|down)\b|\bnothing\s+will\s+be\s+lost\b"
                          r"|\b(?:zero|no)\s+(?:data\s+loss|loss\s+of\s+(?:data|service|e?mail))\b"
                          r"|\bno\s+impact\s+(?:on|to)\b(?!\s+(?:(?:the|your|our|my)\s+)?(?:total\s+)?"
                          r"(?:pric|cost|fee|budget|scope|timeline|estimate|hours))")
# "We do not promise 99.9% uptime" promises nothing; "no lost mail, no downtime" is a list of promises, so a bare "no"
# counts only right before the match, and a comma ends the reach.
PROMISE_NEGATION_RE = re.compile(r"(?i)\b(?:(?:not|never|neither|nor|cannot|\w+n't|no\s+(?:promise|guarantee|commitment|claim)s?)"
                                 r"\s+(?:[^\s.,;:]+\s+){0,3}|no\s+)$")
# What the client wants or was told by others, a figure of the past, and what is out of scope: no promise, unless the
# sentence also says what we do.
NOT_OURS_RE = re.compile(r"(?i)^\W*(?:you\s+(?:asked|told|said|reported)\b|your\s+(?:goal|aim|wish)\s+(?:is|was)\b"
                         r"|your\s+(?:current|previous|existing|last)\s+(?:[\w-]+\s+){1,3}?(?:promise[sd]|had)\b)"
                         r"|\b(?:uptime|availability)\s+(?:was|were)\b|\b(?:is|are)\s+(?:excluded|not\s+included|out\s+of\s+scope)\b")
OURS_RE = re.compile(r"(?i)\b(?:we|our|us|I|will)\b")
KEEP_PROMISE = "Keep it only if your scope or your rules say so."
WARRANTY_MESSAGE = f"This promises a guarantee or a warranty. {KEEP_PROMISE}"
SERVICE_PROMISES = ((UPTIME_RE, f"This promises an uptime figure. {KEEP_PROMISE}"),
                    (NO_IMPACT_RE, f"This promises no impact or no downtime. {KEEP_PROMISE}"))


def _sentence_span(text: str, start: int, end: int) -> tuple[int, int]:
    """The sentence around text[start:end]. Boundaries ignore decimal points and keep newline-separated table and prose
    rows apart. A sentence is read for 1,000 characters each way, so a long text with many amounts stays fast."""
    first, last = max(0, start - 1000), min(len(text), end + 1000)
    before = list(re.finditer(r"[.!?](?:\s|$)|\n", text[first:start]))
    after = re.search(r"[.!?](?:\s|$)|\n", text[end:last])
    return first + before[-1].end() if before else first, end + after.start() if after else last


def _service_promises(section: Section, guaranteed: set[tuple[int, int]]) -> list[Hit]:
    """Uptime figures and promises of no impact: each kind once per sentence, and none in a sentence that is already
    named for its guarantee. What a past project reached is a fact about it, not a promise."""
    if OTHERS_WORK_RE.search(section.heading) or OTHERS_WORK_RE.search(section.top):
        return []
    found = {}
    for pattern, message in SERVICE_PROMISES:
        for match in pattern.finditer(section.text):
            sentence = _sentence_span(section.text, match.start(), match.end())
            words = section.text[slice(*sentence)]
            if sentence in guaranteed or PROMISE_NEGATION_RE.search(section.text[max(0, match.start() - 60):match.start()]) or (
                    NOT_OURS_RE.search(words) and not OURS_RE.search(words)):
                continue
            found.setdefault((sentence, message), Hit(section.heading, message, excerpt(section.text, match.start(), match.end())))
    return list(found.values())


def check_warranty_language(text: ExportText, facts: ExportFacts) -> list[Hit]:
    hits = []
    for section in _authored(text):
        guaranteed = set()
        for match in WARRANTY_RE.finditer(section.text):
            prefix = section.text[max(0, match.start() - 60):match.start()]
            if NEGATION_RE.search(prefix):
                continue
            compound = NON_GUARANTEED_PREFIX_RE.search(prefix)
            # Exempt this exact compound, never a later promise in its clause.
            # Keep double negatives such as "not non-guaranteed" conservative.
            if match.group(0).lower() == "guaranteed" and compound and not NEGATION_RE.search(prefix[:compound.start()]):
                continue
            hits.append(Hit(section.heading, WARRANTY_MESSAGE, excerpt(section.text, match.start(), match.end())))
            guaranteed.add(_sentence_span(section.text, match.start(), match.end()))
        hits += _service_promises(section, guaranteed)
    return hits


PRICING_HEADING_RE = re.compile(r"(?i)\bpricing\b")
EXECUTIVE_HEADING_RE = re.compile(r"(?i)\bexecutive summary\b")
BUDGET_SENTENCE_RE = re.compile(r"This (?:price|monthly (?:fee|burn))\b[^\n.]{0,80}?your stated (?:monthly )?budget of \$[\d,]+(?:\.\d+)?\.")
STATED_BUDGET_RE = re.compile(r"(?i)\byour stated (?:monthly )?budget\b")
INTERNAL_WORDING_RES = (
    re.compile(r"(?i)\bbefore submission\b"),
    re.compile(r"(?i)\bbid team\b"),
    re.compile(r"(?i)\bdeferred to intake\b"),
    re.compile(r"\bQA:[0-9a-f]{8}"),
    re.compile(r"\b(?:" + "|".join(re.escape(s.id) for s in GOV_SECTIONS if "_" in s.id) + r")\b"),
)


def check_budget_unstated(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if facts.prices_hidden:  # there is no price to compare the budget with
        return []
    hits = []
    for label, pattern in (("Pricing", PRICING_HEADING_RE), ("Executive Summary", EXECUTIVE_HEADING_RE)):
        body = " ".join(" ".join(s.text for s in text.sections if pattern.search(s.heading) or pattern.search(s.top)).split())
        missing = next((f"${v:,.0f}" for v in (facts.client_budget, facts.client_monthly_budget) if v and f"${v:,.0f}" not in body), None)
        if missing:
            hits.append(Hit(label, f"The client's stated budget {missing} is not named in {label}"))
        elif facts.budget_over and "above your stated" not in body:
            hits.append(Hit(label, f"The price is above the client's stated budget and {label} does not say so"))
    return hits


# Gov Markdown emits both TOC fragment destinations and empty HTML anchor definitions.
# They are navigation metadata; their visible labels and all ordinary prose remain checked.
_MD_ANCHOR_METADATA = re.compile(r'\]\(\#[^)\n]*\)|<a\s+id=["\'][^"\']+["\']\s*>\s*</a>', re.I)


def check_internal_wording(text: ExportText, facts: ExportFacts) -> list[Hit]:
    sections = _authored(text)
    if facts.format in {"md", "markdown"}:
        sections = [replace(section, text=_MD_ANCHOR_METADATA.sub(lambda m: " " * len(m.group(0)), section.text))
                    for section in sections]
    return _finditer(sections, INTERNAL_WORDING_RES, lambda m: f"Internal wording in client text: {m.group(0)!r}")


PROVISIONAL_RE = re.compile(r"(?i)\b(?:estimate[sd]?|estimating|assuming)\b")
DOLLAR_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:k|K|M|million|billion))?")
PRICED_HEADING_RE = re.compile(r"(?i)pric|cost|fee|budget|invest|schedule|appendi|exhibit|relevant experience|^engagement at a glance$")


def check_stray_dollars(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if facts.typed_amounts is not None:  # typed_amount_stated asks about them
        return []
    if facts.prices_hidden:  # hidden_price_stated stops the ones that nobody knows
        return [hit for hit in _amounts_beside_hidden_prices(text, facts)
                if facts.known_amounts is None or amount_number(hit.amount) in facts.known_amounts]
    sections = [s for s in _authored(text) if not s.in_sow and not PRICED_HEADING_RE.search(s.heading) and not PRICED_HEADING_RE.search(s.top)
                and not THIRD_PARTY_TITLE_RE.search(s.heading) and not THIRD_PARTY_TITLE_RE.search(s.top)]
    hits = []
    for section in sections:
        spans = [m.span() for m in BUDGET_SENTENCE_RE.finditer(section.text)]
        for match in DOLLAR_RE.finditer(section.text):
            if any(start <= match.start() < end for start, end in spans):
                continue
            start, end = _sentence_span(section.text, match.start(), match.end())
            sentence = section.text[start:end]
            if PROVISIONAL_RE.search(sentence):
                continue
            amount = match.group(0).replace("$", "").replace(",", "").strip()
            known = (facts.client_budget, facts.client_monthly_budget)
            if STATED_BUDGET_RE.search(sentence):  # the app's budget sentence, which the review may have worded anew
                known += (facts.pricing_total, facts.monthly_figure)
            try:
                if any(v is not None and abs(float(amount) - v) < 0.5 for v in known):
                    continue
            except ValueError:
                pass
            hits.append(Hit(section.heading, f"Dollar amount {match.group(0)} outside Pricing and the contract",
                            excerpt(section.text, match.start(), match.end())))
    return hits


OTHERS_WORK_RE = re.compile(r"(?i)\brelevant experience\b|\bpast (?:performance|projects?)\b|\bcase stud(?:y|ies)\b")


def _amounts_beside_hidden_prices(text: ExportText, facts: ExportFacts) -> list[Hit]:
    """The stray amounts of a draft that hides its prices, in any wording and under any heading: an estimate, or a price
    under "Investment", states the price too. Pricing has its own check (hidden_price_stated). The contract, past
    projects and third-party estimates state other prices, and the client's budget may be named as their budget."""
    budgets = [v for v in (facts.client_budget, facts.client_monthly_budget) if v is not None]
    hits = []
    for section in _authored(text):
        names = (section.heading, section.top)
        if section.in_sow or section.top == "Pricing" or any(
                OTHERS_WORK_RE.search(name) or THIRD_PARTY_TITLE_RE.search(name) for name in names):
            continue
        for start, end in amounts(section.text):
            amount = " ".join(section.text[start:end].split())
            digits = re.sub(r"[^\d.]", "", amount).strip(".")
            known = digits.count(".") < 2 and digits != "" and any(abs(float(digits) - v) < 0.5 for v in budgets)
            if known and is_client_budget(section.text, start, end, known=True):
                continue
            hits.append(Hit(section.heading, f"{'Dollar amount' if amount.startswith('$') else 'Amount'} {amount} outside Pricing and the contract",
                            excerpt(section.text, start, end), amount))
    return hits


def check_hidden_price_stated(text: ExportText, facts: ExportFacts) -> list[Hit]:
    """An amount in the proposal's own Pricing section, outside the quote tables, in any wording; the client's own ones
    (an approval limit, a backlog) are not the price. The contract repeats that section."""
    if not facts.prices_hidden or facts.typed_amounts is not None:
        return []
    pricing = [replace(s, text=_without_quote_tables(s.text)) for s in text.sections if s.top == "Pricing" and not s.in_contract]
    return [Hit(s.heading, "Prices are hidden on this proposal, but Pricing states one. Remove it, add it as a quote item, or set a rate.",
                excerpt(s.text, start, end)) for s in pricing for start, end in our_amounts(s.text)] + [
        replace(hit, message=f"Prices are hidden on this proposal, but the text says {' '.join(hit.amount.split())}. Change the text, or show prices.")
        for hit in (_amounts_beside_hidden_prices(text, facts) if facts.known_amounts is not None else ())
        if amount_number(hit.amount) not in facts.known_amounts]


def check_hidden_price_wording(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if not facts.prices_hidden or facts.typed_amounts is not None:
        return []
    sections = [replace(s, text=_without_quote_tables(s.text)) for s in text.sections if not s.in_contract]
    return _finditer(sections, [FREE_WORDING_RE],
                     lambda m: "Prices are hidden, but this text says something is free. Check that you mean it.")


def check_typed_price_missing(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if facts.typed_amounts is None or facts.quote_totals is not None:
        return []
    return [Hit("Pricing", "This proposal has no price yet. Add a price, or choose to hide prices.")]


def check_quantity_unsaid(text: ExportText, facts: ExportFacts) -> list[Hit]:
    return [Hit("Pricing", f"{name} is priced per {unit}, and the quantity is still 1. Check how many, then save the item on the Price step.")
            for name, unit in facts.unsaid_quantities]


def check_typed_amount_stated(text: ExportText, facts: ExportFacts) -> list[Hit]:
    """An amount the person did not type and the client did not name, where the person sets the prices."""
    if facts.typed_amounts is None:
        return []
    pricing = [replace(s, text=_without_quote_tables(s.text)) for s in text.sections if s.top == "Pricing" and not s.in_contract]
    found = [Hit(s.heading, "", excerpt(s.text, start, end), s.text[start:end]) for s in pricing for start, end in our_amounts(s.text)]
    # The at-a-glance page prints the same items and totals as Pricing, an item at $0.00 too.
    text = replace(text, sections=[replace(s, text=_without_quote_tables(s.text)) if GLANCE_HEADING_RE.search(s.heading) else s
                                   for s in text.sections])
    return [replace(hit, message=f"The text says {' '.join(hit.amount.split())}. You did not type that price. Change the text, or add the price as an item.")
            for hit in found + _amounts_beside_hidden_prices(text, facts)
            if amount_number(hit.amount) not in facts.typed_amounts]


WORK_HOURS_RE = re.compile(r"(?i)(?<!within )(?<![\d-])\b\d[\d,.]*(?:\s*(?:-|to)\s*\d[\d,.]*)?\s+(?:billable |working |estimated )?hours\b(?! a day| per day| of notice)")


def check_typed_hours_stated(text: ExportText, facts: ExportFacts) -> list[Hit]:
    """Hours of work in a proposal whose prices are typed. A warning: hours of cover or of an answer are ordinary."""
    if facts.typed_amounts is None:
        return []
    sections = [s for s in _authored(text) if not s.in_sow and not OTHERS_WORK_RE.search(s.top)]
    return _finditer(sections, [WORK_HOURS_RE], lambda m: f"The text says {m.group(0)}. You set the prices yourself, so check that you want to state hours.")


STILL_PRICED = "This draft still shows prices. Regenerate Pricing to hide them."
PLANNING_PRICED = ("This draft shows the fee of a planning engagement, which cannot be hidden. "
                   "Enter a rate on the proposal, or export it with its fee.")


def _still_priced(facts: ExportFacts) -> list[Hit]:
    return [Hit("Pricing", PLANNING_PRICED if facts.planning_fee else STILL_PRICED)]


def check_price_choice_proposal(text: ExportText, facts: ExportFacts) -> list[Hit]:
    return _still_priced(facts) if facts.price_choice == "proposal" else []


def check_price_choice_default(text: ExportText, facts: ExportFacts) -> list[Hit]:
    return _still_priced(facts) if facts.price_choice in ("client", "workspace") else []


def check_contract_without_price(text: ExportText, facts: ExportFacts) -> list[Hit]:
    contract = next((s for s in text.sections if s.in_contract), None)
    if not facts.prices_hidden or facts.typed_amounts is not None or contract is None:
        return []
    return [Hit(contract.top, "The attached contract has no price for this work. Check its fees section before you send it for signature.")]


# Margin and utilization are ordinary client vocabulary ("your gross margins", "plant capacity utilization"),
# so they leak only in Hoyack's own voice; the other terms are Hoyack pricing mechanics wherever they appear.
INTERNAL_RES = (
    re.compile(r"(?i)\b(?:our|hoyack(?:'s)?)\s+(?:[\w-]+\s+){0,2}margins?\b"),
    re.compile(r"(?i)\b(?:our|hoyack(?:'s)?)\s+(?:[\w-]+\s+){0,2}utili[sz]ation\b"),
    re.compile(r"(?i)\bcost\s+rates?\b"),
    re.compile(r"(?i)\bgross[- ]?up\b"),
    re.compile(r"(?i)\bupwork\s+(?:service\s+)?fees?\b"),
    re.compile(r"(?i)\brate\s+floors?\b"),
)


MARGIN_PERCENT_RE = re.compile(r"(?i)\bmargins?\s+(?:of\s+)?\d+(?:\.\d+)?\s*%")


def check_internal_leak(text: ExportText, facts: ExportFacts) -> list[Hit]:
    message = lambda m: f"Internal pricing mechanics in client text: {m.group(0)!r}"  # noqa: E731
    # A stated margin percentage is Hoyack's margin only where Hoyack states its price.
    return _finditer(_authored(text), INTERNAL_RES, message) + _finditer(_pricing_sections(text), [MARGIN_PERCENT_RE], message)


SPILL_RULES = (
    ("Issues You Face", "Solutions That Define Success"),
    ("Scope Limitations (Phase 1)", "Pricing"),
)


def _first_content_page(pages: list[str], marker: str) -> int | None:
    # "See <heading>." is the glance page's pointer to a section, not the section.
    pattern = re.compile(r"(?<!See\s)" + re.escape(marker))
    for index, page in enumerate(pages[3:], start=3):
        if pattern.search(page):
            return index
    return None


def check_layout_overflow(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if not text.pdf_pages or facts.is_gov:
        return []
    hits = []
    for heading, following in SPILL_RULES:
        start, end = _first_content_page(text.pdf_pages, heading), _first_content_page(text.pdf_pages, following)
        if start is not None and end is not None and end > start + 1:
            hits.append(Hit(heading, f"{heading} spilled beyond one printed page"))
    return hits


def _block_hours_text(hours) -> str:
    """Block hours for the finding text: exact base hours are shown to one decimal, rounded up so a block over the cap
    never reads as at or under it; short values print as given."""
    from decimal import ROUND_CEILING, Decimal

    value = Decimal(str(hours))
    return str(value.quantize(Decimal("0.1"), rounding=ROUND_CEILING)) if value.as_tuple().exponent < -1 else str(hours)


def check_delivery_block_too_large(text: ExportText, facts: ExportFacts) -> list[Hit]:
    from decimal import Decimal

    if facts.delivery_block_cap_hours is None:
        return []
    cap = Decimal(str(facts.delivery_block_cap_hours))
    return [
        Hit("Pricing", f"Priced delivery block {block['id']} at {_block_hours_text(block['hours'])} hours exceeds the proposal's "
                       f"{cap}-hour delivery-block cap; decompose it explicitly before export.", block["id"])
        for block in facts.delivery_blocks
        if Decimal(str(block["hours"])) > cap
    ]


def check_engine_stale(text: ExportText, facts: ExportFacts) -> list[Hit]:
    return [Hit("Pricing", f"Engine offer cannot be used: {facts.engine_stale}")] if facts.engine_stale else []


def check_engine_run_changed(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if not facts.engine_run_changed:
        return []
    return [Hit("Pricing", "The narrative was written for an earlier engine run; regenerate the draft or check its weeks and dates")]


@dataclass(frozen=True)
class Check:
    fn: Callable[[ExportText, ExportFacts], list[Hit]]
    default: Literal["block", "warn"]
    description: str
    formats: frozenset[str] = ALL_FORMATS


def check_chart_missing(text: ExportText, facts: ExportFacts) -> list[Hit]:
    from app.services.charts import choices

    return [Hit("Pricing", f"The graph \"{choices.LABELS.get(choices.NAME_OF.get(kind), 'Advisory hours')}\" was left out: {reason}")
            for kind, reason in facts.chart_omissions]


def check_visual_unapproved(text: ExportText, facts: ExportFacts) -> list[Hit]:
    if not facts.visual_pending:
        return []
    ready = sum(facts.visual_ready.get(key, 0) for key in facts.visual_pending)
    if not ready:
        return [Hit("Cover artwork", "The cover picture is still being made, so this file has none.")]
    pictures = "1 picture is" if ready == 1 else f"{ready} pictures are"
    return [Hit("Cover artwork", f"No cover is picked: {pictures} ready. Pick one or choose no cover under Advanced options, Cover artwork, "
                                 "or turn covers off.")]


REGISTRY: dict[str, Check] = {
    "placeholder": Check(check_placeholder, "block", "Unfilled placeholders: {{…}}, [[…]], TBD, TODO, XXX, <insert…>, [input needed: …]"),
    "msa_missing": Check(check_msa_missing, "block", "Contract fields with no value"),
    "msa_placeholder": Check(check_msa_placeholder, "warn", "Client contract details printed as generic words (fill them on the client record)"),
    "upwork_leak": Check(check_upwork_leak, "block", "Your or the client's contact details (address, email, phone, website or scheduling link) in an Upwork-safe export"),
    "raw_markdown": Check(check_raw_markdown, "block", "Unrendered markdown in the PDF or Word file", RENDERED_FORMATS),
    "total_mismatch": Check(check_total_mismatch, "block", "A stated total that differs from the priced total"),
    "quote_total_mismatch": Check(check_quote_total_mismatch, "block", "Quote Summary amounts that differ from the totals computed from the quote lines, or quote lines not shown in Pricing"),
    "payment_conflict": Check(check_payment_conflict, "block", "Payment wording that contradicts the structured payment terms or Upwork escrow"),
    "warranty_language": Check(check_warranty_language, "warn", "Warranty or guarantee language, uptime figures, and promises of zero impact or no downtime"),
    "stray_dollars": Check(check_stray_dollars, "warn", "Dollar amounts outside Pricing, the schedules and the contract"),
    "internal_leak": Check(check_internal_leak, "block", "Margins, cost rates, utilization, gross-up, platform fees or rate floors in client text"),
    "layout_overflow": Check(check_layout_overflow, "warn", "A one-page PDF section spilled onto extra pages", frozenset({"pdf"})),
    "engine_stale": Check(check_engine_stale, "block", "The proposal's engine offer is stale or no longer resolves; re-run or re-adopt the engines"),
    "delivery_block_too_large": Check(check_delivery_block_too_large, "block", "A priced delivery block exceeds the proposal's hour cap; decompose it explicitly"),
    "budget_unstated": Check(check_budget_unstated, "warn", "The client's stated budget, monthly band or overage is not named in Pricing and the Executive Summary"),
    "hidden_price_stated": Check(check_hidden_price_stated, "block", "A price in the text, outside the quote items, on a proposal that does not show prices"),
    "hidden_price_wording": Check(check_hidden_price_wording, "warn", "Wording that says something is free, on a proposal that does not show prices"),
    "typed_price_missing": Check(check_typed_price_missing, "block", "A proposal whose prices you type, without a price"),
    "quantity_unsaid": Check(check_quantity_unsaid, "warn", "An item priced per unit, such as per phone, whose quantity nobody has checked"),
    "typed_amount_stated": Check(check_typed_amount_stated, "block", "An amount you did not type, on a proposal whose prices you type"),
    "typed_hours_stated": Check(check_typed_hours_stated, "warn", "Hours of work, on a proposal whose prices you type"),
    "price_choice_proposal": Check(check_price_choice_proposal, "block", "A draft that still shows prices after this proposal's own rate was set to 0"),
    "price_choice_default": Check(check_price_choice_default, "warn", "A draft that still shows prices after the client's or the workspace's rate was set to 0"),
    "contract_without_price": Check(check_contract_without_price, "warn", "A contract attached to a proposal that does not show prices"),
    "internal_wording": Check(check_internal_wording, "warn", "Internal working notes in client text: bid-team notes, intake deferrals, record ids or section ids"),
    "engine_run_changed": Check(check_engine_run_changed, "warn", "The draft was written for an earlier engine run than the current offer"),
    "chart_missing": Check(check_chart_missing, "warn", "A chart was left out of the document"),
    "proposal_expired": Check(check_proposal_expired, "warn", "The expiration date the workspace gave the proposal has passed"),
    "visual_unapproved": Check(check_visual_unapproved, "warn", "A cover picture that is still being made or waits for someone to pick it"),
}
