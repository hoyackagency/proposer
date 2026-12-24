"""Deterministic checks on scenes and captions.

Scenes go to Comfy Cloud and on to Google's image API, so names never leave Proposer through them; digits and
quotes are refused because the model tends to draw them as lettering.
"""

import re

SCENE_MIN, SCENE_MAX = 40, 600
CAPTION_MIN, CAPTION_MAX = 3, 100
_DIGIT = re.compile(r"\d")
_QUOTE = re.compile(r'["“”`]')
_ADDRESS = re.compile(r"https?://|www\.|@", re.I)
_CAPTION_BANNED = re.compile(r"[$*#|`]")


def _domain_stem(website: str | None) -> str | None:
    if not website or not website.strip():
        return None
    host = re.sub(r"^[a-z]+://", "", website.strip().lower()).split("/")[0]
    host = host.removeprefix("www.")
    stem = host.split(".")[0] if host else ""
    return stem if len(stem) >= 3 else None


def _workspace_identity(client):
    """The identity settings of the client's workspace, with the name its documents print, read through the client's
    session; None for a client in no session (or none)."""
    from sqlalchemy import inspect

    session = getattr(inspect(client, raiseerr=False), "session", None) if client is not None else None
    if session is None:
        return None
    from app.services.company_profile import printed_identity
    return printed_identity(session, getattr(client, "organization_id", None))


def workspace_terms(identity) -> list[str]:
    """The workspace's own names a scene must not contain: its legal name and its prepared_by (the neutral default
    "Proposal team" is not a name). `identity` holds the printed prepared_by (company_profile.printed_identity), so a
    workspace whose own name prints in place of the neutral default is covered by that name."""
    from app.services.profile_defaults import NEUTRAL_PROFILE

    terms = []
    for value in (getattr(identity, "legal_name", None), getattr(identity, "prepared_by", None)):
        if value and value.strip() and value.strip() != NEUTRAL_PROFILE.prepared_by:
            terms.append(" ".join(value.split()))
    return terms


def name_terms(client, workspace=None) -> list[str]:
    """Names a scene must not contain: Hoyack, the workspace's legal name and prepared_by (`workspace`, else read from
    the client's workspace), and the client's company, legal and contact names and domain stem."""
    terms = ["Hoyack"]
    terms += workspace_terms(workspace if workspace is not None else _workspace_identity(client))
    if client is not None:
        for value in (getattr(client, "company_name", None), getattr(client, "legal_name", None), getattr(client, "contact_name", None)):
            if value and value.strip():
                terms.append(" ".join(value.split()))
        contact = getattr(client, "contact_name", None)
        if contact and contact.split() and len(contact.split()[-1]) >= 3:
            terms.append(contact.split()[-1])
        stem = _domain_stem(getattr(client, "website", None))
        if stem:
            terms.append(stem)
    return list(dict.fromkeys(terms))


def _mentions(text: str, term: str) -> bool:
    """Whole-word match of the name's words in order; punctuation and spacing between them do not matter."""
    words = [re.escape(word) for word in re.findall(r"\w+", term)]
    if not words:
        return False
    return re.search(r"(?<!\w)" + r"\W+".join(words) + r"(?!\w)", text, re.IGNORECASE) is not None


def check_scene(text: str | None, client, *, workspace=None) -> list[str]:
    value = " ".join((text or "").split())
    problems: list[str] = []
    if len(value) < SCENE_MIN:
        problems.append(f"the scene is shorter than {SCENE_MIN} characters")
    if len(value) > SCENE_MAX:
        problems.append(f"the scene is longer than {SCENE_MAX} characters")
    if _DIGIT.search(value):
        problems.append("the scene contains digits (spell quantities out or leave them out)")
    if _QUOTE.search(value):
        problems.append("the scene contains quotation marks or backticks")
    return problems + _names_in(value, client, workspace, "scene")


LOOK_MAX = 1500  # as long as the workspace's own look


def check_look(text: str, client) -> list[str]:
    """One proposal's own look goes to the picture service too, so it names nobody. Digits stay: a look may hold colour codes."""
    value = " ".join(text.split())
    problems = [f"the look is longer than {LOOK_MAX:,} characters"] if len(value) > LOOK_MAX else []
    return problems + _names_in(value, client, None, "look")


def _names_in(value: str, client, workspace, what: str) -> list[str]:
    problems: list[str] = []
    if _ADDRESS.search(value):
        problems.append(f"the {what} contains a web address or email")
    named = [term for term in name_terms(client, workspace) if _mentions(value, term)]
    for i, term in enumerate(named):
        # One line per name: not the last name again beside the full one, nor a name the client and the contact share.
        if not any(_mentions(other, term) and (not _mentions(term, other) or j < i) for j, other in enumerate(named) if j != i):
            problems.append(f"Leave {term} out of the {what}: a cover names no client and no company")
    return problems


def check_caption(text: str | None) -> list[str]:
    raw = text or ""
    value = raw.strip()
    problems: list[str] = []
    if len(value) < CAPTION_MIN:
        problems.append(f"the caption is shorter than {CAPTION_MIN} characters")
    if len(value) > CAPTION_MAX:
        problems.append(f"the caption is longer than {CAPTION_MAX} characters")
    if "\n" in raw or "\r" in raw:
        problems.append("the caption must be one line")
    if _CAPTION_BANNED.search(value):
        problems.append("the caption contains $, *, #, | or a backtick")
    return problems
