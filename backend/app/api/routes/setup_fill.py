"""Setup materials and member-private review proposals."""
import csv
from io import StringIO
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from northstar_auth import Principal
from pydantic import BaseModel

from app.api.deps import SessionDep
from app.core.auth import Owner
from app.schemas.setup_fill import (
    SETUP_FORMAT,
    SETUP_VERSION,
    ApplyRequest,
    ApplyResult,
    SetupDocument,
    SetupFillRead,
)
from app.services.settings_store import actor_of
from app.services.setup_fill import jobs, prompts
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


@router.post("/autofill", response_model=SetupFillRead, responses={202: {"model": SetupFillRead}})
def start_fill(request: Request, response: Response, session: SessionDep,
               text: Annotated[str | None, Form()] = None,
               file: Annotated[UploadFile | None, File()] = None,
               scope: Annotated[list[str] | None, Form()] = None) -> SetupFillRead:
    row = jobs.start(session, getattr(request.state, "principal", None), getattr(request.state, "membership_id", None),
                     text=text, file=file, scope=scope)
    session.commit()
    session.refresh(row)
    if row.status == "queued":
        response.status_code = 202
    return jobs.read(row)


@router.get("/autofill/{fill_id}", response_model=SetupFillRead)
def get_fill(fill_id: UUID, session: SessionDep) -> SetupFillRead:
    return jobs.read(jobs.get(session, fill_id))


@router.post("/autofill/{fill_id}/apply")
def apply_fill(fill_id: UUID, data: ApplyRequest, session: SessionDep,
               principal: Principal | None = Owner) -> ApplyResult:
    from app.services.setup_fill.apply import apply

    fill = jobs.get(session, fill_id)
    return apply(session, fill, data.accept, data.edits, actor_of(principal))
