"""Importing a shipped sample offering, or a saved blueprint, as an inactive draft, idempotently by ``import_key``
(design record 9.4, 9.11)."""
import json
from decimal import Decimal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models import Campaign
from app.models.offer_template import OfferingCommercial
from app.models.quote import CatalogItem
from app.offer_templates.contracts import OfferTemplate, SampleOffering, sample_item_placeholder
from app.offer_templates.registry import list_templates
from app.schemas.offer_template import ImportCatalogEntry, SampleImportRequest, SampleImportResult
from app.schemas.offering import OfferingCreate, OfferingProfile
from app.schemas.quote import CatalogItemCreate
from app.services import offerings
from app.services.creation_defaults import MissingCampaignRate
from app.services.offer_templates import Refusal
from app.services.offer_templates import blueprints, lifecycle


def find_sample(sample_key: str) -> tuple[OfferTemplate, SampleOffering]:
    for template in list_templates():
        for sample in template.samples():
            if sample.sample_key == sample_key:
                return template, sample
    raise Refusal(404, f"Unknown sample: {sample_key}.", "unknown_sample")


def _replay(session: Session, import_key: str) -> SampleImportResult | None:
    commercial = session.exec(select(OfferingCommercial).where(OfferingCommercial.import_key == import_key)).first()
    if commercial is None:
        return None
    campaign = session.exec(select(Campaign).where(Campaign.id == commercial.offering_id)).one()
    return SampleImportResult(dry_run=False, created=False, offering_key=campaign.offering_key or "",
                              commercial=lifecycle.commercial_read(session, campaign, commercial), catalog=[])


def _source_item(session: Session, raw: dict) -> UUID | None:
    """The catalog item a blueprint entry was captured from, when this session can read it; None for a shipped sample's
    entry, for another organization's item and for one that is gone."""
    try:
        source_id = UUID(str(raw.get("source_item_id")))
    except ValueError:
        return None
    return session.exec(select(CatalogItem.id).where(CatalogItem.id == source_id)).first()


def _plan(session: Session, sample: SampleOffering, mapping: dict[str, UUID]) -> list[ImportCatalogEntry]:
    entries = []
    for raw in sample.catalog:
        base = {f: raw.get(f) for f in ("sample_item_key", "name", "kind", "unit", "billing", "sku")}
        mapped_id = mapping.get(raw["sample_item_key"])
        if mapped_id is not None:
            if session.exec(select(CatalogItem.id).where(CatalogItem.id == mapped_id)).first() is None:
                raise Refusal(404, f"Catalog item {mapped_id} not found.", "catalog_item_not_found")
            entries.append(ImportCatalogEntry(**base, action="mapped", catalog_item_id=mapped_id))
            continue
        source_id = _source_item(session, raw)
        if source_id is not None:  # a blueprint entry whose item this session can read: the organization that saved it
            entries.append(ImportCatalogEntry(**base, action="mapped", catalog_item_id=source_id))
            continue
        existing = None if raw.get("sku") is None else session.exec(
            select(CatalogItem.id).where(CatalogItem.sku == raw["sku"])).first()
        if existing is not None:
            entries.append(ImportCatalogEntry(
                **base, action="conflict", catalog_item_id=existing,
                detail="A catalog item with this SKU already exists; map the sample item to it to reuse it."))
        else:
            entries.append(ImportCatalogEntry(**base, action="create", catalog_item_id=None))
    return entries


def _replace_placeholders(value, replacements: dict[str, str]):
    if isinstance(value, dict):
        return {k: (replacements.get(v, v) if k == "catalog_item_id" and isinstance(v, str) else _replace_placeholders(v, replacements))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_placeholders(v, replacements) for v in value]
    return value


def import_sample(session: Session, data: SampleImportRequest) -> SampleImportResult:
    replayed = _replay(session, data.import_key)
    if replayed is not None:
        return replayed
    template, sample = (find_sample(data.sample_key) if data.blueprint_id is None
                        else blueprints.as_sample(session, data.blueprint_id))
    lifecycle.require_enabled(session, template.key)
    plan = _plan(session, sample, data.catalog_mapping)
    if data.dry_run:
        return SampleImportResult(dry_run=True, created=False, offering_key=data.offering_key, commercial=None, catalog=plan)
    try:
        if session.exec(select(Campaign).where(Campaign.offering_key == data.offering_key)).first() is not None:
            raise Refusal(409, f"Offering {data.offering_key!r} already exists.", "offering_key_taken")
        conflicts = [e for e in plan if e.action == "conflict"]
        if conflicts:
            lines = "\n".join(f"{e.sample_item_key}: {e.catalog_item_id}" for e in conflicts)
            raise Refusal(409, "These sample items match catalog items that already exist; pass catalog_mapping to reuse them:\n"
                               + lines, "catalog_conflict", conflicts=conflicts)
        final = []
        for entry in plan:
            if entry.action != "create":
                final.append(entry)
                continue
            fields = CatalogItemCreate(sku=entry.sku, name=entry.name, kind=entry.kind, unit=entry.unit, billing=entry.billing,
                                       unit_price=0, source="sample").model_dump()
            fields["unit_price"] = Decimal("0.00")
            fields["unit_cost"] = None
            item = CatalogItem(**fields)
            session.add(item)
            session.flush()
            final.append(entry.model_copy(update={"catalog_item_id": item.id}))
        replacements = {str(sample_item_placeholder(sample.sample_key, e.sample_item_key)): str(e.catalog_item_id) for e in final}
        try:
            config = template.parse_config(_replace_placeholders(sample.config, replacements)).model_dump(mode="json")
        except ValidationError as error:
            raise Refusal(409, "The sample configuration does not match its template:\n" + lifecycle.issue_lines(
                lifecycle._issues(error)), "sample_invalid") from None
        try:
            campaign = offerings.create_offering(session, OfferingCreate(
                name=data.name or sample.offering["name"], description=sample.offering["description"],
                default_deliverables_json=json.dumps(sample.offering["deliverables"]),
                default_exclusions_json=json.dumps(sample.offering["exclusions"]), is_active=False,
                profile=OfferingProfile(key=data.offering_key)))
        except MissingCampaignRate as exc:
            raise Refusal(422, str(exc), "billing_rate_required") from None
        commercial = lifecycle._commit_or_drop_campaign(session, campaign, lambda: lifecycle.create_commercial(
            session, campaign, commercial_template=template.key, template_version=template.version, config=config,
            sample_key=sample.sample_key, import_key=data.import_key))
        session.refresh(commercial)
        session.refresh(campaign)
        return SampleImportResult(dry_run=False, created=True, offering_key=data.offering_key,
                                  commercial=lifecycle.commercial_read(session, campaign, commercial), catalog=final)
    except (Refusal, IntegrityError, offerings.DuplicateOfferingKey) as exc:
        session.rollback()
        replayed = _replay(session, data.import_key)  # a request with the same key landed first
        if replayed is not None:
            return replayed
        if isinstance(exc, Refusal):
            raise
        raise Refusal(409, f"Offering {data.offering_key!r} already exists.", "offering_key_taken") from exc
