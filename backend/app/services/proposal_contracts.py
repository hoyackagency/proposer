"""Per-bid contracts (phase 13, FB-33 and OD-3): which library contracts a proposal includes, in what order.

A proposal's list is its ``proposal_contract`` rows. ``proposal.msa_template`` stays a mirror of the list (the first
included MSA's frozen file name, or "none"), so old clients, MCP and Gov code keep working. A proposal with no rows is on
the legacy single-MSA path: it prints the one file its ``msa_template`` names, as before.

Every library query filters ``ContractTemplate.organization_id`` explicitly by the proposal's organization, as well as
through the session's tenancy scope, because some callers (the Sales handoff, renderers, workers) hold a session that
sees every organization.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import wraps
from uuid import UUID

from fastapi import HTTPException
from sqlmodel import Session, select

from app.models import ContractTemplate, Proposal, ProposalContract
from app.schemas.contract import KIND_LABELS
from app.schemas.proposal import ProposalContractItem, ProposalContractsRead
from app.services.contract_library import _of_organization, refused
from app.services.msa_template_service import NO_MSA

MAX_CONTRACTS = 20
LEGACY_TITLE = "Master Services Agreement"
PRIVATE_REFUSAL = "Private drafts use the marketplace proposal template"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def msa_hidden(filename: str | None) -> bool:
    """Whether a single-MSA file name means no MSA ("none" or blank)."""
    return (filename or "").strip().lower() in {"", NO_MSA}


@dataclass(frozen=True)
class IncludedContract:
    """One contract a proposal prints, as the renderers and export checks read it."""

    contract_id: UUID | None   # None: a legacy file with no library row
    title: str
    kind: str
    filename: str
    body: str                  # the frozen snapshot when there is one, else the live text
    legacy: bool               # the single-MSA path of a proposal with no list
    snapshot_version: int | None
    live_version: int | None
    archived: bool


def rows(session: Session, proposal: Proposal) -> list[tuple[ProposalContract, ContractTemplate]]:
    """The proposal's list with each row's contract, in order."""
    return list(session.exec(
        select(ProposalContract, ContractTemplate)
        .join(ContractTemplate, ContractTemplate.id == ProposalContract.contract_id)
        .where(ProposalContract.proposal_id == proposal.id, _of_organization(proposal.organization_id))
        .order_by(ProposalContract.position)).all())


def has_list(session: Session, proposal: Proposal) -> bool:
    return session.exec(select(ProposalContract.id).where(ProposalContract.proposal_id == proposal.id)).first() is not None


def _contracts(session: Session, organization_id: UUID | None, ids: list[UUID]) -> dict[UUID, ContractTemplate]:
    if not ids:
        return {}
    found = session.exec(select(ContractTemplate).where(
        _of_organization(organization_id), ContractTemplate.id.in_(ids))).all()
    return {row.id: row for row in found}


def mirror_of(contracts: list[ContractTemplate]) -> str:
    """The single-MSA mirror of a list: the first MSA's frozen file name, or "none"."""
    return next((row.filename for row in contracts if row.kind == "msa"), NO_MSA)


def mirror_msa_template(session: Session, proposal: Proposal) -> str:
    """Set and return ``proposal.msa_template`` from the proposal's list."""
    proposal.msa_template = mirror_of([contract for _row, contract in rows(session, proposal)])
    session.add(proposal)
    return proposal.msa_template


def checked_contracts(session: Session, organization_id: UUID | None, contract_ids: list[UUID], *,
                      field: str = "contract_ids", allowed_archived: set[UUID] = frozenset()) -> list[ContractTemplate]:
    """The organization's contracts for these ids, in order, or a 422 on `field`: at most MAX_CONTRACTS, no id twice,
    each one the organization's (another workspace's id reads as unknown), and none archived unless it is in
    `allowed_archived` (already on the list)."""
    ids = list(contract_ids)
    if len(ids) > MAX_CONTRACTS:
        raise refused(field, f"Include at most {MAX_CONTRACTS} contracts.", len(ids))
    if len(set(ids)) != len(ids):
        raise refused(field, "A contract is listed more than once.", [str(item) for item in ids])
    found = _contracts(session, organization_id, ids)
    chosen = []
    for contract_id in ids:
        contract = found.get(contract_id)
        if contract is None:
            raise refused(field, f"Contract {contract_id} was not found in this workspace's library.", str(contract_id))
        if contract.archived_at is not None and contract_id not in allowed_archived:
            raise refused(field, f'"{contract.title}" was deleted from the library and cannot be added.',
                          str(contract_id))
        chosen.append(contract)
    return chosen


