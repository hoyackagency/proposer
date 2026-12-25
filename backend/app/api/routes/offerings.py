import json
from uuid import UUID

from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response

from app.api.deps import OfferTemplates, SessionDep
from app.core.auth import Caller, Member, is_member, sees_internal_pricing
from app.models import Campaign
from app.offer_templates.contracts import ValidationResult
from app.schemas.offer_template import (INTEGER_MAX, CloneRequest, CommercialAttach, CommercialWrite, OfferingCommercialRead, OfferingVersionRead,
                                         OfferingVersionSummary, QuotePreviewRequest, SampleImportRequest, SampleImportResult,
                                         SimulateRequest)
from app.services.offer_templates import Refusal, lifecycle, quoting, samples
from app.schemas.offering import OfferingCreate, OfferingRead, OfferingUpdate
from app.schemas.quote import CatalogItemRead, OfferingItemDetail, OfferingItemWrite, TablePrices, TablePricesAnswer
from app.services import catalog as catalog_service
from app.services import offerings as service
from app.services import price_items
from app.services.settings_store import actor_of
from app.services.variants import registry

from app.services.creation_defaults import MissingCampaignRate

router = APIRouter(prefix="/offerings", tags=["offerings"])

_CAMPAIGN_FIELDS = (
    "id", "name", "description", "philosophy", "voice_and_tone", "win_themes_json", "target_client_profile",
    "default_deliverables_json", "default_exclusions_json", "default_pricing_table_json", "default_pricing_method",
    "default_billing_rate", "variant", "is_active", "created_at", "updated_at",
)


def _read(campaign: Campaign) -> OfferingRead:
    fields = {name: getattr(campaign, name) for name in _CAMPAIGN_FIELDS}
    return OfferingRead(**fields, profile=service.offering_profile(campaign),
                        default_contract_ids=service.default_contract_ids(campaign))


@router.get("", response_model=list[OfferingRead])
def list_offerings(session: SessionDep, include_inactive: bool = False) -> list[OfferingRead]:
    return [_read(c) for c in service.list_offerings(session, include_inactive=include_inactive)]


