"""Map setup proposals without writing to a workspace. Validate against the same models used at save time."""
import json
import re
from dataclasses import dataclass, field
from typing import get_args

from app.schemas.company_profile import ExperienceEntry
from app.schemas.contract import KIND_LABELS, ContractCreate
from app.schemas.offering import OfferingCreate
from app.schemas.org_settings import GROUPS, OrgSettings
from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION, MissingField, SetupDocument
from app.services.planning_documents.templates import check_settings_write
from app.services.setup_fill.sections import ITEMS, REQUIRED, SECTIONS
from pydantic import ValidationError
from pydantic_core.core_schema import ErrorType


def _merge(base: dict, changes: dict) -> dict:
    merged = dict(base)
    for key, value in changes.items():
        if isinstance(value, dict):
            value = _merge(base.get(key) or {}, value)
        merged[key] = value
    return merged


def key_of(name: str) -> str | None:
    """The key a service's name gives, or None for a name without Latin letters or digits."""
    key = re.sub("[^a-z0-9]+", "_", name.lower()).strip("_")
    if key and (not key[0].isalpha() or len(key) < 2):
        key = f"o_{key}"
    return key[:64] or None


def _offering(item: dict, index: int) -> dict:
    """A draft key for validation. The apply step checks uniqueness across the workspace."""
    fields = item.copy()
    profile = {"key": key_of(fields.get("name", "")) or f"service_{index}"}
    if "match_criteria" in fields:
        profile["match_criteria"] = fields.pop("match_criteria")
    for source, column in (("win_themes", "win_themes_json"), ("deliverables", "default_deliverables_json"),
                           ("exclusions", "default_exclusions_json"), ("pricing_table", "default_pricing_table_json")):
        if source in fields:
            fields[column] = json.dumps(fields.pop(source), ensure_ascii=False, allow_nan=False)
    return {**fields, "profile": profile}


def _section_targets(section, value, settings: OrgSettings | None) -> dict:
    if section.id == "account.person":
        signature = value.copy()
        name = signature.pop("full_name", None)
        if name is not None:
            signature["name"] = name
        if "phones" in signature:
            signature["phones"] = [{"label": "", **line} for line in signature["phones"]]
        result = {"identity": {"signature": signature}}
        if name and settings is not None and not settings.contract.msa_field_defaults.project_manager.strip():
            result["contract"] = {"msa_field_defaults": {"project_manager": name}}
        return result
    if section.id == "services.offerings":
        value = [_offering(item, index) for index, item in enumerate(value, 1)]
    elif section.id == "experience.past_performance":
        value = {"past_performance": [{"id": f"experience-{index}", **item}
                                      for index, item in enumerate(value, 1)]}
    elif section.id == "contracts.details":
        value = {"msa_field_defaults": value}
    elif section.id == "facts.rules":
        value = {"policies": value}
    elif section.id == "facts.facts":
        value = {"facts": value}
    elif section.id == "proposal.visual_style":
        value = {"style_prompt": value}
    return {section.target: value}


def to_targets(document: SetupDocument, settings: OrgSettings | None = None) -> dict:
    """Partial groups, offering and contract create payloads, and the first brief. Never inject pricing defaults."""
    data = document.model_dump(exclude_none=True)
    result = {}
    for section in SECTIONS.values():
        value = data.get(section.step, {}).get(section.key)
        if value is not None:
            result = _merge(result, _section_targets(section, value, settings))
    return result


# The words on the settings cards, for the details of an item in each list of items.
# A detail not listed here is called by its own name, read as words.
LABELS = {
    "experience.past_performance": {"title": "Title", "client_type": "Client type", "client_name": "Client name",
                                    "may_name_client": "Client may be named", "summary": "Summary"},
    "services.offerings": {"name": "Name", "target_client_profile": "Target client",
                           "pricing_table": "Default pricing table"},
    "contracts.library": {"title": "Name", "kind": "Kind", "body_markdown": "Text",
                          "include_by_default": "Included on new proposals"},
}
# Choices by the words on the settings cards. Any other choice is shown as its own value, read as words.
_CHOICES = {**KIND_LABELS, "auto": "Auto-select pricing", "t_and_m": "Time & materials", "fixed_price": "Fixed price",
            "value_pricing": "Value pricing", "subscription": "Subscription", "license": "License"}
