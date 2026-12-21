"""One organization per request (NRST-17): what a signed-in caller's session can see and write.

Two tables say whose they are, ``client`` and ``proposal`` (``organization_id``); every other proposal table hangs off
``proposal_id``. A session that ``scope`` has been called on is held to one organization in three ways:

* every SELECT it runs returns only that organization's clients and proposals, and only the rows of the other tables
  whose proposal is that organization's. A row with no proposal (a ledger line for a call made for no proposal) is
  not returned. This is added to the statement itself, so a list, a join, a count and ``session.get`` all follow it
  without the route saying so;
* a new client or proposal is given the organization as it is flushed;
* a proposal cannot be written with a client the session cannot see: 404, as for a client that does not exist.

A session nobody scoped (sign-in off, the workers, the seeders, the scripts) sees and writes everything, as before.

What is not covered: the tables that belong to no proposal (agent configs, the company
profile, model settings) are shared by every organization, and require separate ownership. ORM bulk updates and deletes use the same tenant filters as reads. ``app.core.auth.require_caller`` refuses a request whose ``proposal_id`` or ``client_id``
is another organization's before the route runs, which is what guards the writes to the child tables.
"""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, event, or_, select
from sqlalchemy.orm import ORMExecuteState, with_loader_criteria
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import SQLModel

from app.models import AgentConfig, Campaign, Client, ContractTemplate, Proposal, SetupFill, VisualSample
from app.models.offer_template import (CatalogCostVersion, LaborRole, OfferingBlueprint, OfferingCommercial,
                                       OfferingTemplateActivation, OfferingVersion)
from app.models.quote import CatalogItem, OfferingItem

OFFER_TEMPLATE_MODELS = (OfferingTemplateActivation, OfferingCommercial, OfferingVersion, CatalogCostVersion, LaborRole)

_ORGANIZATION = "organization_id"
_CRITERIA = "organization_criteria"
_WRITE_CRITERIA = "organization_write_criteria"


def _proposal_children() -> list[type]:
    """Every mapped table with a proposal_id, bar proposal itself."""
    return [mapper.class_ for mapper in SQLModel._sa_registry.mappers
            if mapper.class_ is not Proposal and "proposal_id" in mapper.columns]


def visibility(model, organization_id: UUID, membership_id: UUID | None, private_only: bool = False):
    own = model.membership_id == membership_id
    access = own if private_only else or_(model.membership_id.is_(None), own)
    return and_(model.organization_id == organization_id, access)


def scope(session: OrmSession, organization_id: UUID, membership_id: UUID | None = None,
          *, private_only: bool = False, owner_membership_id: UUID | None = None) -> None:
    """Hold a request session to one organization and its caller's private records."""
    proposal_filter = visibility(Proposal, organization_id, membership_id, private_only)
    proposals = select(Proposal.id).where(proposal_filter)
    offerings = select(Campaign.id).where(Campaign.organization_id == organization_id)
    items = select(CatalogItem.id).where(CatalogItem.organization_id == organization_id)
    session.info[_ORGANIZATION] = organization_id
    session.info["membership_id"] = membership_id
    session.info["private_only"] = private_only
    # Who owns a proposal created here when the caller is not a member (an organization key's creator): staging 04.
    session.info["owner_membership_id"] = owner_membership_id
    session.info[_CRITERIA] = [
        with_loader_criteria(model, model.organization_id == organization_id, include_aliases=True)
        for model in (AgentConfig, Campaign, CatalogItem, ContractTemplate, *OFFER_TEMPLATE_MODELS)
    ] + [
        with_loader_criteria(VisualSample, visibility(VisualSample, organization_id, membership_id, private_only=True),
                             include_aliases=True),
        with_loader_criteria(SetupFill, visibility(SetupFill, organization_id, membership_id, private_only=True),
                             include_aliases=True),
        with_loader_criteria(Client, visibility(Client, organization_id, membership_id, private_only),
                             include_aliases=True),
        with_loader_criteria(Proposal, proposal_filter, include_aliases=True),
        with_loader_criteria(OfferingItem, and_(OfferingItem.offering_id.in_(offerings),
                                               OfferingItem.item_id.in_(items)), include_aliases=True),
        *(with_loader_criteria(child, child.proposal_id.in_(proposals), include_aliases=True)
          for child in _proposal_children()),
    ]
    # An offering blueprint is read by its own rule: the organization's own rows, and every organization's shared,
    # active ones. An ORM bulk update or delete is held to the organization's own rows, as a flushed row is below.
    own_blueprints = OfferingBlueprint.organization_id == organization_id
    shared_blueprints = and_(OfferingBlueprint.shared.is_(True), OfferingBlueprint.status == "active")
    session.info[_WRITE_CRITERIA] = session.info[_CRITERIA] + [
        with_loader_criteria(OfferingBlueprint, own_blueprints, include_aliases=True)]
    session.info[_CRITERIA] = session.info[_CRITERIA] + [
        with_loader_criteria(OfferingBlueprint, or_(own_blueprints, shared_blueprints), include_aliases=True)]


