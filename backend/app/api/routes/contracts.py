"""The contract library (phase 13, OD-3): an organization's named contracts of five kinds.

Reads are open to every member; writes need an owner (``app.core.auth.require_caller``, resource "contracts"). No
route here calls the storage bucket on a save: contracts live in the proposer database.
"""
from uuid import UUID

from fastapi import APIRouter

from app.api.deps import SessionDep
from app.schemas.contract import ContractCreate, ContractDetail, ContractRead
from app.services import contract_library

router = APIRouter(prefix="/contracts", tags=["contracts"])


@router.get("", response_model=list[ContractRead])
def list_contracts(session: SessionDep) -> list[ContractRead]:
    return [contract_library.to_read(row) for row in contract_library.list_contracts(session)]


@router.post("", response_model=ContractRead)
def create_contract(payload: ContractCreate, session: SessionDep) -> ContractRead:
    return contract_library.to_read(contract_library.create_contract(session, payload))


@router.get("/{contract_id}", response_model=ContractDetail)
def get_contract(contract_id: UUID, session: SessionDep) -> ContractDetail:
    return contract_library.to_detail(contract_library.get_contract(session, contract_id))
