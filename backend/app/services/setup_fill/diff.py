"""Review a setup document without saving any settings."""
import re
import unicodedata
from functools import lru_cache
from itertools import accumulate

from app.schemas.setup_fill import (
    SETUP_FORMAT,
    SETUP_VERSION,
    SetupDocument,
    SetupFieldRead,
    SetupSectionRead,
)
from app.services.settings_store import NEUTRAL_SETTINGS
from app.services.setup_fill import kinds, targets
from app.services.setup_fill.sections import DEFAULTS, ITEMS, SAID_WITH_SERVICES, SECTIONS, for_scope, with_services
from app.services.setup_fill.visible import plain, visible


def normalize_scope(scope: list[str] | None) -> list[str]:
    result = []
    if isinstance(scope, str):
        scope = [scope]
    if scope and sum(map(len, scope)) > 2048:
        raise ValueError("Choose a shorter list of setup sections.")
    for entry in scope or ["master"]:
        for part in entry.split(","):
            name = part.strip()
            if ":" not in name and name != "master":
                name = ("section:" if "." in name else "step:") + name
            for_scope(name)
            if name not in result:
                result.append(name)
    return result


def _slug_base(title: str) -> str:
    """Empty for a title without Latin letters or digits."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", title) if not unicodedata.combining(c))
    return re.sub("[^a-z0-9]+", "-", plain.lower()).strip("-")[:80].rstrip("-")


def _slug(title: str, used: set[str]) -> str:
    base = _slug_base(title) or "entry"
    slug = base
    number = 1
    while slug in used:
        number += 1
        suffix = f"-{number}"
        slug = base[:80 - len(suffix)].rstrip("-") + suffix
    used.add(slug)
    return slug


def _values(section, settings):
    if section.id == "account.person":
        values = settings.identity.signature
        signature = values.model_dump(mode="json") if values else {}
        signature["full_name"] = signature.pop("name", None)
        return signature
    if section.id == "contracts.details":
        return settings.contract.msa_field_defaults.model_dump(mode="json")
    if section.id == "proposal.visual_style":
        return settings.visuals.style_prompt
    if section.id == "proposal.brief":
        return None
    return getattr(settings, section.target).model_dump(mode="json")


def own_yes(section_id, path, value) -> bool:
    """Whether a value needs a yes of its own, in every way of setup: a price, a term, an offer or a promise in words, a
    permission to name a client, or how the business works. It is never ticked for the owner and never part of a yes to
    everything. Its texts are asked what a batch asks (`screen.wording`), so that the two cannot drift apart."""
    if (section_id == "services.commercial" or path in kinds.ASKED
            or path.endswith((".default_billing_rate", ".pricing_table", ".may_name_client"))):
        return True
    from app.services.setup_fill import facts, screen  # they need this module

    if screen.asks(section_id, path, value) or section_id == facts.FACTS and facts.strength(value):
        return True
    return isinstance(value, dict) and (value.get("default_billing_rate") is not None or any(
        value.get(key) for key in ("pricing_table", "may_name_client")))


def ask_about_clients(sections, saved):
    """A text that names the client of a past project, of this review or a `saved` one, needs a yes of its own too."""
    from app.services.setup_fill import screen

    fields = [(section, field) for section in sections for field in section.fields]
    clients = {*saved, *(field.proposed.get("client_name") for section, field in fields
                         if section.id == screen.PROJECTS and isinstance(field.proposed, dict)
                         and isinstance(field.proposed.get("client_name"), str))} - {None, ""}
    for section, field in fields:
        if clients and screen.names_any(section.id, field.path, field.proposed, clients):
            field.own_yes, field.default_accept = True, False


def _field(path, label, proposed, current, seed):
    status = "same" if current == proposed else "empty" if current in (None, "", [], {}) or current == seed else "differs"
    return SetupFieldRead(path=path, label=label, proposed=proposed, current=current, status=status,
                          confidence="provided", default_accept=status == "empty")


_LIMITS = {"experience.past_performance": 100, "services.offerings": 20}


def _normalized(value):
    return " ".join(unicodedata.normalize("NFKC", visible(value)).casefold().split())


def _matching(section, item, supplied_id, settings, offerings, contracts):
    """Return only review metadata. Ambiguous matches must never silently update an arbitrary row."""
    if section.id == "services.offerings":
        # A key made up for a name without Latin letters says nothing: the next such name gets the same one.
        key = targets.key_of(item["name"])
        return [{"key": row.offering_key, "name": row.name, "id": str(row.id),
                 "updated_at": row.updated_at.isoformat()} for row in offerings
                if key and row.offering_key == key or _normalized(row.name) == _normalized(item["name"])]
    title = _normalized(item["title"])
    if section.id == "contracts.library":
        return [{"id": str(row.id), "version": row.version, "title": row.title, "updated_at": row.updated_at.isoformat()}
                for row in contracts if _normalized(row.title) == title]
    known = [key for key in (supplied_id, _slug_base(item["title"])) if key]
    return [{"id": entry.id, "title": entry.title} for entry in settings.writer.past_performance
            if entry.id in known or _normalized(entry.title) == title]


# Legal forms written after a company's name. "Acme Inc." and "Acme" name the same client.
_LEGAL = frozenset(("inc", "incorporated", "llc", "llp", "lp", "ltd", "limited", "plc", "gmbh", "ag", "co", "company",
                    "corp", "corporation", "sa", "bv", "nv", "pty"))
_DOTTED = re.compile(r"(?<![^\W_])(?:[a-z]\.){1,3}[a-z]\b")  # L.L.C., S.A.
_ONE_FORM = {"limited": "ltd", "incorporated": "inc", "corporation": "corp", "company": "co"}
_STREETS = {"street": "st", "avenue": "ave", "road": "rd", "boulevard": "blvd", "drive": "dr", "lane": "ln", "suite": "ste"}
# What is written where a name is withheld or unknown. None of these is a name.
_NO_NAME = targets.STAND_INS | {"confidential", "undisclosed", "anonymous", "withheld"}
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"})
# The details of a past project that are printed in a proposal whether or not its client may be named.
_PRINTED = ("title", "client_type", "summary", "outcomes", "tags")


def _words(text, umlauts):
    """Words only, for comparing: no case, accents or punctuation. An umlaut is read both ways, as u and as ue."""
    return list(_words_of(text, umlauts))


@lru_cache(maxsize=4096)  # one text is looked at for the name of every client
def _words_of(text, umlauts):
    text = unicodedata.normalize("NFKC", visible(text)).casefold()
    if umlauts:
        text = text.translate(_UMLAUTS)
    bare = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    bare = _DOTTED.sub(lambda match: joined if (joined := match[0].replace(".", "")) in _LEGAL else match[0], bare)
    return tuple(re.findall(r"[^\W_]+", bare))


def _bare(words):
    return words[1:] if len(words) > 1 and words[0] in ("a", "an", "the") else words


def _no_name(words):
    return len("".join(words)) < 2 or " ".join(words) in _NO_NAME


def _known_by(name, umlauts):
    """The words that name a client, without the article and the legal form. Empty when it is no name."""
    full = _words(name, umlauts)
    if len(full) > 1 and full[0] == "the":
        del full[0]
    core = list(full)
    while len(core) > 1 and core[-1] in _LEGAL:
        core.pop()
    if _no_name(core):
        return [] if core == full or _no_name(full) else full
    return core


def company_words(name) -> tuple:
    """The words of a company's name, with its legal form written in one way. The form stays: an LLC and an Ltd are two."""
    words = _bare(_words(name, False))
    at = len(words)
    while at > 1 and words[at - 1] in _LEGAL:
        at -= 1
        words[at] = _ONE_FORM.get(words[at], words[at])
    return tuple(words)


