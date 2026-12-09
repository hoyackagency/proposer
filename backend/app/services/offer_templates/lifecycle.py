"""Template library and per-organization activation. Tenancy scopes the session to one organization, so the
activation queries filter by commercial template only (ruling RA2-2)."""
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import TypeVar
from uuid import UUID

from pydantic import BaseModel, ValidationError
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.models import Campaign
from app.models.quote import OfferingItem
from app.models.offer_template import OfferingCommercial, OfferingTemplateActivation, OfferingVersion
from app.offer_templates.contracts import Issue, OfferTemplate, ValidationResult
from app.offer_templates.registry import UnknownTemplate, get_template
from app.schemas.offer_template import OfferingCommercialRead
from app.schemas.offering import OfferingCreate
from app.services import catalog, offerings
from app.services.offer_templates import Refusal
from app.services.creation_defaults import MissingCampaignRate
from app.services.offer_templates.costs import margin_defaults_of, resolve_costs

T = TypeVar("T")


def template_or_refuse(key: str) -> OfferTemplate:
    try:
        return get_template(key)
    except UnknownTemplate:
        raise Refusal(404, f"Unknown commercial template: {key}.", "unknown_commercial_template") from None


def _activation(session: Session, commercial_template: str) -> OfferingTemplateActivation | None:
    return session.exec(select(OfferingTemplateActivation).where(
        OfferingTemplateActivation.commercial_template == commercial_template)).first()


def is_enabled(session: Session, commercial_template: str) -> bool:
    """No row means disabled (record 9.5)."""
    row = _activation(session, commercial_template)
    return row is not None and row.enabled


def set_activation(session: Session, commercial_template: str, enabled: bool) -> OfferingTemplateActivation:
    """Two first activations at once both insert; the loser updates the winner's row (last writer wins)."""
    row = _activation(session, commercial_template)
    if row is None:
        row = OfferingTemplateActivation(commercial_template=commercial_template, enabled=enabled)
        session.add(row)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            row = _activation(session, commercial_template)
            if row is None:  # the unique index refused something else; let it surface
                raise
        else:
            session.refresh(row)
            return row
    row.enabled = enabled
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def require_enabled(session: Session, commercial_template: str) -> None:
    if not is_enabled(session, commercial_template):
        raise Refusal(409, f"The {commercial_template} template is not enabled for this organization.",
                      "commercial_template_disabled")


def issue_lines(issues: list[Issue]) -> str:
    """The first ten issues of severity error, one ``<path>: <message>`` per line."""
    return "\n".join(f"{i.path}: {i.message}" for i in [i for i in issues if i.severity == "error"][:10])


def canonical(content: dict) -> tuple[str, str]:
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def create_commercial(session: Session, campaign: Campaign, *, commercial_template: str, template_version: str, config: dict,
                      sample_key: str | None = None, import_key: str | None = None) -> OfferingCommercial:
    """Stores the configuration as given (never parsed here); the caller commits."""
    commercial = OfferingCommercial(
        organization_id=campaign.organization_id, offering_id=campaign.id, commercial_template=commercial_template,
        template_version=template_version, config_json=canonical(config)[0], sample_key=sample_key, import_key=import_key)
    session.add(commercial)
    session.flush()
    return commercial


def get_commercial(session: Session, key: str) -> tuple[Campaign, OfferingCommercial]:
    try:
        campaign = offerings.get_offering(session, key)
    except LookupError:
        raise Refusal(404, f"Offering {key!r} not found.", "offering_not_found") from None
    commercial = session.exec(select(OfferingCommercial).where(OfferingCommercial.offering_id == campaign.id)).first()
    if commercial is None:
        raise Refusal(404, f"Offering {key!r} has no commercial template.", "offering_not_templated")
    return campaign, commercial


