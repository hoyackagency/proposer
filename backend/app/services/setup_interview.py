"""Workspace completion and short questions. The same review and apply path serves all channels."""
import json
import re
from copy import deepcopy

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlmodel import select

from app.core import auth
from app.models import Campaign, ContractTemplate, SetupFill
from app.schemas.contract import CONTRACT_KINDS, TITLE_MAX_CHARS
from app.schemas.org_settings import TYPED_PRICES
from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION, NeededPart
from app.services.industries import renamed
from app.services.industries.resolve import industry_of
from app.services.planning_documents.templates import READY_MADE
from app.services.settings_store import NEUTRAL_SETTINGS, get_org_settings
from app.services.setup_fill import batch, decide, jobs, parse, words, zero
from app.services.setup_fill.sections import SECTIONS

CONTRACT_QUESTION = (
    "How many months is the initial term in your approved agreement? "
    "You can also paste your approved text exactly as written. Start with these three lines, "
    "then put the text on the next line.\nKind: " + " or ".join(CONTRACT_KINDS) + "\nTitle: [name]\nApproved text:"
)

OWNER_ONLY = "An owner sets up this workspace."
STARTING_NOTE = "These are still our starting values. Change them in Settings, Proposals."

QUESTIONS = {
    "account": ("Who signs", "Who signs proposals, and what email should clients use?", "Sam Lee, sam@example.com"),
    "business": ("Your business", "What names do you use on proposals and on legal documents?",
                 "Pinemill Studio, registered as Pinemill Studio LLC."),
    "services": ("Services and prices", "What do you offer, and what do you charge per hour? Say 'don't show prices' if you would rather not.",
                 "Website reviews at $150 per hour."),
    "experience": ("Past work",
                   "What is one project you completed, what kind of client was it for, and what was the result?",
                   "We simplified the checkout for an independent retailer and reduced abandoned orders."),
    "facts": ("Rules and facts", "What should we always remember when writing a proposal?",
              "Use short sentences and include our weekday support hours."),
    "contracts": ("Contracts", CONTRACT_QUESTION, "The initial term is 12 months."),
    "proposal": ("How your proposals look", "What style should your proposals use?", "Simple covers in warm colors."),
}


class Step(BaseModel):
    id: str
    title: str
    complete: bool
    missing: list[str]
    note: str | None = None


class StartingValue(BaseModel):
    id: str
    label: str
    value: str


class HeldBack(BaseModel):
    """A value that was found, and not saved because something else stands there. The person decides on the setup page."""
    path: str
    part: str  # where it stands on the setup page: "How you set your prices"
    label: str
    found: str  # "$125 an hour"
    saved: str  # "$150 an hour"
    sources: list[str]  # who said it: "hoyack.com", "Pasted text 1"


class SetupStatus(BaseModel):
    steps: list[Step]
    next: str | None  # None too for someone who cannot set up the workspace
    complete: bool
    can_set_up: bool = True  # an owner. Nobody else gets the setup pages, a question or a reminder.
    message: str | None = None
    starting_note: str | None = None
    starting_values: list[StartingValue] = []
    # The four things that a proposal cannot do without, as the setup page counts them. `steps` counts more than these.
    ready: bool = False  # nothing of the four is missing
    needed: list[NeededPart] = []
    held: list[HeldBack] = []  # for an owner


class Question(BaseModel):
    complete: bool
    section: str | None = None
    question: str | None = None
    example: str | None = None
    passed_over: list[str] = []
    message: str | None = None  # why there is no question, when setup is not complete


class Answer(BaseModel):
    section: str = Field(max_length=30)
    text: str = Field(min_length=1, max_length=300_000)


