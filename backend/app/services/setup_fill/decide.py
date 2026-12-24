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
from dataclasses import replace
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
from app.services import contract_library, file_store, offerings, settings_store
from app.services.setup_fill import carry, combine, diff, kinds, repeats, retention, screen, targets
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
NAMED = "This project names the client in its own text, and that text was changed since. Take the name out in Settings first."
KEPT = "Kept. It is saved together with the rest."
WAITS = "Ready. It is saved when you set your hourly rate."
_PERSON, _COMPANY, _BRIEF = "account.person", "business.identity", "proposal.brief"
_NAME = _PERSON + ".full_name"
_DETAIL = re.compile(r"((?:services\.offerings|experience\.past_performance)\[\d+\])\.([a-z_]+(?:\.[a-z_]+)?)(?:\[(\d+)\])?")
_SOURCE = re.compile(r"source:(\d{1,4})")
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


def business_names(session, organization_id) -> tuple[str, ...]:
    """The names certain to be the business: the workspace's own, and the saved ones unless they are built in."""
    saved, built_in = settings_store.get_org_settings(session, organization_id).identity, settings_store.NEUTRAL_SETTINGS.identity
    names = [auth.organization_name(organization_id),
             *(getattr(saved, key) for key in screen.BUSINESS_NAMES if getattr(saved, key) != getattr(built_in, key))]
    return tuple(dict.fromkeys(name for name in names if name and name.strip()))


