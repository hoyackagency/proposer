"""The unattended planning chain a write-from-input runs before writing, for an offering with planning enabled.

generate the proposal's planning documents -> (review gate: stop, drafts wait for a human) -> review them as the agent in
catalog order (each becomes a proposal source) -> for story points: an engine run from the reviewed Jira plan, adopted,
with the engine's recommended row set as the offer (no capacity target: the cheapest priced, selectable row, reason
"no_target_cheapest_row"). Other methodologies stop after review ("fallback"), and so does a write whose billing rate is
0 ("prices_hidden"): an offer the app set would put prices in a proposal the owner wants without them. A firm (a client
workspace) is priced at its own hourly rate, so there the chain also stops when no rate is set ("no_billing_rate"), and
when the write sends another rate than the one typed on the proposal ("sent_rate_differs"): the offer would be out of
date at once. The writer then prices the draft at the rate sent. Only background writes run the chain.

The chain never raises and never blocks the bid: every step runs in a session of its own (rolled back on failure), the
time budget is checked between steps and, while generating, before each next document kind, and the outcome is a
ChainResult the writer run records. A redraft never overwrites what the owner chose: a proposal with an adopted engine
run, an engine offer or an owner-reviewed planning document is skipped ("already_planned").
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from decimal import Decimal
from collections.abc import Callable
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlmodel import Session, select

from app.core import auth
from app.core.tenancy import campaign_for_proposal
from app.models import AgentRun, Client, EngineRun, PlanningDocument, PlanningDocumentVersion, Proposal, QARecord
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.schemas.planning_document import PlanningGenerateRequest
from app.services import offerings
from app.services.commercial import BillingRateMissing, billing_rate_for
from app.services.defaults_snapshot import settings_version_entry
from app.services.engine_runs.pipeline import lowest_fee_row
from app.services.hermes_client import redact
from app.services.offering_binding import effective_review_gate
from app.services.planning_documents.catalog import DOCUMENT_CATALOG, planning_settings
from app.services.planning_documents.service import create_run_from_jira, review_document
from app.services.proposal_definition import (
    DefinitionInput,
    _source_block,
    combine_blocks,
    definition_digest,
    evidence_preamble,
    format_smartform,
    selected_sources,
)

LOG = logging.getLogger(__name__)

ChainStatus = Literal["skipped", "gated", "priced", "no_recommended_row", "fallback", "failed", "timeout"]
CREATED_BY = "offering_chain"
# Kinds only the Jira plan consumes (it reads a missing one as not_provided): one whose reply stays invalid is skipped
# and never stops the chain before the engine, which is built from the plan. A failed call (the gateway, a timeout)
# still stops it. Every other kind feeds a later kind or is the plan itself; the register is derived from the plan.
ENGINE_OPTIONAL_KINDS = frozenset({"ux", "openapi", "database"})


class ChainResult(BaseModel):
    status: ChainStatus
    reason: str | None = None
    engine_run_id: UUID | None = None
    offer_row_id: str | None = None
    documents: list[str] = []  # kinds generated, catalog order
    reviewed: list[str] = []  # kinds the chain reviewed (now proposal sources), catalog order
    skipped_documents: list[str] = []  # optional kinds whose generation failed and was skipped, catalog order


class _Timeout(Exception):
    pass


class _StepFailed(Exception):
    pass


def input_definition(session: Session, proposal_id: UUID, *, include_smartform: bool) -> DefinitionInput:
    """Freeze the saved write-from-input notes plus the selected sources as a definition snapshot.

    The planning generator reads only the snapshot, so it gets the other smartform answers too; the writer keeps reading
    those as QA records (the snapshot only replaces the meeting_notes row), so its snapshot leaves them out.
    """
    notes = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id,
                                                QARecord.question_key == "meeting_notes")).first()
    notes_text = notes.answer if notes is not None and isinstance(notes.answer, str) else ""
    blocks: list[tuple[str, str]] = []
    manifest: list[dict] = [{"meeting_notes_sha256": hashlib.sha256(notes_text.encode("utf-8")).hexdigest()}]
    if include_smartform:
        records = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id).order_by(QARecord.id)).all()
        smartform = format_smartform(records)
        blocks.append(("Smartform Interrogation", smartform))
        manifest.append({"smartform_sha256": hashlib.sha256(smartform.encode("utf-8")).hexdigest()})
    blocks.append(("Meeting Notes", notes_text))
    sources = selected_sources(session, proposal_id)
    if sources:
        blocks.append(("Evidence Notice", evidence_preamble(session.get(Proposal, proposal_id))))
        blocks.extend(_source_block(source) for source in sources)
    manifest.extend({"source_id": str(s.id), "kind": s.kind, "title": s.title, "revision": s.revision,
                     "position": s.position} for s in sources)
    manifest.append(settings_version_entry(session, session.get(Proposal, proposal_id)))
    text = combine_blocks(blocks)
    if not text.strip():
        raise ValueError("The definition is empty")
    snapshot = ProposalDefinitionSnapshot(proposal_id=proposal_id, text=text,
                                          manifest_json=json.dumps(manifest, sort_keys=True),
                                          definition_hash=definition_digest(text, manifest))
    session.add(snapshot)
    session.commit()
    session.refresh(snapshot)
    return DefinitionInput(snapshot.id, snapshot.text)


def _skip_reason(session: Session, proposal: Proposal) -> str | None:
    if proposal.offering_id is None:
        return "no_offering"
    campaign = campaign_for_proposal(session, proposal, proposal.offering_id)
    if campaign is None:
        return "no_offering"
    planning = offerings.offering_profile(campaign).planning
    if not planning.enabled:
        return "planning_disabled"
    if planning.generate == "off":
        return "generate_off"
    return None


def _already_planned(session: Session, proposal: Proposal) -> bool:
    """A redraft never overwrites what the owner chose (R7): an adopted engine run, an engine offer, or a planning
    document version the owner reviewed means planning already happened, so the chain leaves it alone."""
    if proposal.engine_offer:
        return True
    adopted = session.exec(select(EngineRun.id).where(EngineRun.proposal_id == proposal.id,
                                                      EngineRun.adopted == True)).first()  # noqa: E712
    if adopted is not None:
        return True
    owner_reviewed = session.exec(
        select(PlanningDocumentVersion.id)
        .join(PlanningDocument, PlanningDocument.id == PlanningDocumentVersion.document_id)
        .where(PlanningDocument.proposal_id == proposal.id, PlanningDocumentVersion.status == "reviewed",
               PlanningDocumentVersion.channel == "owner")
    ).first()
    return owner_reviewed is not None


def _kinds(session: Session, proposal: Proposal) -> list[str]:
    kinds = planning_settings(proposal)["kinds"]
    if not kinds:
        campaign = campaign_for_proposal(session, proposal, proposal.offering_id)
        if campaign is not None:
            kinds = list(offerings.offering_profile(campaign).planning.kinds)
    return sorted(set(kinds), key=lambda kind: DOCUMENT_CATALOG[kind]["order"])


def cheapest_row(menu: list[dict], approved: bool = False) -> str | None:
    """The cheapest priced, selectable menu row: engine_runs.pipeline.recommend's rule (lowest_fee_row) minus meets_target."""
    row = lowest_fee_row([row for row in menu if row.get("priced") and row.get("selectable")], approved)
    return row["row_id"] if row else None


