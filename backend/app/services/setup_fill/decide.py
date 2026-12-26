"""Save, skip and undo single values of a batch.

A batch has no one-time apply. Each value has its own decision (saved, skipped or undone) in `result_json["decisions"]`,
with what is needed to undo it. A value is saved without a yes only when `_Work._hold` finds nothing against it.

A service or project whose text holds a price, a promise or a client's name is saved without that detail. The detail
becomes a field of its own right after it: `services.offerings[0].default_billing_rate`, `services.offerings[0]
.deliverables[2]`, `experience.past_performance[1].may_name_client`.

Every function gets a row of the signed-in member with path "batch", and commits its own transaction."""
import json
import logging
import re
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func
from sqlmodel import Session, select

from app.core import auth
from app.core.config import get_settings
from app.models import Campaign, ContractTemplate, SetupFill
from app.schemas.company_profile import MAX_FACTS, ExperienceEntry
from app.schemas.offering import OfferingMatchCriteria, OfferingUpdate
from app.schemas.org_settings import TYPED_PRICES
from app.schemas.quote import TablePrice
from app.schemas.setup_fill import (
    SETUP_FORMAT,
    SETUP_VERSION,
    AppliedField,
    AppliedGroup,
    AppliedRow,
    ApplyResult,
    ExperienceDraft,
    NotUndone,
    Option,
    SetupFieldRead,
    SetupSectionRead,
    SourceRead,
)
from app.services import contract_library, file_store, offerings, price_items, settings_store
from app.services.setup_fill import by_itself, carry, combine, diff, earlier, facts, kinds, price_lists, repeats, retention, screen, targets
from app.services.setup_fill.apply import LOGO, RATE, _check_selection, _save
from app.services.setup_fill.apply_rows import apply_row
from app.services.setup_fill.screen import PROJECTS, SERVICES
from app.services.setup_fill.sections import ITEMS, REQUIRED, SECTIONS
from app.services.setup_fill.visible import visible

FACTS_PER_READ = 10  # saved without a yes
NOT_READY = "fill_not_ready"
REFUSED = "You said that this is not about your business, so it was left out."
MOVED = {"code": "fill_moved", "message": "You have added more since, and everything is together now. Reload the page to see it."}
LOG = logging.getLogger(__name__)
CHOOSE = "Select valid fields from this review and edit only your selection."
CHANGED = "This was changed since. Edit it in Settings."
CHANGED_SERVICE = "This was changed since. Edit it in Catalog, under Offerings."
OWN_WORDS = "You already have your own text for this, so nothing was changed."
ASKED_FIRST = "Say first whether the file is about your business. Then this can be saved."
SIGNS = "The name of who signs stays with it, because a signature needs one."
NAMED = "This project names the client in its own text, and that text was changed since. Take the name out in Settings first."
KEPT = "Kept. It is saved together with the rest."
WAITS = "Ready. It is saved when you set your hourly rate."
_PERSON, _COMPANY, _BRIEF = "account.person", "business.identity", "proposal.brief"
_NAME = _PERSON + ".full_name"
_DETAIL = re.compile(r"((?:services\.offerings|experience\.past_performance)\[\d+\])\.([a-z_]+(?:\.[a-z_]+)?)(?:\[(\d+)\])?")
_SOURCE = re.compile(r"source:(\d{1,4})")
_PRICES = ("pricing_table", "default_billing_rate")  # details of a service
_LISTED = {SERVICES, PROJECTS, "contracts.library"}  # sections of items with details
# Never saved without a yes, whatever they say and wherever they come from.
_ALWAYS = {"facts.rules": "rule", "contracts.details": "contract", "contracts.library": "contract",
           "services.commercial": "commitment", "proposal.defaults.pricing_method": "price", RATE: "price",
           kinds.KIND: "unsure", kinds.METHOD: "unsure", kinds.FORMAL: "unsure",
           "services.commercial.default_support_annual_percent": "price",
           "services.commercial.short_bid_budget_max": "price"}
# What setup writes on a service, by the name of each detail.
_COLUMNS = {"name": "name", "description": "description", "target_client_profile": "target_client_profile",
            "win_themes": "win_themes_json", "deliverables": "default_deliverables_json",
            "exclusions": "default_exclusions_json", "pricing_table": "default_pricing_table_json",
            "default_pricing_method": "default_pricing_method", "default_billing_rate": "default_billing_rate",
            "match_criteria": "match_criteria_json", "is_active": "is_active"}
_EMPTY = {"default_pricing_method": "auto", "pricing_table": [], "deliverables": [], "exclusions": [], "win_themes": [],
          "outcomes": [], "tags": [], "may_name_client": False}
_BLANK = {"description": "", "target_client_profile": "", "win_themes": [], "deliverables": [], "exclusions": [], "pricing_table": [],
          "default_pricing_method": "auto", "match_criteria": {"description": "", **dict.fromkeys(("include_signals", "exclude_signals", "example_titles"), [])}}


def business_names(session, organization_id) -> tuple[str, ...]:
    """The names certain to be the business: the workspace's own, and the saved ones unless they are built in."""
    saved, built_in = settings_store.get_org_settings(session, organization_id).identity, settings_store.NEUTRAL_SETTINGS.identity
    names = [auth.organization_name(organization_id),
             *(getattr(saved, key) for key in screen.BUSINESS_NAMES if getattr(saved, key) != getattr(built_in, key))]
    return tuple(dict.fromkeys(name for name in names if name and name.strip()))


def _now():
    return datetime.now(UTC).isoformat()


def _rate_open(settings):
    """Whether a service has to wait for the hourly rate. Nobody asks for one where the prices are typed."""
    return settings.commercial.default_billing_rate is None and settings.estimation.default != TYPED_PRICES


def _same(one, other):
    return isinstance(one, str) and isinstance(other, str) and diff._normalized(one) == diff._normalized(other)


def _live(section, path, settings):
    """The saved value of one settings field."""
    if path == LOGO:
        return settings.identity.logo_light
    values = diff._values(section, settings)
    return values.get(path.removeprefix(section.id + ".")) if isinstance(values, dict) else values


def _columns(row):
    return {name: getattr(row, column) for name, column in _COLUMNS.items()}


def _column_part(detail, value):
    """One detail of a service, in the setup format, from the column that holds it."""
    name, _, leaf = detail.partition(".")
    if leaf:
        return json.loads(value or "{}").get(leaf)
    return json.loads(value or "[]") if _COLUMNS[name].endswith("_json") else value


def _service_value(row, detail):
    return _column_part(detail, getattr(row, _COLUMNS[detail.partition(".")[0]]))


def _empty(detail, value):
    return value in (None, "", [], {}) or value == _EMPTY.get(detail)


def _holds(item, part):
    """Whether an item has a detail in it."""
    now = screen.get(item, part["detail"])
    return part["value"] in (now or ()) if part["entry"] else now == part["value"]


def _without(item, parts):
    for part in parts:
        now = screen.get(item, part["detail"])
        left = [one for one in now or () if one != part["value"]] or None if part["entry"] else None
        item = screen.put(item, part["detail"], left)
    return item


def _part(detail, value, *, entry=False):
    return {"detail": detail, "value": value, "entry": entry}


