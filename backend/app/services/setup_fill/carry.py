"""Put what the member's last read left into the one that just ended, so that a new read never hides an open question, a
service that waits for the hourly rate, or what can still be undone. The page shows one read, the last that ended.

By code only, on the stored form of two rows (batch.py says what they hold). The earlier read keeps its decisions and
gets source numbers and list positions that are free in the new one. A source that was read before, known by its digest,
takes the place of its earlier self: what it says again is not asked again, and only what is new is added."""
import re

from app.services.setup_fill import combine, diff
from app.services.setup_fill.retention import LOGO
from app.services.setup_fill.screen import PROJECTS, SERVICES
from app.services.setup_fill.sections import ITEMS, SECTIONS

RATE = "services.commercial.default_billing_rate"
FACTS = "facts.facts"
_ITEM = re.compile(r"([a-z_]+\.[a-z_]+)\[(\d+)\](.*)")
_SOURCE = re.compile(r"source:(\d+)")


def first_look(sections) -> tuple[dict, dict]:
    """What reading and combining held, and each item's name as read, before decide.py writes over them."""
    fields = [(section["id"], field) for section in sections for field in section["fields"]]
    return ({field["path"]: field["hold"] for _, field in fields if field.get("hold")},
            {field["path"]: field["proposed"].get(ITEMS[section][1]) for section, field in fields
             if section in (SERVICES, PROJECTS) and isinstance(field.get("proposed"), dict)})


def is_open(stored) -> bool:
    """Whether a read still has something without an answer."""
    decided = stored.get("decisions", {})
    return any(field["path"] not in decided and (field.get("hold") or field["status"] != "same")
               for section in stored.get("sections", ()) for field in section["fields"])


def read_again(new, old) -> set[str]:
    """The ids, in the earlier read, of the sources that the new one read again. As the keys of `about`."""
    digests = _digests(new)
    return {key for key, about in old.get("about", {}).items() if about.get("digest") in digests}


def refused(stored) -> set[str]:
    """The digests of the sources that the person said are not about the business."""
    return {about["digest"] for key, about in stored.get("about", {}).items() if about.get("digest")
            and stored.get("decisions", {}).get(f"source:{key}", {}).get("state") == "skipped"}


def _digests(stored):
    return {about["digest"]: int(key) for key, about in stored.get("about", {}).items() if about.get("digest")}


def _root(path):
    """A field's own item, without the detail taken out of it."""
    match = _ITEM.fullmatch(path)
    return f"{match[1]}[{match[2]}]" if match else path


def _says(section, field, names):
    """What an item is known by when it is read again."""
    value = field.get("proposed")
    naming = ITEMS.get(section, (None, None))[1]
    name = (names.get(field["path"]) or value.get(naming)) if naming and isinstance(value, dict) else None
    return diff._normalized(name) if isinstance(name, str) else combine._form(section, value)


