from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, Query, Response, UploadFile
from sqlalchemy import func
from sqlmodel import select

from app.api.deps import SessionDep
from app.services import client_assets, file_store
from app.core.config import get_settings
from app.core.tenancy import organization_of
from app.models import Client, Proposal
from app.schemas.client import ClientCreate, ClientRead, ClientUpdate

router = APIRouter(prefix="/clients", tags=["clients"])


@router.post("", response_model=ClientRead)
def create_client(payload: ClientCreate, session: SessionDep) -> Client:
    if organization_of(session) is not None and payload.logo_path is not None:
        raise HTTPException(status_code=422, detail="Upload a logo through the logo endpoint")
    client = Client.model_validate(payload)
    session.add(client)
    session.commit()
    session.refresh(client)
    return client


@router.get("", response_model=list[ClientRead])
def list_clients(
    session: SessionDep,
    legal_fields: Literal["incomplete"] | None = Query(None),
    q: str | None = Query(None, description="case-insensitive match on the company name or legal name"),
    limit: int | None = Query(None, ge=1, le=1000, description="at most this many, newest first; omit for all"),
    offset: int = Query(0, ge=0),
) -> list[Client]:
    statement = select(Client).order_by(Client.created_at.desc(), Client.id)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        statement = statement.where(Client.company_name.ilike(pattern) | Client.legal_name.ilike(pattern))
    if legal_fields == "incomplete":  # a computed property: filter in Python, then page
        clients = [c for c in session.exec(statement).all() if ClientRead.model_validate(c).legal_fields_missing]
        return clients[offset:] if limit is None else clients[offset : offset + limit]
    statement = statement.offset(offset)  # paged in SQL: a search loads at most `limit` rows
    if limit is not None:
        statement = statement.limit(limit)
    return list(session.exec(statement).all())


@router.get("/{client_id}", response_model=ClientRead)
def get_client(client_id: UUID, session: SessionDep) -> Client:
    client = session.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    return client


@router.patch("/{client_id}", response_model=ClientRead)
def update_client(client_id: UUID, payload: ClientUpdate, session: SessionDep) -> Client:
    client = session.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    if organization_of(session) is not None and payload.logo_path is not None:
        raise HTTPException(status_code=422, detail="Upload a logo through the logo endpoint")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(client, key, value)
    client.updated_at = datetime.now(timezone.utc)
    session.add(client)
    session.commit()
    session.refresh(client)
    return client


@router.delete("/{client_id}", status_code=204)
def delete_client(client_id: UUID, session: SessionDep) -> Response:
    """Delete a client with no proposals (proposal.client_id is the only reference), then its stored logo file."""
    client = session.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    count = session.exec(select(func.count()).select_from(Proposal).where(Proposal.client_id == client_id)).one()
    if count:
        raise HTTPException(status_code=409, detail=f"The client still has {count} proposal(s); delete them first")
    logo_path = client_assets.logo_path(client)
    session.delete(client)
    session.commit()
    if logo_path:
        try:
            target = Path(logo_path).resolve()
            if target.is_relative_to(Path(get_settings().client_assets_dir).resolve()):
                target.unlink(missing_ok=True)
                file_store.discard(target)
        except (OSError, RuntimeError):  # RuntimeError: resolve() on a symlink loop in older Pythons
            pass  # the row is gone; a stray file is harmless
    return Response(status_code=204)


@router.post("/{client_id}/logo", response_model=ClientRead)
async def upload_client_logo(client_id: UUID, session: SessionDep, logo: UploadFile = File(...)) -> Client:
    client = session.get(Client, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    suffix = Path(logo.filename or "").suffix.lower()
    if suffix not in client_assets.LOGO_SUFFIXES:
        raise HTTPException(status_code=400, detail="Client logo must be a PNG, JPG, JPEG, or WEBP file")

    content = await logo.read()
    if len(content) > 2_500_000:
        raise HTTPException(status_code=400, detail="Client logo must be smaller than 2.5MB")

    output_dir = client_assets.logo_directory(client)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{client_id}{suffix}"
    path.write_bytes(content)
    try:
        file_store.publish(path)
    except file_store.StorageError as error:
        path.unlink(missing_ok=True)
        raise HTTPException(status_code=502, detail="The logo could not be stored; try again") from error

    client.logo_path = str(path)
    client.updated_at = datetime.now(timezone.utc)
    session.add(client)
    session.commit()
    session.refresh(client)
    return client
