"""Where the approved cover picture goes in a document: its marker line in the markdown, and the export's VisualSet.

Only active slots are placed. A banner or concept pick an older proposal still holds is read, never placed."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path

from app.services.visuals import service, slots, storage

MARKER_RE = re.compile(r"^<!-- visual:([a-z0-9_]+) -->$")
SOLUTIONS_HEADING = "Solutions That Define Success"
# document_service page packing: what a 1.6 in banner and a 3.7 in concept with its caption used to weigh. The table
# stays per key, but marker_units counts active keys only, so a retired key weighs nothing for the packer.
PRINT_UNITS = {"banner_overview": 650, "banner_issues": 650, "banner_solutions": 650, "concept_1": 1450, "concept_2": 1450}


@dataclass(frozen=True)
class PlacedVisual:
    slot: str
    print_path: Path
    caption: str | None = None


@dataclass(frozen=True)
class VisualSet:
    placed: dict[str, PlacedVisual] = field(default_factory=dict)
    pending: list[str] = field(default_factory=list)
    ready: dict[str, int] = field(default_factory=dict)


def marker(key: str) -> str:
    return f"<!-- visual:{key} -->"


def for_export(session, proposal, draft) -> VisualSet | None:
    """The approved active-slot visuals that have a print file, and the active slots still generating or waiting for a pick.

    None when visuals do not apply (switch off, no draft, or not a standard template).
    """
    if not service.applies(session, proposal, draft):
        return None
    rows, grouped = service.slot_rows(session, proposal.id), service.candidates_by_slot(session, proposal.id)
    request = service.active_request(session, proposal.id)
    requested = set(request.slots) if request else set()
    placed: dict[str, PlacedVisual] = {}
    pending: list[str] = []
    ready: dict[str, int] = {}
    for slot in slots.active_slots():
        row = rows.get(slot.key)
        status = service.slot_status(slot.key, row, grouped[slot.key], requested)
        if status in ("generating", "choose"):
            pending.append(slot.key)
        if status == "choose":
            ready[slot.key] = sum(1 for c in grouped[slot.key] if c.status == "ready")
        if status != "approved":
            continue
        chosen = next(c for c in grouped[slot.key] if c.id == row.approved_candidate_id)
        path = storage.file_path(proposal.id, chosen.print_file, owner=proposal) if chosen.print_file else None
        if path is not None and path.is_file():
            caption = row.caption if slot.kind == "concept" and row.caption else None
            placed[slot.key] = PlacedVisual(slot.key, path, caption)
    return VisualSet(placed, pending, ready)


NO_COVER = "none"


def cover_mark(session, proposal) -> str:
    """Which picture a file of the proposal has on its cover now, or that it has none: left out on purpose, switched off or
    not picked yet. Those read the same in a file."""
    if not service.applies(session, proposal, service.standard_draft(session, proposal)):
        return NO_COVER
    row = service.slot_rows(session, proposal.id).get("cover")
    status = service.slot_status("cover", row, service.candidates_by_slot(session, proposal.id)["cover"], set())
    return str(row.approved_candidate_id) if status == "approved" else NO_COVER


def file_has_old_cover(session, proposal) -> bool:
    """Whether the newest file was made with another cover than the one picked now. A file from
    before this was kept does not say: it is old when the picture was made after it."""
    from app.services.quote_view import newest_file  # deferred: it reaches the documents, and they reach this module

    newest = newest_file(session, proposal.id)
    if newest is None:
        return False
    made, now = (newest.check_report or {}).get("cover"), cover_mark(session, proposal)
    if made is None:  # it cannot have a picture that was made after it, and a text file has none
        if newest.format not in ("docx", "pdf"):
            return False
        picked = next((one for one in service.candidates_by_slot(session, proposal.id)["cover"] if str(one.id) == now), None)
        return picked is not None and _utc(picked.created_at) > _utc(newest.created_at)
    return made != now


def _utc(at):
    return at if at.tzinfo else at.replace(tzinfo=UTC)  # SQLite drops it


def cover_lines(visuals: VisualSet | None) -> list[str]:
    return [marker("cover"), ""] if visuals and "cover" in visuals.placed else []


def section_with_visuals(heading: str, body: str, visuals: VisualSet | None) -> str:
    """The section body with its banner marker first and, for Solutions, the concept markers last."""
    if not visuals or not visuals.placed:
        return body
    parts: list[str] = []
    banner = slots.BANNER_FOR_HEADING.get(heading)
    if banner in visuals.placed:
        parts.append(marker(banner))
    parts.append(body)
    if heading == SOLUTIONS_HEADING:
        parts += [marker(key) for key in slots.CONCEPT_KEYS if key in visuals.placed]
    return "\n\n".join(parts)


def placed_for_line(visuals: VisualSet | None, line: str) -> PlacedVisual | None:
    match = MARKER_RE.match(line.strip())
    if not match or not visuals:
        return None
    return visuals.placed.get(match.group(1))


def markdown_export_lines(markdown: str, visuals: VisualSet | None) -> str:
    """Markdown export: a concept marker becomes `*Concept: <caption>*`; every other visual marker is dropped."""
    if "<!-- visual:" not in markdown:
        return markdown
    lines = []
    for line in markdown.split("\n"):
        match = MARKER_RE.match(line.strip())
        if not match:
            lines.append(line)
            continue
        placed = visuals.placed.get(match.group(1)) if visuals else None
        if placed is not None and placed.caption:
            lines.append(f"*Concept: {placed.caption}*")
    return "\n".join(lines)


def marker_units(body: str) -> int:
    """The packer's weight of the visual markers in a body; a marker of a retired key counts for nothing."""
    matches = (MARKER_RE.match(line.strip()) for line in body.splitlines())
    return sum(PRINT_UNITS.get(m.group(1), 0) for m in matches if m and m.group(1) in slots.ACTIVE_KEYS)
