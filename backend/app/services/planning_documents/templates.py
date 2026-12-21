"""Planning templates (Phase 16, FB-16, OD-7, FB-18).

A planning template selects planning documents, names them the way customers see them, gives the generation prompt
short guidance per document, and sets the bidding methodology and the block-hours cap. The ready-made templates are
data, ``app/data/planning_templates.yaml``, loaded and validated once at import: a broken file stops the app from
starting instead of failing a customer's request later.

One resolver serves every caller (the web app, the MCP tools, the planning chain): ``list_templates`` and ``resolve``
take the session and the organization so a workspace's own templates (keys starting with ``ws_``) join the ready-made
ones in one list. A proposal keeps only the key (``document_profile``); names resolve when documents are generated,
so a document keeps the name it was generated with.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from app.schemas.planning_document import PlanningTemplateDocument
from app.services.planning_documents.catalog import (
    DOCUMENT_CATALOG,
    TEMPLATE_KEY_PATTERN,
    BiddingMethodology,
    DocumentKind,
)

TEMPLATE_FILE = Path(__file__).resolve().parents[2] / "data" / "planning_templates.yaml"
KEY_PATTERN = TEMPLATE_KEY_PATTERN
WORKSPACE_PREFIX = "ws_"


class TemplateSource(BaseModel):
    """Where a ready-made template's documents come from. Provenance for maintainers; never served."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str
    publisher: str
    date: str
    url: str
    used_for: str


class PlanningTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str = Field(pattern=TEMPLATE_KEY_PATTERN)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=300)
    source: Literal["ready_made", "workspace"] = "ready_made"
    listed: bool = True
    methodology: BiddingMethodology
    max_block_hours: int | None = Field(default=None, gt=0)
    documents: tuple[PlanningTemplateDocument, ...] = Field(min_length=1)
    sources: tuple[TemplateSource, ...] = ()

    @field_validator("documents")
    @classmethod
    def known_live_unique_kinds(cls, documents: tuple[PlanningTemplateDocument, ...]):
        seen: set[str] = set()
        for document in documents:
            if DOCUMENT_CATALOG[document.kind]["retired"]:
                raise ValueError(f"{document.kind} is retired and cannot be part of a planning template")
            if document.kind in seen:
                raise ValueError(f"{document.kind} is listed more than once")
            seen.add(document.kind)
        # Catalog order, the order documents are generated in and listed by the catalog read.
        return tuple(sorted(documents, key=lambda document: DOCUMENT_CATALOG[document.kind]["order"]))

    @model_validator(mode="after")
    def story_points_need_a_jira_plan(self) -> PlanningTemplate:
        if self.methodology == "story_points" and "jira_plan" not in self.kinds:
            raise ValueError(f"{self.key}: story-point pricing needs the jira_plan document")
        return self

    @property
    def kinds(self) -> list[DocumentKind]:
        return [document.kind for document in self.documents]


class TemplateFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    templates: list[PlanningTemplate] = Field(min_length=1)


def parse_templates(data: Any) -> dict[str, PlanningTemplate]:
    """Validate the ready-made template data; raises ValueError (a pydantic ValidationError is one) with the rule."""
    parsed = TemplateFile.model_validate(data)
    templates: dict[str, PlanningTemplate] = {}
    for template in parsed.templates:
        if template.key.startswith(WORKSPACE_PREFIX):
            raise ValueError(f"{template.key}: ready-made keys never start with {WORKSPACE_PREFIX} (a workspace's do)")
        if template.source != "ready_made":
            raise ValueError(f"{template.key}: the data file holds ready-made templates only")
        if template.key in templates:
            raise ValueError(f"{template.key} is listed more than once")
        templates[template.key] = template
    return templates


def _load() -> dict[str, PlanningTemplate]:
    return parse_templates(yaml.safe_load(TEMPLATE_FILE.read_text(encoding="utf-8")))


READY_MADE: dict[str, PlanningTemplate] = _load()


def list_templates(session, organization_id: UUID | None) -> list[PlanningTemplate]:
    """Every template the organization may resolve: the ready-made ones in data order (unlisted ones included, marked
    ``listed: false``, so a stored key still shows its name)."""
    return list(READY_MADE.values())


def resolve(session, organization_id: UUID | None, key: str) -> PlanningTemplate:
    """The template a key names, for the organization. Unknown keys raise ValueError (the routes answer 422)."""
    template = READY_MADE.get(key)
    if template is None:
        raise ValueError(f"Unknown planning template {key!r}. GET /planning-templates lists the template keys.")
    return template


def check_settings_write(old, new) -> None:
    """Validate changed references at write time. Always allow reads of old documents."""
    key = new.document_defaults.document_profile
    if key != old.document_defaults.document_profile and key not in READY_MADE:
        raise ValidationError.from_exception_data("OrgSettings", [{
            "type": PydanticCustomError("unknown_template", "Unknown planning template {key}.", {"key": key}),
            "loc": ("document_defaults", "document_profile"), "input": key,
        }])


def template_defaults(template: PlanningTemplate) -> dict:
    """What applying a template sets on a proposal: its key, documents, methodology and cap (fresh lists)."""
    return {
        "profile": template.key,
        "kinds": list(template.kinds),
        "methodology": template.methodology,
        "max_block_hours": template.max_block_hours,
    }


def document_names(session, proposal) -> dict[DocumentKind, PlanningTemplateDocument]:
    """The title and guidance the proposal's template gives each kind it names. Empty for a key that no longer
    resolves; a kind the template does not name is absent (it keeps its catalog title and gets no guidance)."""
    try:
        template = resolve(session, getattr(proposal, "organization_id", None), proposal.document_profile)
    except ValueError:
        return {}
    return {document.kind: document for document in template.documents}