def starting_values(current):
    """What a proposal uses that is still as we set it, the terms first because a client reads them. A value that was
    chosen on purpose and is the same as ours cannot be told apart, so the words never say that nobody chose it."""
    neutral = NEUTRAL_SETTINGS
    terms, ours = current.commercial.payment_terms, neutral.commercial.payment_terms
    defaults, our_defaults = current.document_defaults, neutral.document_defaults
    days = f" Due in {ours.hourly.net_days} days." if ours.hourly.net_days else ""
    payment = [text for same, text in (
        (terms.fixed_price == ours.fixed_price,
         f"{ours.fixed_price.deposit_percent:g}% deposit, then {ours.fixed_price.net_days} days (fixed price)."),
        (terms.hourly == ours.hourly, f"{ours.hourly.advance_percent:g}% in advance (hourly).{days}"),
        (terms.subscription == ours.subscription, f"{ours.subscription.net_days} days (monthly)."),
    ) if same]
    shown = [text for key, text in (("include_charts", "graphs"), ("include_glance", "at-a-glance page"),
                                    ("include_visuals", "cover"))
             if getattr(defaults, key) and getattr(our_defaults, key)]
    validity = neutral.commercial.validity_days
    found = (
        ("payment", "Payment", " ".join(payment)),
        ("expiration", "Expiration date", (f"{validity} days" if validity else "none")
         if current.commercial.validity_days == validity and not current.commercial.validity_off else ""),
        ("kind_of_work", "Kind of work", READY_MADE[our_defaults.document_profile].name
         if defaults.document_profile == our_defaults.document_profile else ""),
        ("shown", "Shown on proposals", ", ".join(shown)),
    )
    return [StartingValue(id=key, label=label, value=value) for key, label, value in found if value]


def hours_note(session, organization_id, current) -> str | None:
    """How the hours behind the rate are worked out and where to use other numbers; None where hours make no price. It asks
    nothing. A new plan uses the story point method the firm starts with, and the server's hours a point where it marked none;
    any other method counts once a proposal picks it."""
    from app.core.config import get_settings
    from app.services.estimates.start import hours_a_point, marked, marked_points
    from app.services.planning_documents.templates import resolve

    if current.estimation.default == TYPED_PRICES or not current.commercial.default_billing_rate:
        return None
    try:
        points = resolve(session, organization_id, current.document_defaults.document_profile).methodology == "story_points"
    except ValueError:  # a template that is no longer there
        points = False
    own, started = marked_points(current.estimation), marked(current.estimation)
    each = hours_a_point(own) if own is not None else get_settings().planning_hours_per_story_point
    where = 'Settings, Proposals, "How you estimate"'
    if points and own is not None:
        return f"Hours come from story points in the plan, at your own {_hours(each)} a point. Change it in {where}."
    how = "Northstar suggests the hours on each proposal."
    if points:
        how = "Hours come from story points in the plan" + (f", {_hours(each)} a point without AI." if each else ".")
    if started is not None:
        return f'{how} You start with "{started.name}": check it on the Price step of a proposal and save it there to use its numbers.'
    if any(not method.archived for method in current.estimation.methods):
        return f'{how} To use your own numbers from the start, mark a method "Start with this one on a proposal" in {where}. You can also pick one on the Price step.'
    return f'{how} To use your own numbers, add them in {where} and mark "Start with this one on a proposal".'


def _hours(number) -> str:
    return "1 hour" if number == 1 else f"{number.normalize():f} hours"


def needed(session, organization_id, fill=None) -> list[NeededPart]:
    """What is missing of who signs, the business name, one service and how prices are set. `fill`: the newest read. A service
    that it found and that waits for the prices is there, as on the page."""
    current = get_org_settings(session, organization_id)
    signer, identity = current.identity.signature, current.identity
    found = []

    def add(key, missing, said):
        found.append(NeededPart(id=key, part=words.PARTS[key], missing=missing, words=said))

    if left := [name for name, value in (("name", signer and signer.name), ("title", signer and signer.title), ("email", signer and signer.email))
                if not (value and value.strip())]:
        add("account", left, "who signs, with a title and an email" if len(left) == 3 else f"the {' and the '.join(left)} of the person who signs")
    if not identity.prepared_by.strip() or identity.prepared_by == NEUTRAL_SETTINGS.identity.prepared_by:
        add("business", ["business name"], "your business name")
    if not _services(session, organization_id) and not any(
            field["path"].startswith("services.offerings[") and field.get("hold") == "rate_needed" and field["path"] not in fill.result_json.get("decisions", {})
            for section in (fill.result_json.get("sections", []) if fill else []) for field in section["fields"]):
        add("services", ["service"], "one service")
    if decide._rate_open(current):
        add("prices", ["hourly rate or another way"], "how you set your prices")
    return found