def lock_campaign(session: Session, campaign_id: UUID) -> Campaign | None:
    """The campaign read again under its row lock (``SELECT ... FOR UPDATE``), which the transaction keeps until the
    caller commits or rolls back. Attaching a commercial row and activating an offering both take it before their
    checks, so the second of two concurrent requests waits and then sees what the first committed: an active offering is
    never left with a draft commercial row. It is an ORM select, so the session's tenancy criteria apply; None when
    the row is gone or is not this organization's. SQLite has no row locks and reads the row again without one."""
    return session.exec(select(Campaign).where(Campaign.id == campaign_id).with_for_update()
                        .execution_options(populate_existing=True)).first()


def attach(session: Session, key: str, commercial_template: str) -> tuple[Campaign, OfferingCommercial]:
    """Gives an existing offering its commercial row: a draft at revision 1 holding the template's default configuration.
    Refused while the offering is active, so a live offering is never pulled from the pickers and only publishing
    activates a templated offering (record 9.5). ``is_active`` is read under the campaign's row lock, which is held to
    the commit, so an activation at the same moment (``refuse_activation``) either committed first and is seen here, or
    waits and finds the draft row."""
    try:
        campaign = offerings.get_offering(session, key)
    except LookupError:
        raise Refusal(404, f"Offering {key!r} not found.", "offering_not_found") from None
    template = template_or_refuse(commercial_template)
    require_enabled(session, template.key)
    campaign = lock_campaign(session, campaign.id)
    if campaign is None:  # deleted since it was loaded
        raise Refusal(404, f"Offering {key!r} not found.", "offering_not_found")
    already = Refusal(409, f"Offering {key!r} already has a commercial template.", "offering_already_templated")
    if session.exec(select(OfferingCommercial).where(OfferingCommercial.offering_id == campaign.id)).first() is not None:
        raise already
    if campaign.is_active:
        raise Refusal(409, f"Offering {key!r} is active. Deactivate the offering first, or clone it.", "offering_active")
    config = template.parse_config({}).model_dump(mode="json")
    try:
        commercial = create_commercial(session, campaign, commercial_template=template.key,
                                       template_version=template.version, config=config)
        session.commit()
    except IntegrityError:  # two attaches at once: the unique offering_id settles it
        session.rollback()
        raise already from None
    session.refresh(commercial)
    return campaign, commercial


def latest_version(session: Session, offering_id: UUID) -> OfferingVersion | None:
    return session.exec(select(OfferingVersion).where(OfferingVersion.offering_id == offering_id).order_by(
        col(OfferingVersion.number).desc())).first()


def _list_or_empty(raw: str | None) -> list:
    """The legacy campaign routes store any string in these columns; what is not a JSON list reads as [] (as
    proposal_writer_service._loads_list does)."""
    try:
        value = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return value if isinstance(value, list) else []


def working_content(session: Session, campaign: Campaign, commercial: OfferingCommercial) -> dict:
    return {"offering": {"key": campaign.offering_key, "name": campaign.name, "description": campaign.description or "",
                         "deliverables": _list_or_empty(campaign.default_deliverables_json),
                         "exclusions": _list_or_empty(campaign.default_exclusions_json),
                         "default_pricing_method": campaign.default_pricing_method},
            "profile": offerings.offering_profile(campaign).model_dump(mode="json"),
            "items": [{"item_id": str(item.id), "sku": item.sku, "name": item.name, "description": item.description,
                       "kind": item.kind, "unit": item.unit, "billing": item.billing, "unit_price": f"{item.unit_price:.2f}",
                       "taxable": item.taxable, "default_term_months": item.default_term_months,
                       "quantity": f"{mapping.quantity:.4f}", "requirement": mapping.requirement, "position": mapping.position,
                       "scope_note": mapping.scope_note, "term_months": mapping.term_months,
                       "offering_unit_price": None if mapping.unit_price is None else f"{mapping.unit_price:.2f}"}
                      for mapping, item in catalog.list_offering_items(session, campaign.offering_key)],
            "commercial_template": commercial.commercial_template, "template_version": commercial.template_version,
            "config": json.loads(commercial.config_json)}


