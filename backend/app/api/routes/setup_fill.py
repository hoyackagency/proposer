"""Setup materials and member-private review proposals."""
import csv
from io import StringIO
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile
from northstar_auth import Principal
from pydantic import BaseModel

from app.api.deps import SessionDep
from app.core.auth import Owner, is_member
from app.core.config import get_settings
from app.core.tenancy import organization_of
from app.schemas.setup_fill import (
    SETUP_FORMAT,
    SETUP_VERSION,
    ApplyRequest,
    ApplyResult,
    SetupDocument,
    SetupFillRead,
    SkipRequest,
    UndoRequest,
    UndoResult,
)
from app.services import runtime_resolver, setup_interview
from app.services.settings_store import actor_of, get_org_settings
from app.services.setup_fill import batch, decide, earlier, jobs, prompts, website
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
    website_enabled: bool
    website_model_enabled: bool
    sections: list[SectionInfo]
    batch_enabled: bool = False  # several sources in one read
    reader_enabled: bool = False  # free text can be read here, not only a reply in our format
    batch_max_items: int = batch.MAX_ITEMS  # files and pasted texts together
    batch_max_urls: int = batch.MAX_URLS
    batch_max_bytes: int = batch.MAX_BYTES  # everything in one request
    batch_max_chars: int = batch.MAX_CHARS  # what the reader takes from all sources together


class PromptRead(BaseModel):
    scope: str
    title: str
    filename: str
    markdown: str
    plain: str | None = None  # the short prompt for a person's own AI, answered in plain text


@router.get("/schema")
def read_schema() -> SchemaRead:
    return SchemaRead(website_enabled=get_settings().setup_fill_website_enabled,
                      website_model_enabled=website.model_enabled(),
                      batch_enabled=batch.ENABLED,
                      reader_enabled=get_settings().setup_fill_worker_enabled and runtime_resolver.gateway_enabled(),
                      format=SETUP_FORMAT, version=SETUP_VERSION, json_schema=SetupDocument.model_json_schema(),
                      sections=[SectionInfo(id=item.id, step=item.step, title=item.title, description=item.description)
                                for item in SECTIONS.values()])


@router.get("/prompts")
def read_prompt(scope: str = "master") -> PromptRead:
    if scope not in SCOPES:
        raise HTTPException(422, "Choose one of " + ", ".join(SCOPES))
    slug = scope.split(":")[-1].replace(".", "-")
    return PromptRead(scope=scope, title=prompts.title(scope), filename=f"setup-prompt-{slug}.md",
                      markdown=prompts.render(scope), plain=prompts.plain(scope))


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
               url: Annotated[str | None, Form()] = None,
               scope: Annotated[list[str] | None, Form()] = None) -> SetupFillRead:
    principal = getattr(request.state, "principal", None)
    membership_id = getattr(request.state, "membership_id", None)
    if url is not None:
        if text is not None or file is not None:
            raise HTTPException(422, "Choose one website, file or pasted reply.")
        row = website.start(session, principal, membership_id, url, scope)
    else:
        row = jobs.start(session, principal, membership_id, text=text, file=file, scope=scope)
    session.commit()
    session.refresh(row)
    if row.status == "queued":
        response.status_code = 202
    return jobs.read(row)


@router.post("/autofill/batch", response_model=SetupFillRead, responses={202: {"model": SetupFillRead}})
def start_batch(request: Request, response: Response, session: SessionDep,
                files: Annotated[list[UploadFile] | None, File()] = None,
                texts: Annotated[list[str] | None, Form()] = None,
                urls: Annotated[list[str] | None, Form()] = None,
                scope: Annotated[list[str] | None, Form()] = None,
                fill_in: Annotated[bool, Form()] = False,
                chat: Annotated[Literal["message", "words"] | None, Form()] = None,
                principal: Principal | None = Owner) -> SetupFillRead:
    """`fill_in`: the person gave these as their own website, words and files, to fill in the setup. What is found is saved
    where nothing was set, as soon as the read ends and also when nobody looks on. Undo takes all of it out again.

    `chat`: it was said in the chat, so only what it brings itself is saved with it. "words": it is a plain statement of
    the owner, which takes the place of what an earlier text, file or website said of the same setting."""
    row = batch.start(session, principal, getattr(request.state, "membership_id", None),
                      files=files or [], texts=texts or [], urls=urls or [], scope=scope, fill_in=fill_in, chat=chat)
    session.commit()
    session.refresh(row)
    if row.status in ("queued", "waiting", "running"):
        response.status_code = 202
    return jobs.read(row)


