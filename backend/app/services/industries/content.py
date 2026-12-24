"""The kinds of work (``app/data/industry_profiles.yaml``), read and checked once at import.

A kind of work is a planning template plus one entry in that file with the same key. A broken file stops the app from
starting instead of failing a customer's request later. The file holds no figures: a number is typed by a person.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.offering import OfferingCreate, OfferingPlanning, OfferingProfile
from app.schemas.quote import MONTHS_PER_PERIOD, Billing, CatalogItemCreate
from app.services.planning_documents.catalog import DocumentKind
from app.services.planning_documents.templates import READY_MADE, PlanningTemplate

CONTENT_FILE = Path(__file__).resolve().parents[2] / "data" / "industry_profiles.yaml"

# In the order in which they are shown.
KEYS = ("software_development", "msp", "mssp", "it_integration", "cloud_devops", "ai_automation", "data_engineering",
        "erp_crm", "consulting")
KEY = r"^[a-z][a-z0-9_]{1,39}$"
PRICING_METHOD = {"fixed": "fixed_price", "hourly": "t_and_m", "usual": "auto", "monthly": "auto"}
ITEM_KIND = {"one_time": "one_time_fee", "usage": "usage"}  # every repeating billing is a recurring service
# These documents would say "not provided" throughout until a firm's own facts are asked.
NOT_YET = {"service_levels", "incident_response"}
NAMES_WITH_DIGITS = ("SOC 2", "ISO 27001", "Microsoft 365", "Dynamics 365")
BANNED = re.compile(r"industry standard|calibrated|certified|best.in.class|world.class|guarantee|_", re.IGNORECASE)
LAYOUT = re.compile(r"\bheading|\bsection|\bbullet|\btable\b", re.IGNORECASE)
HOURLY_RATE = re.compile(r"\$\d[\d.,]* per hour")

Method = Literal["story_points", "tshirt", "counted", "stages", "fixed_time", "past_jobs", "cover"]
Charge = Literal["fixed", "hourly", "usual", "monthly"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Driver(Strict):
    """A quantity: something one can count."""

    label: str = Field(min_length=2, max_length=40)
    unit: str = Field(min_length=1, max_length=40)
    ask: str = Field(min_length=10, max_length=200)


class Fact(Strict):
    label: str = Field(min_length=2, max_length=40)
    ask: str = Field(min_length=10, max_length=200)


class Choice(Strict):
    key: str = Field(pattern=KEY)
    label: str = Field(min_length=1, max_length=60)


class Question(Strict):
    key: str = Field(pattern=KEY)
    needed: bool
    ask: str = Field(min_length=10, max_length=200)
    choices: tuple[Choice, ...] | None = Field(default=None, min_length=2, max_length=5)


class DriverUse(Strict):
    key: str
    needed: bool
    only_if: dict[str, list[str]] | None = None  # asked only after one of these answers to that question


class Item(Strict):
    name: str = Field(min_length=3, max_length=60)
    billing: Billing
    per: str | None = None  # the quantity that one unit of the price stands for; none: a flat fee


class Starter(Strict):
    """An example service. The person reads it, types the price and saves it as an own service."""

    name: str = Field(min_length=3, max_length=60)
    description: str = Field(min_length=20, max_length=200)
    charge: Charge
    suggested_method: Method | None = None  # none: the one of its kind of work
    documents: tuple[DocumentKind, ...] = Field(min_length=1, max_length=3)
    deliverables: tuple[str, ...] = Field(min_length=2, max_length=6)
    exclusions: tuple[str, ...] = Field(min_length=1, max_length=4)
    items: tuple[Item, ...] = Field(default=(), max_length=3)


class Setup(Strict):
    """Example answers shown with the setup questions."""

    services: str = Field(min_length=10, max_length=160)
    experience: str = Field(min_length=10, max_length=160)
    facts: str = Field(min_length=10, max_length=160)


class Charging(Strict):
    questions: tuple[Question, ...] = Field(default=(), max_length=2)
    checks: tuple[str, ...] = Field(min_length=1, max_length=2)
    note: str = Field(min_length=20, max_length=300)


class Buying(Strict):
    checks: tuple[str, ...] = Field(min_length=1, max_length=2)


class Shared(Strict):
    drivers: dict[str, Driver]
    checks: dict[str, str]
    facts: dict[str, Fact]


class Industry(Strict):
    key: str
    choose_when: str = Field(min_length=20, max_length=220)
    technical: bool
    suggested_method: Method
    note: str = Field(default="", max_length=900)  # empty: the text was not better with it than without it
    questions: tuple[Question, ...] = Field(min_length=1, max_length=4)
    drivers: tuple[DriverUse, ...] = Field(min_length=2, max_length=6)
    checks: tuple[str, ...]
    own_checks: tuple[str, ...] = ()
    facts: tuple[str, ...] = Field(default=(), max_length=3)
    setup: Setup
    starters: tuple[Starter, ...] = Field(min_length=3, max_length=4)

    @model_validator(mode="after")
    def enough(self) -> Industry:
        needed = sum(q.needed for q in self.questions) + sum(d.needed for d in self.drivers)
        if not 2 <= needed <= 5:
            raise ValueError(f"{self.key}: {needed} needed questions and quantities; use 2 to 5")
        if self.note and len(self.note) < 200:
            raise ValueError(f"{self.key}: a note has 200 to 900 characters, or is left out")
        if not 2 <= len(self.checks) + len(self.own_checks) <= 6:
            raise ValueError(f"{self.key}: use 2 to 6 checks in all")
        if sum(starter.charge != "monthly" for starter in self.starters) < 2:
            raise ValueError(f"{self.key}: at least two example services must not be monthly")
        return self


class Content(Strict):
    version: Literal[1]
    applies_from: date  # a proposal made before this day gets no note and no questions
    shared: Shared
    charging: dict[Literal["recurring", "fixed", "hourly"], Charging]
    buying: dict[Literal["gov"], Buying]
    industries: tuple[Industry, ...]


def service_key(name: str) -> str:
    """The key the web app gives a service of this name."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:64]