class _Work:
    """One request on one locked batch. `writes` is a savepoint session in the same transaction."""

    def __init__(self, writes, fill, principal, publication):
        self.writes, self.fill, self.org, self.publication = writes, fill, fill.organization_id, publication
        self.actor = settings_store.actor_of(principal)
        self.person = getattr(principal, "person", None)
        stored = deepcopy(fill.result_json)
        self.sections = [SetupSectionRead.model_validate(item) for item in stored.get("sections", [])]
        self.sources = {item["id"]: SourceRead.model_validate(item) for item in stored.get("sources", [])}
        self.about, self.near = stored.get("about", {}), stored.get("near", {})
        self.own, self.own_only, self.looked = stored.get("own"), False, False
        self.aside = stored.get("aside", {})  # path: a disputed value as it was before a source was answered with no
        # What each source says of an item, and the items that a no to one of their files took out (batch.py).
        self.said, self.again = stored.get("said", {}), stored.get("again", {})
        self.clients = sorted({*stored.get("clients", ()), *(  # whatever is answered: the name of a client stays one
            name for section, field in self.fields() if section.id == PROJECTS and isinstance(field.proposed, dict)
            and isinstance(name := field.proposed.get("client_name"), str) and name)})
        self.decisions = stored.get("decisions", {})
        self.approved = stored.get("approved", {})  # a yes that waits for the hourly rate: {path: status at that time}
        self.quotes = stored.get("quotes", {})  # path of a price table: what a yes put on quotes (settle_quotes)
        self.problems = stored.get("problems", {})  # path: [hold, reason], what the last automatic save left out
        self.confirmed = stored.get("confirmed_contract_defaults", False)
        self.fills = bool(stored.get("fill_in"))  # what was given is saved with no question but those of by_itself.py
        self.given = frozenset(key for key in self.sources if self.fills and self.about.get(str(key), {}).get("given", True))
        self.out = bool(stored.get("out"))  # the person took all of it out: nothing is saved by itself until a yes
        self.waiting = {source.id for source in self.sources.values() if source.asks}  # whose they are is not known
        self.shown = frozenset(self.waiting)  # a person was asked: only their answer says it, not a yes to another file
        # What reading and combining held, and each item's name as read, before this module writes over them.
        self.held = stored.get("held")
        self.names = stored.get("names")
        if self.held is None:
            self.held, self.names = carry.first_look(stored.get("sections", []))
        self.names = {path: name for path, name in self.names.items() if isinstance(name, str)}  # one that is no text names nothing
        self.result = ApplyResult()

    def fields(self):
        return [(section, field) for section in self.sections for field in section.fields]

    def find(self, path):
        return next(((SECTIONS[section.id], field) for section, field in self.fields() if field.path == path), None)

    def state(self, path):
        return self.decisions.get(path, {}).get("state")

    def decide(self, path, state, *, automatic=False, **extra):
        kept = {key: value for key, value in self.decisions.get(path, {}).items() if key in ("undo", "counted")}
        self.decisions[path] = {**kept, **extra, "state": state, "automatic": automatic, "at": _now()}

    def store(self):
        """Put everything back on the row."""
        result = {**self.fill.result_json, "sections": [item.model_dump(mode="json") for item in self.sections],
                  "sources": [item.model_dump(mode="json") for item in self.sources.values()],
                  "decisions": self.decisions, "approved": self.approved, "problems": self.problems, "quotes": self.quotes,
                  "held": self.held, "names": self.names, "aside": self.aside, "waiting": sorted(self.waiting),
                  "said": self.said, "again": self.again, "clients": self.clients,
                  "confirmed_contract_defaults": self.confirmed}
        result.pop("out", None)
        if self.out:
            result["out"] = True
        if result != self.fill.result_json:
            self.fill.result_json = result
            self.fill.updated_at = datetime.now(UTC)

    # ---- what is saved now, and what holds each value ----

    def settings(self):
        return settings_store.get_org_settings(self.writes, self.org)

    def services(self):
        return self.writes.exec(select(Campaign).where(Campaign.organization_id == self.org, Campaign.kind == "offering")
                                .execution_options(populate_existing=True)).all()

    def service(self, key):
        return next((row for row in self.services() if row.offering_key == key), None)

    def refresh(self):
        """Compare every value that is not saved with the workspace as it is now, and work out what holds it."""
        settings = self.settings()
        version = settings_store.current_version(self.writes, self.org)
        services = [row for row in self.services() if not offerings.is_taken_out(row)]
        # Sources that disagree about what was saved already. One that is saved later, by hand, is the answer to that.
        self.disputed = {field.path for _, field in self.fields()
                         if field.options and field.hold == "conflict" and field.status == "same"}
        contracts = self.writes.exec(select(ContractTemplate).where(
            ContractTemplate.organization_id == self.org, ContractTemplate.archived_at.is_(None))).all()
        before = {field.path: field.current for _, field in self.fields()}
        self._compare_all(settings, version, services, contracts)
        self._answered_by_hand(before)
        whose = self._whose(settings)
        self.divide()
        self.waiting = {source.id for source in self.sources.values() if source.id not in whose.no
                        and (not whose.ours(source) or source.id in self.shown - whose.yes)}
        while True:
            if self._settle():
                self._compare_all(settings, version, services, contracts)
            names = self._names(settings, services, whose)
            for section, field in self.fields():
                if self.state(field.path) == "saved":
                    field.hold = None
                elif self.state(field.path) is None:
                    field.hold = self._hold(SECTIONS[section.id], field, settings, whose, names)
            asked = self._asked(whose)
            if asked <= self.waiting:
                break
            self.waiting |= asked
        self._ask_whose()
        self._hold_signer(settings)
        self._ask_for_rate(settings)

    def _answered_by_hand(self, before):
        """A setting that somebody changed since the last look is the answer to the question about it. Only the first look
        of a request sees that: after it, what changed was saved here."""
        first, self.looked = not self.looked, True
        for _, field in self.fields() if first else ():
            path = field.path
            if ("[" not in path and path not in (LOGO, kinds.METHOD) and self.state(path) is None
                    and field.status == "differs" and field.current != before[path]
                    # Only a value that replaced another one since the last look: one typed before the question
                    # was ever asked (nothing was compared yet) is what the question is about, not its answer.
                    and not _empty(path, before[path]) and not _empty(path, field.current)):
                self.decide(path, "skipped", by="value")
            elif ("[" not in path and path not in (LOGO, kinds.METHOD) and self.state(path) is None and field.status == "empty"
                  and before[path] == field.proposed):
                self.decide(path, "skipped", by="value")  # the person emptied it: it does not come back by itself

    def _brought(self, field):
        """Whether this may be saved by itself now: in the chat only what the message brought."""
        return not self.own_only or self.own is None or not set(self.own).isdisjoint(field.source_ids)

    def _compare_all(self, settings, version, services, contracts):
        for section, field in self.fields():
            if self.state(field.path) != "saved" and not _DETAIL.fullmatch(field.path):
                if field.path == kinds.METHOD and (kind := self.find(kinds.KIND)) and kinds.known(kind[1].proposed):
                    field.proposed = kinds.method_of(kind[1].proposed, settings) or field.proposed
                before = field.status
                self._compare(SECTIONS[section.id], field, settings, version, services, contracts)
                if field.path in screen.NAMES_OF_BUSINESS and before == "same" and field.status == "empty" and self.state(field.path) is None:
                    self.decide(field.path, "skipped", by="value")  # a person took it out since: it does not come back by itself
        for _, field in self.fields():
            if self.state(field.path) is None and (match := _DETAIL.fullmatch(field.path)):
                self._compare_detail(field, match)

    def _compare(self, section, field, settings, version, services, contracts):
        if field.status == "invalid" and not field.missing_fields:
            return  # could not be read as it stands. The review says why.
        field.invalid_reason = None
        if section.id in _LISTED:
            item = {key: value for key, value in field.proposed.items() if key != "id"}
            document = {"format": SETUP_FORMAT, "version": SETUP_VERSION, section.step: {section.key: [item]}}
            now = diff.propose(document, [section.id], settings, services, contracts)[0].fields[0]
            field.status, field.current, field.missing_fields = now.status, now.current, now.missing_fields
            field.invalid_reason = now.invalid_reason
        elif section.id in ("facts.facts", "facts.rules"):
            lines = settings.writer.facts if section.id == "facts.facts" else settings.writer.policies
            saved = field.proposed.strip().casefold() in {line.strip().casefold() for line in lines} or (
                section.id == facts.FACTS and self.state(field.path) is None and facts.answered(field.proposed, lines))
            field.status, field.current = ("same", field.proposed) if saved else ("new_item", None)
        elif field.path == LOGO:
            field.current = {"logo_light": settings.identity.logo_light, "version": version}
            field.status = "differs" if settings.identity.logo_light else "empty"
        else:
            now = diff._field(field.path, field.label, field.proposed, _live(section, field.path, settings),
                              _live(section, field.path, settings_store.NEUTRAL_SETTINGS))
            field.current, field.status = now.current, now.status

    def _compare_detail(self, field, match):
        """A single value of a saved item, against what stands there now, unless this read put that there itself."""
        parent, detail = self._item(match[1]), match[2]
        field.status, field.current = "empty", None
        if match[3] is not None or self.state(parent) != "saved":
            return  # one more entry in a list replaces nothing
        undo = self.decisions[parent]["undo"]
        if "key" in undo:
            row = self.service(undo["key"])
            now = row and _service_value(row, detail)
            pair = undo["columns"].get(detail.partition(".")[0])
            ours = pair and _column_part(detail, pair[1])
        else:
            now, ours = ((entry or {}).get(detail) for entry in (self._entry(undo["id"]), undo["entry"]))
        if not _empty(detail, now) and now != ours:
            field.status, field.current = "same" if now == field.proposed else "differs", now

    def _item(self, path):
        """The item that a detail belongs to. A guess that was added to another item is part of that one."""
        while self.state(path) == "saved" and "parent" in (undo := self.decisions[path].get("undo", {})):
            path = undo["parent"]
        return path

    def _whose(self, settings):
        business = list(business_names(self.writes, self.org))
        yes = {int(path[7:]) for path in self.decisions if path.startswith("source:") and self.state(path) == "saved"}
        confirmed = {name for source in yes for name in self.decisions[f"source:{source}"].get("names", ())}
        files = {key for key in yes if key in self.sources and self.sources[key].kind == "file"}
        for path in screen.NAMES_OF_BUSINESS:  # saved by itself, and only because of such a yes
            made, found = self.decisions.get(path, {}), self.find(path)
            if made.get("state") == "saved" and made["automatic"] and found and found[1].source_ids and files.issuperset(found[1].source_ids):
                confirmed.add(made["undo"]["after"])
        confirmed.discard(auth.organization_name(self.org))
        business += confirmed
        told = frozenset()
        if self.fills:  # "Your website" and "Paste anything about your business" say whose they are
            no = self._refused()
            own = {key for key in self.given if self.sources[key].ours and self.sources[key].kind != "file"} - no
            told = frozenset(key for key in own if self.sources[key].kind == "paste")
            for source in sorted(own):
                business += (known := self.about.get(str(source), {}).get("business", ()))
                confirmed.difference_update(known)
            yes |= own
        signer = settings.identity.signature
        people = [getattr(self.person, "display_name", None), getattr(self.person, "email", None),
                  signer and signer.name, signer and signer.email]
        return screen.Whose(
            business=tuple(business), people=tuple(value for value in people if value and value.strip()),
            email=getattr(self.person, "email", None), about=self.about, near=self.near, yes=frozenset(yes), told=told, given=self.given,
            confirmed=frozenset(name for name in confirmed if name),
            no=frozenset(int(path[7:]) for path in self.decisions
                         if path.startswith("source:") and self.state(path) == "skipped"))

    def _names(self, settings, services, whose):
        """Every client counts, also one that a project may name: that yes is for the one project (`_names_in`)."""
        clients = [*self.clients, *(entry.client_name for entry in settings.writer.past_performance)]
        clients += [field.proposed.get("client_name") for section, field in self.fields()
                    if section.id == PROJECTS and isinstance(field.proposed, dict)]
        found = [field.proposed.get("name") for section, field in self.fields()
                 if section.id == SERVICES and isinstance(field.proposed, dict)]
        return screen.Names(ours=(*whose.business, *whose.people), clients=tuple(filter(None, clients)),
                            services=tuple(filter(None, [*found, *(row.name for row in services)])))

    def _names_in(self, section, path, names):
        """The names that count in one item or its detail: a project may name its own client once the owner said so."""
        match = _DETAIL.fullmatch(path)
        if section.id != PROJECTS or not isinstance(self.find(match[1] if match else path)[1].proposed, dict):
            return names
        path = self._item(match[1] if match else path)
        if self.state(path) == "saved" and "id" in self.decisions[path]["undo"]:
            entry = self._entry(self.decisions[path]["undo"]["id"]) or {}
        else:
            made = self.decisions.get(path + ".may_name_client", {})
            yes = made.get("state") == "saved" and any(part["value"] is True for part in made["undo"]["parts"])
            entry = {"may_name_client": yes, "client_name": self.find(path)[1].proposed.get("client_name")}
        return names.allowing(entry.get("client_name")) if entry.get("may_name_client") else names

    def divide(self):
        """A yes to an item is never a yes to its price or a permission, also when nothing was saved or shown before it."""
        settings = self.settings()
        names = self._names(settings, self.services(), self._whose(settings))
        for group in self.sections:
            if group.id in (SERVICES, PROJECTS):
                self._divide(SECTIONS[group.id], group, names)

    def _divide(self, section, group, names):
        """Take each detail that needs a yes of its own out of an item, and put it after the item as a field."""
        result = []
        paths = {field.path for field in group.fields}
        before = set(paths)
        for field in group.fields:
            result.append(field)
            guess = field.origin == "guess"
            if _DETAIL.fullmatch(field.path) or self.state(field.path) or field.path in self.approved:
                continue
            if not guess and field.options and all(isinstance(option.value, dict) for option in field.options):
                result += self._disputed(section, field, paths)
            if field.options or field.status == "invalid" and not field.missing_fields:
                continue
            # A guess, and what would replace a saved service, are shown whole to a person who then says yes to them.
            # Prices and permissions are no part of that yes. A project that is saved already is never replaced.
            again = field.path in self.again  # one question for the whole of it
            shown = guess or again or field.status != "new_item" and not field.missing_fields and self.held.get(field.path) != "same_name"
            if shown and not guess and not again and section.id == PROJECTS:
                continue
            allowed = [(part["detail"], part["value"]) for path, made in self.decisions.items() if made["state"] == "saved"
                       and made.get("undo", {}).get("parent") == field.path for part in made["undo"]["parts"]]
            job = (lambda detail, value, field=field: facts.of_one_job(detail, value) and self._only_jobs(
                self._sayers(field.path, detail, value, screen.listed(SERVICES, detail)) or field.source_ids)) if section.id == SERVICES and not guess else None
            divided = screen.divide(section.id, field.proposed, self._names_in(section, field.path, names), allowed, texts=not shown, job=job)
            field.proposed = divided.item
            owner = field
            if guess and (twin := self._twin(section, field, field.proposed)):
                owner = self.find(twin)[1]  # that is the item the detail is about
            for detail, at, value, _ in divided.held:
                if owner is not field and f"{owner.path}.{detail}" in paths:
                    continue  # asked already, from a source that states it
                result.append(self._part_field(section, field, owner, detail, at, value, paths))
            if owner is not field and divided.held and set(field.proposed) <= {ITEMS[section.id][1]}:
                result.remove(field)  # nothing else is left of the guess
        for path in (one.path for one in result if one.path not in before and one.origin != "guess"):
            if made := self.said.get(_DETAIL.fullmatch(path)[1]):
                made["made"].append(path)
        # Once split, a detail stands after its own item, also when it was taken out of the item later than its neighbors.
        order = {field.path: at for at, field in enumerate(f for f in result if not _DETAIL.fullmatch(f.path))}
        parent = lambda field: (match := _DETAIL.fullmatch(field.path)) and match[1] or field.path  # noqa: E731
        group.fields = sorted(result, key=lambda field: (order[parent(field)], bool(_DETAIL.fullmatch(field.path))))

    def _sayers(self, path, detail, value, entry):
        """The sources that give this detail of an item. None at all when that is not known."""
        form = lambda one: combine._form(detail, one)  # noqa: E731
        return sorted({key for one in self.said.get(path, {}).get("by", ()) for given in [screen.get(one["value"], detail)]
                       if (form(value) in map(form, given or ()) if entry else form(given) == form(value)) for key in one["source_ids"]})

    def _part_field(self, section, field, owner, detail, at, value, paths):
        path = f"{owner.path}.{detail}"
        if at is not None:
            while f"{path}[{at}]" in paths:
                at += 1
            path = f"{path}[{at}]"
        paths.add(path)
        return SetupFieldRead(
            path=path, label=f"{owner.label}: {targets.label(section, detail.rsplit('.', 1)[-1])}", proposed=value,
            status="empty", confidence=field.confidence, origin=field.origin, basis=field.basis,
            source_ids=self._sayers(field.path, detail, value, at is not None) or field.source_ids,
            evidence=value if isinstance(value, str) else field.evidence)

    def _disputed(self, section, field, paths):
        """What sources disagree on inside an item, one question for each detail. The rest of the item is not disputed.
        One side alone is what only some sources of the item give. Of a list, each entry is a detail of its own."""
        sides, entries = {}, {}
        for option in field.options:
            for detail, value in option.value.items():
                if screen.listed(section.id, detail):
                    for one in value:
                        entries.setdefault((detail, one), set()).update(option.source_ids)
                else:
                    sides.setdefault(detail, []).append(option.model_copy(update={"value": value}))
        field.options = []
        if self.held.get(field.path) == "conflict":
            del self.held[field.path]
        return [SetupFieldRead(
            path=f"{field.path}.{detail}", label=f"{field.label}: {targets.label(section, detail.rsplit('.', 1)[-1])}",
            options=options if len(options) > 1 else [],
            proposed=options[0].value, status="empty", confidence=field.confidence, evidence=options[0].evidence,
            source_ids=sorted({key for option in options for key in option.source_ids}),
        ) for detail, options in sides.items()] + [
            self._part_field(section, field, field, detail, 0, one, paths).model_copy(update={"source_ids": sorted(sources)})
            for (detail, one), sources in entries.items()]

    def _asked(self, whose):
        """The sources whose question is open. One company detail that may be another business's opens it for the whole."""
        return {source.id for _, field in self.fields() if self.state(field.path) is None and field.path not in self.approved
                and field.status != "same" and field.path not in self.problems and field.hold == "whose"
                and not field.path.startswith(_PERSON) and not _DETAIL.fullmatch(field.path)  # that waits with its item
                for source in self._of(field) if source.kind != "paste" and source.id not in whose.yes | whose.no}

    def _ask_whose(self):
        """Mark the sources that still have something to say after a yes. A question that was put off stays put off, and
        so does one of which everything was left with "skip all": it can still be answered, but it is no card."""
        open_, left = set(), set()
        for _, field in self.fields():
            made = self.decisions.get(field.path)
            if made is None and field.hold == "whose":
                open_.update(field.source_ids)
            elif made and made["state"] == "skipped" and made.get("because") == "whose" and made.get("by") in ("all", "source"):
                (left if made["by"] == "all" else open_).update(field.source_ids)
            if field.path in self.aside and (made is None or made["state"] == "saved" and made["automatic"]):
                open_.update(set(self.aside[field.path]["source_ids"]) - set(field.source_ids))
        for source in self.sources.values():
            source.asks = None if source.id not in self.waiting & (open_ | left) else source.asks or (
                "now" if source.id in open_ else "later")

    def _hold(self, section, field, settings, whose, names):
        """Why a value is not saved without a yes, or None. The rule and table of 17-08, 5.2."""
        path = field.path
        names = self._names_in(section, path, names)
        if match := _DETAIL.fullmatch(path):
            parent = self.find(match[1])[1]
            if self.state(parent.path) is None and parent.hold == "whose":
                return "whose"
            if (field.origin != "guess" and not set(parent.source_ids) <= set(field.source_ids)
                    and (self._rests_on(self.waiting, field) or not self._is_ours(section, field, whose))):
                return "whose"  # the item is ours, and this comes from another source than the item does
            if field.options:
                return "conflict"
            if field.status in ("same", "differs"):
                return "replaces" if field.status == "differs" else None
            return screen.detail_hit(section.id, match[2], field.proposed, names) or (
                "unsure" if match[1] in self.again or section.id == SERVICES and facts.of_one_job(match[2], field.proposed) and self._of_a_job(field) else None)
        if path == RATE and field.proposed is None:
            return "rate_needed"  # no source gave one: the card asks for it
        if path not in self.approved and (field.status != "same" or path in self.disputed) and self._rests_on(self.waiting, field):
            return "whose"  # nothing of a source is offered before its own question has its yes, also no guess and no choice
        if field.status == "same":
            return "conflict" if path in self.disputed else None
        if self.approved.get(path) == "new_item" and field.status in ("duplicate", "differs"):
            return "replaces"  # it was new when the owner said yes. One of that name was added since.
        if path in self.problems and path not in self.approved:
            hold, field.invalid_reason = self.problems[path]
            return hold
        if path not in self.approved:
            if field.origin == "guess":
                return "guess"
            if field.options:
                return "conflict"
            if not self._is_ours(section, field, whose):
                return "whose"
        if field.status == "invalid":
            return "detail" if field.missing_fields or field.invalid_reason == targets.SIGNER_NEEDED else "not_saved"
        if path not in self.approved:
            if section.id == facts.FACTS and isinstance(field.proposed, str) and facts.about_others(field.proposed, field.evidence, names, self._others(field)):
                # True or not, it is about a client or another firm: a yes to the file is no yes to this.
                return "client_named" if any(screen.mentions(client, field.proposed, names) for client in names.clients) else "unsure"
            if section.id == facts.FACTS and facts.strength(field.proposed) and not (
                    screen.price(field.proposed) and re.search(r"\d", field.proposed)):  # a price waits as one, with a note
                return "commitment"  # the reader, a file, a page or our own look at the text found it: it is the same promise
            if section.id == facts.FACTS and isinstance(field.proposed, str) and self._of_a_job(field) and not facts.about_firm(field.proposed, field.evidence, names):
                return "unsure"  # what an old proposal says of its own job is true for that client only
            if (section.id in ("services.commercial", "contracts.details") or path == "proposal.defaults.pricing_method") and self._of_a_job(field):
                return "unsure"  # and so are its price, its terms and its law
            held = self.held.get(path)
            if held == "same_name" and not self._has_namesake(section, field):
                held = None
            if held not in (None, "whose", "conflict", "guess", "rate_needed", "replaces"):  # these are worked out here
                return held
            if field.status in ("differs", "duplicate") and not self._is_off(section, field):
                return "replaces"
            if always := _ALWAYS.get(path) or _ALWAYS.get(section.id):
                return "commitment" if self._was_given(field) and by_itself.is_question(section, field) else always
            if field.confidence == "low":
                return "unsure"
            why = screen.hit(field.proposed, names) if section.id in screen.SCREENED or path in screen.SCREENED else None
            if section.id == "facts.facts" and screen.contact(field.proposed) and (
                    why is None or why == "client_named" and not any(diff.names_client(name, field.proposed) for name in names.clients)):
                return "unsure"  # "Desk (409) 555-0148" looks like a name, and a phone number is what to look at
            if why:
                return why
            if section.id == _COMPANY and not field.default_accept and self._from_sites(field):
                return "guess"  # the website reader left it unticked: a person must choose it
            if section.id in (SERVICES, PROJECTS) and (why := screen.whole_hit(section.id, field.proposed, names)):
                return why
            if path == LOGO and (not self.fill.attachment or retention.expired(self.fill)):
                field.invalid_reason = retention.EXPIRED
                return "not_saved"
            if any(path == one or one.startswith(section.id) and _same(self.names.get(one), self.names.get(path)) for one in self.again):
                return "unsure"  # a no took it out, and only a yes to it saves it
        if (section.id == SERVICES and _rate_open(settings)
                and field.proposed.get("default_billing_rate") is None):
            return "rate_needed"
        return None

    def _has_namesake(self, section, field):
        """Whether another item of this read still has the same name, or a saved one does."""
        naming, name = ITEMS[section.id][1], self.names.get(field.path)
        return field.status == "duplicate" and not self._is_off(section, field) or any(
            group.id == section.id and other.path != field.path and not _DETAIL.fullmatch(other.path)
            and self.state(other.path) not in ("skipped", "undone") and isinstance(other.proposed, dict)
            and (_same(self.names.get(other.path), name) or _same(other.proposed.get(naming), name))
            for group, other in self.fields())

    def _is_off(self, section, field, columns=None):
        """Whether the saved service of this name is one that a no switched off, and still as this read left it. A yes writes
        all of it anew. One that was changed or switched on since is the person's."""
        row = self.service(field.current["key"]) if section.id == SERVICES and field.status == "duplicate" else None
        now = row and (columns or _columns(row))
        return row is not None and not now["is_active"] and any(
            one["off"] and one["off"]["key"] == row.offering_key and all(now[name] == pair[1] for name, pair in one["off"]["columns"].items()
                                                                         if name != "is_active") for one in self.again.values())

    @staticmethod
    def _rests_on(sources, field):
        """Whether a value has nothing left without these sources. A guess needs each one that it was made from."""
        return bool(sources.intersection(field.source_ids) if field.origin == "guess" else field.source_ids and sources.issuperset(field.source_ids))

    def _was_given(self, field):
        """Whether a source that was given to fill in the setup says it. What only an earlier read had keeps its question."""
        return self.fills and not self._rests_on(self.sources.keys() - self.given, field)

    def _told(self, field):
        """Every source that said something for this place, also a side that was set aside."""
        return {*field.source_ids, *self.aside.get(field.path, {}).get("source_ids", ())}

    def _of(self, field):
        return [self.sources[key] for key in field.source_ids if key in self.sources]

    def _from_sites(self, field):
        return all(source.kind == "url" for source in self._of(field))

    def _typed(self, field):
        """Whether the person typed or pasted every text that says it, also the one of a side that was set aside."""
        told = self._told(field)
        return bool(told) and all(key in self.sources and self.sources[key].kind == "paste" for key in told)

    def _others(self, field):
        """The names in its files and texts that are not known to be ours. A website is full of headings that look like names."""
        return tuple(name for source in self._of(field) if source.kind != "url" for name in self.about.get(str(source.id), {}).get("others", ()))

    def _of_a_job(self, field):
        """Whether only proposals and quotes for one client say it. Of a file that was read before this was kept, its name tells."""
        return self._only_jobs(field.source_ids)

    def _only_jobs(self, numbers):
        told = [self.sources[key] for key in numbers if key in self.sources]
        return bool(told) and all(self.about.get(str(source.id), {}).get("job", source.kind == "file" and facts.named_for_a_job(source.name)) for source in told)

    def _is_ours(self, section, field, whose):
        sources = [source for source in self._of(field) if whose.ours(source)]
        if section.id == _COMPANY:
            return whose.company(field, sources)
        if section.id == _PERSON:
            return whose.signer(field, sources)
        return bool(sources)

    def _hold_signer(self, settings):
        """A signature needs a name. Without a saved one, or one to save with them, the other details wait."""
        found = self.find(_NAME)
        if self.fills and found and self.state(_NAME) is None and found[1].status == "differs":
            for section, field in self.fields():  # another person signs already, and gets nothing of this one
                if section.id == _PERSON and field is not found[1] and self.state(field.path) is None and field.hold is None:
                    field.hold = "whose"
        if settings.identity.signature is not None or found and self.state(_NAME) is None and found[1].hold is None:
            return
        for section, field in self.fields():
            if section.id == _PERSON and self.state(field.path) is None and (field.hold is None or field.hold == "whose" and not found):
                field.hold, field.invalid_reason = field.hold or "detail", targets.SIGNER_NEEDED

    def _ask_for_rate(self, settings):
        """Services that wait for the hourly rate need a card that asks for it, also when no source gave one."""
        waiting = any(section.id == SERVICES and field.hold == "rate_needed" and self.state(field.path) is None
                      for section, field in self.fields())
        found = self.find(RATE)
        if waiting and not found:
            section = SECTIONS["services.commercial"]
            group = next((item for item in self.sections if item.id == section.id), None)
            if group is None:
                group = SetupSectionRead(id=section.id, step=section.step, title=section.title, state="ready")
                self.sections.append(group)
                self.sections.sort(key=lambda item: list(SECTIONS).index(item.id))
            group.state = "ready"
            group.fields.append(SetupFieldRead(path=RATE, label="Default billing rate", status="empty", confidence="low",
                                               hold="rate_needed"))
        elif found and found[1].proposed is None and not waiting and self.state(RATE) is None:
            group = next(item for item in self.sections if item.id == "services.commercial")
            group.fields.remove(found[1])

    # ---- saving ----

    def write(self, items, *, automatic):
        """Save (section, field, value) through the same code as an apply, services before projects. Returns the paths
        that are saved now. Whatever was not is in `self.result` with its reason."""
        saved = set()
        for wanted in (("commercial",), ("offerings",), None):
            chosen = [item for item in items if (item[0].target in wanted if wanted
                                                 else item[0].target not in ("commercial", "offerings"))]
            if chosen:
                saved |= self._write(chosen, automatic)
        return saved

    def _write(self, items, automatic):
        version = settings_store.lock_version(self.writes, self.org)
        self.writes.commit()  # the row stays locked in the outer transaction
        before = self.settings()
        rows = {row.offering_key: _columns(row) for row in self.services()}
        selected, unlinked = {}, {}
        for section, field, value in items:
            if field.path == LOGO:
                unchanged = field.current["logo_light"] == before.identity.logo_light
                field = field.model_copy(update={"current": {**field.current, "version": version if unchanged else -1}})
            elif section.id == SERVICES:
                off = self._is_off(section, field)
                if (off or field.status != "duplicate") and value.get("default_billing_rate") is None:
                    # Said outright, so that no built-in rate is ever used instead.
                    value = {**value, "default_billing_rate": before.commercial.default_billing_rate}
                if off:  # nothing of its old texts stays in it
                    value = {**_BLANK, **{key: part for key, part in value.items() if part is not None},
                             "match_criteria": {**_BLANK["match_criteria"], **(value.get("match_criteria") or {})}}
            elif section.id == PROJECTS and field.status != "duplicate":
                value, unlinked[field.path] = self._known_services(value)
            selected.setdefault(section.target, []).append((section, field, value))
        logo = any(field.path == LOGO for _, field, _ in items)
        result = _save(self.writes, self.org, selected, self.actor, self.fill.attachment if logo else None,
                       self.publication, version if logo else None, batch=True)
        after = self.settings()
        self._report(result)
        answers = {row.path: row for row in (*result.offerings, *result.past_performance, *result.contracts)}
        answers |= {field.path: field for group in result.groups for field in group.fields if field.path not in answers}
        saved = set()
        for section, field, value in items:
            undo = self._undo_of(section, field, value, answers.get(field.path), before, after, rows)
            if undo is None:
                continue
            if section.id == PROJECTS:
                undo["unlinked"] = unlinked[field.path]
            earlier = self.decisions.get(field.path, {})
            if earlier.get("state") == "saved" and "before" in earlier.get("undo", {}):
                undo["before"] = earlier["undo"]["before"]  # what was there before this read, not before the last edit
            alone = automatic and field.path not in self.approved
            self.decide(field.path, "saved", automatic=alone, undo=undo, **({"counted": True} if alone else {}))
            self.approved.pop(field.path, None)
            saved.add(field.path)
            if later := self.again.get(field.path, {}).get("later"):  # its price and its permission have a yes of their own
                group = next(group for group in self.sections if group.id == section.id)
                at = [one.path for one in group.fields].index(field.path) + 1
                group.fields[at:at] = [SetupFieldRead.model_validate(one) for one in later]
                self.again[field.path]["later"] = []
            self._bring_back(field.path, value)
        self._follow_services(rows)
        self._link(saved)
        if LOGO in saved:
            self.drop_logo()
        return saved

    def _undo_of(self, section, field, value, answer, before, after, rows):
        """What undoing one saved value needs, or None when it was not saved."""
        if section.id == _BRIEF:
            return {"after": value}  # kept in the setup draft, which the page writes
        if answer is None:
            return None
        if section.id == SERVICES:
            if answer.status not in ("created", "updated"):
                return None
            mine = answer.status == "created" or self._is_off(section, field, rows.get(answer.key))  # made by this read
            old, new = {} if mine else rows.get(answer.key, {}), _columns(self.service(answer.key))
            return {"key": answer.key, "created": mine,
                    "columns": {name: [old.get(name), new[name]] for name in new if not old or old[name] != new[name]}}
        if section.id == PROJECTS:
            return {"id": answer.key, "entry": self._entry(answer.key)} if answer.status == "created" else None
        if section.id == "contracts.library":
            if answer.status != "created":
                return None
            row = self.writes.exec(select(ContractTemplate).where(
                ContractTemplate.organization_id == self.org, ContractTemplate.archived_at.is_(None),
                func.lower(ContractTemplate.title) == value["title"].strip().lower())).one()
            return {"contract": str(row.id), "version": row.version}
        if answer.status not in ("written", "same"):
            return None
        if section.id in ("facts.facts", "facts.rules"):
            return {"line": value.strip(), "existed": answer.status == "same"}
        return {"before": _live(section, field.path, before), "after": _live(section, field.path, after)}

    def _report(self, result):
        for name in ("groups", "offerings", "past_performance", "contracts"):
            getattr(self.result, name).extend(getattr(result, name))
        self.result.onboarding_answers.update(result.onboarding_answers)

    def _row(self, section, path, status, message, key=None):
        getattr(self.result, "offerings" if section.id == SERVICES else "past_performance").append(
            AppliedRow(path=path, status=status, message=message, key=key))

    def _entry(self, key):
        return next((entry.model_dump(mode="json") for entry in self.settings().writer.past_performance if entry.id == key), None)

    def drop_logo(self):
        retention.discard(self.fill)
        if found := self.find(LOGO):
            found[1].preview = None

    def waited(self):
        """The services that waited for the hourly rate, as the owner last saw them."""
        return {field.path for section, field in self.fields()
                if section.id == SERVICES and field.hold == "rate_needed" and self.state(field.path) is None}

    def automatic(self, only=None):
        """Save everything that is safe, or what is safe of the items in `only`. What was saved can make more safe (a
        name, a rate), so look again after it."""
        if self.out:
            self.refresh()
            return
        self.problems = {path: why for path, why in self.problems.items() if only is not None and path not in only}
        for _ in range(5):
            self.refresh()
            ready = [(SECTIONS[section.id], field, field.proposed) for section, field in self.fields()
                     if self.state(field.path) is None and field.hold is None and field.status != "same" and self._brought(field)
                     and (only is None or field.path in only
                          or (part := _DETAIL.fullmatch(field.path)) and self._item(part[1]) in only)]
            if self.fills and only is None:
                ready += self._by_itself()
            details = [item for item in ready if (match := _DETAIL.fullmatch(item[1].path))
                       and self.state(self._item(match[1])) in (None, "saved")]
            items = self._usable([item for item in ready if not _DETAIL.fullmatch(item[1].path)])
            saved = self._write_each(items)
            for _, field, value in items:
                if self.fills and field.path in saved:
                    field.proposed = value  # a project without its client's name: also when it is put back after an undo
            for section, field, value in details:
                saved |= self.detail(section, field, value, automatic=True)
            if not saved:
                break
        self.refresh()

    def _by_itself(self):
        """What waits for a yes that a read which fills in the setup does not ask for (by_itself.py)."""
        settings = self.settings()
        names = self._names(settings, self.services(), self._whose(settings))
        found = []
        for section, field in self.fields():
            if self.state(field.path) is not None or field.hold is None or field.path in self.problems or not self._was_given(field) or not self._brought(field):
                continue
            match = _DETAIL.fullmatch(field.path)
            if section.id == SERVICES and match and match[2] in _PRICES and self._of_a_job(field):
                continue  # what one client paid is no price of the service
            value = by_itself.value_of(section, field, settings=settings, names=self._names_in(section, field.path, names),
                                       on_site=bool(field.source_ids) and self._from_sites(field), typed=self._typed(field),
                                       detail=match and match[2])
            if value is not None:
                found.append((SECTIONS[section.id], field, value))
        return found

    def _usable(self, items):
        """Leave out what cannot be saved as it stands, each with its reason, so it never refuses its neighbors."""
        settings = self.settings()
        facts = {line.strip().casefold() for line in settings.writer.facts}
        used = sum(1 for path, made in self.decisions.items() if path.startswith("facts.facts[") and made.get("counted"))
        result = []
        for section, field, value in items:
            if section.id == _PERSON:
                continue
            if section.id == "facts.facts" and value.strip().casefold() not in facts:
                if len(facts) >= MAX_FACTS:
                    self.problems[field.path] = ["not_saved", f"You can keep {MAX_FACTS} business facts, and they are all used."]
                    continue
                if used >= FACTS_PER_READ:
                    self.problems[field.path] = ["unsure", f"We save up to {FACTS_PER_READ} facts at once. Add this one too?"]
                    continue
            if field.path != LOGO and (reason := self._refusal(section, field.path, value, settings)):
                self.problems[field.path] = ["not_saved", reason]
                continue
            if section.id == "facts.facts":
                used += value.strip().casefold() not in facts
                facts.add(value.strip().casefold())
            result.append((section, field, value))
        return result + self._usable_signer([item for item in items if item[0].id == _PERSON], settings)

    def _usable_signer(self, items, settings):
        """One unit, because a signature needs a name. A detail that is wrong on its own is left out."""
        named = [item for item in items if item[1].path == _NAME]
        result = []
        for section, field, value in named + [item for item in items if item not in named]:
            leaf = field.path.removeprefix(_PERSON + ".")
            together = {"full_name": named[0][2], leaf: value} if named else {leaf: value}
            if reason := self._refusal(section, None, together, settings):
                self.problems[field.path] = ["not_saved", reason]
                if field.path == _NAME and settings.identity.signature is None:
                    return []
                if field.path == _NAME:
                    named = []
                continue
            result.append((section, field, value))
        return result

    @staticmethod
    def _refusal(section, path, value, settings):
        if section.id == _BRIEF:
            return None if isinstance(value, str) and value.strip() else "The brief is empty."
        if section.id == PROJECTS and isinstance(value, dict):
            value = {key: part for key, part in value.items() if key != "id"}  # given by the review, not a detail
        if path is not None:
            value = [value] if path.startswith(section.id + "[") else value if path == section.id \
                else {path.removeprefix(section.id + "."): value}
        document = {"format": SETUP_FORMAT, "version": SETUP_VERSION, section.step: {section.key: value}}
        issues = targets.validate_against(document, settings).get(section.id)
        return targets.together(issues.problems or ["A detail is missing."]) if issues else None

    def _write_each(self, items):
        """Save together. If that refuses a group, save it again one unit at a time and hold only what fails."""
        saved = self.write(items, automatic=True) if items else set()
        left = [item for item in items if item[1].path not in saved]
        units = {}
        for item in left:
            units.setdefault(_PERSON if item[0].id == _PERSON else item[1].path, []).append(item)
        for unit in units.values():
            done = self.write(unit, automatic=True) if len(items) > len(unit) else set()
            saved |= done
            for _, field, _ in unit:
                if field.path not in done:
                    self.problems[field.path] = ["not_saved", self._last_message(field.path)]
        return saved

    def _last_message(self, path):
        rows = [*(field for group in self.result.groups for field in group.fields), *self.result.offerings,
                *self.result.past_performance, *self.result.contracts]
        return next((row.message for row in reversed(rows) if row.path == path), "This could not be saved.")

    # ---- projects and the services they name ----

    def _known_services(self, value):
        """The project without service names that stand for two services, and the names that are not saved yet."""
        names = [diff._normalized(name) for path, name in self.names.items() if path.startswith(SERVICES) and name
                 and (found := self.find(path)) and found[1].origin != "guess"]
        clear = [name for name in value.get("offerings") or () if names.count(diff._normalized(name)) < 2]
        saved = {text.casefold() for row in self.services() if row.is_active for text in (row.name, row.offering_key) if text}
        return {**value, "offerings": clear}, [name for name in clear if name.casefold() not in saved]

    def _link(self, saved):
        """Give a project of this read the service it names, once that service is saved."""
        for path in sorted(saved):
            if not path.startswith(SERVICES):
                continue
            key = self.decisions[path]["undo"]["key"]
            names = {diff._normalized(name) for name in (self.names.get(path), self.service(key).name) if name}
            for other, made in self.decisions.items():
                undo = made.get("undo", {})
                wanted = [name for name in undo.get("unlinked", ()) if diff._normalized(name) in names]
                if made["state"] != "saved" or not wanted:
                    continue
                undo["unlinked"] = [name for name in undo["unlinked"] if name not in wanted]
                self._change_entry(other, lambda entry: {**entry, "offerings": list(dict.fromkeys([*entry["offerings"], key]))},
                                   strict=False)

    def _change_entry(self, path, change, *, strict=True):
        """Change one saved project. With `strict`, only if it is still as this read saved it."""
        undo = self.decisions[path]["undo"]
        done = []

        def update(writer):
            entries = writer.model_dump(mode="json")["past_performance"]
            for at, entry in enumerate(entries):
                if entry["id"] == undo["id"] and (not strict or entry == undo["entry"]):
                    done.append(entry == undo["entry"])
                    changed = change(entry)
                    entries[at:at + 1] = [] if changed is None else [ExperienceEntry.model_validate(changed).model_dump(mode="json")]
                    return {"past_performance": entries}
            return {}

        settings_store.merge_group(self.writes, self.org, "writer", update, actor=self.actor)
        if done and done[0] and (entry := self._entry(undo["id"])):
            undo["entry"] = entry  # still ours. An edit made by hand stays an edit.
        return bool(done)

    def _follow_services(self, rows):
        """Our own later change to a service is not a change by someone else: earlier decisions on it learn of it."""
        now = {row.offering_key: _columns(row) for row in self.services()}
        for made in self.decisions.values():
            undo = made.get("undo", {})
            if made["state"] != "saved" or undo.get("key") not in rows or undo["key"] not in now:
                continue
            for name, pair in undo["columns"].items():
                if rows[undo["key"]][name] == pair[1]:
                    pair[1] = now[undo["key"]][name]

    # ---- one detail of an item ----

    def detail(self, section, field, value, *, automatic=False):
        """Save a detail that was taken out of its item. Returns its path in a set when it is saved or kept."""
        match = _DETAIL.fullmatch(field.path)
        return self.add_parts(section, field.path, self._item(match[1]), [_part(match[2], value, entry=match[3] is not None)],
                              automatic=automatic)

    def add_parts(self, section, path, parent, parts, *, automatic=False):
        """Add details to an item: to the saved one, or to the one that still waits and is saved with them later."""
        target = self.find(parent)[1]
        if self.state(parent) != "saved":
            self._row(section, path, "updated", KEPT)
        elif section.id == SERVICES:
            if not self._add_to_service(path, parent, parts):
                return set()
        else:
            entry = self._entry(self.decisions[parent]["undo"]["id"])
            if entry is None:
                self._row(section, path, "refused", CHANGED)
                return set()
            for part in parts:
                part["before"] = None if part["entry"] else entry[part["detail"]]

            def change(entry):
                for part in parts:
                    value = part["value"]
                    if part["entry"]:
                        value = list(dict.fromkeys([*entry[part["detail"]], value]))
                    entry = {**entry, part["detail"]: value}
                return entry

            try:
                self._change_entry(parent, change, strict=False)
            except ValueError as exc:
                self._row(section, path, "refused", self._sentence(exc, section))
                return set()
            self._row(section, path, "updated", "Saved.", self.decisions[parent]["undo"]["id"])
        for part in parts:  # also when it is saved: after an undo the item comes back with it
            value = part["value"]
            if part["entry"]:
                value = list(dict.fromkeys([*(screen.get(target.proposed, part["detail"]) or ()), value]))
            target.proposed = screen.put(target.proposed, part["detail"], value)
        self.decide(path, "saved", automatic=automatic, undo={"parent": parent, "parts": parts})
        return {path}

    @staticmethod
    def _sentence(exc, section):
        errors = exc.errors(include_input=False, include_url=False) if hasattr(exc, "errors") else []
        return targets.together([targets.plain(error, section) for error in errors], 300) or "This could not be saved."

    def _add_to_service(self, path, parent, parts):
        section = SECTIONS[SERVICES]
        settings_store.lock_version(self.writes, self.org)
        self.writes.commit()
        row = self.service(self.decisions[parent]["undo"]["key"])
        if row is None:
            self._row(section, path, "refused", CHANGED_SERVICE)
            return False
        rows = {row.offering_key: _columns(row)}
        draft = {"name": row.name}
        for part in parts:
            now = _service_value(row, part["detail"])
            part["before"] = None if part["entry"] else now
            value = list(dict.fromkeys([*(now or ()), part["value"]])) if part["entry"] else part["value"]
            draft = screen.put(draft, part["detail"], value)
        active = row.is_active
        field = self.find(parent)[1].model_copy(update={"status": "duplicate", "current": self._snapshot(row)})
        answer = apply_row(self.writes, self.org, SERVICES, field, draft, self.actor, reactivate=active)
        self._row(section, path, answer["status"], answer["message"], answer.get("key"))
        if answer["status"] != "updated":
            return False
        self._follow_services(rows)
        return True

    @staticmethod
    def _snapshot(row):
        return {"key": row.offering_key, "name": row.name, "id": str(row.id), "updated_at": row.updated_at.isoformat()}

    # ---- prices on quotes ----

    def _with_changed_prices(self, paths, edits, quotes):
        """The edits with the price tables as the person changed them on the question."""
        for path, prices in quotes.items():
            match = _DETAIL.fullmatch(path)
            if path not in paths or not match or match[2] != "pricing_table" or not self.find(path):
                raise HTTPException(422, CHOOSE)
            table = edits.get(path, self.find(path)[1].proposed)
            service = str((self.find(match[1])[1].proposed or {}).get("name") or price_lists.NO_NAME)
            if not isinstance(table, list) or not {one.name.casefold() for one in prices} <= {
                    one.name.casefold() for one in price_items.offered(table, service)[0]}:
                raise HTTPException(422, CHOOSE)
            if (now := price_items.agreed(table, prices, service)) != table:
                edits = {**edits, path: now}
        return edits

    def _answer_quotes(self, quotes):
        """A table that is saved anew without an answer has none any more (`decide`), and then the service asks."""
        for path, prices in quotes.items():
            if self.state(path) == "saved":
                self.decisions[path]["quote"] = [one.model_dump() for one in prices]

    def settle_quotes(self):
        """Price items follow the answers: they come with the service of a price that got a yes, which can be saved later
        than the price, and go when the price is undone."""
        for path in dict.fromkeys([*self.quotes, *(path for path, made in self.decisions.items() if "quote" in made)]):
            made, there = self.decisions.get(path, {}), self.quotes.get(path)
            wanted = made.get("quote") if made.get("state") == "saved" else None
            parent = self.decisions.get(made.get("undo", {}).get("parent"), {}) if wanted is not None else {}
            key = parent["undo"].get("key") if parent.get("state") == "saved" else None
            if there and (key is None or (there["key"], there["prices"]) != (key, wanted)):
                if row := self.service(there["key"]):
                    price_items.take_back(self.writes, row, there["made"])
                del self.quotes[path]
                there = None
            if key and not there and (row := self.service(key)):
                prices = [TablePrice.model_validate(one) for one in wanted]
                done = price_items.put(self.writes, row, prices) if prices else price_items.refuse(self.writes, row)
                self.quotes[path] = {"key": key, "prices": wanted, "made": done}
        self.writes.commit()

    # ---- a yes ----

    def with_method(self, paths):
        """What is skipped or undone with the kind of work: its planning method is no question of its own."""
        alone = kinds.KIND in paths and kinds.METHOD not in paths and self.find(kinds.METHOD)
        return [*paths, kinds.METHOD] if alone else paths

    def accept(self, paths, edits):
        """Paths in the order given. Everything is checked before anything is written, because a person reads the answer."""
        kind = self.find(kinds.KIND)
        try:
            paths, edits = kinds.with_method(paths, edits, kind and kind[1].proposed, self.settings())
        except kinds.NotOffered as exc:
            raise HTTPException(422, str(exc)) from None
        for path in [path for path in paths if _SOURCE.fullmatch(path)]:
            self.trust(path)
        items, details, changes = [], [], []
        for path in dict.fromkeys([*paths, *self._prices_with(paths)]):
            if _SOURCE.fullmatch(path):
                continue
            section, field, value = self._chosen(path, edits)
            if path not in edits and self.state(path) is None and path not in self.approved and self._rests_on(self.waiting, field):
                raise HTTPException(422, ASKED_FIRST)
            if self.state(path) == "saved":
                if path in edits:
                    changes.append((section, field, value))
            elif match := _DETAIL.fullmatch(path):
                parent = self._item(match[1])
                if self.state(parent) in ("skipped", "undone") and parent not in paths:
                    raise HTTPException(422, f"Add {self.find(parent)[1].label} first. This is a part of it.")
                details.append((section, field, value))
            elif twin := self._twin(section, field, value):
                details.append((section, field, value, twin))
            else:
                items.append((section, self._as_new(section, field, value, edits), value))
        settings = self.settings()
        selected = {}
        for item in items:
            selected.setdefault(item[0].target, []).append(item)
        _check_selection(settings, selected)
        if (settings.identity.signature is None and any(section.id == _PERSON for section, _, _ in items)
                and not any(field.path == _NAME for _, field, _ in items)):
            raise HTTPException(422, targets.SIGNER_NEEDED)
        first = [item for item in items if item[0].target == "commercial"]
        saved = self.write(first, automatic=False)
        rate_open = _rate_open(self.settings())
        rest = []
        for section, field, value in (item for item in items if item not in first):
            if (section.id == SERVICES and rate_open and (field.status != "duplicate" or self._is_off(section, field))
                    and value.get("default_billing_rate") is None):
                self.approved[field.path] = field.status
                self._row(section, field.path, "needs_rate", WAITS)
                self.find(field.path)[1].proposed = value
                self.decisions.pop(field.path, None)
                self._bring_back(field.path, value)
            else:
                rest.append((section, field, value))
        saved |= self.write(rest, automatic=False)
        for _, field, value in items:
            if field.path in saved:
                self.find(field.path)[1].proposed = value
        # After the items: a detail that is accepted together with its item goes into the saved one.
        for section, field, value, *twin in details:
            if twin:
                self._add_guess(section, field, value, twin[0])
            else:
                self.detail(section, field, value)
        for change in changes:
            self.change(*change)
        self._confirm_contract()

    def _add_guess(self, section, field, value, twin):
        """Add what a guess says to the item it is about, but only where that has nothing."""
        known = dict(self.find(twin)[1].proposed)
        if self.state(twin) == "saved":
            undo = self.decisions[twin]["undo"]
            row = self.service(undo["key"]) if "key" in undo else None
            now = {key: _service_value(row, key) if key != "match_criteria" else json.loads(row.match_criteria_json or "{}")
                   for key in value if key in _COLUMNS} if row else self._entry(undo.get("id")) or {}
            known |= {key: part for key, part in now.items() if not _empty(key, part)}
        parts = [_part(key, part) for key, part in value.items()
                 if key not in (ITEMS[section.id][1], "id", "offerings") and _empty(key, known.get(key))]
        if parts:
            self.add_parts(section, field.path, twin, parts)
        else:
            self._row(section, field.path, "skipped", OWN_WORDS)
            self.decide(field.path, "skipped", by="value")

    def _chosen(self, path, edits):
        found = self.find(path)
        # No source gave it, and a card asks for it. The planning method comes with the kind of work.
        if not found and path in (RATE, _NAME, kinds.METHOD) and path in edits:
            settings = self.settings()
            section = SECTIONS[path.rsplit(".", 1)[0]]
            group = next((item for item in self.sections if item.id == section.id), None)
            if group is None:
                group = SetupSectionRead(id=section.id, step=section.step, title=section.title, state="ready")
                self.sections.append(group)
            label = {RATE: "Default billing rate", _NAME: "Name"}.get(path, "Bidding methodology")
            field = SetupFieldRead(path=path, label=label, status="empty", confidence="low", current=_live(section, path, settings))
            group.fields.append(field)
            found = section, field
        if found and path == kinds.KIND and path in edits and found[1].status == "invalid":
            # We do not have what the source says, and we have what the person chose instead.
            found[1].status, found[1].invalid_reason = "empty", None
            found[1].current = _live(found[0], path, self.settings())
        if not found or found[1].status == "invalid" and not found[1].missing_fields:
            raise HTTPException(422, CHOOSE)
        section, field = found
        if path == LOGO:
            if path in edits:
                raise HTTPException(422, "Choose the reviewed logo or leave it out.")
            if self.state(path) != "saved" and (retention.expired(self.fill) or not self.fill.attachment
                                                or self.fill.attachment_type != "image/png"):
                raise HTTPException(409, retention.EXPIRED)
        value = edits.get(path, field.proposed)
        if match := _DETAIL.fullmatch(path):
            if value is None or match[3] is not None and not (isinstance(value, str) and value.strip()):
                raise HTTPException(422, f"Enter a value for {field.label}.")
            if path in edits and (reason := self._refused_part(section, match, value)):
                raise HTTPException(422, reason)
        if value is None:
            raise HTTPException(422, "Enter your hourly rate." if path == RATE else f"Enter a value for {field.label}.")
        if isinstance(field.proposed, dict) and (section.id in _LISTED) and not isinstance(value, dict) and not _DETAIL.fullmatch(path):
            raise HTTPException(422, CHOOSE)
        if section.id in ("facts.facts", "facts.rules") and not (isinstance(value, str) and value.strip()):
            raise HTTPException(422, f"Enter a value for {field.label}.")
        if field.options and self.state(path) != "saved" and path not in edits:
            raise HTTPException(422, f"Choose which value is right for {field.label}.")
        return section, field, value

    def _refused_part(self, section, match, value):
        """Why an edited detail cannot be used, looked at in an item that has all it needs."""
        whole = self.find(match[1])[1].proposed or {}
        item = {key: whole.get(key) or "Text" for key in REQUIRED[section.id]} | {
            key: whole[key] for key in ("client_name",) if whole.get(key)}
        item = screen.put(item, match[2], [value] if match[3] is not None else value)
        return self._refusal(section, None, [item], self.settings())

    def _as_new(self, section, field, value, edits):
        """A second service with a name of its own is a new one. It never writes over the first."""
        if section.id != SERVICES:
            return field
        renamed = field.path in edits and not _same(value.get("name"), (field.current or {}).get("name") or self.names.get(field.path))
        if (self.held.get(field.path) == "same_name" and self.state(field.path) != "undone"
                and self._has_namesake(section, field)):
            if _same(value.get("name"), self.names.get(field.path)):
                raise HTTPException(422, f"Give {field.label} a name of its own. Another service already has this one.")
            renamed = True
        if field.status == "duplicate" and renamed:
            return field.model_copy(update={"status": "new_item", "current": None})
        return field

    def _twin(self, section, field, value):
        """The stated item a guess adds details to: the same name, in this read, not removed."""
        if section.id not in (SERVICES, PROJECTS) or field.origin != "guess":
            return None
        naming = ITEMS[section.id][1]
        return next((other.path for group, other in self.fields() if group.id == section.id and other.origin != "guess"
                     and not _DETAIL.fullmatch(other.path) and self.state(other.path) in (None, "saved")
                     and isinstance(other.proposed, dict) and _same(other.proposed.get(naming), value.get(naming))), None)

    def trust(self, path):
        """Yes, this source is about the business. The names it gives as the business's own are then known ones."""
        source = self.sources.get(int(path[7:]))
        if source is None:
            raise HTTPException(422, CHOOSE)
        # Of two that it gives for one place, only the owner knows which is theirs. The one they choose is saved.
        disputed = [side["value"] for _, field in self.fields() if field.path in screen.NAMES_OF_BUSINESS for side in (
            self.aside[field.path]["options"] if field.path in self.aside else [side.model_dump() for side in field.options])]
        names = [name for name in self.about.get(str(source.id), {}).get("business", [])
                 if not any(isinstance(side, str) and (screen._is(name, side) or diff.same_but_for_the_form(name, side)) for side in disputed)]
        self.decide(path, "saved", names=names)
        source.ours, source.message = True, None if source.message == REFUSED else source.message
        self.waiting.discard(source.id)
        self._ask_again(source.id)
        self._settle()
        self._ask_anew(source.id)
        gone = self._refused()
        for _, field in self.fields():
            made = self.decisions.get(field.path, {})
            # Left out only because the source was unclear. What was skipped by itself stays out.
            if source.id in self._told(field) and made.get("state") == "skipped" and (
                    made.get("by") == "source" or self._put_off(field.path)) and not (
                    field.origin == "guess" and self._rests_on(gone, field)):
                del self.decisions[field.path]
                self._bring_back(field.path, field.proposed)

    def _ask_anew(self, source):
        """After a no to one of its files an item is taken out whole, if no person said yes to it, and is one question with
        what the other files say. Later answers to its files word that question again, and never save it (17-23, T8)."""
        settings, gone, services = self.settings(), self._refused(), self.services()
        whose = self._whose(settings)
        ours = {one.id for one in self.sources.values() if one.id not in self.waiting and whose.ours(one)}
        for group in (group for group in self.sections if group.id in (SERVICES, PROJECTS)):
            naming, items = ITEMS[group.id][1], [  # without what could not be read, which is not saved
                (one, self.said.get(one.path) or self._said_before(group, one)) for one in group.fields if one.origin != "guess"
                and not _DETAIL.fullmatch(one.path) and (one.status != "invalid" or one.missing_fields or one.path in self.again)]
            named = [self.names.get(field.path) for field, said in items if source in said["whole"]["source_ids"]]
            for field, said in items:
                path, made, told = field.path, self.decisions.get(field.path, {}), said["whole"]["source_ids"]
                if not (source in told or any(_same(self.names.get(path), name) for name in named)) or not (
                        source in gone or path in self.again or made.get("by") == "source"):
                    continue  # one of the same name is taken out too, so that the order of the answers makes no difference
                self.said[path] = said
                own = [one for one in group.fields if one.path in said["made"]]
                if made.get("state") == "saved":
                    for one in own:  # one that is not known to be said by another file goes with this one
                        if source in gone and len(one.source_ids) > 1 and source in one.source_ids and not one.options:
                            _, detail, at = _DETAIL.fullmatch(one.path).groups()
                            one.source_ids = self._sayers(path, detail, one.proposed, at is not None) or [source]
                    if not made["automatic"] or not self._take_out([path]):  # it is the person's, and gets nothing more by itself
                        self.again.setdefault(path, {"off": None, "later": []})
                        continue
                by_hand = made if made.get("by") == "value" or made.get("state") == "undone" else None
                off = made["undo"] if made.get("undo", {}).get("created") else self.again.get(path, {}).get("off")
                for other, one in list(self.decisions.items()):
                    if other in (path, *said["made"]) or not by_hand and (one.get("undo", {}).get("parent") == path or (
                            one.get("by") == "item" and other.startswith(path + "."))):
                        del self.decisions[other]
                for kept in (self.approved, self.problems, self.aside):
                    kept.pop(path, None)
                group.fields = [one for one in group.fields if one not in own]
                left = [key for key in told if key not in gone] or self._priced_by(field, gone)
                now = said["whole"]
                if left and (said["by"] or left != told):
                    name = {naming: self.names.get(path) or now["value"].get(naming)}
                    by = [{**one, "source_ids": keys} for one in said["by"] if (keys := [key for key in one["source_ids"] if key in left])]
                    now = combine.again(group.id, by or [{"value": name, "source_ids": left, "evidence": None, "confidence": "low"}], ours, sorted(
                        {one["value"]["client_name"] for one in (now, *said["by"]) if one["value"].get("client_name")})).model_dump(mode="json")
                item = {name: part for name, part in now["value"].items() if name != "id"}
                document = {"format": SETUP_FORMAT, "version": SETUP_VERSION, group.step: {SECTIONS[group.id].key: [item]}}
                read = diff.propose(document, [group.id], settings_store.NEUTRAL_SETTINGS)[0].fields[0]
                same = {"id": field.proposed["id"]} if "id" in field.proposed else {}
                field.proposed, field.status, field.missing_fields = {**read.proposed, **same}, read.status, read.missing_fields
                field.invalid_reason, field.evidence, field.confidence = read.invalid_reason, now["evidence"], now["confidence"]
                field.source_ids, field.options = now["source_ids"], [Option.model_validate(one) for one in now.get("options", ())]
                self.again[path] = {"off": off, "later": []}
                alone, there = group.model_copy(update={"fields": [field]}), {one.path for one in group.fields}
                self._divide(SECTIONS[group.id], alone, self._names(settings, services, whose))
                self.again[path]["later"] = [one.model_dump(mode="json") for one in alone.fields[1:] if one.path not in there]
                if by_hand:
                    self.decisions[path] = by_hand
                elif not left:
                    self._skip(field, "whose", "source")
                    field.hold = "whose"

    def _said_before(self, group, field):
        """What is known of an item that has no record of what each source says: that of a single source."""
        was = {**field.model_dump(mode="json", include={"proposed", "source_ids", "evidence", "confidence", "options"}), **self.aside.get(field.path, {})}
        parts = [one for one in group.fields if one.path.startswith(field.path + ".") and one.origin != "guess"]
        own, value = [one for one in parts if one.source_ids == field.source_ids and not one.options], was.pop("proposed")
        for one in own:
            _, detail, at = _DETAIL.fullmatch(one.path).groups()
            value = screen.put(value, detail, one.proposed if at is None else [*(screen.get(value, detail) or ()), one.proposed])
        whole = {**was, "value": value, "source_ids": sorted({key for one in (field, *parts) for key in self._told(one)})}
        return {"by": [whole] * (len(whole["source_ids"]) == 1), "whole": whole, "made": [one.path for one in own]}

    def _ask_again(self, source):
        """What was saved without a yes while this source, which says something else, still waited. Now it is a question."""
        paths = [path for path, before in self.aside.items() if self.state(path) == "saved" and self.decisions[path]["automatic"]
                 and any(source in side["source_ids"] for side in before["options"])]
        if any(path.startswith(_PERSON) for path in paths):  # one signature
            paths = list(dict.fromkeys([*paths, *(path for path, made in self.decisions.items() if path.startswith(_PERSON)
                                                  and made["state"] == "saved" and made["automatic"])]))
        for path in self._take_out(paths):
            del self.decisions[path]
            self._bring_back(path, self.find(path)[1].proposed)

    def _take_out(self, paths):
        """Undo these and no others. Those that were changed since stay."""
        self.undo(paths, alone=True)
        return [path for path in paths if self.state(path) == "undone"]

    def _confirm_contract(self):
        """An unchanged contract default that was accepted marks the contracts step done."""
        self.confirmed = any(made["state"] == "saved" and path.startswith("contracts.details.")
                             and path != "contracts.details.project_manager"
                             and made["undo"]["before"] == made["undo"]["after"] for path, made in self.decisions.items())

    def change(self, section, field, value):
        """Edit a value this read saved, if nobody changed it since."""
        undo = self.decisions[field.path]["undo"]
        if match := _DETAIL.fullmatch(field.path):
            withdrawn = match[2] == "may_name_client" and value is False
            if refused := self._undo_permission(field.path) if withdrawn else self.undo_one(field.path):
                self._row(section, field.path, "refused", refused)
            elif withdrawn:
                self.decide(field.path, "undone")
                self._row(section, field.path, "updated", "Saved.")
            elif self.detail(section, field, value):
                field.proposed = value
            else:
                self.detail(section, field, undo["parts"][0]["value"])  # the new one was refused: put the old one back
            return
        if section.id == "contracts.library" or "parent" in undo:
            raise HTTPException(422, "This is saved. Edit it in Settings.")
        if section.id == SERVICES and (reason := self._refusal(section, field.path, value, self.settings())):
            self._row(section, field.path, "refused", reason)
            return
        if section.id == PROJECTS:
            try:
                draft = ExperienceDraft.model_validate({key: part for key, part in value.items() if key not in ("id", "offerings")})
                edit = draft.model_dump(mode="json", exclude_none=True)
                done = self._change_entry(field.path, lambda entry: {**entry, **edit})
            except ValueError as exc:
                self._row(section, field.path, "refused", self._sentence(exc, section))
                return
            self._row(section, field.path, "updated" if done else "refused", "Saved." if done else CHANGED, undo["id"])
        elif section.id in ("facts.facts", "facts.rules"):
            done = self._change_line(section, undo["line"], value.strip())
            if done:
                undo.update(line=value.strip(), existed=False)
            self.result.groups.append(AppliedGroup(group="writer", status="written" if done else "refused", fields=[
                AppliedField(path=field.path, status="written" if done else "changed_since_review",
                             message="Saved." if done else CHANGED)]))
        else:
            if section.id == SERVICES:
                row = self.service(undo["key"])
                if row is None or any(_columns(row)[name] != pair[1] for name, pair in undo["columns"].items()):
                    self._row(section, field.path, "refused", CHANGED_SERVICE)
                    return
                before = undo
                field_now = field.model_copy(update={"status": "duplicate", "current": self._snapshot(row)})
                if self.write([(section, field_now, value)], automatic=False):
                    self._as_one(self.decisions[field.path]["undo"], before)
                    field.proposed = value
                return
            current = undo["after"] if section.id != _BRIEF else None
            done = self.write([(section, field.model_copy(update={"current": current}), value)], automatic=False)
        if done:
            field.proposed = value

    @staticmethod
    def _as_one(now, before):
        """One undo takes back the save of a service and what this read did to it after that."""
        now["created"] = before["created"]
        now["columns"] = {**now["columns"], **{name: [pair[0], now["columns"].get(name, pair)[1]]
                                               for name, pair in before["columns"].items()}}

    def _change_line(self, section, line, new):
        """Replace a saved fact or rule, or remove it with None. False when it is no longer there as saved."""
        done = []

        def update(writer):
            lines = list(getattr(writer, section.card))
            if line not in lines:
                return {}
            at = lines.index(line)
            done.append(True)
            lines[at:at + 1] = [] if new is None else [new]
            return {section.card: lines}

        try:
            settings_store.merge_group(self.writes, self.org, "writer", update, actor=self.actor)
        except ValueError:
            return False
        return bool(done)

    # ---- no, and undo ----

    def put_off(self, paths):
        for source in self.sources.values():
            if source.asks and (paths is None or f"source:{source.id}" in paths):
                source.asks = "later"

    def skip(self, paths, by="value"):
        for path in dict.fromkeys(paths):
            if _SOURCE.fullmatch(path):
                source = int(path[7:])
                if source not in self.sources:
                    raise HTTPException(422, CHOOSE)
                self.decide(path, "skipped")
                self.sources[source].ours = False
                self.waiting.discard(source)
                self._ask_anew(source)
                self._settle()  # the side of another file is there again
                gone = self._refused()
                for _, field in self.fields():
                    if (source in field.source_ids and (self.state(field.path) is None or self._put_off(field.path)) and self._rests_on(gone, field)
                            and not self._priced_by(field, gone)):
                        self._skip(field, "whose", "source")
                        field.hold = "whose"  # the no to the source is its answer, whatever else was to ask
                self._take_back(source, gone)
                self._settle()
                continue
            found = self.find(path)
            if not found:
                raise HTTPException(422, CHOOSE)
            if self._skip(found[1], found[1].hold, by) and found[0].id in (SERVICES, PROJECTS) and not _DETAIL.fullmatch(path):
                self._take_along(path, "skipped")

    def _refused(self):
        return {int(key[7:]) for key in self.decisions if key.startswith("source:") and self.state(key) == "skipped"}

    def _take_back(self, source, gone):
        """What was saved without a yes, only because this source seemed to be about the business. A yes of a person stays,
        and so does what was changed since."""
        whose = self._whose(self.settings())
        paths = [field.path for section, field in self.fields() if source in field.source_ids and self.state(field.path) == "saved"
                 and self.decisions[field.path]["automatic"] and not self._is_ours(SECTIONS[section.id], field, whose)
                 and (section.id not in (SERVICES, PROJECTS) or _DETAIL.fullmatch(field.path))]  # an item is `_ask_anew`'s
        for path in self._take_out(paths):
            field = self.find(path)[1]
            if gone.issuperset(self._told(field)):
                self.decide(path, "skipped", because="whose", by="source")
                for _, one in self.fields():
                    if one is field or one.path.startswith(path + "."):
                        one.hold = "whose"
            else:  # another source says it too, and whose that one is has to be asked
                del self.decisions[path]
                self._bring_back(path, field.proposed)

    def _priced_by(self, field, gone):
        """The other sources with a price or a detail for a service: they name it too, so it stays when its own source is
        left out."""
        if not re.fullmatch(r"services\.offerings\[\d+\]", field.path) or not isinstance(field.proposed, dict):
            return []
        return sorted({key for _, other in self.fields() if other.path.startswith(field.path + ".") and other.origin == "stated"
                       for key in other.source_ids} - gone)

    def _settle(self) -> bool:
        """What a source answered with no says is no side of a dispute any more, and what one says that still waits for
        its answer is none yet. One side left is no dispute. Whether that changed anything."""
        gone, known, changed = self._refused(), business_names(self.writes, self.org), False
        for _, field in self.fields():
            if self.state(field.path) is not None or field.path in self.again:
                continue
            was = field.proposed, field.source_ids, field.options
            if before := self.aside.pop(field.path, None):  # work it out again: an answer can be changed
                field.proposed, field.evidence, field.confidence = before["proposed"], before["evidence"], before["confidence"]
                field.source_ids, field.options = before["source_ids"], [Option.model_validate(one) for one in before["options"]]
            sides = [one for one in field.options if not gone.issuperset(one.source_ids)]
            left = [one for one in sides if not (gone | self.waiting).issuperset(one.source_ids)] or sides
            others = [] if field.options or not gone.issuperset(field.source_ids) else self._priced_by(field, gone)
            if others or left and len(left) < len(field.options):
                self.aside[field.path] = field.model_dump(mode="json", include={"proposed", "evidence", "confidence", "source_ids",
                                                                                "options"})
            if others:
                field.proposed, field.source_ids = {"name": self.names.get(field.path) or field.proposed.get("name")}, others
            elif left and len(left) < len(field.options):
                field.source_ids = sorted({key for one in left for key in one.source_ids})
                if not any(one.value == field.proposed for one in left):
                    # How sure the reader was of this side is not known, so it is still asked about.
                    field.proposed, field.evidence, field.confidence = left[0].value, left[0].evidence, "low"
                field.options = left if len(left) > 1 else []
                if field.path in screen.NAMES_OF_BUSINESS and not any(
                        screen._is(name, field.proposed) or diff.same_but_for_the_form(name, field.proposed) for name in known):
                    field.confidence = "low"  # the card of the source did not show this name, for it was disputed then
            changed |= was != (field.proposed, field.source_ids, field.options)
        return changed

    def _put_off(self, path):
        """Whether whose it is was only skipped with everything else. A no to it, or to its source, is still an answer."""
        made = self.decisions.get(path, {})
        return made.get("by") == "all" and made.get("because") == "whose"

    def _skip(self, field, because, by):
        """`by` says how: the value itself, "all" of them, its "source", or the "item" it is a detail of."""
        if self.state(field.path) is not None and (by == "all" or not self._put_off(field.path)) and not (
                by == "value" and self.decisions[field.path].get("by") in ("source", "item")):  # the no of a person is the last word
            return False  # saved stays saved, and undone stays undone
        self.decide(field.path, "skipped", because=because, by=by)
        self.approved.pop(field.path, None)
        if field.path == LOGO:
            self.drop_logo()
        return True

    def _take_along(self, path, state):
        """The details of an item that is skipped or undone go with it. Its texts stay in it, for a later yes. A price
        or a permission does not: that needs a yes of its own again."""
        section, field = self.find(path)
        for other, made in list(self.decisions.items()):
            if made["state"] == "saved" and made.get("undo", {}).get("parent") == path:
                self.decide(other, state, automatic=made["automatic"], by="item")
                # What names the client was saved only because of the permission, unless a person said yes to it.
                field.proposed = _without(field.proposed, [part for part in made["undo"]["parts"] if screen.always_held(
                    section.id, part["detail"]) or made["automatic"] and self._names_client(field.proposed, part["value"])])
        for _, other in self.fields():
            if other.path.startswith(path + "."):
                self._skip(other, other.hold, "item")

    def _names_client(self, project, value):
        known = screen.Names(ours=business_names(self.writes, self.org), services=tuple(row.name for row in self.services()))
        return bool(project.get("client_name")) and screen.mentions(project["client_name"], value, known)

    def _bring_back(self, path, value):
        """An item is there again. So are the details in it, and the others are asked again."""
        for other, made in list(self.decisions.items()):
            undo = made.get("undo", {})
            if made.get("by") != "item" or undo.get("parent", path) != path or not undo and not other.startswith(path + "."):
                continue
            if undo and all(_holds(value, part) for part in undo["parts"]):
                for part in undo["parts"]:
                    part["before"] = None
                self.decide(other, "saved", automatic=made["automatic"])
            else:
                del self.decisions[other]

    def open_questions(self):
        """Everything that waits for a yes, and never a service that is ready and only waits for the rate."""
        return [field.path for section, field in self.fields() if self.state(field.path) is None and field.hold
                and not (section.id == SERVICES and field.hold == "rate_needed")]

    def undo(self, paths, *, alone=False):
        """`alone`: these and no others. A person who undoes one detail of the signer means all of them."""
        wanted = []
        for path in dict.fromkeys(paths):
            if not alone and earlier.clear(self, path):
                continue
            if path not in self.decisions and not self.find(path):
                raise HTTPException(422, CHOOSE)
            if path.startswith(_PERSON + ".") and not alone:
                wanted += [key for key in self.decisions if key.startswith(_PERSON + ".")]
            else:
                wanted.append(path)
        wanted = [path for path in dict.fromkeys(wanted) if self.state(path) == "saved"]
        refused = []
        signer = [path for path in wanted if path.startswith(_PERSON + ".")]
        # A detail before the item it was added to.
        for path in sorted((path for path in wanted if path not in signer),
                           key=lambda path: "parent" not in self.decisions[path].get("undo", {})):
            undo = self.decisions[path].get("undo", {})
            permission = any(part["detail"] == "may_name_client" for part in undo.get("parts", ())) and undo["parent"] not in wanted
            if message := self._undo_permission(path) if permission else self.undo_one(path):
                refused.append(NotUndone(path=path, message=message))
                continue
            if "columns" in undo and not undo["created"]:
                # It was there before, and is put back. A detail that was added to it later is not among its columns.
                for other, made in self.decisions.items():
                    if made["state"] == "saved" and made.get("undo", {}).get("parent") == path:
                        proposed = self.find(path)[1].proposed
                        self.undo_one(other)
                        self.find(path)[1].proposed = proposed
            self.decide(path, "undone")
            if "columns" in undo or "entry" in undo:
                self._take_along(path, "undone")
        kept = self._undo_signer(signer) if signer else {}
        for path in signer:
            if path in kept:
                refused.append(NotUndone(path=path, message=kept[path]))
            else:
                self.decide(path, "undone")
        self._confirm_contract()
        return refused

    def take_out(self, mine, waiting, refused):
        """The rest of an undo of everything. What waits goes too, so that a rate given later does not bring it back, and a
        value that the person has changed since is theirs."""
        for path in mine:
            if self.state(path) == "undone":
                self.decisions[path]["automatic"] = True  # nobody said no to it: `put_back`
        for path in waiting:
            self.approved.pop(path, None)
            self.decide(path, "undone", automatic=True)
            self._take_along(path, "undone")
        for one in refused:
            self.decisions[one.path]["automatic"] = False
        self.out = True

    def put_back(self, paths, edits):
        """After an undo of everything: what of these can come back. Where the person has put something of their own since,
        that stays, and the picture of a logo is not kept."""
        self.refresh()
        theirs = {path for path in paths if self.state(path) == "undone" and path not in edits
                  and self.find(path) and self.find(path)[1].status in ("differs", "duplicate")}
        if LOGO in paths and (not self.fill.attachment or retention.expired(self.fill)):
            theirs.add(LOGO)
        if _NAME in theirs:  # another person signs now, and gets nothing of this one
            theirs |= {path for path in paths if path.startswith(_PERSON + ".") and path not in edits}
        for path in theirs:
            self.decide(path, "skipped", by="value")
        for path in paths:  # what was once saved with no yes, and is a promise by the rules of today, is a question now
            found = self.find(path)
            if (found and found[0].id in (facts.FACTS, SERVICES) and self.state(path) == "undone" and self.decisions[path]["automatic"] and path not in edits
                    and isinstance(found[1].proposed, str) and (facts.strength(found[1].proposed) or screen.commitment(found[1].proposed))):
                del self.decisions[path]
                self._bring_back(path, found[1].proposed)
                theirs.add(path)
        return [path for path in paths if path not in theirs and not ((match := _DETAIL.fullmatch(path)) and match[1] in theirs)]

    def undo_copies(self):
        """A fact that only repeats company, signer or service details goes when one of them is undone. Reads leave such
        facts out now (combine.py), and earlier ones saved them. A yes of a person stays, and so does an older fact."""
        found = [field for _, field in self.fields() if field.origin == "stated" and not _DETAIL.fullmatch(field.path)]
        every = repeats.Details((field.path, field.proposed) for field in found)
        left = repeats.Details((field.path, field.proposed) for field in found if self.state(field.path) != "undone")
        for section, field in self.fields():
            made = self.decisions.get(field.path, {})
            if section.id == "facts.facts" and made.get("state") == "saved" and made["automatic"] and not made["undo"]["existed"]:
                line = made["undo"]["line"]
                if every.repeated(line) and not left.repeated(line) and self.undo_one(field.path) is None:
                    self.decide(field.path, "undone")

    def undo_one(self, path):
        """Put back what was there before. Returns why not, if it was changed since."""
        if _SOURCE.fullmatch(path):
            return "Undo the details that were saved from it instead."
        undo = self.decisions[path]["undo"]
        section = self.find(path)[0]
        if section.id == _BRIEF:
            return None  # the page takes it out of the setup draft
        if "parent" in undo:
            return self._undo_parts(section, undo)
        if section.id == SERVICES:
            return self._undo_service(undo)
        if section.id == PROJECTS:
            return None if self._change_entry(path, lambda entry: None) else CHANGED
        if section.id == "contracts.library":
            row = self.writes.get(ContractTemplate, _uuid(undo["contract"]), populate_existing=True)
            if row is None or row.archived_at is not None or row.version != undo["version"]:
                return "This was changed since. Edit it in the contract library."
            contract_library.delete_contract(self.writes, row)
            return None
        if section.id in ("facts.facts", "facts.rules"):
            return None if undo["existed"] or self._change_line(section, undo["line"], None) else CHANGED
        if path == LOGO:
            return self._undo_logo(undo)
        leaf = path.removeprefix(section.id + ".")
        patch = {"contracts.details": {"msa_field_defaults": {leaf: undo["before"]}},
                 "proposal.visual_style": {"style_prompt": undo["before"]}}.get(section.id, {leaf: undo["before"]})
        return self._put_back(section.target, patch, lambda settings: _live(section, path, settings) == undo["after"])

    def _put_back(self, group, patch, unchanged):
        settings_store.lock_version(self.writes, self.org)
        self.writes.commit()
        if not unchanged(self.settings()):
            return CHANGED
        try:
            settings_store.merge_group(self.writes, self.org, group, lambda _: patch, actor=self.actor)
        except ValueError:
            return "The value from before no longer fits your other settings. Edit it in Settings."
        return None

    def _undo_signer(self, paths):
        """Put back each detail that is still as this read left it. Returns why not for each of the others. Where there was
        no signer, the name goes last: it stays while the signature holds a detail that is not taken out."""
        settings_store.lock_version(self.writes, self.org)
        self.writes.commit()
        signature = self.settings().identity.signature
        now, empty = signature.model_dump(mode="json") if signature else {}, {"title": "", "phones": []}
        kept, back = {}, {}
        for path in paths:
            leaf, undo = "name" if path == _NAME else path.removeprefix(_PERSON + "."), self.decisions[path]["undo"]
            if now.get(leaf) != undo["after"]:
                kept[path] = CHANGED
            else:
                back[leaf] = empty.get(leaf) if undo["before"] is None else undo["before"]
        if "name" in back and back["name"] is None:
            if any(value for leaf, value in {**now, **back}.items() if leaf != "name"):
                kept[_NAME] = SIGNS
                del back["name"]
            else:
                back = None
        if back != {} and (refused := self._put_back("identity", {"signature": back}, lambda _: True)):
            kept |= {path: refused for path in paths if path not in kept}
        return kept

    def _undo_logo(self, undo):
        if undo["before"]:
            return "The logo from before is no longer kept. Upload it again in Settings."
        version = settings_store.lock_version(self.writes, self.org)
        self.writes.commit()
        identity = self.settings().identity
        if identity.logo_light != undo["after"]:
            return CHANGED
        settings_store.write_group(self.writes, self.org, "identity", identity.model_copy(update={"logo_light": None}),
                                   expected_version=version, actor=self.actor)
        self.publication.candidate = Path(get_settings().client_assets_dir) / undo["after"]  # removed after the commit
        return None

    def _undo_service(self, undo):
        """Switch a new service off, for there may be proposals that use it. Put an earlier one back as it was."""
        row = self.service(undo["key"])
        changed = {name for name, pair in undo["columns"].items() if _columns(row)[name] != pair[1]} if row else None
        if undo["created"] and changed == {"is_active"} and not row.is_active:
            return None  # the person has switched it off already, and it stays theirs
        if changed is None or changed:
            return CHANGED_SERVICE
        rows = {row.offering_key: _columns(row)}
        if undo["created"]:
            offerings.take_out(self.writes, row.offering_key)
        else:
            self._update_service(row, {name: pair[0] for name, pair in undo["columns"].items()})
        self._follow_services(rows)
        return None

    def _update_service(self, row, columns):
        fields = {_COLUMNS[name]: value for name, value in columns.items() if name != "match_criteria"}
        if "match_criteria" in columns:
            fields["profile"] = offerings.offering_profile(row).model_copy(update={
                "match_criteria": OfferingMatchCriteria.model_validate_json(columns["match_criteria"] or "{}")})
        offerings.update_offering(self.writes, row.offering_key, OfferingUpdate(**fields))

    def _undo_permission(self, path):
        """Take back that a client may be named, and with it every text of that project that names the client. What a
        person said yes to by itself stays. Returns why not."""
        parent = self.decisions[path]["undo"]["parent"]
        section, field = self.find(parent)
        saved = self.state(parent) == "saved"
        entry = self._entry(self.decisions[parent]["undo"]["id"]) if saved else field.proposed
        if entry is None:
            return CHANGED
        whole = saved and any(self._names_client(entry, entry.get(key)) for key in ("title", "client_type", "summary"))
        if whole and entry != self.decisions[parent]["undo"]["entry"]:
            return NAMED
        if refused := self.undo_one(path):
            return refused
        kept = set()
        for other, made in list(self.decisions.items()):
            if other == path or made["state"] != "saved" or made.get("undo", {}).get("parent") != parent:
                continue
            values = [part["value"] for part in made["undo"]["parts"]]
            if made["automatic"] and any(self._names_client(entry, value) for value in values):
                if self.undo_one(other) is None:
                    del self.decisions[other]  # asked now
            else:
                kept.update(value for value in values if isinstance(value, str))
        if whole:  # nothing of it can stay, so all of it is asked
            self.undo_one(parent)
            del self.decisions[parent]
        elif saved:
            paths = {one.path for _, one in self.fields()}
            group = next(item for item in self.sections if item.id == section.id)
            for detail in ("outcomes", "tags"):
                named = [value for value in entry[detail] if value not in kept and self._names_client(entry, value)
                         and value in self._entry(self.decisions[parent]["undo"]["id"])[detail]]
                if not named:
                    continue
                self._change_entry(parent, lambda now, detail=detail, named=named: {
                    **now, detail: [value for value in now[detail] if value not in named]}, strict=False)
                field.proposed = _without(field.proposed, [_part(detail, value, entry=True) for value in named])
                group.fields += [self._part_field(section, field, field, detail, 0, value, paths) for value in named]
        return None

    def _undo_parts(self, section, undo):
        parent, parts = undo["parent"], undo["parts"]
        refused = self._undo_saved_parts(section, undo) if self.state(parent) == "saved" else None
        if refused is None:
            target = self.find(parent)[1]
            target.proposed = _without(target.proposed, parts)
        return refused

    def _prices_with(self, paths):
        """The new prices of saved services that are replaced: their card shows them, so its yes is a yes to them too.
        One that sources disagree on, or that is a guess, keeps its own question."""
        return [field.path for section, field in self.fields() if section.id == SERVICES and (match := _DETAIL.fullmatch(field.path))
                and match[1] in paths and match[2] in _PRICES and self.find(match[1])[1].status == "duplicate"
                and self.state(match[1]) is None and self.state(field.path) is None and not field.options and field.origin != "guess"
                and field.proposed is not None]

    def _undo_saved_parts(self, section, undo):
        parent, parts = undo["parent"], undo["parts"]
        made = self.decisions[parent]
        if section.id == SERVICES:
            row = self.service(made["undo"]["key"])
            if row is None:
                return CHANGED_SERVICE
            columns, rows = {}, {row.offering_key: _columns(row)}
            criteria = json.loads(row.match_criteria_json or "{}")
            for part in parts:
                detail, now = part["detail"], _service_value(row, part["detail"])
                if part["value"] not in (now or ()) if part["entry"] else now != part["value"]:
                    return CHANGED_SERVICE
                value = [item for item in now if item != part["value"]] if part["entry"] else part.get("before")
                if value is None and detail == "default_billing_rate":
                    value = self.settings().commercial.default_billing_rate
                    if value is None:
                        return "This service needs a rate. Change it in Catalog, under Offerings."
                value = _EMPTY.get(detail) if value is None else value
                if detail.startswith("match_criteria."):
                    criteria[detail.partition(".")[2]] = value if value is not None else "" if detail.endswith("description") else []
                    columns["match_criteria"] = json.dumps(criteria)
                else:
                    columns[detail] = json.dumps(value, ensure_ascii=False) if _COLUMNS[detail].endswith("_json") \
                        and not isinstance(value, str) else value
            self._update_service(row, columns)
            self._follow_services(rows)
            return None
        entry = self._entry(made["undo"]["id"])
        if entry is None or any(part["value"] not in entry[part["detail"]] if part["entry"] else entry[part["detail"]] != part["value"]
                                for part in parts):
            return CHANGED
        if any(part.get("before") is None and not part["entry"] and part["detail"] not in _EMPTY for part in parts):
            return CHANGED  # a detail the project cannot be without
        back = {part["detail"]: [item for item in entry[part["detail"]] if item != part["value"]] if part["entry"]
                else _EMPTY.get(part["detail"]) if part.get("before") is None else part["before"] for part in parts}
        self._change_entry(parent, lambda now: {**now, **back}, strict=False)
        return None