# Before /autofill/{fill_id}, which would take "latest" for an id.
@router.get("/autofill/latest", response_model=SetupFillRead, dependencies=[Owner])
def latest_batch(session: SessionDep) -> SetupFillRead:
    row = batch.latest(session)
    if row is None:
        raise HTTPException(404, "Setup fill not found.")
    return _with_needed(session, row)


def _with_needed(session, row) -> SetupFillRead:
    review = jobs.read(row)
    if row.status == "completed":
        review.needed = setup_interview.needed(session, organization_of(session), row)
        review.still_set = earlier.still_set(session, row)
    return review


@router.get("/autofill/{fill_id}", response_model=SetupFillRead)
def get_fill(fill_id: UUID, session: SessionDep) -> SetupFillRead:
    row = jobs.get(session, fill_id)
    review = jobs.read(row)
    if row.path == "batch" and row.status == "completed":
        review.still_set = earlier.still_set(session, row)
    return review


@router.post("/autofill/{fill_id}/apply")
def apply_fill(fill_id: UUID, data: ApplyRequest, session: SessionDep,
               principal: Principal | None = Owner) -> ApplyResult:
    from app.services.setup_fill.apply import apply

    fill = jobs.get(session, fill_id)
    if fill.path == "batch":
        return decide.accept(session, fill, data.accept, data.edits, principal, data.quotes, data.own)

    def rate():
        return get_org_settings(session, organization_of(session)).commercial.default_billing_rate

    before = rate()
    result = apply(session, fill, data.accept, data.edits, actor_of(principal))
    if before is None and rate() is not None:
        decide.rate_given(session, batch.last_read(session), principal)
    return result


def _batch(session, fill_id):
    fill = jobs.get(session, fill_id)
    if fill.path != "batch":
        raise HTTPException(409, "This review is applied as a whole.")
    return fill


@router.post("/autofill/{fill_id}/save-stated")
def save_stated(fill_id: UUID, session: SessionDep, own: bool = False, principal: Principal | None = Owner) -> SetupFillRead:
    """`own`: only what this read brought, and nothing that it carries on from an earlier one."""
    return _with_needed(session, decide.save_stated(session, _batch(session, fill_id), principal, own))


@router.post("/autofill/{fill_id}/skip")
def skip_fields(fill_id: UUID, data: SkipRequest, session: SessionDep,
                principal: Principal | None = Owner) -> SetupFillRead:
    return _with_needed(session, decide.skip(session, _batch(session, fill_id), data.paths, data.all, principal, data.later))


@router.post("/autofill/{fill_id}/undo")
def undo_fields(fill_id: UUID, data: UndoRequest, session: SessionDep,
                principal: Principal | None = Owner) -> UndoResult:
    fill, refused = decide.undo(session, _batch(session, fill_id), data.paths, principal, data.all, data.own)
    return UndoResult(fill=_with_needed(session, fill), refused=refused)


@router.get("/status")
def setup_status(request: Request, session: SessionDep) -> setup_interview.SetupStatus:
    owner = is_member(getattr(request.state, "principal", None), request, "owner")
    return setup_interview.status(session, organization_of(session), owner)


@router.get("/interview/next")
def next_question(request: Request, session: SessionDep,
                  passed_over: Annotated[list[str] | None, Query()] = None) -> setup_interview.Question:
    """`passed_over`: the steps that the person wants to leave for later. The caller remembers them, nothing is stored."""
    return setup_interview.next_question(session, organization_of(session), setup_status(request, session),
                                         passed_over or ())


@router.post("/interview/answer", responses={202: {"model": SetupFillRead}})
def answer_question(request: Request, response: Response, session: SessionDep,
                    data: setup_interview.Answer) -> SetupFillRead:
    row = setup_interview.answer(session, getattr(request.state, "principal", None), data.section, data.text)
    session.commit()
    session.refresh(row)
    if row.status == "queued":
        response.status_code = 202
    return jobs.read(row)
