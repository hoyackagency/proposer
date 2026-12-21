"""Relevant experience: the writer picks library ids; the app renders the entries itself (spec 2026-10-12-ws1)."""

from app.schemas.company_profile import CompanyProfile, ExperienceEntry
from app.schemas.proposal_writer import ProposalDraft, RelevantExperience

MAX_SELECTED = 4
RULES_HEADING = "Rules for every proposal (always follow; they override any conflicting constraint or input):"
FACTS_HEADING = ("Facts about the company you may state where they are relevant (true statements; they never override "
                 "the client's input or the rules):")


def _selection(selection: dict | None) -> tuple[list[str], set[str]]:
    selection = selection or {}
    pinned = [str(item) for item in selection.get("pinned") or []]
    excluded = {str(item) for item in selection.get("excluded") or []}
    return [item for item in pinned if item not in excluded], excluded


def _available(profile: CompanyProfile, excluded: set[str]) -> dict[str, ExperienceEntry]:
    return {entry.id: entry for entry in profile.past_performance if entry.active and entry.id not in excluded}


def entry_text(entry: ExperienceEntry) -> str:
    """The library wording, anonymous unless the entry allows naming its client."""
    summary = entry.summary
    if entry.may_name_client and entry.client_name:
        summary = f"For {entry.client_name}: {summary}"
    if entry.outcomes:
        summary = f"{summary.rstrip('.')}. Outcomes: {'; '.join(entry.outcomes)}."
    return summary


def prompt_block(profile: CompanyProfile, selection: dict | None, offering_key: str | None = None) -> str:
    pinned, excluded = _selection(selection)
    available = _available(profile, excluded)
    lines = [RULES_HEADING]
    lines += [f"- {policy}" for policy in profile.policies] or ["- none"]
    if profile.facts:
        lines.append("")
        lines.append(FACTS_HEADING)
        lines += [f"- {fact}" for fact in profile.facts]
    lines.append("")
    lines.append(
        "Past performance library. Return relevant_experience_ids: 0-4 ids, only entries whose work matches this client's industry or the proposed scope; an empty array is correct when none fit. "
        "The app renders the chosen entries itself; do not restate or embellish them elsewhere in the proposal."
    )
    ordered = sorted(available.values(), key=lambda entry: not (offering_key and offering_key in entry.offerings))  # stable
    lines += [
        f"- {entry.id}: {entry.title}: {entry.summary} (client type: {entry.client_type}; tags: {', '.join(entry.tags) or 'none'})"
        + (" (offering match)" if offering_key and offering_key in entry.offerings else "")
        for entry in ordered
    ] or ["- none"]
    pinned = [item for item in pinned if item in available]
    if pinned:
        lines.append(f"Pinned (always included): {', '.join(pinned)}")
    return "\n".join(lines)


def apply_experience(draft: ProposalDraft, profile: CompanyProfile, selection: dict | None) -> ProposalDraft:
    """Pinned entries first, then the writer's valid ids; capped at max(4, pinned)."""
    pinned, excluded = _selection(selection)
    available = _available(profile, excluded)
    chosen: list[str] = []
    for item in [*pinned, *draft.relevant_experience_ids]:
        if item in available and item not in chosen:
            chosen.append(item)
    chosen = chosen[: max(MAX_SELECTED, len([p for p in pinned if p in available]))]
    rendered = [RelevantExperience(id=item, title=available[item].title, text=entry_text(available[item])) for item in chosen]
    return draft.model_copy(update={"relevant_experience": rendered, "relevant_experience_ids": []})