def address_words(lines) -> tuple:
    """The words of an address, with Street and St. written in one way."""
    return tuple(_STREETS.get(word, word) for word in _words(" ".join(map(str, lines)), False))


def same_but_for_the_form(one, other) -> bool:
    """Whether two names are the same once their legal forms are taken off. Not enough to call them one company."""
    return any((core := _bare(_known_by(one, umlauts))) and core == _bare(_known_by(other, umlauts)) for umlauts in (False, True))


def names_client(name, text, whole=False) -> bool:
    """Whether a text holds a client's name as whole words: however it is cased or punctuated, with or without the
    legal form after it. Never part of a longer word. With `whole`, whether the text is that name and nothing more
    than an article before it. One letter, bare punctuation and a stand-in such as Confidential are not names. A name
    that is only one letter or a stand-in once its legal form is taken off ("X Corp", "Unknown LLC") is looked for as
    written, legal form included: it is still a client's name."""
    if not isinstance(name, str) or not isinstance(text, str):
        return False
    for umlauts in (False, True):
        core = _known_by(name, umlauts)
        if not core:
            return False
        words = _words(text, umlauts)
        if whole:
            if _bare(words) == _bare(core):
                return True
        elif any(words[at:at + len(core)] == core for at in range(len(words))):
            return True
    return False