def _uuid(value):
    from uuid import UUID

    return UUID(value)


def _run(session, fill, principal, action):
    """Lock the row, let `action` work on it, and commit all of it or nothing. A second request waits for the lock and
    then sees the decisions of the first."""
    fill = session.exec(select(SetupFill).where(SetupFill.id == fill.id).with_for_update()
                        .execution_options(populate_existing=True)).one()
    if fill.status != "completed":
        session.rollback()
        raise HTTPException(409, NOT_READY)
    if fill.result_json.get("moved"):
        session.rollback()
        raise HTTPException(409, MOVED)
    organization_id = fill.organization_id
    publication = settings_store.LogoPublication()
    try:
        # The services commit each write. Bound to savepoints, those commits stay inside this transaction.
        with Session(bind=session.connection(), info=session.info, join_transaction_mode="create_savepoint") as writes:
            work = _Work(writes, fill, principal, publication)
            answer = action(work)
            work.settle_quotes()
            writes.commit()
        work.store()
        session.add(fill)
        session.commit()
    except file_store.StorageError:
        session.rollback()
        raise HTTPException(503, "The logo could not be stored. Try again.") from None
    except Exception:
        session.rollback()
        raise
    finally:
        publication.cleanup(session, organization_id)
    session.refresh(fill)
    return fill, answer


