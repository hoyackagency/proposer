"""What a read that fills in the setup saves with no question, beyond what `decide._Work._hold` finds nothing against.

The person gave these sources on the page "Tell us about your business", looks over what came out of them on the next page,
and can take all of it out again at once. So a value is a question there only when saving it could do harm that a look at
the page does not show: a promise or an offer, two answers for one place, and a source that seems to be about another firm.
Everything else that has a reason to wait is left out without a question, and the page lists it as not added.

By code only, no model and no database."""
import re

from app.schemas.org_settings import TYPED_PRICES
from app.services.setup_fill import facts, kinds, price_lines, screen
from app.services.setup_fill.apply import LOGO, RATE

# "On site within an hour: $250" says how soon, and not what an hour costs.
_HOW_SOON = re.compile(r"\b(?:within|in|after|under)\s+an\s+hour\b", re.IGNORECASE)
_MANNER = re.compile(r"\b(?:always|never)\b", re.IGNORECASE)  # "Never use jargon" is a rule and no promise


def by_the_hour(field) -> bool:
    """Whether a rate is one for an hour by the words it was read from: "$140 an hour", "hourly rate: $140". Hours beside a
    price are not enough: "After-hours support $250", "24 hour support $90", "8 hours of training $400". A ready answer in
    our format has no words, and its rate is one."""
    if field.confidence == "provided":
        return True
    words = _HOW_SOON.sub("soon", field.evidence or "")
    return price_lines._stated(float(field.proposed), "", price_lines.places_of(words), words) is True


def _promise(text) -> bool:
    return isinstance(text, str) and screen.commitment(_MANNER.sub(" ", text))


def is_question(section, field) -> bool:
    """Whether a rule that waits holds a promise or an offer, so that it is asked like one."""
    return section.id == "facts.rules" and _promise(field.proposed)


def without_client(item, client, names):
    """A project with its client's name taken out of its texts, or None when they still name a client this read knows, its
    own or another one, or hold a price or a promise: the name was only the first thing found."""
    if not client or not isinstance(item, dict):
        return None
    forms = sorted({client, *screen._short_forms(client)}, key=len, reverse=True)
    pattern = re.compile(r"(?<!\w)(?:the\s+)?(?:" + "|".join(r"\s+".join(map(re.escape, form.split())) for form in forms) + r")(?!\w)", re.IGNORECASE)

    def clean(text):
        text = re.sub(r"\bthe client(['\u2019])s?(?=\s)", r"the client\1s", pattern.sub("the client", text))
        return text[:1].upper() + text[1:]

    value = {key: clean(part) if isinstance(part, str) and key in ("title", "summary") else
             [clean(one) for one in part] if key == "outcomes" and isinstance(part, list) else part for key, part in item.items()}
    texts = [(value.get("title"), False), (value.get("client_type"), False), (value.get("summary"), True),
             *((one, True) for one in value.get("outcomes") or ())]
    known = {client, *(one for one in names.clients if not any(screen._is(own, one) for own in names.ours))}
    left = any(text and (screen.wording(text, result=result) or any(screen.mentions(one, text, names) for one in known))
               for text, result in texts)
    return None if left else value


def value_of(section, field, *, settings, names, on_site, typed, detail=None):
    """The value to save, or None when it stays out. `on_site`: only pages of a website say it. `typed`: every source of it
    is text that the person typed or pasted. `detail`: the name of the detail when the value is one that was taken out of a
    service or a project."""
    path, value, hold = field.path, field.proposed, field.hold
    if value is None or field.options or field.status not in ("empty", "new_item"):
        return None  # a person's own value stays, and so does an item that is there
    if hold == "price":
        if path == RATE or detail == "default_billing_rate":
            free = path != RATE or settings.commercial.default_billing_rate is None and settings.estimation.default != TYPED_PRICES
            return value if free and by_the_hour(field) else None
        kept = detail == "pricing_table" or path == "proposal.defaults.pricing_method" or section.id == "services.commercial"
        return value if kept else None
    if hold == "commitment":  # the payment terms and the like are how the firm works, whatever word they use
        return value if section.id == "services.commercial" else None
    if hold == "rule":  # what the writer is told to do is never taken from a page or a file, which others can have written
        return value if typed and not _promise(value) else None
    if hold == "contract":
        if section.id == "contracts.details":
            return value  # which law applies, how long a contract runs: seen on the page
        return None if on_site else {**value, "include_by_default": False}  # terms of a website are for its visitors
    if hold == "unsure":
        return value if path in (kinds.KIND, kinds.METHOD, kinds.FORMAL) else None
    if hold == "guess":
        return value if path == kinds.KIND or section.id == "business.identity" and path != LOGO else None
    if hold == "client_named":
        if section.id == screen.PROJECTS and detail is None:
            return without_client(value, value.get("client_name"), names)
        known = any(screen.mentions(client, text, names) for client in names.clients
                    for text in (value if isinstance(value, list) else [value]) if isinstance(text, str))
        if section.id == facts.FACTS and isinstance(value, str) and facts.names_somebody(value, names):
            return None  # every proposal may use it as it stands, also the one for that client's competitor
        return None if known or not isinstance(value, str) else value  # "a move to Microsoft 365" names no client
    return None