def held(session, organization_id, fill) -> list[HeldBack]:
    """What the newest read found for a place where something else is saved now, both in words."""
    if fill is None:
        return []
    current, review, result = get_org_settings(session, organization_id), jobs.read(fill), []
    names = {source.id: source.name for source in review.sources}
    for section in review.sections:
        for field in section.fields:
            if field.decision or field.status != "differs" or field.hold not in ("replaces", "conflict") or field.path.endswith("]"):
                continue
            # As it is now: a person may have changed it since the read.
            now = decide._live(SECTIONS[section.id], field.path, current) if "[" not in field.path else field.current
            found, saved = [one.words for one in field.options if one.words] or [field.words], words.of(field.path, words.like(now, field.proposed))
            if all(found) and saved and saved not in found:
                result.append(HeldBack(path=field.path, part=words.part(section.id, field.path), label=field.label, found=" or ".join(found), saved=saved,
                                       sources=[names[one] for one in field.source_ids if one in names]))
    return result


def _services(session, organization_id) -> bool:
    return session.exec(select(Campaign.id).where(Campaign.organization_id == organization_id,
                        Campaign.kind == "offering", Campaign.is_active.is_(True)).limit(1)).first() is not None


def status(session, organization_id, can_set_up=True):
    current = get_org_settings(session, organization_id)
    fill = batch.last_read(session) if can_set_up else None
    identity, neutral = current.identity, NEUTRAL_SETTINGS
    signer = identity.signature
    services = _services(session, organization_id)
    contracts = session.exec(select(ContractTemplate.id).where(ContractTemplate.organization_id == organization_id,
                             ContractTemplate.archived_at.is_(None)).limit(1)).first()
    # Saving a signer also populates the project manager. It says nothing about contract review.
    details = current.contract.msa_field_defaults.model_dump(exclude={"project_manager"})
    defaults = neutral.contract.msa_field_defaults.model_dump(exclude={"project_manager"})
    contract_ready = bool(contracts) or details != defaults
    if not contract_ready:
        # Only the workspace-wide confirmation is public. Reviews themselves stay member-private.
        table = SetupFill.__table__
        contract_ready = session.connection().scalar(select(table.c.id).where(
            table.c.organization_id == organization_id,  # only an apply writes the flag, and a batch has no applied_at
            table.c.result_json["confirmed_contract_defaults"].as_boolean().is_(True),
        ).limit(1)) is not None
    required = {
        "account": {"Signer name": signer and signer.name.strip(), "Signer email": signer and signer.email},
        "business": {"Business name": identity.prepared_by.strip() and identity.prepared_by != neutral.identity.prepared_by,
                     "Legal name": identity.legal_name.strip() and identity.legal_name != neutral.identity.legal_name},
        "services": {"Hourly rate": current.commercial.default_billing_rate is not None or current.estimation.default == TYPED_PRICES, "An offering": services},
        "experience": {"A past project": current.writer.past_performance},
        "facts": {"A writing rule or fact": current.writer.policies or current.writer.facts},
        "contracts": {"A contract or its details": contract_ready},
        "proposal": {},
    }
    steps = []
    for key, values in required.items():
        missing = [label for label, value in values.items() if not value]
        note = None
        if (key == "proposal" and current.document_defaults == neutral.document_defaults
                and current.visuals.style_prompt == neutral.visuals.style_prompt):
            note = "Using recommended defaults."
        elif key == "services":
            note = hours_note(session, organization_id, current)
        steps.append(Step(id=key, title=QUESTIONS[key][0], complete=not missing, missing=missing, note=note))
    pending = next((step.id for step in steps if not step.complete), None)
    missing = needed(session, organization_id, fill)
    ours = starting_values(current)
    notes = [STARTING_NOTE] if ours else []
    if renamed.asked_again(session, organization_id, current):
        # It is no missing answer: a finished setup stays finished.
        notes.append(renamed.NOTE)
        ours.append(StartingValue(id="kind_of_work", label="Kind of work", value=renamed.QUESTION))
    return SetupStatus(steps=steps, next=pending if can_set_up else None, complete=pending is None, can_set_up=can_set_up,
                       message=None if can_set_up else OWNER_ONLY, starting_note=" ".join(notes) or None, starting_values=ours,
                       ready=not missing, needed=missing, held=held(session, organization_id, fill))