def save_stated(session, fill, principal, own=False) -> SetupFill:
    """Save what is safe and has no decision yet. Repeating it changes nothing. `own`: only what this read brought."""
    def action(work):
        work.own_only = own
        work.automatic()

    return _run(session, fill, principal, action)[0]


def rate_given(session, fill, principal) -> None:
    """The first hourly rate was saved, and not on a card of this read. Save the services that waited for it. The lock
    and the decisions keep it to one time. The rate is saved already, so a failure here is no failure of that: the
    services stay on their cards, and are saved when the review is opened."""
    if fill is None or fill.status != "completed" or fill.result_json.get("moved"):
        return
    try:
        _run(session, fill, principal, lambda work: work.automatic(only=waited) if (waited := work.waited()) else None)
    except Exception as exc:  # noqa: BLE001 -- see above
        LOG.warning("The services that waited for the hourly rate were not saved (%s).", type(exc).__name__)


def accept(session, fill, paths, edits, principal, quotes=None, own=False) -> ApplyResult:
    """A yes on cards. "source:2" in paths means that source 2 is about this business. What the yes makes safe is saved
    with it: the services that waited for a rate, and what waited for the source. `quotes`: ApplyRequest says."""
    if not paths or not set(edits).issubset(paths) or any(_SOURCE.fullmatch(path) for path in edits):
        raise HTTPException(422, CHOOSE)

    edits = visible(edits)

    def action(work):
        work.own_only = own
        wanted = work.put_back(paths, edits) if work.out else paths
        # Taken out with everything else, and put back as it was: saved by itself, or waiting for the rate.
        again = [path for path in wanted if path not in edits and work.state(path) == "undone" and work.decisions[path]["automatic"]]
        work.out = False
        work.divide()
        work.accept(wanted, work._with_changed_prices(wanted, edits, quotes or {}))
        work._answer_quotes(quotes or {})
        for path in again:
            work.approved.pop(path, None)
            if work.state(path) == "saved":
                work.decisions[path]["automatic"] = True
        if again:
            earlier.put_back(work, principal)  # before anything of this read takes the empty places
        work.automatic()
        work.result.settings_version = settings_store.current_version(work.writes, work.org)
        return work.result

    return _run(session, fill, principal, action)[1]


