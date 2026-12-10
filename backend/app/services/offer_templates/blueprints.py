"""Offering blueprints: a saved starting point captured from a templated offering, with every tenant number blanked.

What is stored is the ``SampleOffering`` shape (``offering``, ``catalog``, ``config``), so importing a blueprint runs the
sample import. A catalog entry also stores ``source_item_id``, the item it was captured from, which lets an import by
the same organization reuse that item. No read returns it: every read goes through ``BlueprintCatalogEntry``, which has
no such field. No price, cost, unit cost or supplier term is stored at all.
"""
import json
import re
from datetime import datetime, timezone
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlmodel import Session, col, or_, select

from app.core import auth, tenancy
from app.models.offer_template import OfferingBlueprint
from app.models.quote import CatalogItem
from app.offer_templates import registry
from app.offer_templates.contracts import OfferTemplate, SampleOffering, sample_item_placeholder
from app.schemas.offer_template import (BlueprintCatalogEntry, BlueprintContent, BlueprintSummary, OfferingBlueprintDetail,
                                        OfferingBlueprintRead, OfferingBlueprintUpdate)
from app.offer_templates.registry import UnknownTemplate
from app.services.offer_templates import Refusal, lifecycle

_OFFERING_FIELDS = ("name", "description", "deliverables", "exclusions")
_ENTRY_FIELDS = ("sample_item_key", "name", "kind", "unit", "billing", "sku")
_ITEM_REF = "catalog_item_id"  # the key every template configuration names a catalog item by (as samples.py reads it)


def sample_key(blueprint_id: UUID) -> str:
    """The namespace of a blueprint's placeholders, and what ``OfferingCommercial.sample_key`` records for its imports."""
    return f"blueprint:{blueprint_id}"


def _references(node, found: list[str]) -> list[str]:
    """Every distinct catalog item id the configuration refers to, in the order met."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == _ITEM_REF and isinstance(value, str):
                if value not in found:
                    found.append(value)
            else:
                _references(value, found)
    elif isinstance(node, list):
        for value in node:
            _references(value, found)
    return found


def _rewrite(node, placeholders: dict[str, str]):
    """The configuration with each item reference replaced by its placeholder. A reference to an item that is gone
    becomes a ``none`` cost where it is a catalog cost source, and is unset anywhere else."""
    if isinstance(node, list):
        return [_rewrite(value, placeholders) for value in node]
    if not isinstance(node, dict):
        return node
    reference = node.get(_ITEM_REF)
    if isinstance(reference, str) and reference not in placeholders:
        if node.get("kind") == "catalog":
            return {"kind": "none"}
        return {key: None if key == _ITEM_REF else _rewrite(value, placeholders) for key, value in node.items()}
    return {key: placeholders[value] if key == _ITEM_REF and isinstance(value, str) else _rewrite(value, placeholders)
            for key, value in node.items()}


def _slug(item: CatalogItem, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", (item.sku or item.name or "").lower()).strip("_")[:48] or "item"
    slug, n = base, 1
    while slug in taken:
        n += 1
        slug = f"{base}_{n}"
    taken.add(slug)
    return slug


def _item(session: Session, reference: str) -> CatalogItem | None:
    try:
        return session.get(CatalogItem, UUID(reference))
    except ValueError:
        return None


def capture(session: Session, *, offering_key: str, name: str, description: str, industry: str, version: int | None,
            actor: str | None) -> OfferingBlueprint:
    """Save the offering's working copy, or its published ``version``, as a private blueprint."""
    loaded = lifecycle.load(session, offering_key, version)
    if loaded.version is not None:
        offering = json.loads(loaded.version.content_json).get("offering", {})
        template_version = loaded.version.template_version
    else:
        offering = lifecycle.working_content(session, loaded.campaign, loaded.commercial)["offering"]
        template_version = loaded.commercial.template_version
    blank = loaded.template.blank_config(loaded.config)
    blueprint_id = uuid4()
    catalog, placeholders, taken = [], {}, set()
    for reference in _references(blank, []):
        item = _item(session, reference)
        if item is None:
            continue
        key = _slug(item, taken)
        placeholders[reference] = str(sample_item_placeholder(sample_key(blueprint_id), key))
        catalog.append({"sample_item_key": key, "name": item.name, "kind": item.kind, "unit": item.unit, "billing": item.billing,
                        "sku": item.sku, "source_item_id": str(item.id)})
    try:
        config = loaded.template.parse_config(_rewrite(blank, placeholders)).model_dump(mode="json")
    except ValidationError as error:  # a template whose blank configuration does not parse: its own fault, said plainly
        raise Refusal(409, "The blank configuration does not match its commercial template:\n" + lifecycle.issue_lines(
            lifecycle._issues(error)), "blueprint_invalid") from None
    content = {"offering": {"name": offering.get("name") or "", "description": offering.get("description") or "",
                            "deliverables": offering.get("deliverables") or [], "exclusions": offering.get("exclusions") or []},
               "catalog": catalog, "config": config}
    text, content_hash = lifecycle.canonical(content)
    row = OfferingBlueprint(id=blueprint_id, organization_id=loaded.campaign.organization_id, name=name, description=description,
                            industry=industry, commercial_template=loaded.template.key, template_version=template_version,
                            content_json=text, content_hash=content_hash, source_offering_key=loaded.campaign.offering_key,
                            created_by=actor)
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _mine(session: Session, row: OfferingBlueprint) -> bool:
    return row.organization_id == tenancy.organization_of(session)