def select_offer_row(client: dict, has_target: bool, approved: bool) -> tuple[str | None, str | None]:
    """The row the chain offers for an engine run's client view: the engine's recommended row, or, when no capacity target
    was set (so no row can meet one and none is flagged), the cheapest priced, selectable row (recommend()'s rule without
    meets_target; reason "no_target_cheapest_row"). (None, ...) when the run leaves nothing to offer. The Jira plan's dry
    run asks the same question, so what generation accepts is what the chain can price."""
    recommended = client.get("recommended")
    reason = None
    if not recommended and not has_target:
        recommended = cheapest_row(list(client.get("menu") or []), approved)
        reason = "no_target_cheapest_row"
    return recommended, reason


def _error(exc: BaseException) -> str:
    return redact(f"{type(exc).__name__}: {exc}")


def run_planning_chain(session: Session, proposal_id: UUID, *, budget_seconds: float,
                       now: Callable[[], float] = time.monotonic,
                       definition: DefinitionInput | None = None,
                       billing_rate_override: float | None = None) -> ChainResult:
    """Run the chain for ``proposal_id``; never raises. ``session`` only supplies the database: every step opens a
    session of its own, so a failed step can't leave the caller's session in a failed transaction.

    ``definition`` is a brief write's snapshot (the person's selected sources and interview answers): generation reads
    it instead of freezing the saved free-text notes (input_definition). ``billing_rate_override`` is the rate sent with
    the write, which comes before the proposal's, the client's and the workspace's."""
    bind = session.get_bind()
    started = now()
    state: dict = {"documents": [], "reviewed": [], "skipped": [], "engine_run_id": None}

    def step(name: str, work: Callable[[Session], object]):
        with Session(bind, expire_on_commit=False) as own:
            try:
                return work(own)
            except (_Timeout, _StepFailed):
                own.rollback()
                raise
            except Exception as exc:
                own.rollback()
                raise _StepFailed(f"{name}: {_error(exc)}") from exc

    def over_budget() -> bool:
        return now() - started > budget_seconds

    def check_budget(after: str) -> None:
        if over_budget():
            raise _Timeout(f"budget of {budget_seconds:g}s exceeded after {after}")

    def result(status: ChainStatus, reason: str | None = None, offer_row_id: str | None = None) -> ChainResult:
        return ChainResult(status=status, reason=reason, engine_run_id=state["engine_run_id"], offer_row_id=offer_row_id,
                           documents=list(state["documents"]), reviewed=list(state["reviewed"]),
                           skipped_documents=list(state["skipped"]))

    try:
        def start(own: Session):
            proposal = own.get(Proposal, proposal_id)
            if proposal is None:
                raise ValueError("Proposal not found")
            reason = _skip_reason(own, proposal)
            if reason is not None:
                return reason, [], None, False
            if _already_planned(own, proposal):
                return "already_planned", [], None, False
            kinds = _kinds(own, proposal)
            return None, kinds, proposal.bidding_methodology, effective_review_gate(own, proposal)

        skip, kinds, methodology, gated = step("start", start)
        if skip is not None:
            return result("skipped", skip)
        if not kinds:
            return result("skipped", "no_kinds")

        optional = ENGINE_OPTIONAL_KINDS if methodology == "story_points" else frozenset()

        def generate(own: Session) -> AgentRun:
            from app.services.planning_documents.generate import generate_documents

            source = definition or input_definition(own, proposal_id, include_smartform=True)
            request = PlanningGenerateRequest(definition_snapshot_id=source.snapshot_id, kinds=kinds)
            return generate_documents(own, proposal_id, request, definition=source, should_stop=over_budget,
                                      optional_kinds=optional, engine_check=methodology == "story_points",
                                      sent_rate=billing_rate_override)

        run = step("generate", generate)
        output = json.loads(run.output_json or "{}")
        versions = output.get("versions") or {}
        state["documents"] = [kind for kind in kinds if kind in versions]
        failures = output.get("failures") or {}
        state["skipped"] = [kind for kind in kinds if kind in failures and kind in optional and kind != output.get("failed_kind")]
        stopped_before = output.get("stopped_before")
        if stopped_before:
            raise _Timeout(f"budget of {budget_seconds:g}s exceeded during generate, before {stopped_before}")
        if run.status != "completed":
            kind = output.get("failed_kind")
            detail = failures.get(kind) if kind else run.error_message
            raise _StepFailed(f"generate:{kind}: {detail}" if kind else f"generate: {detail}")
        check_budget("generate")

        if gated:
            return result("gated", "review_gate")

        for kind in state["documents"]:  # catalog order: the Jira plan is reviewed before its register
            document_id = UUID(versions[kind]["document_id"])
            step(f"review:{kind}", lambda own, doc=document_id: review_document(own, proposal_id, doc, channel="agent"))
            state["reviewed"].append(kind)
            check_budget(f"review:{kind}")

        if methodology != "story_points":
            return result("fallback", f"methodology {methodology} has no automatic engine run")
        if "jira_plan" not in versions:
            raise _StepFailed("engine_run: no Jira plan was generated")

        def no_price(own: Session) -> str | None:
            """Why this write gets no automatic price, or None."""
            proposal = own.get(Proposal, proposal_id)
            firm = not auth.is_internal(proposal.organization_id)
            try:
                rate = billing_rate_for(own, own.get(Client, proposal.client_id), proposal, billing_rate_override)
            except BillingRateMissing:
                return "no_billing_rate" if firm else None  # the writer refuses the write itself
            if rate == 0:
                return "prices_hidden"
            typed = proposal.billing_rate_override
            return "sent_rate_differs" if firm and typed is not None and typed != rate else None

        unpriced = step("price_choice", no_price)
        if unpriced is not None:
            return result("fallback", unpriced)
        plan = versions["jira_plan"]

        def engine_run(own: Session):
            created = create_run_from_jira(own, proposal_id, UUID(plan["document_id"]), UUID(plan["version_id"]),
                                           created_by=CREATED_BY, sent_rate=billing_rate_override)
            client = created.outputs.get("client") or {}
            has_target = bool((created.inputs.get("capacity") or {}).get("target_date"))
            approved = (created.inputs.get("commercial") or {}).get("approved_rate") is not None
            return created.id, created.status, client, has_target, approved

        run_id, run_status, client, has_target, approved = step("engine_run", engine_run)
        state["engine_run_id"] = run_id
        if run_status != "complete":
            raise _StepFailed(f"engine_run: the run is {run_status}")
        check_budget("engine_run")

        def adopt(own: Session) -> None:
            from app.services.engine_runs import service as engine_runs

            engine_runs.adopt(own, proposal_id, run_id, channel="agent")

        step("adopt", adopt)
        # The engine's own outputs are left as they are; with no target the cheapest priced, selectable row is the offer.
        recommended, reason = select_offer_row(client, has_target, approved)
        if not recommended:
            return result("no_recommended_row", "the engine recommended no row" if has_target
                          else "no priced, selectable row")
        check_budget("adopt")

        def offer(own: Session) -> None:
            from app.services.engine_runs import service as engine_runs

            engine_runs.set_offer(own, proposal_id, run_id, recommended, channel="agent")

        step("offer", offer)
        return result("priced", reason, offer_row_id=recommended)
    except _Timeout as exc:
        outcome = result("timeout", str(exc))
    except _StepFailed as exc:
        outcome = result("failed", redact(str(exc)))
    except Exception as exc:  # anything outside a step: still never raised to the writer
        outcome = result("failed", f"chain: {_error(exc)}")
    LOG.warning("offering_chain.%s proposal_id=%s reason=%s", outcome.status, proposal_id, outcome.reason)
    return outcome