def _now():
    return datetime.now(UTC).isoformat()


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
        self.aside = stored.get("aside", {})  # path: a disputed value as it was before a source was answered with no
        self.said = stored.get("said", {})  # path of a service or project: what each source says of it
        self.off = stored.get("off", {})  # key of a service that this read made and took back with its source: its undo
        # Every name of a client that a source gave. It stays one, also when that source is answered with no.
        given = [one["value"] for entry in self.said.values() for one in entry["by"]] + [
            field.proposed for _, field in self.fields() if isinstance(field.proposed, dict)]
        self.clients = sorted({*stored.get("clients", ()), *(name for one in given if isinstance(name := one.get("client_name"), str))})
        self.decisions = stored.get("decisions", {})
        self.approved = stored.get("approved", {})  # a yes that waits for the hourly rate: {path: status at that time}
        self.problems = stored.get("problems", {})  # path: [hold, reason], what the last automatic save left out
        self.confirmed = stored.get("confirmed_contract_defaults", False)
        self.waiting = {source.id for source in self.sources.values() if source.asks}  # whose they are is not known
        self.shown = frozenset(self.waiting)  # a person was asked: only their answer says it, not a yes to another file
        # What reading and combining held, and each item's name as read, before this module writes over them.
        self.held = stored.get("held")
        self.names = stored.get("names")
        if self.held is None:
            self.held, self.names = carry.first_look(stored.get("sections", []))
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
                  "decisions": self.decisions, "approved": self.approved, "problems": self.problems,
                  "held": self.held, "names": self.names, "aside": self.aside, "said": self.said, "off": self.off, "clients": self.clients,
                  "waiting": sorted(self.waiting),
                  "confirmed_contract_defaults": self.confirmed}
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
        services = self.services()
        # Sources that disagree about what was saved already. One that is saved later, by hand, is the answer to that.
        self.disputed = {field.path for _, field in self.fields()
                         if field.options and field.hold == "conflict" and field.status == "same"}
        contracts = self.writes.exec(select(ContractTemplate).where(
            ContractTemplate.organization_id == self.org, ContractTemplate.archived_at.is_(None))).all()
        self._compare_all(settings, version, services, contracts)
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
            saved = field.proposed.strip().casefold() in {line.strip().casefold() for line in lines}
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
        for source in yes:
            business += self.decisions[f"source:{source}"].get("names", ())
        signer = settings.identity.signature
        people = [getattr(self.person, "display_name", None), getattr(self.person, "email", None),
                  signer and signer.name, signer and signer.email]
        return screen.Whose(
            business=tuple(business), people=tuple(value for value in people if value and value.strip()),
            email=getattr(self.person, "email", None), about=self.about, near=self.near, yes=frozenset(yes),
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
            shown = guess or field.status != "new_item" and not field.missing_fields and self.held.get(field.path) != "same_name"
            if shown and not guess and section.id == PROJECTS:
                continue
            allowed = [(part["detail"], part["value"]) for path, made in self.decisions.items() if made["state"] == "saved"
                       and made.get("undo", {}).get("parent") == field.path for part in made["undo"]["parts"]]
            divided = screen.divide(section.id, field.proposed, self._names_in(section, field.path, names), allowed, texts=not shown)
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
        # Once split, a detail stands after its own item, also when it was taken out of the item later than its neighbors.
        order = {field.path: at for at, field in enumerate(f for f in result if not _DETAIL.fullmatch(f.path))}
        parent = lambda field: (match := _DETAIL.fullmatch(field.path)) and match[1] or field.path  # noqa: E731
        group.fields = sorted(result, key=lambda field: (order[parent(field)], bool(_DETAIL.fullmatch(field.path))))

    def _part_field(self, section, field, owner, detail, at, value, paths):
        path = f"{owner.path}.{detail}"
        if at is not None:
            while f"{path}[{at}]" in paths:
                at += 1
            path = f"{path}[{at}]"
        paths.add(path)
        return SetupFieldRead(
            path=path, label=f"{owner.label}: {targets.label(section, detail.rsplit('.', 1)[-1])}", proposed=value,
            status="empty", confidence=field.confidence, source_ids=self._who_says(field, detail, value), origin=field.origin,
            basis=field.basis, evidence=value if isinstance(value, str) else field.evidence)

    def _who_says(self, field, detail, value):
        """The sources that give a detail of an item. Another one may only name the item."""
        given = [(screen.get(one["value"], detail), one["source_ids"]) for one in self.said.get(field.path, {}).get("by", ())]
        same = [ids for part, ids in given if part == value or isinstance(part, list) and value in part]
        found = {key for ids in same or [ids for part, ids in given if not _empty(detail, part)] for key in ids}
        return sorted(found & set(field.source_ids)) or field.source_ids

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
            if (self.state(parent.path) is None and parent.hold == "whose"
                    or self.state(parent.path) == "saved" and self._rests_on(self.waiting, field)):
                return "whose"
            if (field.origin != "guess" and not set(parent.source_ids) <= set(field.source_ids)
                    and (self._rests_on(self.waiting, field) or not self._is_ours(section, field, whose))):
                return "whose"  # the item is ours, and this comes from another source than the item does
            if field.options:
                return "conflict"
            if field.status in ("same", "differs"):
                return "replaces" if field.status == "differs" else None
            return screen.detail_hit(section.id, match[2], field.proposed, names)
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
            held = self.held.get(path)
            if held == "same_name" and not self._has_namesake(section, field):
                held = None
            if held not in (None, "whose", "conflict", "guess", "rate_needed", "replaces"):  # these are worked out here
                return held
            if field.status in ("differs", "duplicate") and not self._free(section, field):
                return "replaces"
            if always := _ALWAYS.get(path) or _ALWAYS.get(section.id):
                return always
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
        if (section.id == SERVICES and settings.commercial.default_billing_rate is None
                and field.proposed.get("default_billing_rate") is None):
            return "rate_needed"
        return None

    def _has_namesake(self, section, field):
        """Whether another item of this read still has the same name, or a saved one does."""
        naming, name = ITEMS[section.id][1], self.names.get(field.path)
        return field.status == "duplicate" and not self._free(section, field) or any(
            group.id == section.id and other.path != field.path and not _DETAIL.fullmatch(other.path)
            and self.state(other.path) not in ("skipped", "undone") and isinstance(other.proposed, dict)
            and (_same(self.names.get(other.path), name) or _same(other.proposed.get(naming), name))
            for group, other in self.fields())

    def _free(self, section, field):
        """Whether the service of this name is only what is left of one that this read made and took back with its source.
        Nobody changed it since, so it is no other service, and an item may take its place."""
        undo = self.off.get(field.current["key"]) if section.id == SERVICES and field.status == "duplicate" else None
        row = self.service(undo["key"]) if undo else None
        return row is not None and not row.is_active and all(_columns(row)[name] == pair[1] for name, pair in undo["columns"].items())

    @staticmethod
    def _rests_on(sources, field):
        """Whether a value has nothing left without these sources. A guess needs each one that it was made from."""
        return bool(sources.intersection(field.source_ids) if field.origin == "guess" else field.source_ids and sources.issuperset(field.source_ids))

    def _told(self, field):
        """Every source that said something for this place, also a side that was set aside."""
        said = [key for one in self.said.get(field.path, {}).get("by", ()) for key in one["source_ids"]]
        return {*field.source_ids, *self.aside.get(field.path, {}).get("source_ids", ()), *said}

    def _of(self, field):
        return [self.sources[key] for key in field.source_ids if key in self.sources]

    def _from_sites(self, field):
        return all(source.kind == "url" for source in self._of(field))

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
            elif section.id == SERVICES and field.status != "duplicate" and value.get("default_billing_rate") is None:
                # Said outright, so that no built-in rate is ever used instead.
                value = {**value, "default_billing_rate": before.commercial.default_billing_rate}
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
            by_itself = automatic and field.path not in self.approved
            self.decide(field.path, "saved", automatic=by_itself, undo=undo,
                        **({"counted": True} if by_itself else {}))
            self.approved.pop(field.path, None)
            saved.add(field.path)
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
            old, new = rows.get(answer.key, {}), _columns(self.service(answer.key))
            undo = {"key": answer.key, "created": answer.status == "created",
                    "columns": {name: [old.get(name), new[name]] for name in new if not old or old[name] != new[name]}}
            off = self.off.pop(answer.key, None)
            if off and all(old.get(name) == pair[1] for name, pair in off["columns"].items()):
                self._as_one(undo, off)
            return undo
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
        self.problems = {path: why for path, why in self.problems.items() if only is not None and path not in only}
        for _ in range(5):
            self.refresh()
            ready = [(SECTIONS[section.id], field, field.proposed) for section, field in self.fields()
                     if self.state(field.path) is None and field.hold is None and field.status != "same"
                     and (only is None or field.path in only
                          or (part := _DETAIL.fullmatch(field.path)) and self._item(part[1]) in only)]
            details = [item for item in ready if (match := _DETAIL.fullmatch(item[1].path))
                       and self.state(self._item(match[1])) in (None, "saved")]
            items = self._usable([item for item in ready if not _DETAIL.fullmatch(item[1].path)])
            saved = self._write_each(items)
            for section, field, value in details:
                saved |= self.detail(section, field, value, automatic=True)
            if not saved:
                break
        self.refresh()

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
        self._give_back(saved)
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
        self.newer(paths)
        items, details, changes = [], [], []
        for path in dict.fromkeys(paths):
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
        rate = self.settings().commercial.default_billing_rate
        rest = []
        for section, field, value in (item for item in items if item not in first):
            if (section.id == SERVICES and rate is None and field.status != "duplicate"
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
        self._said_before()
        source.ours, source.message = True, None if source.message == REFUSED else source.message
        self.waiting.discard(source.id)
        self._ask_again(source.id)
        self._settle()
        self._read_again()
        gone = self._refused()
        for _, field in self.fields():
            made = self.decisions.get(field.path, {})
            # Left out only because the source was unclear. What was skipped by itself stays out.
            if source.id in self._told(field) and made.get("state") == "skipped" and (
                    made.get("by") == "source" or self._put_off(field.path)) and not (
                    field.origin == "guess" and self._rests_on(gone, field)):
                if made.get("undo", {}).get("created"):  # taken back before such services were kept in `off`
                    self._strip(made["undo"])
                    self.off.setdefault(made["undo"]["key"], made["undo"])
                del self.decisions[field.path]
                self._bring_back(field.path, field.proposed)
        self._first_of_a_name()

    def _first_of_a_name(self):
        """Of the items with one name the first is saved without a yes and the others are asked about, whichever source
        had its yes first."""
        items = [(section, field) for section, field in self.fields() if section.id in (SERVICES, PROJECTS)
                 and not _DETAIL.fullmatch(field.path) and isinstance(field.proposed, dict)]
        for section, field in items:
            others = [other.path for group, other in items if group.id == section.id and self.held.get(other.path) == "same_name"
                      and self.state(other.path) == "saved" and self.decisions[other.path]["automatic"]
                      and _same(self.names.get(other.path), self.names.get(field.path))]
            if others and self.state(field.path) is None and self._if_new(SECTIONS[section.id], field) is None:
                for path in self._take_out(others):
                    del self.decisions[path]
                    self._bring_back(path, self.find(path)[1].proposed)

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
        signer = [path for path in paths if path.startswith(_PERSON + ".")]
        if signer and self._undo_signer(signer) is None:
            for path in signer:
                self.decide(path, "undone")
        hand = {}  # what a person said yes to comes back with its item
        for path, made in self.decisions.items():
            if made["state"] == "saved" and not made["automatic"] and (parent := made.get("undo", {}).get("parent")) in self.said:
                hand.setdefault(parent, {})[path] = made["undo"]["parts"]
        self.undo([path for path in paths if path not in signer])
        gone = [path for path in paths if self.state(path) == "undone"]
        for path in gone:
            if path in hand:
                self.said[path]["hand"] = hand[path]
            undo = self.decisions[path].get("undo", {})
            if undo.get("created"):
                self._strip(undo)
                self.off[undo["key"]] = undo
        return gone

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
                self._said_before()
                self.decide(path, "skipped")
                self.sources[source].ours = False
                self.waiting.discard(source)
                self._settle()  # the side of another file is there again
                gone = self._refused()
                self._take_back(source, gone, details=True)
                self._read_again()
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
            self.newer([path])
            if by == "value" and self.decisions.get(path, {}).get("by") in ("source", "item"):  # only the app left it out so far
                self.decide(path, "skipped", because=found[1].hold, by=by)
            if self._skip(found[1], found[1].hold, by) and found[0].id in (SERVICES, PROJECTS) and not _DETAIL.fullmatch(path):
                self._take_along(path, "skipped")

    def _refused(self):
        return {int(key[7:]) for key in self.decisions if key.startswith("source:") and self.state(key) == "skipped"}

    def _take_back(self, source, gone, details=False):
        """What was saved without a yes, only because this source seemed to be about the business. A yes of a person stays,
        and so does what was changed since. With `details`, only what was added to items that stay."""
        whose = self._whose(self.settings())
        paths = [field.path for section, field in self.fields() if source in self._told(field) and self.state(field.path) == "saved"
                 and self.decisions[field.path]["automatic"] and not self._is_ours(SECTIONS[section.id], field, whose)]
        # A detail goes with its item. When another source names the item too, it is taken out of it first.
        paths = [path for path in paths if not ((part := _DETAIL.fullmatch(path)) and (item := self._item(part[1])) in paths
                                                and gone.issuperset(self._told(self.find(item)[1])))]
        paths = [path for path in paths if _DETAIL.fullmatch(path)] if details else paths
        taken = self._take_out(paths)
        for path in paths:  # changed by hand since: it stays, but not the rest of what this source said
            if path in self.said and path not in taken and gone.issuperset(self._told(self.find(path)[1])):
                section, field = self.find(path)
                taken += self._take_out([other for other, made in self.decisions.items() if made["state"] == "saved" and made["automatic"]
                                         and made.get("undo", {}).get("parent") == path])
                naming = ITEMS[section.id][1]
                bare = {"value": {naming: self._own(field).get(naming)}, "source_ids": field.source_ids, "evidence": None, "confidence": "low"}
                self._say(section, field, self.said[path], bare, gone)
                self.said[path]["less"] = True
        for path in taken:
            field = self.find(path)[1]
            if gone.issuperset(self._told(field)):
                self.decide(path, "skipped", because="whose", by="source")
                for _, one in self.fields():
                    if one is field or one.path.startswith(path + "."):
                        one.hold = "whose"
            else:  # another source says it too, and whose that one is has to be asked
                del self.decisions[path]
                self._bring_back(path, field.proposed)

    # ---- a service or project without what the sources that were answered with no say of it ----

    def _read_again(self):
        """An item is what the sources without a no say of it, worked out from their own words after each answer, so that
        the order of the answers makes no difference. What a person said yes to or changed since stays."""
        gone, whose = self._refused(), self._whose(self.settings())
        ours = {source.id for source in self.sources.values() if source.id not in self.waiting and whose.ours(source)}
        for path, entry in self.said.items():
            left = [{**one, "source_ids": keys} for one in entry["by"] if (keys := [key for key in one["source_ids"] if key not in gone])]
            if not left or not (found := self.find(path)):
                continue
            now = entry["whole"]
            if len(left) < len(entry["by"]) or gone.intersection(now["source_ids"]):
                clients = sorted({one["value"]["client_name"] for one in entry["by"] if one["value"].get("client_name")})
                now = combine.again(found[0].id, left, ours, clients).model_dump(mode="json")
            elif not entry.get("less"):
                continue  # nothing was taken out of it
            self._say(*found, entry, now, gone)
            entry["less"] = now is not entry["whole"]

    def _said_before(self):
        """A read from before it was kept what each source says. The words of an item are those of the one source that was
        ours without a question. When there is no such one, it is not known who said them: a source that is left names the
        item, and that is asked about."""
        whose = replace(self._whose(self.settings()), yes=frozenset(), no=frozenset())
        for group, field in self.fields():
            if (group.id not in (SERVICES, PROJECTS) or field.path in self.said or field.origin == "guess" or not field.source_ids
                    or _DETAIL.fullmatch(field.path) or not isinstance(field.proposed, dict)):
                continue
            naming, ids = ITEMS[group.id][1], field.source_ids
            known = [one.id for one in self._of(field) if whose.ours(one.model_copy(update={"ours": False}))]
            whole = {"value": self._own(field), "source_ids": ids, "evidence": field.evidence, "confidence": field.confidence}
            bare = not any(part for key, part in whole["value"].items() if key != naming)
            sayer = ids if len(ids) == 1 or bare else known if len(known) == 1 else []
            name = {"value": {naming: self.names.get(field.path) or field.proposed.get(naming)}, "evidence": None,
                    "confidence": field.confidence if sayer else "low"}
            self.said[field.path] = {"whole": whole, "by": [{**(whole if key in sayer else name), "source_ids": [key]} for key in ids]}
            for one in group.fields:
                if sayer and one.path.startswith(field.path + ".") and one.source_ids == ids:
                    one.source_ids = sayer

    def _parts(self, path):
        """The details that were added to an item, each with a decision of its own."""
        return [part for made in self.decisions.values() if made["state"] == "saved" and made.get("undo", {}).get("parent") == path
                for part in made["undo"]["parts"]]

    def _own(self, field):
        """An item without the details that were added to it."""
        return _without(field.proposed, self._parts(field.path))

    def _say(self, section, field, entry, now, gone):
        """Put `now` in the place of what an item says, in the review and where it is saved."""
        path, group = field.path, next(one for one in self.sections if one.id == section.id)
        if path in self.approved or self.state(path) == "saved" and not self.decisions[path]["automatic"]:
            return
        self._forget_details(group, entry)
        document = {"format": SETUP_FORMAT, "version": SETUP_VERSION, section.step: {section.key: [now["value"]]}}
        # As if nothing were saved: the item itself is, and then nothing would be missing.
        read = diff.propose(document, [section.id], settings_store.NEUTRAL_SETTINGS, (), ())[0].fields[0]
        value = {key: part for key, part in {**(read.proposed or {}), "id": field.proposed.get("id")}.items() if key != "id" or part}
        for one in group.fields:  # what has a question of its own is asked there
            if (match := _DETAIL.fullmatch(one.path)) and match[1] == path and not gone.issuperset(one.source_ids):
                value = _without(value, [_part(match[2], one.proposed, entry=match[3] is not None)])
        before, undo = self._own(field), self.decisions.get(path, {}).get("undo", {})
        field.proposed, field.missing_fields = value, read.missing_fields
        field.status = "new_item" if field.status == "invalid" else field.status  # compared again with what is said now
        field.source_ids, field.evidence, field.confidence = now["source_ids"], now["evidence"], now["confidence"]
        shown = field.status == "duplicate" and not (undo.get("created") or "entry" in undo or self._free(section, field))  # whole, as in `_divide`
        if not shown or section.id == SERVICES:
            settings = self.settings()
            names = self._names_in(section, path, self._names(settings, self.services(), self._whose(settings)))
            divided = screen.divide(section.id, value, names, texts=not shown)
            value = divided.item
            for detail, at, part, _ in divided.held:
                self._ask_detail(section, group, field, entry, detail, at, part)
        self.names[path] = value.get(ITEMS[section.id][1]) or self.names.get(path)
        field.proposed = value
        if self.state(path) == "undone":
            self._strip(undo)  # a later yes to it writes only what is said now
        elif self.state(path) == "saved":
            if self._if_new(section, field):
                self._no_longer_safe(section, group, field, entry, before)
            else:
                self._swap(section, path, before, value)
        for part in self._parts(path):
            more = list(dict.fromkeys([*(screen.get(field.proposed, part["detail"]) or ()), part["value"]])) if part["entry"] else part["value"]
            field.proposed = screen.put(field.proposed, part["detail"], more)

    def _no_longer_safe(self, section, group, field, entry, before):
        """What is left of a saved item needs a yes. It is taken out. If it was changed by hand it stays, without what is
        said no more, and what is new is asked about."""
        path, value = field.path, field.proposed
        if self._take_out([path]):
            del self.decisions[path]
            self._bring_back(path, value)
            return
        kept = {ITEMS[section.id][1]: before.get(ITEMS[section.id][1])}
        for detail in self._details(before, value):
            was, will = screen.get(before, detail), screen.get(value, detail)
            listed = isinstance(was or will, list) and detail != "pricing_table"
            same = [one for one in was or () if one in (will or ())] if listed else was if was == will else None
            kept = screen.put(kept, detail, same) if same else kept
            if will and will != same and detail not in (ITEMS[section.id][1], "offerings"):
                for at, one in enumerate(will) if listed else ((None, will),):
                    if not listed or one not in same:
                        self._ask_detail(section, group, field, entry, detail, at, one)
        self._swap(section, path, before, kept)
        field.proposed = kept

    def _if_new(self, section, field):
        """Why an item would not be saved without a yes if it were not there yet. The rate is there: it was saved once."""
        settings = self.settings()
        whose, new = self._whose(settings), {"status": "invalid" if field.missing_fields else "new_item", "current": None}
        why = self._hold(section, field.model_copy(update=new), settings, whose, self._names(settings, self.services(), whose))
        return None if why == "rate_needed" else why

    def _forget_details(self, group, entry):
        """The questions that an earlier answer made go, and those that they took the place of come back. One that a
        person answered stays."""
        for path in entry.pop("made", ()):
            made = self.decisions.get(path)
            if made and not (made["state"] == "saved" and made["automatic"] and self.undo_one(path) is None) and (
                    made.get("by") not in ("source", "item")):
                continue
            self.decisions.pop(path, None)
            group.fields = [one for one in group.fields if one.path != path]
        there, instead = {one.path for one in group.fields}, entry.get("instead", {})
        for path in [path for path in instead if path not in there]:
            field, made = instead.pop(path)
            self._add_detail(group, SetupFieldRead.model_validate(field))
            if made:
                self.decisions[path] = made

    def _ask_detail(self, section, group, field, entry, detail, at, value):
        """A question for a detail that needs one. It takes the place of that of a refused source for the same detail."""
        path = f"{field.path}.{detail}"
        if at is None and (old := next((one for one in group.fields if one.path == path), None)):
            if self.state(path) == "saved":
                return  # a person said yes to that one
            entry.setdefault("instead", {})[path] = [old.model_dump(mode="json"), self.decisions.pop(path, None)]
            group.fields.remove(old)
        new = self._part_field(section, field, field, detail, at, value, {one.path for one in group.fields})
        self._add_detail(group, new)
        entry.setdefault("made", []).append(new.path)

    @staticmethod
    def _add_detail(group, new):
        item = _DETAIL.fullmatch(new.path)[1]
        group.fields.insert(1 + max(at for at, one in enumerate(group.fields) if one.path == item or one.path.startswith(item + ".")), new)

    @staticmethod
    def _details(*items):
        return dict.fromkeys(f"{key}.{leaf}" if leaf else key for item in items for key, part in item.items() if key != "id"
                             for leaf in (part if isinstance(part, dict) else (None,)))

    def _swap(self, section, path, old, new):
        """Give a saved item the details of `new` in the place of those of `old`. What is not as this read wrote it was
        changed by hand, and stays."""
        undo = self.decisions[path]["undo"]
        row = self.service(undo["key"]) if undo.get("created") else None
        entry = self._entry(undo["id"]) if "entry" in undo else None
        if not row and not entry:
            return
        parts, active = [], True
        for detail in self._details(old, new):
            was, will = screen.get(old, detail), screen.get(new, detail)
            now = _service_value(row, detail) if row else entry[detail]
            if was == will:
                continue
            if screen.listed(section.id, detail) or detail == "offerings":
                gone = set(was or ()) - set(will or ())
                if detail == "offerings":
                    gone |= {one.offering_key for one in self.services() if one.name in gone}
                    undo["unlinked"] = [one for one in undo.get("unlinked", ()) if one not in gone]
                will = [*(will or ()), *(one for one in now or () if one not in gone and one not in (will or ()))]
            elif now != was and not (_empty(detail, now) and _empty(detail, was)):
                continue
            elif will is None and entry and detail in REQUIRED[section.id]:
                active = False  # a project cannot be without it, so proposals do not use the project
                continue
            elif will is None and detail != "client_name":
                will = _EMPTY.get(detail, "")
            parts.append({**_part(detail, now), "before": will})
        if entry:
            values = {part["detail"]: part["before"] for part in parts}
            if not active or undo.get("switched_off"):
                undo["switched_off"], values["active"] = not active, active
            self._change_entry(path, lambda one: {**one, **values}, strict=False)
        elif parts:
            self._undo_saved_parts(section, {"parent": path, "parts": parts})

    def _strip(self, undo):
        """Take the texts out of a service that this read made and that is off now, if nobody changed it since. It keeps
        its name, and a later yes writes what is said then."""
        row = self.service(undo["key"]) if undo.get("created") else None
        if not row or row.is_active or any(_columns(row)[name] != pair[1] for name, pair in undo["columns"].items()):
            return
        empty = {name: "[]" if column.endswith("_json") else _EMPTY.get(name, "") for name, column in _COLUMNS.items()
                 if name not in ("name", "is_active")} | {"match_criteria": "{}"}
        rate = self.settings().commercial.default_billing_rate
        self._update_service(row, {**empty, "default_billing_rate": row.default_billing_rate if rate is None else rate})
        now = _columns(self.service(undo["key"]))
        for name, pair in undo["columns"].items():
            pair[1] = now[name]

    def _give_back(self, saved):
        """The details that a person said yes to are in an item again that was only taken out with its source."""
        for path in saved:
            for other, parts in self.said.get(path, {}).pop("hand", {}).items():
                if self.state(path) == "saved" and self.state(other) != "saved" and self.find(other):
                    self.add_parts(SECTIONS[path.partition("[")[0]], other, path, parts)

    def newer(self, paths=None, state=None):
        """A person decided about these now, or put off all of it. An earlier yes that waits for its item to come back
        is over then: the detail gets `state`, or is asked again with its item."""
        for item, entry in self.said.items():
            kept = entry.get("hand", {})
            for path in list(kept) if paths is None or item in paths else [path for path in kept if path in paths]:
                field, parts = self.find(item)[1], kept.pop(path)
                field.proposed = _without(field.proposed, parts)
                if state and path in paths:
                    self.decide(path, state)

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
            if self.state(field.path) is not None:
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
        if self.state(field.path) is not None and (by == "all" or not self._put_off(field.path)):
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
                if (one := self.find(other)) and self._rests_on(self._refused(), one[1]):
                    self.decide(other, "skipped", because="whose", by="source")
                    one[1].hold = "whose"

    def open_questions(self):
        """Everything that waits for a yes, and never a service that is ready and only waits for the rate."""
        return [field.path for section, field in self.fields() if self.state(field.path) is None and field.hold
                and not (section.id == SERVICES and field.hold == "rate_needed")]

    def undo(self, paths):
        wanted = []
        for path in dict.fromkeys(paths):
            if path not in self.decisions and not self.find(path):
                raise HTTPException(422, CHOOSE)
            if path.startswith(_PERSON + "."):  # together, because a signature needs a name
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
        if signer and (message := self._undo_signer(signer)):
            refused += [NotUndone(path=path, message=message) for path in signer]
        elif signer:
            for path in signer:
                self.decide(path, "undone")
        self._confirm_contract()
        return refused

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
        leaf = {path: "name" if path == _NAME else path.removeprefix(_PERSON + ".") for path in paths}
        undo = {leaf[path]: self.decisions[path]["undo"] for path in paths}
        before = {name: made["before"] for name, made in undo.items()}
        if "name" in before and before["name"] is None:
            # There was no signer. Take the whole one away, unless something was added to it by hand.
            empty = {"title": "", "email": None, "phones": [], "scheduling_url": None}
            whole = {**empty, **{name: made["after"] for name, made in undo.items()}}
            return self._put_back("identity", {"signature": None}, lambda settings: settings.identity.signature is not None
                                  and settings.identity.signature.model_dump(mode="json") == whole)
        before = {name: "" if name == "title" and value is None else value for name, value in before.items()}

        def unchanged(settings):
            now = settings.identity.signature.model_dump(mode="json") if settings.identity.signature else {}
            return all(now.get(name) == made["after"] for name, made in undo.items())

        return self._put_back("identity", {"signature": before}, unchanged)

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
        if row is None or any(_columns(row)[name] != pair[1] for name, pair in undo["columns"].items()):
            return CHANGED_SERVICE
        rows = {row.offering_key: _columns(row)}
        values = {"is_active": False} if undo["created"] else {name: pair[0] for name, pair in undo["columns"].items()}
        self._update_service(row, values)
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

    def _undo_saved_parts(self, section, undo):
        parts, item = undo["parts"], self.decisions[undo["parent"]]["undo"]
        if section.id == SERVICES:
            row = self.service(item["key"])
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
        entry = self._entry(item["id"])
        if entry is None or any(part["value"] not in entry[part["detail"]] if part["entry"] else entry[part["detail"]] != part["value"]
                                for part in parts):
            return CHANGED
        if any(part.get("before") is None and not part["entry"] and part["detail"] not in _EMPTY for part in parts):
            return CHANGED  # a detail the project cannot be without
        back = {part["detail"]: [item for item in entry[part["detail"]] if item != part["value"]] if part["entry"]
                else _EMPTY.get(part["detail"]) if part.get("before") is None else part["before"] for part in parts}
        self._change_entry(undo["parent"], lambda now: {**now, **back}, strict=False)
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


def save_stated(session, fill, principal) -> SetupFill:
    """Save what is safe and has no decision yet. Repeating it changes nothing."""
    return _run(session, fill, principal, _Work.automatic)[0]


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


def accept(session, fill, paths, edits, principal) -> ApplyResult:
    """A yes on cards. "source:2" in paths means that source 2 is about this business. What the yes makes safe is saved
    with it: the services that waited for a rate, and what waited for the source."""
    if not paths or not set(edits).issubset(paths) or any(_SOURCE.fullmatch(path) for path in edits):
        raise HTTPException(422, CHOOSE)

    edits = visible(edits)

    def action(work):
        work.divide()
        work.accept(paths, edits)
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
        if everything:
            work.newer()
        if later:
            return
        work.skip(work.open_questions() if everything else work.with_method(paths), "all" if everything else "value")
        # A no to a source can end a dispute, and what is left of it may be safe to save.
        work.automatic() if any(map(_SOURCE.fullmatch, paths)) else work.refresh()

    return _run(session, fill, principal, action)[0]


def undo(session, fill, paths, principal) -> tuple[SetupFill, list[NotUndone]]:
    """Put back the values from before. A value changed since stays, and is listed with the reason."""
    def action(work):
        work.newer(paths, "undone")
        refused = work.undo(work.with_method(paths))
        work.undo_copies()
        work.refresh()
        return refused

    return _run(session, fill, principal, action)
