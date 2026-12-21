"""Read-only setup materials available to any workspace member."""
import csv
from io import StringIO

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION, SetupDocument
from app.services.setup_fill import prompts
from app.services.setup_fill.sections import CSV_TEMPLATES, SCOPES, SECTIONS

router = APIRouter(prefix="/setup", tags=["setup"])


class SectionInfo(BaseModel):
    id: str
    step: str
    title: str
    description: str


class SchemaRead(BaseModel):
    format: str
    version: int
    json_schema: dict
    sections: list[SectionInfo]


class PromptRead(BaseModel):
    scope: str
    title: str
    filename: str
    markdown: str


@router.get("/schema")
def read_schema() -> SchemaRead:
    return SchemaRead(format=SETUP_FORMAT, version=SETUP_VERSION, json_schema=SetupDocument.model_json_schema(),
                      sections=[SectionInfo(id=item.id, step=item.step, title=item.title, description=item.description)
                                for item in SECTIONS.values()])


@router.get("/prompts")
def read_prompt(scope: str = "master") -> PromptRead:
    if scope not in SCOPES:
        raise HTTPException(422, "Choose one of " + ", ".join(SCOPES))
    slug = scope.split(":")[-1].replace(".", "-")
    return PromptRead(scope=scope, title=prompts.title(scope), filename=f"setup-prompt-{slug}.md",
                      markdown=prompts.render(scope))


@router.get("/templates/{name}", response_class=Response, responses={200: {"content": {"text/csv": {}}}})
def read_template(name: str) -> Response:
    template = CSV_TEMPLATES.get(name)
    if template is None:
        raise HTTPException(404, "Setup template not found.")
    output = StringIO(newline="")
    csv.writer(output).writerows([template.headers, template.example_row()])
    return Response(output.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
