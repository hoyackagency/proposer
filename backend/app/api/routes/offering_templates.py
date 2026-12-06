"""The commercial-template library: list, read, switch on or off for the organization, and list sample offerings."""
from fastapi import APIRouter

from app.api.deps import OfferTemplates, SessionDep
from app.core.auth import Owner
from app.offer_templates.contracts import OfferTemplate, SampleOffering
from app.offer_templates.registry import list_templates
from app.schemas.offer_template import ActivationWrite, OfferingTemplateDetail, OfferingTemplateRead
from app.services.offer_templates import lifecycle

router = APIRouter(prefix="/offering-templates", tags=["offering-templates"], dependencies=[OfferTemplates])


def _read(session, template: OfferTemplate, enabled: bool | None = None) -> dict:
    return dict(key=template.key, name=template.name, description=template.description,
                estimation_model=template.estimation_model, version=template.version,
                sample_keys=[s.sample_key for s in template.samples()],
                enabled=lifecycle.is_enabled(session, template.key) if enabled is None else enabled)


@router.get("", response_model=list[OfferingTemplateRead])
def list_offering_templates(session: SessionDep):
    return [_read(session, t) for t in list_templates()]


@router.get("/{commercial_template}", response_model=OfferingTemplateDetail)
def get_offering_template(commercial_template: str, session: SessionDep):
    template = lifecycle.template_or_refuse(commercial_template)
    return {**_read(session, template), "configuration_schema": template.configuration_schema()}


@router.put("/{commercial_template}/activation", response_model=OfferingTemplateRead, dependencies=[Owner])
def put_offering_template_activation(commercial_template: str, body: ActivationWrite, session: SessionDep):
    template = lifecycle.template_or_refuse(commercial_template)
    row = lifecycle.set_activation(session, template.key, body.enabled)
    return _read(session, template, row.enabled)


@router.get("/{commercial_template}/samples", response_model=list[SampleOffering])
def list_sample_offerings(commercial_template: str):
    return lifecycle.template_or_refuse(commercial_template).samples()