_ONE_WORD, _IN_A_WORD = 5, 8  # letters. A shorter name is found in too many other words.


def gives_away(name, text) -> bool:
    """Whether a text names a client in any way a reader sees: also as one word or in pieces (BirchMarket, #birchmarket,
    birchmarket.example, B i r c h Market), or with letters that only look like the name's. It can take ordinary words
    for a name, so it only ever holds something back. What proves whose a text is asks `names_client`."""
    if names_client(name, text):
        return True
    if not isinstance(name, str) or not isinstance(text, str):
        return False
    pairs = [(name, text, umlauts) for umlauts in (False, True)]
    if not (name.isascii() and text.isascii()):
        pairs.append((plain(name), plain(text), False))
        if names_client(*pairs[-1][:2]):
            return True
    for one, other, umlauts in pairs:
        core, words = "".join(_known_by(one, umlauts)), _words(other, umlauts)
        if len(core) < _ONE_WORD:
            continue
        if len(core) >= _IN_A_WORD and any(core in word for word in words):
            return True
        ends = list(accumulate(map(len, words), initial=0))
        joined, edges, at = "".join(words), set(ends), -1
        while (at := joined.find(core, at + 1)) >= 0:
            if at in edges and at + len(core) in edges:
                return True
    return False


def printed_with(name, item) -> list[str]:
    """The details of a past project that are printed in a proposal and hold this name."""
    return [key for key in _PRINTED if isinstance(item, dict)
            and any(gives_away(name, text) for text in (item[key] if isinstance(item.get(key), list) else [item.get(key)]))]


def _naming(section, item):
    """A sentence for a past project whose own text names a client that proposals may not name. The project is
    printed through that text, so the owner decides: take the name out, or allow it."""
    name = item.get("client_name")
    if section.id != "experience.past_performance" or not name or item.get("may_name_client") is True:
        return None
    found = [f"the {targets.label(section, key).lower()}" for key in printed_with(name, item)]
    return (f"The client's name appears in {targets.listed(found)}. Remove it, or allow proposals to name this client."
            if found else None)


def _label(section, raw, index, csv):
    """The item's own name for its card. Built from raw input: the name may be absent or not text."""
    kind, naming = ITEMS[section.id]
    name = raw.get(naming) if isinstance(raw, dict) else None
    name = " ".join(name.split())[:80].rstrip() if isinstance(name, str) and not targets.blank(name) else ""
    label = f"{kind}: {name}" if name else f"{kind} {index + 1}"
    return f"{label} (row {index + 2})" if csv else label