def organization_of(session: OrmSession) -> UUID | None:
    """The organization `session` is held to, or None for one that sees everything."""
    return session.info.get(_ORGANIZATION)


@event.listens_for(OrmSession, "do_orm_execute")
def _only_this_organization(state: ORMExecuteState) -> None:
    criteria = state.session.info.get(_CRITERIA)
    # A refresh of a row already loaded, or of one of its columns or relationships, is not a new question.
    if not criteria:
        return
    if state.is_update or state.is_delete:
        state.statement = state.statement.options(*state.session.info[_WRITE_CRITERIA])
    elif state.is_select and not state.is_column_load and not state.is_relationship_load:
        state.statement = state.statement.options(*criteria)


@event.listens_for(OrmSession, "before_flush")
def _stamp_and_check(session: OrmSession, _context, _instances) -> None:
    organization_id = organization_of(session)
    if organization_id is None:
        return
    roots = (AgentConfig, Campaign, CatalogItem, Client, ContractTemplate, Proposal, SetupFill, VisualSample, *OFFER_TEMPLATE_MODELS,
             OfferingBlueprint)
    membership_id = session.info["membership_id"]
    private_only = session.info["private_only"]
    for row in session.new:
        if isinstance(row, roots) and row.organization_id is None:
            row.organization_id = organization_id
        if isinstance(row, SetupFill) and row.membership_id is None:
            row.membership_id = membership_id
        if private_only and isinstance(row, (Client, Proposal)):
            row.membership_id = membership_id
        if isinstance(row, Proposal) and row.owner_membership_id is None:
            row.owner_membership_id = _owner_for_new_proposal(session, organization_id, row)
    for row in session.new | session.dirty | session.deleted:
        if isinstance(row, VisualSample) and (membership_id is None or row.membership_id != membership_id):
            raise HTTPException(status_code=404, detail="Sample not found")
        if isinstance(row, SetupFill) and (membership_id is None or row.membership_id != membership_id):
            raise HTTPException(status_code=404, detail="Setup fill not found")
    # A row another organization may read (a shared blueprint) loads here, so deleting it is refused as writing it is.
    for row in session.deleted:
        if isinstance(row, roots) and row.organization_id != organization_id:
            raise HTTPException(status_code=404, detail=f"{type(row).__name__} not found")
    for row in list(session.new) + list(session.dirty):
        if isinstance(row, roots) and row.organization_id != organization_id:
            raise HTTPException(status_code=404, detail=f"{type(row).__name__} not found")
        if isinstance(row, (Client, Proposal)) and (
            row.membership_id not in (None, membership_id)
            or (private_only and row.membership_id != membership_id)
        ):
            raise HTTPException(status_code=404, detail=f"{type(row).__name__} not found")
        if isinstance(row, Proposal):
            with session.no_autoflush:
                client = session.get(Client, row.client_id)
                if client is None or client.membership_id != row.membership_id:  # another organization's, or none at all
                    raise HTTPException(status_code=404, detail="Client not found")


def _owner_for_new_proposal(session: OrmSession, organization_id: UUID, proposal: Proposal) -> UUID | None:
    """The membership that owns a proposal created in this session (alembic 0032): its member's for a private one, the
    caller's (or an organization key's creator), else the organization's owner. None of them: 409 on Postgres, where
    ck_proposal_owner_required would refuse the row anyway; a database without `core` (SQLite) has no owners to find
    and no such check, so the proposal is left without one."""
    from app.services import owners

    owner = (proposal.membership_id or session.info.get("owner_membership_id") or session.info.get("membership_id"))
    if owner is None:
        with session.no_autoflush:
            owner = owners.organization_owner(session, organization_id)
    if owner is None and owners.has_core(session):
        raise HTTPException(status_code=409, detail="This organization has no owner membership to own the proposal.")
    return owner


def owner_of(session: OrmSession, model: type, row_id: UUID) -> tuple[bool, UUID | None]:
    """Whether the client or proposal exists, and its organization. Asked on a session that sees everything."""
    row = session.execute(select(model.organization_id).where(model.id == row_id)).first()
    return (row is not None, row[0] if row else None)


def campaign_for_proposal(session: OrmSession, proposal: Proposal, campaign_id: UUID | None) -> Campaign | None:
    """Resolve a campaign for a proposal, including from an unscoped worker session."""
    if campaign_id is None:
        return None
    campaign = session.get(Campaign, campaign_id)
    return campaign if campaign and campaign.organization_id == proposal.organization_id else None