def refuse_private(session: Session, proposal: Proposal) -> None:
    """Private marketplace drafts (and membership-bound keys, which work only on them) carry no contracts."""
    if proposal.membership_id is not None or session.info.get("private_only"):
        raise HTTPException(status_code=422, detail=PRIVATE_REFUSAL)


def set_contracts(session: Session, proposal: Proposal, contract_ids: list[UUID], refresh: list[UUID] | tuple = (),
                  *, field: str = "contract_ids") -> list[ContractTemplate]:
    """Replace the proposal's list with these contracts in this order and update the msa_template mirror. Rows kept
    keep their frozen snapshot unless their contract is in `refresh`. The proposal must already be flushed (its rows
    reference it). Nothing is committed here."""
    refuse_private(session, proposal)
    existing = {row.contract_id: row for row in session.exec(
        select(ProposalContract).where(ProposalContract.proposal_id == proposal.id)).all()}
    chosen = checked_contracts(session, proposal.organization_id, contract_ids, field=field,
                               allowed_archived=set(existing))
    wanted = {contract.id for contract in chosen}
    for contract_id, row in existing.items():
        if contract_id not in wanted:
            session.delete(row)
    renewed = set(refresh)
    for position, contract in enumerate(chosen):
        row = existing.get(contract.id)
        if row is None:
            row = ProposalContract(proposal_id=proposal.id, contract_id=contract.id, position=position)
        else:
            row.position = position
            if contract.id in renewed:
                row.body_snapshot = row.version_snapshot = row.snapshot_at = None
        session.add(row)
    proposal.msa_template = mirror_of(chosen)
    proposal.updated_at = _now()
    session.add(proposal)
    session.flush()
    return chosen


def legacy_text(session: Session, organization_id: UUID | None, filename: str) -> str:
    """A single-MSA file's text: the library row with that frozen file name (no bucket call), else today's file chain."""
    from app.services import contract_library
    from app.services.msa_template_service import read_msa_template

    text = contract_library.text_for_filename(session, organization_id, filename)
    return text if text is not None else read_msa_template(filename, organization_id)


# Pin the exact bodies read for one render. The TOC, checks and snapshot must agree even if a
# library edit commits while Chromium is printing. Outside the scope every read is fresh.
_render: ContextVar[tuple[Proposal, list[IncludedContract]] | None] = ContextVar("render_contracts", default=None)


def with_render_contracts(fn):
    @wraps(fn)
    def wrapped(session, proposal_id, *args, **kwargs):
        proposal = session.get(Proposal, proposal_id)
        if proposal is None or proposal.proposal_template == "gov":
            return fn(session, proposal_id, *args, **kwargs)
        token = _render.set((proposal, listed_contracts(session, proposal)))
        try:
            return fn(session, proposal_id, *args, **kwargs)
        finally:
            _render.reset(token)
    return wrapped


def freeze_snapshots(session: Session, proposal: Proposal) -> None:
    """Stage the rendered bodies in the document transaction. Never replace a previous snapshot."""
    scope = _render.get()
    if scope is None or scope[0] is not proposal or not scope[1]:
        return
    rendered = scope[1]
    # Lock only at save time. A concurrent refresh or first export must not be overwritten.
    current = session.exec(
        select(ProposalContract).where(ProposalContract.proposal_id == proposal.id)
        .order_by(ProposalContract.position).with_for_update().execution_options(populate_existing=True)).all()
    if ([(row.contract_id, row.version_snapshot) for row in current]
            != [(entry.contract_id, entry.snapshot_version) for entry in rendered]):
        raise ValueError("Proposal contracts changed during export. Please export again.")
    for row, entry in zip(current, rendered, strict=True):
        if row.body_snapshot is None:
            row.body_snapshot = entry.body
            row.version_snapshot = entry.live_version
            row.snapshot_at = _now()
            session.add(row)


def listed_contracts(session: Session, proposal: Proposal) -> list[IncludedContract]:
    """Only explicit entries. Detached previews and proposals without a list use legacy readers."""
    scope = _render.get()
    if scope is not None and scope[0] is proposal:
        return scope[1]
    with session.no_autoflush:
        listed = rows(session, proposal)
        return [IncludedContract(
            contract_id=contract.id, title=contract.title, kind=contract.kind, filename=contract.filename,
            body=row.body_snapshot if row.body_snapshot is not None else contract.body_markdown, legacy=False,
            snapshot_version=row.version_snapshot, live_version=contract.version,
            archived=contract.archived_at is not None) for row, contract in listed]