class _Carried:
    def __init__(self, new, old, logo, words=False):
        self.new, self.old, self.logo, self.words = new, old, logo, words
        self.decided = old.get("decisions", {})  # a no to a source holds, also when it is read again (batch._refused)
        self.held, self.names = first_look(new["sections"])
        self.old_held, self.old_names = ((old["held"], old["names"]) if old.get("held") is not None
                                         else first_look(old["sections"]))
        self.numbers = self._numbers()
        self.paths, self.repeated, self.namesakes = {}, {}, {}
        self._place()

    def _numbers(self):
        digests, result = _digests(self.new), {}
        free = max((source["id"] for source in self.new["sources"]), default=0)
        known = {number: digest for digest, number in _digests(self.old).items()}
        for source in self.old["sources"]:
            twin = digests.get(known.get(source["id"]))
            free += twin is None
            result[source["id"]] = twin or free
        return result

    def _place(self):
        """The path of each earlier item in the new read, None for one that gives way, and which new ones repeat it."""
        fields = {section["id"]: {field["path"]: field for field in section["fields"]} for section in self.new["sections"]}
        used = {path for section in fields.values() for path in section}
        for section in self.old["sections"]:
            mine = fields.get(section["id"], {})
            at = 0
            for field in section["fields"]:
                path = field["path"]
                if path != _root(path):
                    continue
                if not _ITEM.fullmatch(path):
                    self.paths[path] = path if self._stays(path, field, mine.get(path)) else None
                    continue
                again = [there for there, other in mine.items() if there not in self.repeated
                         and self._again(section["id"], field, other)]
                if self.words and again and self.decided.get(path, {}).get("state") in ("undone", "skipped"):
                    self.paths[path] = None  # said once more by the owner: a no of before is not for this one
                    continue
                while f"{section['id']}[{at}]" in used:
                    at += 1
                self.paths[path] = f"{section['id']}[{at}]"
                used.add(self.paths[path])
                self.repeated.update(dict.fromkeys(again, path))
                made = self.decided.get(path, {})
                if section["id"] in (SERVICES, PROJECTS) and (made.get("state") in (None, "saved") or made.get("by") == "value"):
                    name = _says(section["id"], field, self.old_names)
                    twins = [there for there, other in mine.items() if there not in self.repeated
                             and other["origin"] != "guess" and _says(section["id"], other, self.names) == name]
                    if made.get("by") == "value":  # a person said no to it, whichever file names it
                        self.repeated.update(dict.fromkeys(twins, path))
                    else:  # Another source has an item of this name. Both are shown, and neither is saved over the other.
                        self.namesakes.update(dict.fromkeys(twins, self.paths[path]))
            if section["id"] == FACTS:
                self._reworded(section["fields"], mine)

    def _reworded(self, before, mine):
        """A source that was read fully gives no new facts when it is read again, only the same ones in other words."""
        if self.words:
            return  # a short statement, and what it says again after an undo counts again
        gave = {key for field in before for key in field["source_ids"]}
        known = {self.numbers[source["id"]] for source in self.old["sources"] if source["state"] == "read" and source["id"] in gave}
        self.repeated.update({path: None for path, other in mine.items() if path not in self.repeated and other["source_ids"]
                              and other["origin"] == "stated" and known.issuperset(other["source_ids"])})

    def _stays(self, path, field, other):
        """Whether a single earlier value stays beside or instead of the new one."""
        if path == RATE and field.get("proposed") is None:
            # Its card comes back by itself while a service waits for it. One that was skipped is no card again.
            return other is None and self.decided.get(path, {}).get("state") == "skipped"
        if path == LOGO and self.logo is None:
            return False  # its picture is gone
        if other is None:
            return True
        if self.words and other["origin"] == "stated":
            return False  # what the owner says now is the answer to it, also to an answer of before
        # An answer that was one of the sides already is not asked again. One that nobody has seen yet is.
        known = _sides(field) if field["origin"] == other["origin"] else {_form(path, field.get("proposed"))}
        if self.logo == "same" if path == LOGO else _sides(other) <= known:
            self.repeated[path] = path
            return True
        return False

    def _again(self, section, field, other):
        """Whether a new item says what an earlier one said: the same words, or the same name in the same source."""
        if field.get("proposed") == other.get("proposed"):
            return True
        theirs = {self.numbers[key] for key in field["source_ids"] if key in self.numbers}
        return (bool(other["source_ids"]) and set(other["source_ids"]) <= theirs
                and _says(section, field, self.old_names) == _says(section, other, self.names))

    def path(self, path):
        if match := _SOURCE.fullmatch(path):
            number = self.numbers.get(int(match[1]))
            return number and f"source:{number}"
        root = _root(path)
        return self.paths.get(root) and self.paths[root] + path[len(root):]

    def sources(self, numbers):
        return sorted({self.numbers[key] for key in numbers if key in self.numbers})

    def options(self, options):
        return [{**one, "source_ids": self.sources(one["source_ids"])} for one in options]

    def by_path(self, values, change=lambda value: value):
        return {there: change(value) for path, value in (values or {}).items() if (there := self.path(path))}

    def field(self, field):
        there = self.path(field["path"])
        repeats = [other for section in self.new["sections"] for other in section["fields"]
                   if self.repeated.get(other["path"]) == field["path"]]
        options = self.options(field.get("options", ()))
        for side in (side for other in repeats for side in _given(other)):
            _add_side(field["path"], options, side, new=False)
        return {**field, "path": there, "options": options,
                "source_ids": sorted({*self.sources(field["source_ids"]), *(key for other in repeats for key in other["source_ids"])}),
                "similar": [path for other in field.get("similar", ()) if (path := self.path(other))]}

    def said(self):
        """What each source says of an item, also those that were found to repeat it."""
        new = self.new.get("said") or {}
        result = {path: entry for path, entry in new.items() if path not in self.repeated}
        for path, entry in (self.old.get("said") or {}).items():
            whole, *by = ({**one, "source_ids": self.sources(one["source_ids"])} for one in (entry["whole"], *entry["by"]))
            for other in (other for other, mine in self.repeated.items() if mine == path and other in new):
                known = set(whole["source_ids"])
                whole["source_ids"] = sorted(known.union(new[other]["whole"]["source_ids"]))
                more = [{**one, "source_ids": keys} for one in new[other]["by"] if (keys := [key for key in one["source_ids"] if key not in known])]
                by = by and more and by + more or (by if known.issuperset(whole["source_ids"]) else [])
            if there := self.path(path):
                result[there] = {"by": by, "whole": whole, "made": [self.path(one) for one in entry["made"]]}
        return result

    def decision(self, made):
        made = {key: value for key, value in made.items() if key != "counted"}  # the limit on facts is one for each read
        if "parent" in made.get("undo", {}):
            made["undo"] = {**made["undo"], "parent": self.path(made["undo"]["parent"])}
        return made


