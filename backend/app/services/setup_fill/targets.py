"""Map setup proposals without writing to a workspace. Validate against the same models used at save time."""
import json
import re

from app.schemas.company_profile import ExperienceEntry
from app.schemas.contract import ContractCreate
from app.schemas.offering import OfferingCreate
from app.schemas.org_settings import GROUPS, OrgSettings
from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION, SetupDocument
from app.services.planning_documents.templates import check_settings_write
from app.services.setup_fill.sections import SECTIONS
from pydantic import ValidationError


def _merge(base: dict, changes: dict) -> dict:
    merged = dict(base)
    for key, value in changes.items():
        if isinstance(value, dict):
            value = _merge(base.get(key) or {}, value)
        merged[key] = value
    return merged


def _offering(item: dict, index: int) -> dict:
    """A draft key for validation. The apply step checks uniqueness across the workspace."""
    fields = item.copy()
    name = fields.get("name", "")
    key = re.sub("[^a-z0-9]+", "_", name.lower()).strip("_")
    if not key:
        key = f"service_{index}"
    elif not key[0].isalpha() or len(key) < 2:
        key = f"o_{key}"
    profile = {"key": key[:64]}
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


def _issues(exc: ValidationError, prefix="") -> list[str]:
    return [f"{prefix}{'.'.join(map(str, error['loc']))} {error['msg']}".strip()
            for error in exc.errors(include_input=False, include_url=False)]


def _validate(group, change, settings):
    if group in {"offerings", "contracts"}:
        model = OfferingCreate if group == "offerings" else ContractCreate
        errors = []
        for index, item in enumerate(change):
            try:
                model.model_validate(item)
            except ValidationError as exc:
                errors.extend(_issues(exc, f"[{index}]."))
        return errors
    if group == "brief":
        return []  # bounded by the setup schema, saved as an onboarding answer
    base = getattr(settings, group).model_dump()
    if group == "identity" and "signature" in change and base["signature"] is None:
        base["signature"] = {"email": None, "title": "", "phones": [], "scheduling_url": None}
    if group == "writer" and "past_performance" in change:
        for item in change["past_performance"]:
            ExperienceEntry.model_validate(item)
    validated = GROUPS[group].model_validate(_merge(base, change))
    if group == "document_defaults":
        check_settings_write(settings, settings.model_copy(update={group: validated}))
    return []


def validate_against(document: SetupDocument | dict, settings: OrgSettings) -> dict[str, list[str]]:
    """Validate each section independently so a bad color never invalidates a valid signer or vice versa."""
    raw = document.model_dump(exclude_none=True) if isinstance(document, SetupDocument) else document
    errors = {}
    if not isinstance(raw, dict):
        return {"document": ["Expected a setup object."]}
    header = {key: raw[key] for key in ("format", "version") if key in raw}
    try:
        SetupDocument.model_validate(header)
    except ValidationError as exc:
        errors["document"] = _issues(exc)
    for step, fields in raw.items():
        if step in header:
            continue
        if step not in SetupDocument.model_fields or not isinstance(fields, dict):
            errors[step] = ["Unknown step or invalid section object."]
            continue
        for key, value in fields.items():
            section = f"{step}.{key}"
            if section not in SECTIONS:
                errors[section] = ["Unknown setup section."]
                continue
            try:
                part = SetupDocument.model_validate({"format": SETUP_FORMAT, "version": SETUP_VERSION, step: {key: value}})
                for group, change in to_targets(part, settings).items():
                    issues = _validate(group, change, settings)
                    if issues:
                        errors.setdefault(section, []).extend(issues)
            except ValidationError as exc:
                errors.setdefault(section, []).extend(_issues(exc))
    return errors