def skip(session, fill, paths, everything, principal, later=False) -> SetupFill:
    """Skip the paths, or with everything each open question and guess. Never services that wait for a rate. With `later`
    the paths are sources, and their question is only put off."""
    if later and not (paths and all(map(_SOURCE.fullmatch, paths))):
        raise HTTPException(422, CHOOSE)

    def action(work):
        work.refresh()
        if everything or later:
            work.put_off(None if everything else paths)
        if later:
            return
        work.skip(work.open_questions() if everything else work.with_method(paths), "all" if everything else "value")
        # A no to a source can end a dispute, and what is left of it may be safe to save.
        work.automatic() if any(map(_SOURCE.fullmatch, paths)) else work.refresh()

    return _run(session, fill, principal, action)[0]


def undo(session, fill, paths, principal, everything=False, own=False) -> tuple[SetupFill, list[NotUndone]]:
    """Put back the values from before. A value changed since stays, and is listed with the reason. With `everything`, all
    that was saved by itself, by this read or an earlier one that it carries on, and the services that wait for the rate. `own`: what an earlier read
    brought stays."""
    def action(work):
        work.own_only = own
        others = [path for path in paths if own and (found := work.find(path)) and not work._brought(found[1])]
        waiting = work.waited() if everything else ()
        mine = work.with_method([path for path, made in work.decisions.items() if made["state"] == "saved" and made["automatic"]]
                                if everything else [path for path in paths if path not in others])
        refused = work.undo(mine, alone=everything)
        work.undo_copies()
        if everything:
            work.take_out(mine, waiting, refused)
            refused = [*refused, *earlier.take_out(work, principal, mine, refused)]
        work.refresh()
        return [*refused, *(NotUndone(path=path, message="An earlier text gave this, so it stays.") for path in others)]

    return _run(session, fill, principal, action)