@router.get("/{key}", response_model=OfferingRead)
def get_offering(key: str, session: SessionDep) -> OfferingRead:
    try:
        return _read(service.get_offering(session, key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("", response_model=OfferingRead, status_code=201)
def create_offering(payload: OfferingCreate, session: SessionDep) -> OfferingRead:
    if registry.is_retired(payload.variant):
        raise HTTPException(status_code=422, detail=registry.RETIRED_VARIANT_WRITE_REFUSAL.format(key=payload.variant.strip()))
    try:
        return _read(service.create_offering(session, payload, again=True))
    except MissingCampaignRate as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except service.DuplicateOfferingKey as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/{key}", response_model=OfferingRead)
def update_offering(key: str, payload: OfferingUpdate, session: SessionDep) -> OfferingRead:
    if registry.is_retired(payload.variant):
        raise HTTPException(status_code=422, detail=registry.RETIRED_VARIANT_WRITE_REFUSAL.format(key=payload.variant.strip()))
    try:
        if payload.is_active is True:
            lifecycle.refuse_activation(session, service.get_offering(session, key))
        return _read(service.update_offering(session, key, payload))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _detail(mapping, item, internal: bool) -> OfferingItemDetail:
    read = CatalogItemRead.model_validate(item)
    if not internal:
        read = read.model_copy(update={"target_margin": None})        # an internal pricing figure
    return OfferingItemDetail.model_validate({**{f: getattr(mapping, f) for f in OfferingItemDetail.model_fields if f != "item"},
                                              "item": read})


@router.get("/{key}/items", response_model=list[OfferingItemDetail])
def list_offering_items(key: str, session: SessionDep, request: Request, principal=Caller) -> list[OfferingItemDetail]:
    internal = sees_internal_pricing(principal, request)
    try:
        return [_detail(m, i, internal) for m, i in catalog_service.list_offering_items(session, key)]
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put("/{key}/items/{item_id}", response_model=OfferingItemDetail)
def put_offering_item(key: str, item_id: UUID, payload: OfferingItemWrite, session: SessionDep, request: Request,
                      principal=Caller) -> OfferingItemDetail:
    if payload.item_id != item_id:
        raise HTTPException(status_code=422, detail="item_id in the body must match the path")
    try:
        return _detail(*catalog_service.upsert_offering_item(session, key, item_id, payload),
                       sees_internal_pricing(principal, request))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/{key}/items/{item_id}", status_code=204)
def delete_offering_item(key: str, item_id: UUID, session: SessionDep) -> Response:
    try:
        catalog_service.delete_offering_item(session, key, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(status_code=204)


@router.get("/{key}/table-prices", response_model=TablePrices)
def get_table_prices(key: str, session: SessionDep) -> TablePrices:
    """The firm prices of the service's price table that nobody has said yes or no to: "Put these prices on quotes?"."""
    try:
        return price_items.question(session, service.get_offering(session, key))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{key}/table-prices", response_model=TablePrices)
def answer_table_prices(key: str, payload: TablePricesAnswer, session: SessionDep) -> TablePrices:
    """A yes makes each price an item of the service, for new proposals. No proposal that is there changes."""
    try:
        offering = service.get_offering(session, key)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session.refresh(offering, with_for_update=True)  # two answers at once make no item twice
    open_ = {price.name.casefold() for price in price_items.question(session, offering).prices}
    if payload.prices and not {price.name.casefold() for price in payload.prices} <= open_:
        raise HTTPException(status_code=409, detail="These prices have changed. Look at them again.")
    price_items.answered(session, offering, payload.prices, open_)
    session.commit()
    session.refresh(offering)
    return price_items.question(session, offering)


@router.get("/{key}/commercial", response_model=OfferingCommercialRead, dependencies=[OfferTemplates, Member])
def get_offering_commercial(key: str, session: SessionDep):
    campaign, commercial = lifecycle.get_commercial(session, key)
    return lifecycle.commercial_read(session, campaign, commercial)


@router.post("/{key}/commercial", response_model=OfferingCommercialRead, status_code=201, dependencies=[OfferTemplates])
def attach_offering_commercial(key: str, body: CommercialAttach, session: SessionDep):
    """Owner only: it is not in MEMBER_OFFERING_WRITES."""
    campaign, commercial = lifecycle.attach(session, key, body.commercial_template)
    return lifecycle.commercial_read(session, campaign, commercial)


@router.put("/{key}/commercial", response_model=OfferingCommercialRead, dependencies=[OfferTemplates])
def put_offering_commercial(key: str, body: CommercialWrite, session: SessionDep):
    try:
        commercial = lifecycle.put_config(session, key, body.config, body.expected_revision)
    except lifecycle.StaleRevision as stale:
        campaign, current = lifecycle.get_commercial(session, key)
        raise Refusal(409, f"The configuration changed and is now at revision {stale.current.revision}; "
                           "read it again and reapply your change.", "stale_revision",
                      current=lifecycle.commercial_read(session, campaign, current)) from None
    campaign, _ = lifecycle.get_commercial(session, key)
    return lifecycle.commercial_read(session, campaign, commercial)


@router.post("/{key}/commercial/validate", response_model=ValidationResult, dependencies=[OfferTemplates])
def validate_offering_commercial(key: str, session: SessionDep):
    return lifecycle.validate(session, key)


def _visible(version, member: bool) -> tuple[dict, str]:
    """The content a caller may see and its hash. A viewer's content has no config (record 9.6), and a hash a caller
    receives covers only what that caller sees (as SEC1), so a viewer cannot test guessed configs against it offline."""
    content = json.loads(version.content_json)
    if member:
        return content, version.content_hash
    content["config"] = None
    return content, lifecycle.canonical(content)[1]


def _version_read(version, member: bool) -> OfferingVersionRead:
    content, content_hash = _visible(version, member)
    return OfferingVersionRead(
        number=version.number, commercial_template=version.commercial_template, template_version=version.template_version,
        content_hash=content_hash, published_at=version.published_at, published_by=version.published_by, content=content)


@router.get("/{key}/versions", response_model=list[OfferingVersionSummary], dependencies=[OfferTemplates])
def list_offering_versions(key: str, session: SessionDep, request: Request, principal=Caller):
    member = is_member(principal, request)
    return [OfferingVersionSummary.model_validate(version, from_attributes=True).model_copy(
                update={"content_hash": _visible(version, member)[1]}) for version in lifecycle.list_versions(session, key)]


@router.get("/{key}/versions/{number}", response_model=OfferingVersionRead, dependencies=[OfferTemplates])
def get_offering_version(key: str, session: SessionDep, request: Request, number: int = Path(ge=1, le=INTEGER_MAX),
                         principal=Caller):
    return _version_read(lifecycle.get_version(session, key, number), is_member(principal, request))


@router.post("/{key}/versions", response_model=OfferingVersionRead, status_code=201, dependencies=[OfferTemplates])
def publish_offering_version(key: str, session: SessionDep, request: Request, response: Response, principal=Caller):
    version, created = lifecycle.publish(session, key, actor=actor_of(principal).id)
    response.status_code = 201 if created else 200
    return _version_read(version, is_member(principal, request))


@router.post("/{key}/archive", response_model=OfferingCommercialRead, dependencies=[OfferTemplates])
def archive_offering(key: str, session: SessionDep):
    commercial = lifecycle.archive(session, key)
    campaign, _ = lifecycle.get_commercial(session, key)
    return lifecycle.commercial_read(session, campaign, commercial)


@router.post("/import-sample", response_model=SampleImportResult, status_code=201, dependencies=[OfferTemplates])
def import_sample_offering(body: SampleImportRequest, session: SessionDep, response: Response):
    result = samples.import_sample(session, body)
    response.status_code = 201 if result.created else 200
    return result


@router.post("/{key}/clone", response_model=OfferingCommercialRead, status_code=201, dependencies=[OfferTemplates])
def clone_offering(key: str, body: CloneRequest, session: SessionDep):
    commercial = lifecycle.clone(session, key, offering_key=body.offering_key, name=body.name)
    campaign, _ = lifecycle.get_commercial(session, body.offering_key)
    return lifecycle.commercial_read(session, campaign, commercial)


@router.post("/{key}/quote-preview", response_model=dict[str, Any], dependencies=[OfferTemplates])
def preview_offering_quote(key: str, body: QuotePreviewRequest, session: SessionDep, request: Request, principal=Caller):
    return quoting.preview(session, key, body, version=body.version, internal=sees_internal_pricing(principal, request))


@router.post("/{key}/simulate", response_model=dict[str, Any], dependencies=[OfferTemplates])
def simulate_offering(key: str, body: SimulateRequest, session: SessionDep, request: Request, principal=Caller):
    if not sees_internal_pricing(principal, request):
        raise Refusal(403, "Simulation needs access to internal pricing.", "internal_pricing_required")
    return quoting.simulate(session, key, body, body.scenarios, version=body.version)


@router.get("/{key}/discovery-schema", response_model=dict[str, Any], dependencies=[OfferTemplates])
def get_offering_discovery_schema(key: str, session: SessionDep, version: int | None = Query(default=None, ge=1, le=INTEGER_MAX),
                                  selected: list[str] = Query(default=[])):
    return quoting.discovery(session, key, version=version, selected=selected)
