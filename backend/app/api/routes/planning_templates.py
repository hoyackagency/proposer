"""GET /planning-templates (Phase 16, FB-16): the planning templates a caller may pick and the document catalog they
are built from. Any signed-in member or machine key reads it; the templates' internal source notes are never served.

"Planning template" is the set of planning documents for a kind of work. It is distinct from the commercial offering
templates (/offering-templates) and from the proposal template (standard or formal RFP).
"""

from fastapi import APIRouter

from app.api.deps import SessionDep
from app.core.tenancy import organization_of
from app.schemas.planning_document import (
    PlanningCatalogItem,
    PlanningTemplateRead,
    PlanningTemplatesRead,
)
from app.services.planning_documents import templates
from app.services.planning_documents.catalog import DOCUMENT_CATALOG

router = APIRouter(prefix="/planning-templates", tags=["planning-templates"])


def catalog_items() -> list[PlanningCatalogItem]:
    return [PlanningCatalogItem(
        kind=kind,
        title=entry["title"],
        order=entry["order"],
        formats=list(entry["formats"]),
        dependencies=list(entry["dependencies"]),
        description=entry["description"],
        retired=entry["retired"],
    ) for kind, entry in sorted(DOCUMENT_CATALOG.items(), key=lambda item: item[1]["order"])]


def template_read(template: templates.PlanningTemplate) -> PlanningTemplateRead:
    # Field by field: the source notes stay in the data file.
    return PlanningTemplateRead(
        key=template.key,
        name=template.name,
        description=template.description,
        source=template.source,
        listed=template.listed,
        methodology=template.methodology,
        max_block_hours=template.max_block_hours,
        documents=list(template.documents),
    )


@router.get("", response_model=PlanningTemplatesRead)
def list_planning_templates(session: SessionDep) -> PlanningTemplatesRead:
    found = templates.list_templates(session, organization_of(session))
    return PlanningTemplatesRead(templates=[template_read(item) for item in found], documents=catalog_items())