def service_of(starter: Starter, industry: Industry, template: PlanningTemplate) -> OfferingCreate:
    """The service an example stands for, as it is saved. It has no rate of its own: `default_billing_rate` here is only the
    model's default. Planning documents are made when the person asks for them, never by themselves."""
    if (starter.suggested_method or industry.suggested_method) == "story_points":
        methodology = "story_points"
    else:
        methodology = "sfp" if template.methodology == "story_points" else template.methodology
    planning = OfferingPlanning(enabled=True, document_profile=industry.key, kinds=list(starter.documents),
                                methodology=methodology, max_block_hours=template.max_block_hours, generate="off")
    return OfferingCreate(
        name=starter.name, description=starter.description,
        default_deliverables_json=json.dumps(starter.deliverables, ensure_ascii=False),
        default_exclusions_json=json.dumps(starter.exclusions, ensure_ascii=False),
        default_pricing_method=PRICING_METHOD[starter.charge],
        profile=OfferingProfile(key=service_key(starter.name), planning=planning),
    )


def _text(where: str, text: str, *, figures: bool = False) -> list[str]:
    """What is wrong with one text that a person or the writer will read."""
    found = []
    kept = text
    for name in NAMES_WITH_DIGITS:
        kept = kept.replace(name, "")
    if not figures and re.search(r"[\d$€£%]", kept):
        found.append(f"{where}: no number, percentage or price here: {text!r}")
    if match := BANNED.search(text):
        found.append(f"{where}: {match.group(0)!r} is not allowed: {text!r}")
    if text != text.strip() or "  " in text or "\n" in text:
        found.append(f"{where}: stray space or line break: {text!r}")
    return found


def _check(where: str, text: str) -> list[str]:
    found = _text(where, text)
    if len(text) > 200 or not text.endswith("?"):
        found.append(f"{where}: a check is one question of at most 200 characters: {text!r}")
    return found


def _questions(where: str, questions: tuple[Question, ...], asks: dict[str, str]) -> list[str]:
    found = []
    for question in questions:
        at = f"{where} question {question.key}"
        found += _text(at, question.ask)
        if asks.setdefault(question.key, question.ask) != question.ask:
            found.append(f"{at}: asked in other words elsewhere")
        choices = question.choices or ()
        for choice in choices:
            found += _text(at, choice.label)
        if len({choice.key for choice in choices}) != len(choices):
            found.append(f"{at}: an answer is listed twice")
    if len({question.key for question in questions}) != len(questions):
        found.append(f"{where}: a question is listed twice")
    return found


