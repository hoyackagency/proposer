"""GET /industries: the kinds of work a person may choose, with example services. On screen it is called "kind of work"."""

from fastapi import APIRouter

from app.schemas.industry import IndustriesRead, IndustryRead, ServiceExampleRead
from app.services.industries.content import INDUSTRIES, Industry, service_of
from app.services.planning_documents.templates import READY_MADE

router = APIRouter(prefix="/industries", tags=["industries"])


def _read(industry: Industry) -> IndustryRead:
    template = READY_MADE[industry.key]
    # A monthly example needs a typed price before it can be written, so those come later.
    examples = [(starter.charge, service_of(starter, industry, template))
                for starter in industry.starters if starter.charge != "monthly"]
    return IndustryRead(
        key=industry.key, name=template.name, description=template.description, choose_when=industry.choose_when,
        examples=[ServiceExampleRead(
            name=service.name, description=service.description or "", charge=charge,
            default_deliverables_json=service.default_deliverables_json,
            default_exclusions_json=service.default_exclusions_json,
            default_pricing_method=service.default_pricing_method, profile=service.profile,
        ) for charge, service in examples])


@router.get("", response_model=IndustriesRead)
def list_industries() -> IndustriesRead:
    return IndustriesRead(industries=[_read(industry) for industry in INDUSTRIES.values()])