def has_unpublished_changes(session: Session, campaign: Campaign, commercial: OfferingCommercial) -> bool:
    latest = latest_version(session, campaign.id)
    return latest is None or canonical(working_content(session, campaign, commercial))[1] != latest.content_hash


def commercial_read(session: Session, campaign: Campaign, commercial: OfferingCommercial) -> OfferingCommercialRead:
    latest = latest_version(session, campaign.id)
    return OfferingCommercialRead(
        offering_key=campaign.offering_key, offering_id=campaign.id, name=campaign.name,
        commercial_template=commercial.commercial_template, template_version=commercial.template_version,
        status=commercial.status, revision=commercial.revision, config=json.loads(commercial.config_json),
        sample_key=commercial.sample_key,
        has_unpublished_changes=has_unpublished_changes(session, campaign, commercial),
        latest_version=None if latest is None else latest.number, is_active=campaign.is_active, updated_at=commercial.updated_at)


@dataclass(frozen=True)
class Loaded:
    campaign: Campaign
    commercial: OfferingCommercial
    version: OfferingVersion | None
    template: OfferTemplate
    config: BaseModel


def _issues(error: ValidationError) -> list[Issue]:
    return [Issue(path="/".join(str(part) for part in e["loc"]), code=e["type"], severity="error", message=e["msg"])
            for e in error.errors(include_input=False, include_url=False)]


def _template_for(commercial_template: str, template_version: str) -> OfferTemplate:
    try:
        return get_template(commercial_template, template_version)
    except UnknownTemplate:
        raise Refusal(409, f"The {commercial_template} template, version {template_version}, is not available.",
                      "commercial_template_unavailable") from None


def load(session: Session, key: str, version: int | None = None) -> Loaded:
    campaign, commercial = get_commercial(session, key)
    held = None
    if version is not None:
        held = session.exec(select(OfferingVersion).where(
            OfferingVersion.offering_id == campaign.id, OfferingVersion.number == version)).first()
        if held is None:
            raise Refusal(404, f"Offering {key!r} has no version {version}.", "version_not_found")
        source = (held.commercial_template, held.template_version, json.loads(held.content_json)["config"])
    else:
        source = (commercial.commercial_template, commercial.template_version, json.loads(commercial.config_json))
    template = _template_for(source[0], source[1])
    try:
        config = template.parse_config(source[2])
    except ValidationError as error:
        issues = _issues(error)
        raise Refusal(409, "The stored configuration no longer matches this commercial template:\n" + issue_lines(issues),
                      "stored_config_invalid", issues=issues) from None
    return Loaded(campaign=campaign, commercial=commercial, version=held, template=template, config=config)


class StaleRevision(Exception):
    def __init__(self, current: OfferingCommercial) -> None:
        super().__init__(f"The configuration is now at revision {current.revision}.")
        self.current = current


def put_config(session: Session, key: str, config: dict, expected_revision: int) -> OfferingCommercial:
    _campaign, commercial = get_commercial(session, key)
    if commercial.status == "archived":
        raise Refusal(409, "An archived offering cannot be changed.", "offering_archived")
    template = _template_for(commercial.commercial_template, commercial.template_version)
    try:
        parsed = template.parse_config(config)
    except ValidationError as error:
        issues = _issues(error)
        raise Refusal(422, "The configuration is not valid:\n" + issue_lines(issues), "invalid_config", issues=issues) from None
    changed = session.exec(update(OfferingCommercial).where(
        OfferingCommercial.id == commercial.id, OfferingCommercial.revision == expected_revision).values(
        config_json=canonical(parsed.model_dump(mode="json"))[0], revision=expected_revision + 1,
        updated_at=datetime.now(timezone.utc))).rowcount  # one statement decides the race
    if changed != 1:
        session.rollback()
        session.refresh(commercial)
        raise StaleRevision(commercial)
    session.commit()
    session.refresh(commercial)
    return commercial