SIGNER_NEEDED = "Add the name of the person who signs proposals to save these."
_UNCLEAR = "{label} is not in the expected form."
_SENTENCES = {
    "missing": "{label} is missing.",
    "string_too_long": "{label} is too long. Keep it to {max_length} characters.",
    "too_long": "{label} has {actual_length} entries. Keep it to {max_length}.",
    "greater_than": "{label} must be more than {gt}.",
    "greater_than_equal": "{label} must be at least {ge}.",
    "less_than": "{label} must be less than {lt}.",
    "less_than_equal": "{label} must be at most {le}.",
    "string_type": "{label} must be text.",
    "list_type": "{label} must be a list.",
    **dict.fromkeys(("bool_type", "bool_parsing"), "{label} must be yes or no."),
    **dict.fromkeys(("int_type", "int_parsing", "int_from_float"), "{label} must be a whole number."),
    **dict.fromkeys(("float_type", "float_parsing"), "{label} must be a number."),
}
_BUILT_IN = frozenset(get_args(ErrorType))
_STORED = {"experience.past_performance": ExperienceEntry, "services.offerings": OfferingCreate}


def listed(words: list[str], last: str = "and") -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} {last} {words[-1]}"


def together(sentences, limit: int = 500, before: str = "") -> str:
    """Every problem once, as whole sentences, within the room a review card gives them."""
    kept = []
    for sentence in dict.fromkeys(sentences):
        if kept and len(before) + sum(map(len, kept)) + len(kept) + len(sentence) > limit:
            break
        kept.append(sentence)
    return (before + " ".join(kept))[:limit]


def label(section, key: str | None) -> str:
    """What a person sees for one detail: the settings card's words, else the detail's own name read as words."""
    if section is None:
        return key.replace("_", " ").capitalize() if key else "This value"
    sample = section.example[0] if isinstance(section.example, list) else section.example
    if key in (None, section.key) or not isinstance(sample, dict):
        return section.title  # the section itself, or one value or a list of lines with nothing else to name
    if section.id == "account.person" and key == "name":
        key = "full_name"  # where the signer's name is saved, and what the review calls it
    return LABELS.get(section.id, {}).get(key) or key.replace("_", " ").capitalize()


