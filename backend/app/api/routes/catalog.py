"""Catalog items. Internal routes: the read model includes unit_cost, which never reaches a client-facing document."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Response

from app.api.deps import SessionDep
from app.schemas.quote import CatalogItemCreate, CatalogItemRead, CatalogItemUpdate, ItemKind
from app.services import catalog as service

router = APIRouter(prefix="/catalog", tags=["catalog"])


@router.get("/items", response_model=list[CatalogItemRead])
def list_items(session: SessionDep, kind: ItemKind | None = None, active: bool = True, q: str | None = None):
    return service.list_items(session, kind=kind, active=active, q=q)


@router.post("/items", response_model=CatalogItemRead, status_code=201)
def create_item(payload: CatalogItemCreate, session: SessionDep):
    try:
        return service.create_item(session, payload)
    except service.DuplicateSku as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/items/{item_id}", response_model=CatalogItemRead)
def get_item(item_id: UUID, session: SessionDep):
    try:
        return service.get_item(session, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/items/{item_id}", response_model=CatalogItemRead)
def update_item(item_id: UUID, payload: CatalogItemUpdate, session: SessionDep):
    try:
        return service.update_item(session, item_id, payload)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except service.DuplicateSku as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/items/{item_id}", status_code=204)
def delete_item(item_id: UUID, session: SessionDep) -> Response:
    try:
        service.delete_item(session, item_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(status_code=204)
