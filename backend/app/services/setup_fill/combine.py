"""Combine what several sources say. Code only, no model: two services can never be merged because they look alike.

Call it with every finding of a read, after grounding.verify. It answers one finding per value or list item, sorted
by source, with `source_ids`, `options`, `similar` and `hold` filled. It sets only these holds: "conflict",
"same_name" and "guess".

A conflict over a single value holds that value. A conflict inside a service (its rate, price table or way of
charging) takes that detail out of the service and puts it in `options`, each value as {detail: value}. So does a
detail that only a source not known to be ours gives: it waits with that source. The rest of the service is not in
dispute and can be saved."""
import json
import re

from app.schemas.setup_fill import Finding, Option
from app.services.setup_fill import diff, repeats, screen, targets
from app.services.setup_fill.grounding import normalize, restrict, web_address
from app.services.setup_fill.sections import ITEMS

SHARE = 0.6  # of the words of the longer of two texts
_RANK = {"low": 0, "medium": 1, "high": 2, "provided": 3}
_FILLER = frozenset(("service", "services", "managed", "management", "solution", "solutions", "support", "the", "and", "for"))
_SMALL = frozenset(("the", "and", "for", "our", "your", "you", "we", "us", "with", "of", "to", "in", "on", "at", "an", "is", "are",
                    "or", "by", "as", "it", "its", "all", "any", "from", "that", "this", "their", "them", "they", "will", "can"))
_BUSINESS, _LEGAL_NAME = "business.identity.prepared_by", "business.identity.legal_name"
_USUAL = "proposal.defaults.pricing_method"
_SERVICES, _PROJECTS, _CONTRACTS = "services.offerings", "experience.past_performance", "contracts.library"
_LISTS = frozenset(ITEMS)
_TEXT = {_SERVICES: "description", _PROJECTS: "summary", _CONTRACTS: "body_markdown"}  # tells two items of one name apart
_FOR = {_SERVICES: "target_client_profile", _PROJECTS: "client_name"}  # two that differ are never one item
_WHOLE = ("business.identity.address_lines", "account.person.full_name", "account.person.title")  # a part of one is no second one
_DISPUTED = ("default_pricing_method", "default_billing_rate", "pricing_table")
_PRICES = ("default_billing_rate", "pricing_table")
_AUDIENCE = 40  # characters. A longer description of the audience does not fit in a name.
_NAME = 120
LEFT_OUT = "Another source says more about this. It was left out, because that source may not be about your business."


def _ending(way, quote):
    """What tells one way of charging from another in a service's name. Clients read it."""
    if way == "subscription":
        quote = normalize(quote or "")
        for word, ending in (("month", "monthly"), ("year", "yearly"), ("annual", "yearly"), ("quarter", "quarterly"),
                             ("week", "weekly")):
            if word in quote:
                return ending
    return {"t_and_m": "hourly", "fixed_price": "fixed price", "subscription": "subscription", "license": "license",
            "value_pricing": "value pricing"}[way]


def _name_words(text):
    return tuple(diff._words(text, False)) if isinstance(text, str) else ()


def _core(words):
    """A company's name without the legal form after it."""
    words = list(words)
    while len(words) > 1 and words[-1] in diff._LEGAL:
        words.pop()
    return tuple(words)


