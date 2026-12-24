"""What one proposal shows: its graphs, the at-a-glance page and the method notes (17-15)."""
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.api.deps import SessionDep
from app.models import Proposal
from app.schemas.shows import Graph
from app.services import settings_store, shows
from app.services.charts import choices

router = APIRouter(prefix="/proposals/{proposal_id}/shows", tags=["proposals"])
settings_router = APIRouter(prefix="/settings/proposal-graphs", tags=["settings"])


class StartingGraphs(BaseModel):
    graphs: list[Graph]


@settings_router.get("", response_model=StartingGraphs)
def read_starting_graphs(session: SessionDep) -> StartingGraphs:
    """The graphs a new proposal of this workspace starts with while nobody chose a list in Settings."""
    return StartingGraphs(graphs=choices.starting(settings_store.organization_for(session, None)))


@router.get("", response_model=shows.ShowsRead)
def read_shows(proposal_id: UUID, session: SessionDep) -> shows.ShowsRead:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(404, "Proposal not found")
    return shows.read(session, proposal)


@router.patch("", response_model=shows.ShowsRead)
def update_shows(proposal_id: UUID, payload: shows.ShowsUpdate, session: SessionDep) -> shows.ShowsRead:
    try:
        proposal = shows.save(session, proposal_id, payload)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if proposal is None:
        raise HTTPException(404, "Proposal not found")
    return shows.read(session, proposal)