def included_contracts(session: Session, proposal: Proposal) -> list[IncludedContract]:
    """What the proposal prints, in order: its list (each with the frozen text when there is one), else one legacy
    entry for the file its msa_template names, else nothing."""
    listed = listed_contracts(session, proposal)
    if listed:
        return listed
    if msa_hidden(proposal.msa_template):
        return []
    library = session.exec(select(ContractTemplate).where(
        _of_organization(proposal.organization_id), ContractTemplate.filename == proposal.msa_template)).first()
    return [IncludedContract(
        contract_id=library.id if library else None, title=LEGACY_TITLE, kind="msa", filename=proposal.msa_template,
        body=legacy_text(session, proposal.organization_id, proposal.msa_template), legacy=True,
        snapshot_version=None, live_version=library.version if library else None,
        archived=bool(library and library.archived_at is not None))]


def field_context(session: Session, proposal: Proposal) -> tuple[dict[str, str], list[str]]:
    """The placeholder values every contract of the proposal is filled with, and the client fields printed as generic
    words, computed as the export computes them (the draft's bound pricing and schedule, the proposal's identity)."""
    from app.models import Client
    from app.schemas.proposal_writer import ProposalDraft
    from app.services import document_service, engagement_binding
    from app.services.engine_pricing import bind_standard
    from app.services.identity import identity_for, identity_scope
    from app.services.msa_fields import msa_values_and_gaps
    from app.services.quote import has_client_quote

    draft = document_service.latest_proposal_draft(session, proposal.id) if proposal.proposal_template != "gov" else None
    draft = bind_standard(session, proposal, draft)
    if isinstance(draft, ProposalDraft) and has_client_quote(proposal):
        # The quote block's deposit reads the bound schedule, as the export does; without lines nothing changes.
        draft = engagement_binding.bind(session, proposal, draft, charts=False)
    with identity_scope(identity_for(session, proposal=proposal)):
        return msa_values_and_gaps(proposal, session.get(Client, proposal.client_id),
                                   draft if isinstance(draft, ProposalDraft) else None)


def fields_for(body: str, values: dict[str, str], gaps: list[str]) -> dict:
    """How one contract's text is filled: the values it uses, the placeholders with no value, the client fields printed
    as generic words, and whether it binds the SOW schedules."""
    from app.services.msa_fields import (
        binds_schedules,
        drop_unknown_address,
        fill_msa,
        used_keys,
    )

    used = used_keys(body)
    _, missing = fill_msa(drop_unknown_address(body, gaps), values)
    return {"binds_schedules": binds_schedules(body), "values": {key: value for key, value in values.items() if key in used},
            "missing": missing, "placeholders": [key for key in gaps if key in used]}


def contract_fields(session: Session, proposal: Proposal) -> list[tuple[IncludedContract, dict]]:
    """Each included contract with how its own text is filled (`fields_for`)."""
    included = included_contracts(session, proposal)
    if not included:
        return []
    values, gaps = field_context(session, proposal)
    return [(entry, fields_for(entry.body, values, gaps)) for entry in included]


def read(session: Session, proposal: Proposal) -> ProposalContractsRead:
    """GET /proposals/{id}/contracts: the list with each contract's version state and placeholder gaps."""
    if not has_list(session, proposal):
        legacy = None if msa_hidden(proposal.msa_template) else proposal.msa_template
        return ProposalContractsRead(items=[], legacy_msa_template=legacy)
    items = []
    for position, (entry, fields) in enumerate(contract_fields(session, proposal)):
        outdated = entry.snapshot_version is not None and (entry.live_version or 0) > entry.snapshot_version
        items.append(ProposalContractItem(
            contract_id=entry.contract_id, title=entry.title, kind=entry.kind,
            kind_label=KIND_LABELS.get(entry.kind, entry.kind), filename=entry.filename, position=position,
            version=entry.live_version or 1, snapshot_version=entry.snapshot_version, outdated=outdated,
            archived=entry.archived, missing=fields["missing"], placeholders=fields["placeholders"]))
    return ProposalContractsRead(items=items, legacy_msa_template=None)