def _form(path, value):
    return combine._form(path, value)


def _given(field):
    """The sides of a dispute, or the one value there is."""
    return field.get("options") or [{"value": field.get("proposed"), "source_ids": field["source_ids"], "evidence": field.get("evidence")}]


def _sides(field):
    return {_form(field["path"], value) for value in (field.get("proposed"), *(side["value"] for side in _given(field)))}


def _add_side(path, sides, side, *, new=True):
    """Add one side to the others. One that is there already gets its sources."""
    for at, there in enumerate(sides):
        if _form(path, there["value"]) == _form(path, side["value"]):
            sides[at] = {**there, "source_ids": sorted({*there["source_ids"], *side["source_ids"]})}
            return
    if new:
        sides.append(side)


def _disputed(field, other):
    """Two values for one place, and no answer yet: the owner chooses."""
    if field["origin"] != other["origin"]:
        return field if field["origin"] == "stated" else other
    sides = []
    for side in (*_given(field), *_given(other)):
        _add_side(field["path"], sides, side)
    return {**field, "options": sides, "source_ids": sorted({*field["source_ids"], *other["source_ids"]}),
            "hold": "guess" if field["origin"] == "guess" else "conflict"}


def _with_all_sides(old):
    """The earlier read with the sides that were set aside back in the values without an answer. They meet the new ones
    whole, and decide.py sets aside again what still waits or was refused."""
    aside, decided = dict(old.get("aside") or {}), old.get("decisions", {})
    sections = [{**section, "fields": [{**field, **aside.pop(field["path"])} if field["path"] in aside and field["path"] not in decided
                                       else field for field in section["fields"]]} for section in old["sections"]]
    return {**old, "sections": sections, "aside": aside}