def _number(value):
    """A limit as a person writes it: 1500 and 0, never 1,500 or 0.0."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _sentence(message) -> str:
    """A message written where a rule is checked, as a sentence: field names read as words, a capital first."""
    text = str(message).removeprefix("Value error, ").removeprefix("Assertion failed, ").strip()
    text = re.sub(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", lambda name: name[0].replace("_", " "), text)
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else text + "."


def plain(error: dict, section=None) -> str:
    """One validator error as a sentence a person can act on, in the words on screen.
    Never an internal path, a field's stored name or the validator's own wording."""
    kind, ctx = error["type"], error.get("ctx") or {}
    names = [part for part in error["loc"] if isinstance(part, str)]
    key = names[-1] if names else None
    if kind == "missing" and key == "name" and section and section.id == "account.person":
        return SIGNER_NEEDED
    if kind == "extra_forbidden" and key:
        return f'We do not read a detail called "{key}" here. Remove it.'
    if kind in {"value_error", "assertion_error"}:
        return _sentence(ctx.get("error") or error["msg"])
    if kind not in _BUILT_IN:
        return str(error["msg"])  # raised by this app with a sentence written for people
    name = label(section, key)
    if error["loc"] and isinstance(error["loc"][-1], int):
        if section and key == section.key and section.id in LABELS:
            name = f"This {ITEMS[section.id][0].lower()}"  # a whole item of the list, not one of its details
        elif key:
            # One entry of a list of lines. The list itself is not what is wrong, and its other entries are fine.
            name = f"One of the {name.lower()}" if name.endswith("s") else f"One entry in the {name.lower()}"
    if kind == "string_too_short" and ctx.get("min_length") == 1:
        return f"{name} is empty."
    if kind in {"literal_error", "enum"}:
        choices = [_CHOICES.get(value, value.replace("_", " "))
                   for value in re.findall(r"'([^']*)'", str(ctx.get("expected", "")))]
        return f"{name} must be {listed(choices, 'or')}." if choices else _UNCLEAR.format(label=name)
    if kind == "string_pattern_mismatch" and "#" in str(ctx.get("pattern")):
        return f"{name} must be a color such as #1A2B3C."
    if kind == "string_pattern_mismatch" and "http" in str(ctx.get("pattern")):
        return f"{name} must be a web address that starts with http:// or https://."
    try:
        return _SENTENCES.get(kind, _UNCLEAR).format(**{k: _number(v) for k, v in ctx.items()} | {"label": name})
    except (KeyError, IndexError, ValueError):
        return _UNCLEAR.format(label=name)


def missing_field(section, key: str) -> MissingField:
    """What the owner is asked for when an item was read without a required detail."""
    stored = _STORED[section.id].model_fields[key]
    longest = next((rule.max_length for rule in stored.metadata if hasattr(rule, "max_length")), None)
    return MissingField(field=key, label=label(section, key), help=REQUIRED[section.id][key],
                        example=section.example[0][key], max_length=longest)


@dataclass
class Issues:
    """Why a section cannot be saved as it stands.
    An item listed in `missing` with no problems was read and only lacks those details."""
    problems: list[str] = field(default_factory=list)  # plain sentences
    missing: dict[int, list[str]] = field(default_factory=dict)  # position of a list item -> required details it lacks

    def __bool__(self):
        return bool(self.problems or self.missing)


def _errors(exc: ValidationError) -> list[dict]:
    return exc.errors(include_input=False, include_url=False)


def _item_errors(model, item, gaps) -> list[dict]:
    """One list item against its stored form. A required detail already known to be missing is not a problem."""
    try:
        model.model_validate(item)
    except ValidationError as exc:
        return [error for error in _errors(exc) if not (len(error["loc"]) == 1 and error["loc"][0] in gaps)]
    return []


def _validate(group, change, settings, missing) -> list[dict]:
    if group in {"offerings", "contracts"}:
        model = OfferingCreate if group == "offerings" else ContractCreate
        return [error for index, item in enumerate(change)
                for error in _item_errors(model, item, missing.get(index, ()))]
    if group == "brief":
        return []  # bounded by the setup schema, saved as an onboarding answer
    errors = []
    if group == "writer" and "past_performance" in change:
        # One by one, so a project that lacks a detail says so and never hides the projects beside it.
        change = dict(change)
        for index, item in enumerate(change.pop("past_performance")):
            errors.extend(_item_errors(ExperienceEntry, item, missing.get(index, ())))
        if not change:
            return errors
    base = getattr(settings, group).model_dump()
    if group == "identity" and "signature" in change and base["signature"] is None:
        base["signature"] = {"email": None, "title": "", "phones": [], "scheduling_url": None}
    try:
        validated = GROUPS[group].model_validate(_merge(base, change))
        if group == "document_defaults":
            check_settings_write(settings, settings.model_copy(update={group: validated}))
    except ValidationError as exc:
        errors.extend(_errors(exc))
    return errors


# Written where nothing is known. None of these is a name, a title, a summary or a kind of client.
STAND_INS = frozenset(("na", "n a", "none", "unknown", "tbd", "not specified", "not stated", "not known", "not given",
                       "not provided"))


def blank(value) -> bool:
    """Nothing to keep: left out, only spaces or punctuation, or a stand-in such as N/A or Unknown."""
    return value is None or (isinstance(value, str)
                             and " ".join(re.findall(r"[^\W_]+", value.casefold())) in {"", *STAND_INS})


def _check(section, value, settings: OrgSettings) -> Issues:
    """One section's value against the setup schema and the models used at save time."""
    issues = Issues()
    required = REQUIRED.get(section.id, ())
    if required and isinstance(value, list):
        # A required detail left blank is one left out. The item is kept and the review asks for the detail.
        value = [{key: item[key] for key in item if key not in required or not blank(item[key])}
                 if isinstance(item, dict) else item for item in value]
        issues.missing = {index: gaps for index, item in enumerate(value) if isinstance(item, dict)
                          and (gaps := [key for key in required if key not in item])}
    try:
        part = SetupDocument.model_validate({"format": SETUP_FORMAT, "version": SETUP_VERSION,
                                             section.step: {section.key: value}})
        # Only where this section is saved. A value it also copies elsewhere, such as the signer's name into the
        # contract details, is not something the person sent and has the same limits there.
        errors = [error for group, change in to_targets(part, settings).items() if group == section.target
                  for error in _validate(group, change, settings, issues.missing)]
    except ValidationError as exc:
        errors = _errors(exc)
    issues.problems = list(dict.fromkeys(plain(error, section) for error in errors))
    return issues


def validate_against(document: SetupDocument | dict, settings: OrgSettings) -> dict[str, Issues]:
    """Validate each section independently so a bad color never invalidates a valid signer or vice versa.
    Only a section with something to report is returned, with its problems apart from the details it lacks."""
    raw = document.model_dump(exclude_none=True) if isinstance(document, SetupDocument) else document
    found = {}
    if not isinstance(raw, dict):
        return {"document": Issues(["Expected a setup object."])}
    header = {key: raw[key] for key in ("format", "version") if key in raw}
    try:
        SetupDocument.model_validate(header)
    except ValidationError as exc:
        found["document"] = Issues([plain(error) for error in _errors(exc)])
    for step, fields in raw.items():
        if step in header:
            continue
        if step not in SetupDocument.model_fields or not isinstance(fields, dict):
            found[step] = Issues(["Unknown step or invalid section object."])
            continue
        for key, value in fields.items():
            section = f"{step}.{key}"
            if section not in SECTIONS:
                found[section] = Issues(["Unknown setup section."])
            elif issues := _check(SECTIONS[section], value, settings):
                found[section] = issues
    return found