def _library(session: Session, organization_id: UUID | None) -> list[ContractTemplate]:
    """The organization's library including archived rows in library order (no adoption here: that reads the bucket)."""
    from sqlalchemy import func

    return list(session.exec(
        select(ContractTemplate)
        .where(_of_organization(organization_id))
        .order_by(ContractTemplate.position, func.lower(ContractTemplate.title))).all())


def by_filename(session: Session, organization_id: UUID | None, filename: str | None) -> ContractTemplate | None:
    """The organization's contract with this frozen file name, archived ones included."""
    if not filename:
        return None
    return session.exec(select(ContractTemplate).where(
        _of_organization(organization_id), ContractTemplate.filename == filename)).first()


def offering_contract_ids(offering) -> list[UUID] | None:
    """An offering's default contract list (None: it follows the workspace)."""
    import json

    if offering is None or offering.default_contract_ids_json is None:
        return None
    try:
        items = json.loads(offering.default_contract_ids_json)
    except ValueError:
        return None
    ids = []
    for item in items if isinstance(items, list) else []:
        try:
            ids.append(UUID(str(item)))
        except ValueError:
            continue
    return ids


def creation_contracts(session: Session, organization_id: UUID | None, *, sent_contract_ids: list[UUID] | None,
                       sent_msa_template: str | None, offering=None,
                       private: bool = False) -> list[ContractTemplate] | None:
    """The contracts a new proposal starts with, by this precedence: the ids the request sent (validated: a 422 on
    contract_ids); else the contract an explicit msa_template names ("none" or a file with no library row: no list);
    else the offering's list when it has one; else the workspace's "include on new proposals" contracts in library
    order. Archived contracts are skipped. None means no list: a private draft, or a workspace with no library rows,
    which keeps its single default MSA (msa_template from settings) on the legacy path."""
    if private:
        return None
    if sent_contract_ids is not None:
        return checked_contracts(session, organization_id, sent_contract_ids)
    if sent_msa_template is not None:
        if msa_hidden(sent_msa_template):
            return None
        named = by_filename(session, organization_id, sent_msa_template)
        return [named] if named is not None and named.archived_at is None else None
    listed = offering_contract_ids(offering)
    if listed is not None:
        found = _contracts(session, organization_id, listed)
        return [found[item] for item in listed if item in found and found[item].archived_at is None]
    library = _library(session, organization_id)
    if not library:
        return None
    return [row for row in library if row.archived_at is None and row.include_by_default]


def apply_mirror(proposal: Proposal, chosen: list[ContractTemplate] | None) -> None:
    """Before the proposal is flushed: with a list, msa_template is its mirror; without one it is left alone."""
    if chosen is not None:
        proposal.msa_template = mirror_of(chosen)


def seed_contracts(session: Session, proposal: Proposal, chosen: list[ContractTemplate] | None) -> None:
    """After the proposal is flushed, in the same transaction: write its starting list (``creation_contracts``) and
    the msa_template mirror. Nothing for a proposal on the legacy path (None)."""
    if chosen is None:
        return
    for position, contract in enumerate(chosen):
        session.add(ProposalContract(proposal_id=proposal.id, contract_id=contract.id, position=position))
    proposal.msa_template = mirror_of(chosen)
    session.add(proposal)
    session.flush()


def map_legacy_msa_template(session: Session, proposal: Proposal, filename: str) -> list[ContractTemplate]:
    """A legacy PATCH of msa_template on a proposal with a list: its MSA entries are replaced by the named contract at
    the first MSA's place (the front when it has none); "none" removes them; other kinds stay. A file name with no
    library row is a 422 on msa_template: this proposal's contracts come from the library."""
    listed = [contract for _row, contract in rows(session, proposal)]
    first = next((index for index, contract in enumerate(listed) if contract.kind == "msa"), 0)
    others = [contract.id for contract in listed if contract.kind != "msa"]
    if msa_hidden(filename):
        return set_contracts(session, proposal, others, field="msa_template")
    named = by_filename(session, proposal.organization_id, filename)
    if named is None:
        raise refused("msa_template", "This proposal's contracts come from the contract library: choose one of its "
                                      "contracts.", filename)
    before = sum(1 for contract in listed[:first] if contract.kind != "msa")
    others = [item for item in others if item != named.id]
    return set_contracts(session, proposal, [*others[:before], named.id, *others[before:]], field="msa_template")