def list_blueprints(session: Session, *, include_archived: bool = False, commercial_template: str | None = None) -> list[OfferingBlueprint]:
    """The organization's own blueprints and every shared one (the session's read rule). Archived ones are listed only
    on request, and only the organization's own."""
    organization_id = tenancy.organization_of(session)
    own = col(OfferingBlueprint.organization_id).is_(None) if organization_id is None else OfferingBlueprint.organization_id == organization_id
    active = OfferingBlueprint.status == "active"
    query = select(OfferingBlueprint).where(or_(active, own) if include_archived else active)
    if commercial_template is not None:
        query = query.where(OfferingBlueprint.commercial_template == commercial_template)
    return list(session.exec(query.order_by(OfferingBlueprint.name, col(OfferingBlueprint.created_at))).all())


def get_blueprint(session: Session, blueprint_id: UUID) -> OfferingBlueprint:
    row = session.get(OfferingBlueprint, blueprint_id)
    if row is None:
        raise Refusal(404, f"Offering blueprint {blueprint_id} not found.", "blueprint_not_found")
    return row


def update(session: Session, blueprint_id: UUID, data: OfferingBlueprintUpdate, principal) -> OfferingBlueprint:
    """Rename, describe, share, unshare, archive or restore one of the organization's own blueprints. A shared one of
    another organization is readable here and is 404 to write, as a private one is."""
    row = get_blueprint(session, blueprint_id)
    if not _mine(session, row):
        raise Refusal(404, f"Offering blueprint {blueprint_id} not found.", "blueprint_not_found")
    changes = data.model_dump(exclude_unset=True)
    if changes.get("shared") is True and principal is not None and auth.organization_kind(principal.organization_id) != "internal":
        raise Refusal(403, "Only an internal workspace can share a template with every organization.", "internal_workspace_required")
    for name, value in changes.items():
        setattr(row, name, value)
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def as_sample(session: Session, blueprint_id: UUID) -> tuple[OfferTemplate, SampleOffering]:
    """A blueprint the session can read, as the pair the sample import runs on. Its catalog entries keep
    ``source_item_id`` for the import plan, which maps an entry to that item when the importing session can read it."""
    row = get_blueprint(session, blueprint_id)
    if row.status != "active":
        raise Refusal(409, "This template is archived; restore it before importing from it.", "blueprint_archived")
    template = lifecycle._template_for(row.commercial_template, row.template_version)
    stored = json.loads(row.content_json)
    return template, SampleOffering(
        sample_key=sample_key(row.id), commercial_template=row.commercial_template, template_version=row.template_version,
        name=row.name, description=row.description, offering=stored["offering"], catalog=stored["catalog"], config=stored["config"])


def content_of(row: OfferingBlueprint) -> BlueprintContent:
    """The stored content as any reader may see it: a catalog entry is cut down to its public fields here."""
    stored = json.loads(row.content_json)
    return BlueprintContent(
        offering={field: stored["offering"].get(field) for field in _OFFERING_FIELDS},
        catalog=[BlueprintCatalogEntry(**{field: entry.get(field) for field in _ENTRY_FIELDS}) for entry in stored["catalog"]],
        config=stored["config"])


def _counts(row: OfferingBlueprint, config: dict) -> dict[str, int]:
    """The template's own counts of a stored configuration; empty when its template is gone or the configuration no longer parses."""
    try:
        template = registry.get_template(row.commercial_template)
        return template.config_summary(template.parse_config(config))
    except (UnknownTemplate, ValidationError):
        return {}


def read(session: Session, row: OfferingBlueprint) -> OfferingBlueprintRead:
    stored = json.loads(row.content_json)
    counts = _counts(row, stored["config"])
    summary = BlueprintSummary(drivers=counts.get("drivers", 0), components=counts.get("components", 0),
                               activities=counts.get("activities", 0), catalog=len(stored["catalog"]), counts=counts)
    return OfferingBlueprintRead(
        id=row.id, name=row.name, description=row.description, industry=row.industry, commercial_template=row.commercial_template,
        template_version=row.template_version, shared=row.shared, mine=_mine(session, row), status=row.status, summary=summary,
        created_at=row.created_at, updated_at=row.updated_at)


def detail(session: Session, row: OfferingBlueprint) -> OfferingBlueprintDetail:
    return OfferingBlueprintDetail(**read(session, row).model_dump(), content=content_of(row))
