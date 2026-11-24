"""The signed server-to-server Sales-Funnel-Hub integration.

Auth policy: these routes are a separate, signed auth mode (northstar-spine docs/unified-frontend/CONTRACTS.md, section 3).
They take no ``Caller`` and so do NOT check that an organization has the ``proposer`` app: the HMAC signature, its
replay window, the idempotency key and the organization id inside the signature are the check. Turning the app off
does not stop a new signed handoff. test_auth_postgres.py::test_the_signed_sfh_integration_route_does_not_check_the_app
pins that; change both together if the policy changes.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.db import get_session
from app.models import GeneratedDocument, Proposal, SalesFunnelHandoff
from app.services import file_store, sales_funnel
from app.services.document_storage import resolve

router = APIRouter(prefix="/integrations/sales-funnel-hub", tags=["sales-funnel-hub"])


def _single_header(request: Request, name: str) -> str:
    values = request.headers.getlist(name)
    if len(values) != 1:
        raise HTTPException(status_code=400, detail=f"Exactly one {name} header is required")
    return values[0]


def _organization_id(request: Request) -> UUID:
    try:
        return UUID(_single_header(request, "X-Sales-Funnel-Organization-Id"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid organization id") from None


def _signer_for(organization_id: UUID) -> str | None:
    settings = get_settings()
    if settings.sales_funnel_hub_signers_dir is not None:
        try:
            # The validated UUID has a canonical spelling and cannot escape the private mount.
            key = (settings.sales_funnel_hub_signers_dir / str(organization_id)).read_text().strip()
        except FileNotFoundError:
            raise HTTPException(status_code=401, detail="Invalid handoff signature") from None
        except (OSError, UnicodeError):
            raise HTTPException(status_code=503, detail="Signer unavailable") from None
        return key
    if settings.sales_funnel_hub_organization_id is None:
        return None
    if organization_id != settings.sales_funnel_hub_organization_id:
        raise HTTPException(status_code=401, detail="Invalid handoff signature")
    return settings.sales_funnel_hub_signing_secret


def _verify(request: Request, raw: bytes, *, idempotency_key: str = "") -> UUID:
    organization_id = _organization_id(request)
    raw_path = request.scope.get("raw_path", request.url.path.encode()).decode("ascii")
    query = request.scope.get("query_string", b"").decode("ascii")
    target = raw_path + (f"?{query}" if query else "")
    try:
        sales_funnel.verify_signature(
            raw,
            _single_header(request, "X-Sales-Funnel-Timestamp"),
            _single_header(request, "X-Sales-Funnel-Signature"),
            _signer_for(organization_id),
            method=request.method,
            target=target,
            organization_id=organization_id,
            idempotency_key=idempotency_key,
        )
    except sales_funnel.SalesFunnelRejected as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    return organization_id


async def _body(request: Request) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > sales_funnel.MAX_HANDOFF_BYTES:
            raise HTTPException(status_code=413, detail="Handoff body too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _handoff(session: Session, organization_id: UUID, handoff_id: UUID) -> SalesFunnelHandoff:
    handoff = session.get(SalesFunnelHandoff, handoff_id)
    if handoff is not None and handoff.organization_id != str(organization_id):
        handoff = None
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")
    return handoff


@router.post("/handoffs", status_code=202)
async def receive_handoff(request: Request, session: Session = Depends(get_session)) -> JSONResponse:
    raw = await _body(request)
    idempotency_key = _single_header(request, "Idempotency-Key")
    organization_id = _verify(request, raw, idempotency_key=idempotency_key)
    try:
        sales_funnel.validate_idempotency_key(idempotency_key)
        brief = sales_funnel.parse_brief(raw)
        if brief.organization_id != organization_id:
            raise sales_funnel.SalesFunnelRejected(400, "Organization id does not match brief")
        handoff = await run_in_threadpool(sales_funnel.receive, session, raw, idempotency_key, brief)
    except sales_funnel.SalesFunnelRejected as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    return JSONResponse(status_code=202, content=sales_funnel.receipt(handoff))


@router.get("/handoffs/{handoff_id}")
def handoff_status(handoff_id: UUID, request: Request, session: Session = Depends(get_session)) -> dict:
    organization_id = _verify(request, b"")
    try:
        return sales_funnel.generation_status(session, _handoff(session, organization_id, handoff_id))
    except sales_funnel.SalesFunnelRejected as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None


@router.get("/handoffs/{handoff_id}/documents/{document_id}")
def handoff_document(
    handoff_id: UUID, document_id: UUID, request: Request, session: Session = Depends(get_session)
) -> FileResponse:
    organization_id = _verify(request, b"")
    handoff = _handoff(session, organization_id, handoff_id)
    document = session.get(GeneratedDocument, document_id)
    if document is None or document.proposal_id != handoff.proposal_id or document.superseded_by is not None:
        raise HTTPException(status_code=404, detail="Document not found")
    proposal = session.get(Proposal, document.proposal_id)
    if proposal is None or proposal.organization_id != organization_id or proposal.membership_id is not None:
        raise HTTPException(status_code=404, detail="Document not found")
    try:
        path = resolve(document.storage_key, proposal)
    except ValueError:
        raise HTTPException(status_code=404, detail="Document file not found") from None
    if not file_store.materialize(path):  # from the bucket when this machine's disk does not have it (NRST-33)
        raise HTTPException(status_code=404, detail="Document file not found")
    media_type = "application/pdf" if document.format == "pdf" else None
    return FileResponse(path, filename=document.filename, media_type=media_type)
