"""Pure, deterministic clustering of review findings into claims (WS11).

Reviewers cite the same weakness many times, in different words and under different free-text
categories. A cluster is one claim the writer decides and the owner answers. Nothing here reads
the database or calls a model: the same findings and packet always give the same clusters.

`revision`, `document_profiles`, `document_service` and `report` are imported inside the functions
that need them: revision.py and report.py import this module.
"""

import re

from app.services.adversarial.packet import digest

QUOTE_SIMILARITY = 0.3
GAP_SIMILARITY = 0.15
LINE_QUOTE_OVERLAP = 0.5
# A quote at least this long (normalised) that a non-editable page repeats from an editable
# section belongs to that section (Ruling G: the glance page repeats scope limitations verbatim).
RELOCATE_MIN_CHARS = 20
EVIDENCE_SECTION = "Evidence and inputs"
CHECKS_SECTION = "Application checks"
OTHER_SECTION = "Other"
FRONT_SECTION = "(front)"

SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}
# Rendered level-1 headings of the standard prose fields. document_service writes them as literal
# strings (no constants), so a test checks each one still appears there.
PROSE_HEADINGS = {
    "Overview & Objectives": "overview_objectives",
    "Issues You Face": "issues_you_face",
    "Solutions That Define Success": "solutions_that_define_success",
    "Executive Summary": "executive_summary",
}

_HEADING = re.compile(r"^#{1,2}\s+(.*)$")
_LOCATION = re.compile(r"^proposal:\s*lines?\s+(\d+)(?:\s*-\s*(\d+))?$")
_GOV_HEADING = re.compile(r"^\d+\.\s+(.*)$")
_TOKEN = re.compile(r"[a-z0-9]{3,}")
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_STOPWORDS = frozenset(
    "the and for are but not you all any can had her was one our out has his how its may new now "
    "see two who did get let put say she too use with that this from have will would their there "
    "which when what been were into than then them they your also such each more most only over "
    "some these those other about after before should could shall must does".split()
)


def _heading_text(line):
    match = _HEADING.match(line)
    if not match:
        return None
    return " ".join(match.group(1).replace("*", "").replace("_", "").split())


def sections(packet):
    """Section name of every line of the packet's `proposal` document (index 0 is line 1)."""
    text = next(
        (d.get("text", "") for d in packet.get("documents", []) if d.get("document_id") == "proposal"),
        "",
    )
    current, out = FRONT_SECTION, []
    for line in text.splitlines():
        heading = _heading_text(line)
        if heading:
            current = heading
        out.append(current)
    return out


def normalised(text):
    """Casefolded, emphasis-free, bullet-free text with runs of whitespace collapsed."""
    lines = [_BULLET.sub("", line) for line in (text or "").splitlines()]
    return " ".join(" ".join(lines).replace("*", "").replace("_", "").casefold().split())


def _proposal_lines(packet):
    text = next(
        (d.get("text", "") for d in packet.get("documents", []) if d.get("document_id") == "proposal"),
        "",
    )
    return text.splitlines()


def _editable_sections(packet, heads, template):
    """[(section, normalised text, [(line number, normalised line)])] of every editable section,
    in document order."""
    out, by_name = [], {}
    for number, (line, section) in enumerate(zip(_proposal_lines(packet), heads), 1):
        if _heading_text(line) or editable_field(section, template) is None:
            continue
        if section not in by_name:
            by_name[section] = (section, [])
            out.append(by_name[section])
        by_name[section][1].append((number, normalised(line)))
    return [(name, " ".join(t for _, t in lines if t), lines) for name, lines in out]


def _relocation(quote, editable):
    """(section, line span) of the first editable section whose text contains the quote."""
    q = normalised(quote)
    if len(q) < RELOCATE_MIN_CHARS:
        return None
    for name, text, lines in editable:
        if q in text:
            hit = [n for n, t in lines if q in t]
            span = (hit[0], hit[0]) if hit else (lines[0][0], lines[-1][0])
            return name, span
    return None


def _span(location):
    match = _LOCATION.match((location or "").strip())
    if not match:
        return None
    first = int(match.group(1))
    last = int(match.group(2) or first)
    return min(first, last), max(first, last)


def section_of(location, heads):
    """Section of a finding's location: a heading for `proposal:line N[-M]`, the evidence and
    checks sections for the literals, `Other` for anything else."""
    loc = (location or "").strip()
    if loc == "evidence":
        return EVIDENCE_SECTION
    if loc == "package":
        return CHECKS_SECTION
    span = _span(loc)
    if span is None or not 1 <= span[0] <= len(heads):
        return OTHER_SECTION
    return heads[span[0] - 1]


def stems(text):
    return frozenset(
        t[:5] for t in _TOKEN.findall((text or "").lower()) if t not in _STOPWORDS
    )


def jaccard(a, b):
    a, b = frozenset(a), frozenset(b)
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def editable_field(section, raw_template):
    """The writer's editable field whose rendered heading is `section`, else None."""
    from app.services import document_profiles, document_service
    from app.services.adversarial import revision

    allowed = revision.allowed_sections({"template_key": "gov" if raw_template == "gov" else None})
    if raw_template == "gov":
        match = _GOV_HEADING.match(section)
        title = match.group(1) if match else None
        for field in revision.GOV_FIELDS:
            if title is not None and field in document_profiles.GOV_BY_ID and (
                document_profiles.GOV_BY_ID[field].title == title
            ):
                return field if field in allowed else None
        return None
    field = PROSE_HEADINGS.get(section)
    if section == document_service.SCOPE_SECTION_HEADING:
        field = "scope_limitations"
    return field if field in allowed else None