def _cut(value):
    if isinstance(value, str):
        return value[:300]
    if isinstance(value, list):
        return [_cut(item) for item in value]
    if isinstance(value, dict):
        return {key: _cut(item) for key, item in value.items()}
    return value


def _shown(section, value):
    """What was read, shown beside the reason it cannot be used: known details only, long text cut. Never applied."""
    sample = section.shape
    if isinstance(sample, dict):
        value = {key: value[key] for key in sample if value.get(key) is not None} if isinstance(value, dict) else None
    return _cut(value) or None


def _record_fields(section, items, settings, offerings, contracts, warnings, csv, limits):
    limit = limits.get(section.id, len(items))
    kind, naming = ITEMS[section.id]
    if len(items) > limit:
        omitted = []
        for i, item in enumerate(items[limit:], limit + 1):
            name = item.get(naming) if isinstance(item, dict) else None
            omitted.append(name[:160] if isinstance(name, str) and name else f"Item {i}")
        warnings.append(f"{section.title} has a limit of {limit} items per fill. Left out " + ", ".join(omitted) + ".")
    used = {entry.id for entry in settings.writer.past_performance}
    for index, raw in enumerate(items[:limit]):
        where = f"Row {index + 2}. " if csv else ""
        field = SetupFieldRead(path=f"{section.id}[{index}]", label=_label(section, raw, index, csv),
                               status="invalid", confidence="provided")
        item = dict(raw) if isinstance(raw, dict) else raw
        shortened = {}
        supplied_id = None
        if section.id == "experience.past_performance" and isinstance(raw, dict):
            # A supplied ID may identify a stored entry, but never becomes a new ID.
            supplied_id = item.pop("id", None)
            for key, size in (("title", 160), ("summary", 1200)):
                if isinstance(item.get(key), str) and len(item[key]) > size:
                    item[key] = item[key][:size]
                    shortened[key] = f"{key.capitalize()} shortened to {size:,} characters."
        part = {"format": SETUP_FORMAT, "version": SETUP_VERSION, section.step: {section.key: [item]}}
        issues = targets.validate_against(part, settings).get(section.id) or targets.Issues()
        gaps = issues.missing.get(0, ())
        if issues.problems:
            # Not usable as read. Say everything that is wrong at once, a missing detail included.
            lacking = [targets.plain({"type": "missing", "loc": (key,)}, section) for key in gaps]
            field.invalid_reason = targets.together([*lacking, *issues.problems], before=where)
            field.proposed = _shown(section, item)
            yield field
            continue
        for key in gaps:
            item.pop(key, None)  # left blank, which is the same as left out
        notes = [note for key, note in shortened.items() if key not in gaps]  # a detail that is missing was not cut
        item = SetupDocument.model_validate(part).model_dump(mode="json", exclude_none=True)[section.step][section.key][0]
        naming_client = _naming(section, item)
        # Saved items are known by their name or title. Without it a repeat of a saved item cannot be told yet, and
        # is caught when it is applied. With it, a repeat is said now, whatever else the row lacks.
        matches = [] if naming in gaps else _matching(section, item, supplied_id, settings, offerings, contracts)
        if gaps and not matches:
            # Read, but not complete: the owner sees it and adds the detail.
            field.proposed = item
            field.missing_fields = [targets.missing_field(section, key) for key in gaps]
            wanted = targets.listed([f"a {gap.label.lower()}" for gap in field.missing_fields])
            field.note = " ".join(filter(None, [f"{where}Add {wanted} to use this {kind.lower()}.", *notes, naming_client]))
            yield field
            continue
        if len(matches) > 1:
            field.invalid_reason = (f"{where}This {kind.lower()} matches more than one saved item. "
                                    f"Check the {targets.label(section, naming).lower()}.")
            field.proposed = _shown(section, item)
            yield field
            continue
        current = matches[0] if matches else None
        if current:
            notes.append(f"Matches saved item {current.get('key') or current['id']}.")
        elif naming_client:
            notes.append(naming_client)  # shown as read and left for the owner to select: never rewritten or refused
        if section.id == "experience.past_performance":
            item["id"] = current["id"] if current else _slug(item["title"], used)
        field.proposed = item
        field.current = current
        field.status = "duplicate" if current else "new_item"
        field.default_accept = not current and not item.get("may_name_client", False) and not naming_client
        field.note = " ".join(notes) or None
        yield field


