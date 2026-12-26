"""What a review's revision that waits for a press would change, in plain words ("See them"): the reviewed draft and the
revised one are compared section by section, and each section that reads differently is one change, with its old and
new sentences. The count on the page ("It suggests N changes.") is the length of this same list. No model is asked."""
import json
from difflib import SequenceMatcher

from sqlmodel import select

from app.models.adversarial import ReviewCorrection
from app.services.adversarial import revision
from app.services.adversarial.packet import canonical

# The sections a revision may change, as the document orders and heads them.
TITLES = {
    "executive_summary": "Executive Summary",
    "overview_objectives": "Overview & Objectives",
    "issues_you_face": "Issues You Face",
    "solutions_that_define_success": "Solutions That Define Success",
    "scope_limitations": "Scope Limitations",
}
SENTENCES_LIMIT = 400  # one old or new piece; longer ones are cut with "…"
EDITS_PER_SECTION = 5  # the rest of a section is counted in `more`


def _sections(draft: dict) -> list[tuple[str, str, object]]:
    if draft.get("template_key") == "gov":
        return [(str(s.get("id")), str(s.get("title") or s.get("id")), s.get("content"))
                for s in draft.get("sections") or [] if isinstance(s, dict)]
    return [(key, title, draft.get(key)) for key, title in TITLES.items()]


def between(reviewed_json: str | None, candidate_json: str | None) -> list[dict]:
    """One entry for each section that reads differently in the revised draft: its name and the sentences that change."""
    try:
        reviewed, candidate = json.loads(reviewed_json or ""), json.loads(candidate_json or "")
    except ValueError:
        return []
    if not isinstance(reviewed, dict) or not isinstance(candidate, dict):
        return []
    before = {key: content for key, _, content in _sections(reviewed)}
    found = []
    for key, title, content in _sections(candidate):
        if canonical(content) == canonical(before.get(key)):
            continue
        old, new = revision._units(before.get(key) or ""), revision._units(content or "")
        edits = [
            {"before": revision._clip(" ".join(old[i1:i2]), SENTENCES_LIMIT) or None,
             "after": revision._clip(" ".join(new[j1:j2]), SENTENCES_LIMIT) or None}
            for tag, i1, i2, j1, j2 in SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes() if tag != "equal"
        ]
        found.append({"section": key, "title": title, "edits": edits[:EDITS_PER_SECTION],
                      "more": max(0, len(edits) - EDITS_PER_SECTION)})
    return found


def waiting(session, panel) -> list[dict]:
    """The changes of a revision that waits for a press (revision_status "held"); none otherwise."""
    from app.services.adversarial.service import first_round

    if panel is None or panel.revision_status != "held":
        return []
    round = first_round(session, panel.id)
    correction = session.exec(select(ReviewCorrection).where(ReviewCorrection.round_id == round.id)).first() if round else None
    return between(round.draft_json, correction.candidate_json) if correction else []