def merge(new: dict, old: dict, logo=None, words=False) -> dict:
    """What the row of the new read holds, with the earlier one in it. `logo` says whether the earlier logo can still be
    shown or undone: "kept", "same" when the new read found the same one, or None. `words`: the new one is a plain statement
    of the owner, so what it says of a setting takes the place of what an earlier source said."""
    old = _with_all_sides(old)
    it = _Carried(new, old, logo, words)
    sections = {section["id"]: {**section, "fields": [field for field in section["fields"] if field["path"] not in it.repeated]}
                for section in new["sections"]}
    held = {path: hold for path, hold in it.held.items() if path not in it.repeated}
    for section in sections.values():
        for field in section["fields"]:
            if twin := it.namesakes.get(field["path"]):
                field["similar"] = list(dict.fromkeys([*field.get("similar", ()), twin]))
                if it.decided.get(next(path for path, there in it.paths.items() if there == twin), {}).get("state") is None:
                    held.setdefault(field["path"], "same_name")
    for section in old["sections"]:
        there = sections.setdefault(section["id"], {**section, "fields": []})
        by_path = {field["path"]: at for at, field in enumerate(there["fields"])}
        for field in section["fields"]:
            path, at = field["path"], by_path.get(field["path"])
            if it.path(path):
                there["fields"].append(it.field(field))
            elif (at is not None and path != LOGO and not (words and there["fields"][at]["origin"] == "stated") and field.get("proposed") is not None and path not in it.decided
                  and field["status"] != "same"
                  and "invalid" not in (field["status"], there["fields"][at]["status"])):
                both = _disputed(there["fields"][at], {**field, "options": it.options(field["options"]),
                                                       "source_ids": it.sources(field["source_ids"])})
                there["fields"][at] = both
                held = {**held, path: both["hold"]} if both["hold"] else held
        if there["state"] != "ready" and any(field["status"] != "invalid" or field.get("missing_fields") for field in there["fields"]):
            there["state"] = "ready"
    decisions = it.by_path(it.decided, it.decision)
    gone = {int(path[7:]) for path, made in decisions.items() if path.startswith("source:") and made["state"] == "skipped"}
    for field in (field for section in sections.values() for field in section["fields"]):
        # It only went with its source, and now one without that answer says it too.
        if decisions.get(field["path"], {}).get("by") == "source" and not gone.issuperset(field["source_ids"]):
            del decisions[field["path"]]
    order = list(SECTIONS)

    sources = {source["id"]: source for source in new["sources"]}
    about, near = dict(new["about"]), {path: list(places) for path, places in new["near"].items()}
    for source in old["sources"]:
        number = it.numbers[source["id"]]
        theirs = {"given": bool(old.get("fill_in")), **old["about"].get(str(source["id"]), {})}
        twin = sources.get(number)
        if twin is None:
            sources[number], about[str(number)] = {**source, "id": number}, theirs
            continue
        # A call that fails says so of every source that was in it. What was read fully before is still there.
        failed = twin["state"] != "read" and source["state"] == "read" or twin["state"] == "failed" and source["state"] != "failed"
        answered = f"source:{source['id']}" in it.decided
        # A question that was asked stays asked, and one that was put off stays put off.
        sources[number] = {**twin, "ours": source["ours"] if answered else twin["ours"] or source["ours"], "asks": source.get("asks"),
                           **({"state": source["state"], "message": source["message"]} if failed else {})}
        mine = about.get(str(number), {})
        about[str(number)] = {**theirs, **mine, "business": list(dict.fromkeys([*mine.get("business", ()), *theirs.get("business", ())]))}
    for path, places in it.by_path(old.get("near"), lambda places: [
            {**place, "source_id": it.numbers[place["source_id"]]} for place in places]).items():
        near[path] = [*near.get(path, ()), *(place for place in places if place not in near.get(path, ()))]
    return {
        **new, "own": sorted(source["id"] for source in new["sources"]), "sections": sorted(sections.values(), key=lambda section: order.index(section["id"])),
        "sources": [sources[number] for number in sorted(sources)], "about": about, "near": near,
        "clients": sorted({*new.get("clients", ()), *old.get("clients", ())}),
        "decisions": decisions, "said": it.said(), "again": it.by_path(old.get("again"), lambda one: {
            **one, "later": [it.field(field) for field in one["later"]]}), "approved": it.by_path(old.get("approved")), "quotes": it.by_path(old.get("quotes")),
        "problems": it.by_path(old.get("problems")), "held": {**held, **it.by_path(it.old_held)},
        "names": {**{path: name for path, name in it.names.items() if path not in it.repeated}, **it.by_path(it.old_names)},
        "aside": it.by_path(old.get("aside"), lambda one: {**one, "options": it.options(one["options"]),
                                                          "source_ids": it.sources(one["source_ids"])}),
        "confirmed_contract_defaults": old.get("confirmed_contract_defaults", False)}