def _form(path, value):
    """How a single value is compared. Values with the same form are the same value."""
    detail = path.rsplit(".", 1)[-1]
    if detail == "phones" and isinstance(value, list):
        return tuple(sorted(re.sub(r"\D", "", str(line.get("number") or "")) for line in value))
    if isinstance(value, str):
        if detail in ("website", "scheduling_url"):
            return web_address(value)
        if detail in ("prepared_by", "legal_name", "full_name"):
            return (_name_words if detail == "full_name" else diff.company_words)(value) or normalize(value)
        return normalize(value)
    if detail == "address_lines" and isinstance(value, list):
        return diff.address_words(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return normalize(json.dumps(value, sort_keys=True, ensure_ascii=False))


def _sources(findings):
    return sorted({key for finding in findings for key in finding.source_ids})


def _best(findings):
    """The most certain of several that say the same. An address with its scheme goes first: it can be saved as it is."""
    return max(findings, key=lambda item: (_RANK[item.confidence], isinstance(item.value, str) and "://" in item.value))


def _joined(findings):
    return _best(findings).model_copy(update={"source_ids": _sources(findings)})


def _alike(path, findings, ours):
    """Findings of one path, those with the same value together. A part gives way to the whole, but says nothing for the
    words that only the whole has. So the whole keeps its own sources, and one of them has to be ours or to give both."""
    groups = {}
    for finding in findings:
        groups.setdefault(_form(path, finding.value), []).append(finding)
    for part in sorted(groups, key=len) if path in _WHOLE else ():
        words, given = _name_words(part) if isinstance(part, str) else part, set(_sources(groups[part]))
        for whole in groups:
            if whole == part or not _within(words, _name_words(whole) if isinstance(whole, str) else whole):
                continue
            known = set(_sources(groups[whole]))
            # A first name is no second name. Jane Reed and Jane Reed Holloway can be two people.
            if given <= known or (ours is None or ours & known) and not (path.endswith("full_name") and len(words) > 1):
                del groups[part]
                break
    return [_joined(group) for group in groups.values()]


def _single(path, findings, ours):
    values = _alike(path, findings, ours)
    # Of several, one that a source of ours gives stands first.
    values.sort(key=lambda item: ours is not None and not ours & set(item.source_ids))
    best = _best([item for item in values if ours is None or ours & set(item.source_ids)] or values)
    if len(values) == 1:
        return best
    # The options say which source gave which value. For a guess, they are the other guesses.
    options = [Option(value=item.value, source_ids=item.source_ids, evidence=item.evidence) for item in values]
    return best.model_copy(update={"options": options, "source_ids": _sources(values),
                                   "hold": "guess" if best.origin == "guess" else "conflict"})


def _legal_endings(found):
    """"Acme" and "Acme LLC" are one company: the short form is the business name, the long one the legal name."""
    for path in (_BUSINESS, _LEGAL_NAME):
        groups = {}
        for finding in found.get(path, ()):
            groups.setdefault(_core(_name_words(finding.value)), []).append(finding)
        for core, group in groups.items():
            short = [item for item in group if _name_words(item.value) == core]
            long = [item for item in group if _name_words(item.value) != core]
            if not core or not short or not long:
                continue
            if path == _BUSINESS:
                # Every source that gave the long form gave the business name too.
                kept = _best(short).model_copy(update={"source_ids": _sources(group)})
                found.setdefault(_LEGAL_NAME, []).extend(item.model_copy(update={"path": _LEGAL_NAME}) for item in long)
            else:
                kept = None
                if not found.get(_BUSINESS):
                    found[_BUSINESS] = [item.model_copy(update={"path": _BUSINESS}) for item in short]
            found[path] = [item for item in found[path] if not any(item is other for other in group)]
            found[path].extend([kept] if kept else long)
    # The reader lists every name it sees. A legal name that a source gives beside the name of the business is not another one.
    legal = {_name_words(item.value) for item in found.get(_LEGAL_NAME, ())}
    others = {key for item in found.get(_BUSINESS, ()) if _name_words(item.value) not in legal for key in item.source_ids}
    if others:
        found[_BUSINESS] = [item for item in found[_BUSINESS]
                            if _name_words(item.value) not in legal or not others.issuperset(item.source_ids)]


def _longer(text):
    return {word for word in _name_words(text) if len(word) >= 4}


def _share(one, other):
    """Of the longer one's words, so a short text does not match every long one that contains it."""
    return len(one & other) / max(len(one), len(other)) if one and other else 0


def _telling(text):
    """The words that can tell two texts apart. Short ones too: PCs and Macs are not the same."""
    return {word for word in _name_words(text) if (len(word) > 1 or word.isdigit()) and word not in _SMALL}


def _within(one, other):
    return any(other[at:at + len(one)] == one for at in range(len(other) - len(one) + 1))


def _agree(path, one, other):
    """Whether two items of one name are the same item. When in doubt they are two: nothing is lost that way."""
    if path in _FOR:
        first, second = (_core(_name_words(item.get(_FOR[path]))) for item in (one, other))
        if first and second and not _within(first, second) and not _within(second, first):
            return False  # each says who it is for, and it is not the same
    first, second = one.get(_TEXT[path]), other.get(_TEXT[path])
    if not first or not second or normalize(first) == normalize(second):
        return True
    if path == _CONTRACTS or _share(_longer(first), _longer(second)) < SHARE:
        return False
    first, second = _telling(first), _telling(second)
    return first <= second or second <= first  # else each says something the other does not, and one would be lost


def _empty(value):
    return value is None or value == "" or value == [] or value == {}


def _ways(finding):
    """The ways of charging a service was read with: {way: its quote}."""
    value = finding.value
    ways = {}
    for way in value.get("sold_as") or ():
        way = way if isinstance(way, dict) else {"value": way}
        if way.get("value") not in (None, "auto"):
            ways.setdefault(way["value"], way.get("evidence"))
    if not ways and value.get("default_pricing_method") not in (None, "auto"):
        ways[value["default_pricing_method"]] = None
    return ways


def _besides_price(value):
    return {key: _form(key, part) for key, part in value.items() if not _empty(part) and key not in (*_DISPUTED, "sold_as")}


def _more(path, item, value):
    """What an item says that `value` lacks, each detail by its path. Not its prices, its way of charging or its client."""
    for key, part in item.value.items():
        if key in (*_DISPUTED, "sold_as", "client_name", "may_name_client", ITEMS[path][1]):
            continue
        leaves = {f"{key}.{leaf}": (one, (value.get(key) or {}).get(leaf)) for leaf, one in part.items()} if isinstance(part, dict) else {
            key: (part, value.get(key))}
        yield from ((detail, one) for detail, (one, now) in leaves.items() if not _empty(one) and _empty(now))


def _merge(path, items, ours, dropped):
    """One item from several that agree: the fullest, with only its empty details filled from the others.
    When it is not known of any source whose it is, no words go from one to another: a yes to one is no yes to both. The
    service is then what all of them say, its name at least. Each other detail and each price waits with its own source."""
    known = [item for item in items if ours is None or ours & set(item.source_ids)]
    trusted = known or items
    # A version whose quote was not found gives nothing to one that has its proof.
    trusted = [item for item in trusted if item.confidence != "low"] or trusted
    base = max(trusted, key=lambda item: (sum(not _empty(part) for part in item.value.values()),
                                          len(str(item.value.get(_TEXT[path]) or "")), _RANK[item.confidence]))
    others = []
    if not known:
        others = [item for item in trusted if set(item.source_ids) != set(base.source_ids)]
        trusted = [item for item in trusted if set(item.source_ids) == set(base.source_ids)]
    value = dict(base.value)
    confidence, note = base.confidence, base.note
    for item in trusted:
        if extra := {key: part for key, part in item.value.items() if not _empty(part) and _empty(value.get(key))}:
            value.update(extra)
            confidence = min(confidence, item.confidence, key=_RANK.get)
    words, ways = _besides_price(value), {way for item in trusted for way in _ways(item)}
    alike = [item for item in others if _besides_price(item.value) == words
             and (set(_ways(item)) == ways or len(_ways(item)) == len(ways) == 1)]
    strange = [item for item in items if known and not any(item is other for other in known)]
    # Of the others, each detail that is missing here waits with its own source, but never one whose quote was not found.
    more = [(detail, part, item) for item in (*others, *strange) if path != _CONTRACTS and item.confidence != "low"
            for detail, part in _more(path, item, value)]
    waits = {(id(item), detail.partition(".")[0]) for detail, _, item in more}
    if any((id(item), key) not in waits and words.get(key) != part for item in (*others, *strange) for key, part in _besides_price(item.value).items()):
        note = " ".join(filter(None, (note, LEFT_OUT)))
    voices, naming, evidence = [*trusted, *alike], [*trusted, *others], base.evidence
    shared = path == _SERVICES and others and all(len(_ways(item)) < 2 for item in naming)
    for detail, part in list(_more(path, base.model_copy(update={"value": value}), {})) if shared else ():
        who = [item for item in naming if _form(detail, dict(_more(path, item, {})).get(detail)) == _form(detail, part)]
        if len(_sources(who)) < len(_sources(naming)):
            value = screen.put(value, detail, None)
            more = [*((detail, part, item) for item in who), *more]
    if shared:
        evidence = value[ITEMS[path][1]]  # the words of one are no proof of the others
    sources = _sources(items if known else naming if shared else voices)
    if any(item.value.get("may_name_client") is False for item in items):
        value["may_name_client"] = False  # one source that says no is enough
    for name in sorted({item.value.get("client_name") for item in items} - {None, "", value.get("client_name")}):
        # Left out with its source, but still the name of a client: it says what the text may not hold.
        dropped.add(name)
        if not value.get("client_name"):
            value = restrict(value, name)
    sides = {}
    for detail, part, item in more:
        sides.setdefault((detail, _form(detail, part)), (part, []))[1].append(item)
    options = [Option(value={detail: part}, source_ids=_sources(who), evidence=who[0].evidence) for (detail, _), (part, who) in sides.items()]
    if path == _SERVICES:
        by_item = [_ways(item) for item in voices]
        ways = {}
        for one in by_item:
            for way, quote in one.items():
                ways[way] = ways.get(way) or quote
        value.pop("sold_as", None)
        value.pop("default_pricing_method", None)
        if any(len(one) > 1 for one in by_item):
            value["sold_as"] = [{"value": way, "evidence": quote} for way, quote in ways.items()]
        elif len(ways) == 1:
            value["default_pricing_method"], = ways
        elif not ways and any(item.value.get("default_pricing_method") for item in voices):
            value["default_pricing_method"] = "auto"
        for detail in _DISPUTED:
            if detail == "default_pricing_method":
                given = [] if "sold_as" in value else [(way, item) for item, one in zip(voices, by_item, strict=True)
                                                       for way in one] or [
                    (way, item) for item in (*others, *strange) if len(one := _ways(item)) == 1 for way in one]
            else:
                given = [(item.value[detail], item) for item in (*trusted, *others, *strange) if not _empty(item.value.get(detail))]
            sides = {}
            for part, item in given:
                sides.setdefault(_form(detail, part), (part, []))[1].append(item)
            # One price is no dispute, but it is not said of a source of the item that does not give it.
            if len(sides) > 1 or sides and not any(item is other for _, item in given for other in known) and not set(sources) <= set(_sources([item for _, item in given])):
                value.pop(detail, None)
                options.extend(Option(value={detail: part}, source_ids=_sources(who), evidence=who[0].evidence)
                               for part, who in sides.values())
    said = [item.model_dump(mode="json", include={"value", "source_ids", "evidence", "confidence"}) for item in items]
    return base.model_copy(update={"value": value, "source_ids": sources, "confidence": confidence, "note": note, "evidence": evidence,
                                   "options": options, "hold": "conflict" if options else None,
                                   "said": said if path != _CONTRACTS else []})


def again(path, said, ours, clients):
    """One item from what is left of `said`, after some of its sources were answered with no. `clients` were named by any
    of them: a text that holds such a name still says so."""
    item = _merge(path, [Finding(path=path, **one) for one in said], ours, set())
    for name in clients if path == _PROJECTS else ():
        if not item.value.get("client_name"):
            item.value = restrict(item.value, name)
    return item


def _clusters(path, items):
    """Items of one name, those that are the same item together."""
    text = _TEXT[path]
    clusters = []
    for item in sorted(items, key=lambda item: _empty(item.value.get(text))):  # described ones first
        fits = [cluster for cluster in clusters if all(_agree(path, item.value, other.value) for other in cluster)]
        # With no description it could be any of several, so it joins one only when there is no choice to make.
        if fits and (len(fits) == 1 or not _empty(item.value.get(text))):
            fits[0].append(item)
        else:
            clusters.append([item])
    order = {id(item): at for at, item in enumerate(items)}
    return sorted(clusters, key=lambda cluster: min(order[id(item)] for item in cluster))


def _apart(path, items, taken):
    """Several items of one name. Each gets its audience in its name, or the second and later ones are held."""
    if path == _SERVICES:
        audiences = [" ".join(str(item.value.get(_FOR[path]) or "").split()).strip(" .") for item in items]
        names = [f"{item.value['name']} ({audience})" for item, audience in zip(items, audiences, strict=True)]
        forms = {normalize(name) for name in names}
        if (all(audience and len(audience) <= _AUDIENCE for audience in audiences) and len(forms) == len(items)
                and not forms & taken and all(len(name) <= _NAME for name in names)):
            return [item.model_copy(update={"value": {**item.value, "name": name}, "said": [
                one if _empty(one["value"].get(_FOR[path])) else {**one, "value": {**one["value"], "name": name}} for one in item.said]})
                    for item, name in zip(items, names, strict=True)]
    return [items[0], *(item.model_copy(update={"hold": "same_name"}) for item in items[1:])]


def _split(item, taken):
    """One service for each way it is sold, when the source ties several ways to it."""
    ways = item.value.get("sold_as")
    if not ways:
        return [item]
    value = {key: part for key, part in item.value.items() if key not in ("sold_as", *_DISPUTED[1:])}
    names = [f"{value['name']} ({_ending(way['value'], way['evidence'])})" if value.get("name") else None for way in ways]
    if None in names or any(len(name) > _NAME or normalize(name) in taken for name in names):
        # No name to tell them apart by. The owner chooses the way.
        options = [Option(value={"default_pricing_method": way["value"]}, source_ids=item.source_ids,
                          evidence=way["evidence"]) for way in ways]
        rest = {key: part for key, part in item.value.items() if key != "sold_as"}
        return [item.model_copy(update={"value": rest, "options": [*item.options, *options], "hold": item.hold or "conflict"})]
    kinds = [way["value"] for way in ways]
    rate_at = kinds.index("t_and_m") if "t_and_m" in kinds else 0
    table_at = kinds.index("fixed_price") if "fixed_price" in kinds else 0
    result = []
    for at, (way, name) in enumerate(zip(ways, names, strict=True)):
        one = {**value, "name": name, "default_pricing_method": way["value"]}
        options = [option for option in item.options if not {"default_billing_rate", "pricing_table"} & set(option.value)]
        for detail, place in (("default_billing_rate", rate_at), ("pricing_table", table_at)):
            if at == place:
                if not _empty(item.value.get(detail)):
                    one[detail] = item.value[detail]
                options.extend(option for option in item.options if detail in option.value)
        hold = item.hold if item.hold != "conflict" else None
        result.append(item.model_copy(update={"value": one, "evidence": way["evidence"] or item.evidence, "options": options,
                                              "hold": hold or ("conflict" if options else None),
                                              "said": _said_of(item, way["value"], name, at == 0)}))
    return result


def _said_of(item, way, name, first):
    """What each source says of one of the services that an item was split into. One that does not tell them apart names
    the first of them."""
    result = []
    for one in item.said:
        ways, value = _ways(Finding(path=item.path, **one)), one["value"]
        if len(ways) > 1 and way in ways:
            value = {key: part for key, part in value.items() if key not in ("sold_as", *_DISPUTED)} | {
                "name": name, "default_pricing_method": way}
        elif len(ways) > 1 or (way not in ways if ways else not first):
            continue
        result.append({**one, "value": value})
    return result


def _named(path, item):
    name = item.value.get(ITEMS[path][1]) if isinstance(item.value, dict) else None
    return None if targets.blank(name) or not isinstance(name, str) else normalize(name)


def _records(path, stated, guesses, ours, dropped):
    """Services, projects or contracts: [(item, its name before anything was added to it)]."""
    groups = {}
    for item in stated:
        # An item without a name is known by its content, so one read twice counts once.
        key = _named(path, item) or "\0" + json.dumps(item.value, sort_keys=True)
        groups.setdefault(key, []).append(item)
    names = {key for key in groups if key[0] != "\0"}
    result = []
    for key, items in groups.items():
        if key[0] == "\0":
            item = _merge(path, items, ours, dropped)
            result.extend((one, None) for one in (_split(item, names) if path == _SERVICES else [item]))
            continue
        merged = [_merge(path, cluster, ours, dropped) for cluster in _clusters(path, items)]
        if len(merged) > 1:
            merged = _apart(path, merged, names)
        for item in merged:
            result.extend((one, key) for one in (_split(item, names) if path == _SERVICES else [item]))
    # A guess never competes with what is stated: only the details the stated item lacks are left of it.
    seen = {}
    for guess in guesses:
        key = _named(path, guess)
        if key is None:
            continue
        value = dict(guess.value)
        ways = list(_ways(guess))
        value.pop("sold_as", None)
        if len(ways) == 1:
            value["default_pricing_method"], = ways
        elif ways:
            value.pop("default_pricing_method", None)
        same = [item for item, name in result if name == key and item.origin == "stated"]
        naming = ITEMS[path][1]
        if same:
            if len(same) > 1:
                continue  # it cannot be told which of them it is about
            disputed = {detail for option in same[0].options for detail in option.value}
            value = {detail: part for detail, part in value.items()
                     if detail == naming or _empty(same[0].value.get(detail)) and detail not in disputed}
            if set(value) <= {naming}:
                continue
        if key in seen:  # guessed twice: the first one stays, with the details only the second has
            at, first = seen[key]
            extra = {detail: part for detail, part in value.items() if _empty(first.value.get(detail))}
            guess = first.model_copy(update={"value": {**first.value, **extra},
                                             "source_ids": _sources([first, guess]),
                                             "basis": list(dict.fromkeys([*first.basis, *guess.basis]))[:3]})
            result[at] = (guess, key)
        else:
            at = len(result)
            guess = guess.model_copy(update={"value": value, "hold": "guess"})
            result.append((guess, key))
        seen[key] = (at, guess)
    return result


def _lines(stated, guesses):
    """Facts and rules. Each is its own text."""
    groups = {}
    for item in [*stated, *guesses]:
        key = normalize(str(item.value)).rstrip(" .!")
        if key and not (item.origin == "guess" and key in groups and groups[key][0].origin == "stated"):
            groups.setdefault(key, []).append(item)
    return [(_joined(items), None) for items in groups.values()]


def _resembles(one, other):
    """Whether two names look alike. This only flags them; it never joins them."""
    first, second = set(_name_words(one)), set(_name_words(other))
    if first - _FILLER and second - _FILLER:
        first, second = first - _FILLER, second - _FILLER
    return first == second or _share(first, second) >= SHARE


# "We support our clients" does not name the service Support.
_DONE_TO = frozenset(("our", "your", "their", "the", "all", "every", "each", "you", "them", "a", "an", "clients", "customers"))


def _of_a_service(found):
    """Tells which services of this read a sentence is about, if it is about some and so not about the whole business. One
    that names or describes all of them is about the business."""
    services = {}
    for item in found.get(_SERVICES, ()):
        if words := isinstance(item.value, dict) and _name_words(item.value.get("name")):
            sold = [way["evidence"] for way in item.value.get("sold_as") or () if isinstance(way, dict) and way.get("evidence")]
            services.setdefault(words, []).extend(normalize(quote) for quote in (item.evidence, *sold) if quote)

    def about(quote):
        row = _name_words(quote)
        said, words = normalize(quote or ""), set(map(_one, row))
        done = {word for word, after in zip(row, row[1:], strict=False) if after in _DONE_TO} - {
            word for word, after in zip(row, (*row[1:], ""), strict=True) if after not in _DONE_TO}
        named = {name for name in services if set(map(_one, name)) <= words and not (len(name) == 1 and name[0] in done)}
        told = named or {name for name, quotes in services.items() if said and any(said in one for one in quotes)}
        return told if told != set(services) or named and len(services) == 1 else set()

    return about


def _one(word):
    """Repair and repairs are one word here."""
    return word.removesuffix("s") if len(word) > 3 else word


def _business_ways(found):
    """`proposal.defaults.sold_as` holds the ways the whole business charges. Services are not multiplied by it: the
    sentence is kept as a fact, and the owner says which way is the usual one. The way of a named service is no way of
    the whole business."""
    about = _of_a_service(found)
    usual, listed = found.get(_USUAL, ()), found.pop("proposal.defaults.sold_as", ())
    _to_services(found, about, [(one, one.value, one.evidence) for one in usual if one.origin == "stated"] + [
        (one, way["value"], way.get("evidence") or one.evidence) for one in listed if one.origin == "stated"
        for way in (one.value if isinstance(one.value, list) else [one.value]) if isinstance(way, dict) and way.get("value")])
    if _USUAL in found:
        found[_USUAL] = [finding for finding in usual if not about(finding.evidence)]
    for finding in listed:
        ways = finding.value if isinstance(finding.value, list) else [finding.value]
        ways = [way for way in ways if not about(way.get("evidence") or finding.evidence if isinstance(way, dict) else finding.evidence)]
        for way in ways:
            way = way if isinstance(way, dict) else {"value": way}
            if way.get("value") in (None, "auto"):
                continue
            quote = way.get("evidence") or finding.evidence
            found.setdefault(_USUAL, []).append(finding.model_copy(update={
                "path": _USUAL, "value": way["value"], "evidence": quote}))
            if quote and len(ways) > 1 and finding.origin == "stated":
                found.setdefault("facts.facts", []).append(finding.model_copy(update={
                    "path": "facts.facts", "value": quote, "evidence": quote}))


def _new_facts(found, ours):
    """The facts that say more than the details of this read. Each source of a fact is asked by itself: the details have to
    be its own or ours, for what a stranger's paper says is left out with that paper."""
    stated = [one for group in found.values() for one in group if one.origin == "stated"]
    known = {}

    def repeated(fact, source):
        if source not in known:
            known[source] = repeats.Details((one.path, one.value) for one in stated
                                            if ours is None or source in one.source_ids or ours & set(one.source_ids))
        return known[source].repeated(fact)

    return [one for one in found["facts.facts"] if not all(repeated(one.value, source) for source in one.source_ids or (None,))]


def _to_services(found, about, said):
    """A way of charging that was read for the whole business, but whose quote is about one service, is that service's, when
    the same source gives the service without a way."""
    for at, item in enumerate(found.get(_SERVICES, ())):
        if not isinstance(item.value, dict) or item.origin != "stated" or _ways(item):
            continue
        ways = {way: quote for one, way, quote in said if way != "auto" and set(one.source_ids) & set(item.source_ids)
                and about(quote) == {_name_words(item.value.get("name"))}}
        if ways:
            found[_SERVICES][at] = item.model_copy(update={"value": {**item.value, "sold_as": [
                {"value": way, "evidence": quote} for way, quote in ways.items()]}})


def combine(found: list[Finding], ours: set[int] | None = None, dropped: set[str] | None = None) -> list[Finding]:
    """One finding per value or item, from the findings of every source.

    `ours` are the ids of the sources known to be about this business. A service that such a source names gets no
    details from another one: they would be saved as if they were ours. Without it every source counts alike.
    `dropped` is given the client names that were left out, for they still have to be looked for in every other text."""
    dropped = set() if dropped is None else dropped
    by_path = {}
    for finding in sorted(found, key=lambda item: min(item.source_ids, default=0)):
        by_path.setdefault(finding.path, []).append(finding)
    _business_ways(by_path)
    if "facts.facts" in by_path:
        by_path["facts.facts"] = _new_facts(by_path, ours)
    stated = {path: items for path, group in by_path.items() if (items := [one for one in group if one.origin == "stated"])}
    guessed = {path: items for path, group in by_path.items() if (items := [one for one in group if one.origin == "guess"])}
    _legal_endings(stated)
    result = []
    for path in dict.fromkeys((*by_path, *stated)):
        sure, guesses = stated.get(path, []), guessed.get(path, [])
        if path not in _LISTS:
            if sure or guesses:
                one = _single(path, sure or guesses, ours)
                result.append(one if sure else one.model_copy(update={"hold": "guess"}))
            continue
        if path in _TEXT:
            items = _records(path, sure, guesses, ours, dropped)
        else:
            items = [(item.model_copy(update={"hold": "guess"}) if item.origin == "guess" else item, None)
                     for item, _ in _lines(sure, guesses)]
        start = len(result)
        result.extend(item for item, _ in items)
        if path not in (_SERVICES, _PROJECTS):
            continue
        for at, (item, name) in enumerate(items):
            if name and item.origin == "stated":
                similar = [start + other for other, (one, theirs) in enumerate(items)
                           if other != at and theirs and one.origin == "stated" and (name == theirs or _resembles(name, theirs))]
                result[start + at] = item.model_copy(update={"similar": similar})
    return result