def next_question(session, organization_id, progress, passed_over=()):
    """The first question that is still open and that the person did not pass over in this conversation."""
    if not set(passed_over) <= set(QUESTIONS):
        raise HTTPException(422, "Choose a workspace setup step.")
    passed = [key for key in QUESTIONS if key in passed_over]
    if progress.complete:
        return Question(complete=True, passed_over=passed)
    if not progress.can_set_up:
        return Question(complete=False, passed_over=passed, message=progress.message)
    open_steps = [step for step in progress.steps if not step.complete]
    if (step := next((step for step in open_steps if step.id not in passed), None)) is None:
        names = [step.title for step in open_steps]
        left = " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))
        return Question(complete=False, passed_over=passed,
                        message=f"Only what you passed over is left: {left}. You can answer it any time.")
    _, question, example = QUESTIONS[step.id]
    if step.id in ("services", "experience", "facts") and not auth.is_internal(organization_id):
        # The question is the same for everyone; the example is from the kind of work that the workspace chose.
        settings = get_org_settings(session, organization_id)
        if industry := industry_of(settings, settings.document_defaults.document_profile):
            example = getattr(industry.setup, step.id)
    return Question(complete=False, section=step.id, question=question, example=f"Made-up example: {example}",
                    passed_over=passed)


def _contract_reply(text):
    """Only transform a literal duration or an explicitly labelled, unmodified agreement."""
    match = re.fullmatch(r"(?:(?:the )?initial term(?: is |: *))?([0-9]{1,3}) months?\.?", text.strip(), re.IGNORECASE)
    entry = re.fullmatch(r"Kind: *([a-z_]+) *\r?\nTitle:([^\r\n]+)\r?\nApproved text: *\r?\n(.+)", text, re.IGNORECASE | re.DOTALL)
    if match and 1 <= int(match[1]) <= 120:
        contracts = {"details": {"initial_term_months": int(match[1])}}
    elif (entry and entry[1].lower() in CONTRACT_KINDS and 0 < len(entry[2].strip()) <= TITLE_MAX_CHARS
          and entry[3].strip()):
        contracts = {"library": [{"kind": entry[1].lower(), "title": entry[2].strip(),
                                  "body_markdown": entry[3], "include_by_default": False}]}
    elif parse.has_csv_header(text) or (not text.lstrip().lower().startswith("kind:") and parse._OPEN.search(text)):
        return text
    else:
        raise HTTPException(422, CONTRACT_QUESTION + "\nUse a term of 1 to 120 months, such as '12 months'.")
    return _block({"format": SETUP_FORMAT, "version": SETUP_VERSION, "contracts": contracts})


def _block(document):
    return f"```{SETUP_FORMAT}\n{json.dumps(document, ensure_ascii=False)}\n```"


def answer(session, principal, section, text):
    if section not in QUESTIONS:
        raise HTTPException(422, "Choose a workspace setup step.")
    scope = [s.id for s in SECTIONS.values() if s.step == section and s.id != "proposal.brief"]
    if section == "contracts":
        text = _contract_reply(text)
    elif section == "services" and (rate := zero.reply(text)) is not None:
        text = _block(zero.as_answer(rate))
    row = jobs.start(session, principal, session.info.get("membership_id"), text=text, scope=scope)
    if section == "contracts":
        review = deepcopy(row.result_json)
        for item in review["sections"]:
            for field in item["fields"]:
                field["default_accept"] = False
        row.result_json = review
    return row