def _starter(where: str, starter: Starter, industry: Industry, template: PlanningTemplate, shared: Shared) -> list[str]:
    found = []
    for text in (starter.name, starter.description, *starter.deliverables, *starter.exclusions,
                 *(item.name for item in starter.items)):
        found += _text(where, text)
        if len(text) > 200:
            found.append(f"{where}: too long: {text!r}")
    if missing := set(starter.documents) - set(template.kinds):
        found.append(f"{where}: {sorted(missing)} not in the planning template")
    if early := NOT_YET & set(starter.documents):
        found.append(f"{where}: {sorted(early)} needs the firm's own facts, which nobody asks for yet")
    monthly = starter.charge == "monthly"
    if monthly != any(item.billing in MONTHS_PER_PERIOD for item in starter.items) or (starter.items and not monthly):
        found.append(f"{where}: a monthly example needs a repeating item, and only a monthly one has items")
    quantities = {use.key for use in industry.drivers}
    for item in starter.items:
        if item.per is not None and item.per not in quantities:
            found.append(f"{where}: {item.per} is not one of its quantities")
            continue
        repeats = item.billing in MONTHS_PER_PERIOD
        unit = shared.drivers[item.per].unit if item.per else ("month" if repeats else "each")
        CatalogItemCreate(name=item.name, kind=ITEM_KIND.get(item.billing, "recurring_service"), unit=unit,
                          billing=item.billing, unit_price=1)  # only to see that it can be saved; a person types the price
    try:
        service_of(starter, industry, template)
    except ValueError as exc:
        found.append(f"{where}: the app would not save it: {exc}")
    return found


def problems(content: Content, templates: Mapping[str, PlanningTemplate] = READY_MADE) -> list[str]:
    """Every rule that one field alone cannot tell."""
    shared, found = content.shared, []
    asks: dict[str, str] = {}
    for key, item in {**shared.drivers, **shared.facts}.items():
        found += _text(f"shared {key}", item.label) + _text(f"shared {key}", item.ask, figures=True)
    for key, driver in shared.drivers.items():
        found += _text(f"shared {key}", driver.unit)
    for key, text in shared.checks.items():
        found += _check(f"shared check {key}", text)
    for key, part in content.charging.items():
        found += _text(f"charging {key}", part.note) + _questions(f"charging {key}", part.questions, asks)
        for text in part.checks:
            found += _check(f"charging {key}", text)
    for key, part in content.buying.items():
        for text in part.checks:
            found += _check(f"buying {key}", text)

    listed = [industry.key for industry in content.industries]
    if tuple(listed) != KEYS:
        found.append(f"the kinds of work are {', '.join(KEYS)}, once each and in this order; the file has {', '.join(listed)}")
    services: dict[str, str] = {}
    used: set[str] = set()
    for industry in content.industries:
        at, template = industry.key, templates.get(industry.key)
        if template is None:
            found.append(f"{at}: no planning template has this key")
            continue
        found += _text(f"{at} choose_when", industry.choose_when) + _text(f"{at} note", industry.note)
        if LAYOUT.search(industry.note):
            found.append(f"{at} note: a note says what to cover, not how to lay it out")
        if industry.technical == (at == "consulting"):
            found.append(f"{at}: only business consulting is not technical")
        found += _questions(at, industry.questions, asks)
        answers = {question.key: {choice.key for choice in question.choices or ()} for question in industry.questions}
        for use in industry.drivers:
            if use.key not in shared.drivers:
                found.append(f"{at}: unknown quantity {use.key}")
            for question, wanted in (use.only_if or {}).items():
                if not wanted or not set(wanted) <= answers.get(question, set()):
                    found.append(f"{at}: {use.key} depends on an unknown answer to {question}: {wanted}")
        quantities = [use.key for use in industry.drivers]
        if len(set(quantities)) != len(quantities):
            found.append(f"{at}: a quantity is listed twice")
        used |= set(quantities)
        found += [f"{at}: unknown check {key}" for key in industry.checks if key not in shared.checks]
        found += [f"{at}: unknown fact {key}" for key in industry.facts if key not in shared.facts]
        for text in industry.own_checks:
            found += _check(f"{at} check", text)
        for text in (industry.setup.services, industry.setup.experience, industry.setup.facts):
            found += _text(f"{at} setup", text, figures=True)
        if not HOURLY_RATE.search(industry.setup.services):
            found.append(f"{at} setup: the services example names an hourly rate, because that setup step asks for one")
        for starter in industry.starters:
            where, key = f"{at} example {starter.name!r}", service_key(starter.name)
            if key in services:
                found.append(f"{where}: same name as in {services[key]}")
            services[key] = at
            found += _starter(where, starter, industry, template, shared)
    found += [f"shared quantity nobody uses: {key}" for key in shared.drivers if key not in used]
    return found


def parse_content(data: Any, templates: Mapping[str, PlanningTemplate] = READY_MADE) -> Content:
    """Check the file; raises ValueError (a pydantic ValidationError is one) with every rule it breaks."""
    content = Content.model_validate(data)
    if found := problems(content, templates):
        raise ValueError("\n".join(found))
    return content


def _load() -> Content:
    return parse_content(yaml.safe_load(CONTENT_FILE.read_text(encoding="utf-8")))


CONTENT: Content = _load()
INDUSTRIES: dict[str, Industry] = {industry.key: industry for industry in CONTENT.industries}