def validate(session: Session, key: str, *, today: date | None = None) -> ValidationResult:
    loaded = load(session, key)
    stale_days = getattr(getattr(loaded.config, "policies", None), "stale_cost_days", None)
    costs = resolve_costs(session, loaded.template.cost_keys(loaded.config), today or datetime.now(timezone.utc).date(), stale_days,
                          margin_defaults_of(session, loaded.commercial.organization_id))
    return loaded.template.validate_offer(loaded.config, costs)


def _stale_days(config) -> int | None:
    return getattr(getattr(config, "policies", None), "stale_cost_days", None)


def publish(session: Session, key: str, *, actor: str | None, today: date | None = None) -> tuple[OfferingVersion, bool]:
    """Stores the working copy as the next immutable version; ``(version, created)``. The same content as the latest
    version creates nothing. A concurrent publish is settled by the unique ``(offering_id, number)`` (record 9.11)."""
    loaded = load(session, key)
    campaign, commercial = loaded.campaign, loaded.commercial
    if commercial.status == "archived":
        raise Refusal(409, "An archived offering cannot be published.", "offering_archived")
    require_enabled(session, commercial.commercial_template)
    costs = resolve_costs(session, loaded.template.cost_keys(loaded.config), today or datetime.now(timezone.utc).date(),
                          _stale_days(loaded.config), margin_defaults_of(session, commercial.organization_id))
    issues = loaded.template.validate_offer(loaded.config, costs).issues
    if any(i.severity == "error" for i in issues):
        raise Refusal(422, "This offering cannot be published yet:\n" + issue_lines(issues), "offering_invalid", issues=issues)
    content = working_content(session, campaign, commercial)
    text, content_hash = canonical(content)
    latest = latest_version(session, campaign.id)
    if latest is not None and latest.content_hash == content_hash:
        return latest, False
    version = OfferingVersion(
        organization_id=campaign.organization_id, offering_id=campaign.id, number=1 if latest is None else latest.number + 1,
        commercial_template=commercial.commercial_template, template_version=commercial.template_version,
        content_json=text, content_hash=content_hash, published_by=actor)
    session.add(version)
    commercial.status = "published"
    commercial.updated_at = datetime.now(timezone.utc)
    campaign.is_active = True
    session.add(commercial)
    session.add(campaign)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        winner = latest_version(session, campaign.id)
        if winner is not None and winner.content_hash == content_hash:
            return winner, False
        raise Refusal(409, "Another publish finished first; read the offering and publish again.", "publish_conflict") from None
    session.refresh(version)
    return version, True


def archive(session: Session, key: str) -> OfferingCommercial:
    """Terminal and idempotent: the history stays, the offering stops being active and editable."""
    campaign, commercial = get_commercial(session, key)
    if commercial.status != "archived" or campaign.is_active:
        commercial.status = "archived"
        commercial.updated_at = datetime.now(timezone.utc)
        campaign.is_active = False
        session.add(commercial)
        session.add(campaign)
        session.commit()
        session.refresh(commercial)
    return commercial


def list_versions(session: Session, key: str) -> list[OfferingVersion]:
    campaign, _commercial = get_commercial(session, key)
    return list(session.exec(select(OfferingVersion).where(OfferingVersion.offering_id == campaign.id).order_by(
        col(OfferingVersion.number).desc())).all())


def get_version(session: Session, key: str, number: int) -> OfferingVersion:
    campaign, _commercial = get_commercial(session, key)
    version = session.exec(select(OfferingVersion).where(
        OfferingVersion.offering_id == campaign.id, OfferingVersion.number == number)).first()
    if version is None:
        raise Refusal(404, f"Offering {key!r} has no version {number}.", "version_not_found")
    return version


