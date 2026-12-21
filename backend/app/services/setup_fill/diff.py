"""Review a setup document without saving any settings."""
import re
import unicodedata

from app.schemas.setup_fill import (
    SETUP_FORMAT,
    SETUP_VERSION,
    SetupDocument,
    SetupFieldRead,
    SetupSectionRead,
)
from app.services.settings_store import NEUTRAL_SETTINGS
from app.services.setup_fill import targets
from app.services.setup_fill.sections import SECTIONS, for_scope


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


def _slug(title: str, used: set[str]) -> str:
    plain = "".join(c for c in unicodedata.normalize("NFKD", title) if not unicodedata.combining(c))
    base = re.sub("[^a-z0-9]+", "-", plain.lower()).strip("-")[:80].rstrip("-") or "entry"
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


def _field(path, label, proposed, current, seed):
    status = "same" if current == proposed else "empty" if current in (None, "", [], {}) or current == seed else "differs"
    return SetupFieldRead(path=path, label=label, proposed=proposed, current=current, status=status,
                          confidence="provided", default_accept=status == "empty")


_LIMITS = {"experience.past_performance": 100, "services.offerings": 20}


def _normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _matching(section, item, index, supplied_id, settings, offerings, contracts):
    """Return only review metadata. Ambiguous matches must never silently update an arbitrary row."""
    if section.id == "services.offerings":
        key = targets._offering(item, index + 1)["profile"]["key"]
        return [{"key": row.offering_key, "name": row.name, "id": str(row.id),
                 "updated_at": row.updated_at.isoformat()} for row in offerings
                if row.offering_key == key or _normalized(row.name) == _normalized(item["name"])]
    title = _normalized(item["title"])
    if section.id == "contracts.library":
        return [{"id": str(row.id), "version": row.version, "title": row.title, "updated_at": row.updated_at.isoformat()}
                for row in contracts if _normalized(row.title) == title]
    derived = _slug(item["title"], set())
    return [{"id": entry.id, "title": entry.title} for entry in settings.writer.past_performance
            if entry.id in (supplied_id, derived) or _normalized(entry.title) == title]


def _record_fields(section, items, settings, offerings, contracts, warnings, csv):
    limit = _LIMITS.get(section.id, len(items))
    if len(items) > limit:
        label = "name" if section.id == "services.offerings" else "title"
        omitted = []
        for i, item in enumerate(items[limit:], limit + 1):
            name = item.get(label) if isinstance(item, dict) else None
            omitted.append(name[:160] if isinstance(name, str) and name else f"Item {i}")
        warnings.append(f"{section.title} has a limit of {limit} items per fill. Left out " + ", ".join(omitted) + ".")
    used = {entry.id for entry in settings.writer.past_performance}
    for index, raw in enumerate(items[:limit]):
        label = f"Row {index + 2}" if csv else f"{section.title} {index + 1}"
        field = SetupFieldRead(path=f"{section.id}[{index}]", label=label, status="invalid", confidence="provided")
        item = dict(raw) if isinstance(raw, dict) else {}
        notes = []
        supplied_id = None
        if section.id == "experience.past_performance":
            # A supplied ID may identify a stored entry, but never becomes a new ID.
            supplied_id = item.pop("id", None)
            for key, size in (("title", 160), ("summary", 1200)):
                if isinstance(item.get(key), str) and len(item[key]) > size:
                    item[key] = item[key][:size]
                    notes.append(f"{key.capitalize()} shortened to {size:,} characters.")
        part = {"format": SETUP_FORMAT, "version": SETUP_VERSION, section.step: {section.key: [item]}}
        errors = targets.validate_against(part, settings).get(section.id)
        if errors:
            field.invalid_reason = f"{label}. {errors[0]}"[:500]
            yield field
            continue
        item = SetupDocument.model_validate(part).model_dump(mode="json", exclude_none=True)[section.step][section.key][0]
        matches = _matching(section, item, index, supplied_id, settings, offerings, contracts)
        if len(matches) > 1:
            field.invalid_reason = f"{label} matches more than one saved item. Check the name."
            yield field
            continue
        current = matches[0] if matches else None
        if current:
            notes.append(f"Matches saved item {current.get('key') or current['id']}.")
        if section.id == "experience.past_performance":
            item["id"] = current["id"] if current else _slug(item["title"], used)
        field.proposed = item
        field.current = current
        field.status = "duplicate" if current else "new_item"
        field.default_accept = not current and not item.get("may_name_client", False)
        field.note = " ".join(notes) or None
        yield field


def _fields(section, value, settings):
    if isinstance(value, list):
        saved = set(settings.writer.policies if section.id == "facts.rules" else settings.writer.facts)
        for index, item in enumerate(value):
            item = item.strip()
            same = item in saved
            yield SetupFieldRead(path=f"{section.id}[{index}]", label=f"{section.title} {index+1}",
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


def propose(document, scope, settings, offerings=(), contracts=(), *, warnings=None, csv=False) -> list[SetupSectionRead]:
    allowed = {item.id for name in normalize_scope(scope) for item in for_scope(name)}
    sections = []
    if warnings is None:
        warnings = []
    for section in SECTIONS.values():
        group = document.get(section.step)
        if section.id not in allowed or not isinstance(group, dict) or group.get(section.key) is None:
            continue
        value = group[section.key]
        if isinstance(value, list) and section.id in {*_LIMITS, "contracts.library"}:
            fields = list(_record_fields(section, value, settings, offerings, contracts, warnings, csv))
            state = "ready" if any(f.status != "invalid" for f in fields) else "invalid" if fields else "empty"
            sections.append(SetupSectionRead(id=section.id, step=section.step, title=section.title,
                                             state=state, fields=fields))
            continue
        part = {"format": document["format"], "version": document["version"],
                section.step: {section.key: group[section.key]}}
        errors = targets.validate_against(part, settings).get(section.id)
        if errors:
            fields = [SetupFieldRead(path=section.id, label=section.title, status="invalid", confidence="provided",
                                     invalid_reason=errors[0][:500])]
        else:
            clean = SetupDocument.model_validate(part).model_dump(mode="json", exclude_none=True)
            fields = list(_fields(section, clean[section.step][section.key], settings))
        sections.append(SetupSectionRead(id=section.id, step=section.step, title=section.title,
                                         state="invalid" if errors else "ready" if fields else "empty", fields=fields))
    return sections