def is_material(cluster):
    return (
        SEVERITY_RANK.get(cluster.get("severity"), 0) >= SEVERITY_RANK["high"]
        or cluster.get("reviewers", 0) >= 2
    )


def derive(report, packet):
    """Stored clusters, or clusters derived from the findings of a report written before WS11."""
    if report.get("clusters") is not None:
        return report["clusters"]
    return cluster(report.get("findings", []), packet)


def _template(packet):
    """The packet does not record its template; gov markdown is the one with a level-2 contents
    heading (gov_document_service.markdown), the standard render uses level 1."""
    text = next(
        (d.get("text", "") for d in packet.get("documents", []) if d.get("document_id") == "proposal"),
        "",
    )
    return "gov" if "\n## Table of Contents" in "\n" + text else "standard"


def _reviewers(finding):
    return {p for p in finding.get("provenance", []) if p != "application"}


def _dimension(members):
    from app.services.adversarial import report

    counts = {}
    for f in members:
        d = report.dimension(f.get("category") or "")
        counts[d] = counts.get(d, 0) + 1
    order = list(report.WEIGHTS)
    return max(counts, key=lambda d: (counts[d], -order.index(d) if d in order else -len(order)))


def _overlap(a, b):
    return len(a & b) / max(1, min(len(a), len(b)))


def _linked(a, b):
    """Whether two findings, already known to share a section, are one claim."""
    if a["_section"] == EVIDENCE_SECTION:
        return jaccard(a["_gap"], b["_gap"]) >= GAP_SIMILARITY
    if a["_section"] == CHECKS_SECTION:
        return (a.get("explanation"), a.get("proposal_quote")) == (
            b.get("explanation"),
            b.get("proposal_quote"),
        )
    if a["_section"] == OTHER_SECTION:
        return False
    sa, sb = a["_span"], b["_span"]
    if sa[0] <= sb[1] and sb[0] <= sa[1]:
        # One rendered line can carry many claims: overlapping lines also need shared wording.
        if _overlap(a["_quote"], b["_quote"]) >= LINE_QUOTE_OVERLAP:
            return True
    return jaccard(a["_quote"], b["_quote"]) >= QUOTE_SIMILARITY


def cluster(findings, packet):
    heads = sections(packet)
    template = _template(packet)
    from app.services.adversarial import revision

    editable = None
    items = []
    for f in findings:
        section = section_of(f.get("proposal_location"), heads)
        span, moved_from = _span(f.get("proposal_location")), None
        if span is not None and editable_field(section, template) is None:
            if editable is None:
                editable = _editable_sections(packet, heads, template)
            moved = _relocation(f.get("proposal_quote"), editable)
            if moved:
                moved_from, (section, span) = section, moved
        items.append(
            dict(
                f,
                _section=section,
                _span=span,
                _moved_from=moved_from,
                _quote=stems(f.get("proposal_quote")),
                _gap=stems(f.get("explanation") or f.get("proposal_quote")),
            )
        )
    # Leader clustering: a finding joins the first cluster whose leader it matches, so a chain of
    # pairwise links cannot grow one cluster. Most severe findings lead.
    items.sort(key=lambda f: (-SEVERITY_RANK.get(f.get("severity"), 0), f["stable_key"]))
    groups = []
    for item in items:
        for group in groups:
            if group[0]["_section"] == item["_section"] and _linked(group[0], item):
                group.append(item)
                break
        else:
            groups.append([item])

    out = []
    for group in groups:
        group.sort(key=lambda f: (-SEVERITY_RANK.get(f.get("severity"), 0), f["stable_key"]))
        rep = max(
            group,
            key=lambda f: (
                SEVERITY_RANK.get(f.get("severity"), 0),
                len(_reviewers(f)),
                _neg(f["stable_key"]),
            ),
        )
        keys = [f["stable_key"] for f in group]
        section = group[0]["_section"]
        field = editable_field(section, template)
        fixes = []
        for f in group:
            fix = f.get("required_fix")
            if fix and fix not in fixes:
                fixes.append(fix)
        c = dict(
            cluster_key=digest(sorted(keys))[:24],
            section=section,
            editable=field is not None,
            field=field,
            severity=group[0].get("severity"),
            dimension=_dimension(group),
            reviewers=len(set().union(*(_reviewers(f) for f in group))),
            members=keys,
            representative=rep["stable_key"],
            quote=rep.get("proposal_quote"),
            explanation=rep.get("explanation"),
            fixes=fixes,
            owner_evidence_required=any(
                f.get("category") in revision.OWNER_EVIDENCE_CATEGORIES for f in group
            ),
            categories=list(dict.fromkeys(f.get("category") for f in group)),
            # Sections a relocated member was quoted from (a page repeating this section's text).
            quoted_in=list(dict.fromkeys(f["_moved_from"] for f in group if f["_moved_from"])),
        )
        c["material"] = is_material(c)
        out.append(c)
    out.sort(key=lambda c: (-SEVERITY_RANK.get(c["severity"], 0), c["cluster_key"]))
    return out


def _neg(text):
    """Sort key that makes the smallest string the maximum."""
    return tuple(-ord(ch) for ch in text) + (1,)