def refuse_activation(session: Session, campaign: Campaign) -> None:
    """A templated offering becomes active only by publishing (record 9.5). Takes the campaign's row lock before looking
    for the commercial row; the caller sets ``is_active`` and commits in the same transaction, so an ``attach`` at the
    same moment has either committed its draft row, which is found here, or waits and finds the offering active."""
    lock_campaign(session, campaign.id)
    commercial = session.exec(select(OfferingCommercial).where(OfferingCommercial.offering_id == campaign.id)).first()
    if commercial is not None and commercial.status != "published":
        raise Refusal(409, "Publish this offering to make it active.", "offering_not_published")


def _commit_or_drop_campaign(session: Session, campaign: Campaign, build: Callable[[], T]) -> T:
    """Runs ``build`` (the commercial row and any offering items made beside a campaign that is already stored) and commits.
    If either fails, the campaign (and any offering items it was given) is removed again, so no half-made offering is left
    behind, and the error re-raised."""
    campaign_id = campaign.id
    try:
        built = build()
        session.commit()
        return built
    except Exception:
        session.rollback()
        for mapping in session.exec(select(OfferingItem).where(OfferingItem.offering_id == campaign_id)).all():
            session.delete(mapping)
        stored = session.get(Campaign, campaign_id)
        if stored is not None:
            session.delete(stored)
        session.commit()
        raise


def _new_offering(session: Session, create: OfferingCreate) -> Campaign:
    try:
        return offerings.create_offering(session, create)
    except offerings.DuplicateOfferingKey:
        session.rollback()
        raise Refusal(409, f"Offering {create.profile.key!r} already exists.", "offering_key_taken") from None
    except IntegrityError:
        session.rollback()
        raise Refusal(409, f"Offering {create.profile.key!r} already exists.", "offering_key_taken") from None


def clone(session: Session, key: str, *, offering_key: str, name: str) -> OfferingCommercial:
    """An independent inactive draft of a templated offering: its own campaign, items and working configuration."""
    source, commercial = get_commercial(session, key)
    if commercial.status == "archived":
        raise Refusal(409, "An archived offering cannot be cloned.", "offering_archived")
    require_enabled(session, commercial.commercial_template)
    if session.exec(select(Campaign).where(Campaign.offering_key == offering_key)).first() is not None:
        raise Refusal(409, f"Offering {offering_key!r} already exists.", "offering_key_taken")
    fields = {f: getattr(source, f) for f in (
        "description", "philosophy", "voice_and_tone", "win_themes_json", "target_client_profile", "default_deliverables_json",
        "default_exclusions_json", "default_pricing_table_json", "default_pricing_method", "variant")}
    profile = offerings.offering_profile(source).model_copy(update={"key": offering_key})
    mappings = [(m.item_id, m.quantity, m.requirement, m.position, m.scope_note, m.unit_price, m.term_months)
                for m in session.exec(select(OfferingItem).where(OfferingItem.offering_id == source.id)).all()]
    sample_key, template_version, config = commercial.sample_key, commercial.template_version, json.loads(commercial.config_json)
    commercial_template = commercial.commercial_template
    try:
        created = _new_offering(session, OfferingCreate(
            name=name, **fields, default_billing_rate=float(source.default_billing_rate), is_active=False, profile=profile))
    except MissingCampaignRate as exc:
        raise Refusal(422, str(exc), "billing_rate_required") from None
    def build() -> OfferingCommercial:
        for item_id, quantity, requirement, position, scope_note, unit_price, term_months in mappings:
            session.add(OfferingItem(offering_id=created.id, item_id=item_id, quantity=quantity, requirement=requirement,
                                     position=position, scope_note=scope_note, unit_price=unit_price, term_months=term_months))
        return create_commercial(session, created, commercial_template=commercial_template, template_version=template_version,
                                 config=config, sample_key=sample_key)

    cloned = _commit_or_drop_campaign(session, created, build)
    session.refresh(cloned)
    return cloned