def _fields(section, value, settings):
    if isinstance(value, list):
        saved = set(settings.writer.policies if section.id == "facts.rules" else settings.writer.facts)
        for index, item in enumerate(value):
            item = item.strip()
            if not item:
                continue  # nothing to save. The position still counts, so later paths keep matching their source.
            same = item in saved
            yield SetupFieldRead(path=f"{section.id}[{index}]", label=f"{ITEMS[section.id][0]} {index+1}",
                                 proposed=item, current=item if same else None, status="same" if same else "new_item",
                                 confidence="provided", default_accept=not same)
        return
    current = _values(section, settings)
    seed = _values(section, NEUTRAL_SETTINGS)
    if not isinstance(value, dict):
        yield _field(section.id, section.title, value, current, seed)
        return
    for name, proposed in value.items():
        yield _field(f"{section.id}.{name}", name.replace("_", " ").capitalize(), proposed,
                     current.get(name), seed.get(name))


def propose(document, scope, settings, offerings=(), contracts=(), *, warnings=None, csv=False,
            limits=None) -> list[SetupSectionRead]:
    """`limits` replaces the number of items one fill may hold, per section: {"services.offerings": 60}."""
    allowed = {item.id for name in normalize_scope(scope) for item in for_scope(name)}
    beside = with_services(allowed)
    sections = []
    unknown = None
    if warnings is None:
        warnings = []
    limits = {**_LIMITS, **(limits or {})}
    for section in SECTIONS.values():
        group = document.get(section.step)
        beside_services = beside and section.id == DEFAULTS
        if not (section.id in allowed or beside_services) or not isinstance(group, dict) or group.get(section.key) is None:
            continue
        value = group[section.key]
        if beside_services:
            value = {key: value[key] for key in SAID_WITH_SERVICES if value.get(key) is not None} if isinstance(value, dict) else None
            if not value:
                continue
        if isinstance(value, list) and section.id in {*limits, "contracts.library"}:
            fields = list(_record_fields(section, value, settings, offerings, contracts, warnings, csv, limits))
            # A row that only lacks a detail can still be completed and saved, so it keeps the section ready.
            state = ("ready" if any(f.status != "invalid" or f.missing_fields for f in fields)
                     else "invalid" if fields else "empty")
            sections.append(SetupSectionRead(id=section.id, step=section.step, title=section.title,
                                             state=state, fields=fields))
            continue
        if section.id == DEFAULTS:
            value, unknown = kinds.settle(value, settings)
        part = {"format": document["format"], "version": document["version"], section.step: {section.key: value}}
        issues = targets.validate_against(part, settings).get(section.id)
        if issues:
            fields = [SetupFieldRead(path=section.id, label=section.title, status="invalid", confidence="provided",
                                     proposed=_shown(section, value), invalid_reason=targets.together(issues.problems))]
        else:
            clean = SetupDocument.model_validate(part).model_dump(mode="json", exclude_none=True)
            fields = list(_fields(section, clean[section.step][section.key], settings))
        if unknown and section.id == DEFAULTS:
            fields.insert(0, SetupFieldRead(path=kinds.KIND, label="Document profile", status="invalid", proposed=_cut(unknown),
                                            confidence="provided", invalid_reason=kinds.NOT_YET))
        sections.append(SetupSectionRead(id=section.id, step=section.step, title=section.title,
                                         state="invalid" if issues else "ready" if fields else "empty", fields=fields))
    for section in sections:
        for field in section.fields:
            field.default_accept = field.default_accept and not own_yes(section.id, field.path, field.proposed)
    return sections
