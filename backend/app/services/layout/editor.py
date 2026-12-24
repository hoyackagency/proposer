"""The layout editor: the sidecar run that prepares the layout kit for a finished draft (spec §5.5).

A kit job is an AgentRun named `layout_editor` (never `proposal_writer`, so the latest-draft queries, the review outbox and the
finalized-run check never see it): queued by a trigger, processed on the layout-worker thread through the `layout-editor` Hermes
profile, and read back by the export as the newest completed kit whose `draft_hash` equals the hash of the draft being exported.
The export itself never waits for it and never calls a model.

Import rules (Global Constraints): KitState is re-exported from layout.report; proposal_writer_service is imported at module
level (it reaches neither document_service nor export_check); document_service is imported only inside the job function."""

import json
import logging
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import AgentRun, Client, Proposal
from app.services.estimates.store import newest_price
from app.services import gov_writer_service, hermes_client, llm_ledger
from app.services import proposal_writer_service as pws
from app.services.adversarial import service, store
from app.services.adversarial.packet import canonical
from app.services.identity import (
    NEUTRAL_VENDOR, SEED_VENDOR, bound_for_proposal, identity_for, identity_scope, in_export_voice, vendor_name,
)
from app.services.charts import data as chart_data
from app.services.layout import registry
from app.services.layout.kit import (
    FILLER_HEADINGS, FILLER_ROW_KINDS, SECTION_KEYS, ChartCandidate, Declined, FillerSection, KitRejected, LayoutKit,
    PullLine, TightenedSection, _cells, accept_kit, draft_hash, first_error, own_vendor_only,
)
from app.services.layout.overrides import split_prose_template
from app.services.proposal_definition import writer_qa_records
from app.services.layout.report import KitState  # noqa: F401  (re-exported: editor.KitState)

LOGGER = logging.getLogger(__name__)

AGENT_NAME = "layout_editor"
ROLE = "layout"
CALLER = "layout.kit"
EFFORT = "high"
LEASE_SECONDS = 60
REASONS = ("review_terminal", "owner_edit", "answers_pass", "section_regenerated", "on_demand", "review_disabled", "offer_changed")
NO_DRAFT = "No completed draft to lay out."
NOT_STANDARD = "Layout kits apply to standard proposals only."
LAYOUT_BUSY = "A review or owner-answer pass is running; prepare the layout once it is finished."
INTERRUPTED = "Layout kit interrupted; prepare it again."
KIT_REJECTED = "Layout kit rejected: no item passed acceptance."

SCOPE_HEADING = "Scope Limitations (Phase 1)"
PRICING_HEADING = "Pricing"


def _offer_row_id(proposal) -> str | None:
    return (proposal.engine_offer or {}).get("row_id") if proposal is not None else None


def parse_kit(raw: dict, *, draft_hash: str) -> tuple[LayoutKit, list[Declined], list[dict]]:
    """Validate each item independently, preserving usable siblings of malformed items."""
    parsed, declined, invalid = {}, [], []
    for name, model in (("candidates", ChartCandidate), ("tightened", TightenedSection),
                        ("fillers", FillerSection), ("pull_lines", PullLine)):
        parsed[name] = []
        items = raw.get(name)
        if items is None:
            continue
        if not isinstance(items, list):
            declined.append(Declined(item=name, reason=f"{name}: invalid: not a list"))
            continue
        for i, item in enumerate(items):
            try:
                parsed[name].append(model.model_validate(item))
            except ValidationError as exc:
                label = f"{name}[{i}]"
                declined.append(Declined(item=label, reason=f"{label}: invalid: {first_error(exc)}"))
                if name == "candidates":
                    invalid.append(item if isinstance(item, dict) else {"value": item})
    return LayoutKit(draft_hash=draft_hash, **parsed), declined, invalid


def _proposed(invalid: list[dict], kit: LayoutKit | None, accepted: LayoutKit | None) -> list[dict]:
    accepted_keys = {(c.section, c.kind) for c in accepted.candidates} if accepted is not None else set()
    items = (invalid + [c.model_dump() for c in kit.candidates if (c.section, c.kind) not in accepted_keys]
             if kit is not None else list(invalid))[:PROPOSED_MAX_ITEMS]
    while len(canonical(items).encode("utf-8")) > PROPOSED_MAX_BYTES:
        items.pop()
    return items


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _runs(session: Session, proposal_id: UUID) -> list[AgentRun]:
    """Every layout_editor run of the proposal, newest first."""
    return list(session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal_id, AgentRun.agent_name == AGENT_NAME)
                             .order_by(AgentRun.created_at.desc())).all())


def _output(run: AgentRun) -> dict:
    try:
        value = json.loads(run.output_json or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# -- the run row ---------------------------------------------------------------------------------------------------------------

def enqueue_layout_kit(session: Session, proposal_id: UUID, *, reason: str) -> AgentRun:
    """Queue a kit job for the proposal's latest draft, superseding any job still queued. The caller commits, so a trigger lands
    in the transaction of the draft it follows. ValueError: no completed draft, or not a standard proposal."""
    from app.services import engine_pricing
    from app.services.document_profiles import parse_draft

    if reason not in REASONS:
        raise ValueError(f"unknown layout reason {reason!r}")
    latest = pws._latest_writer_run(session, proposal_id)
    if latest is None or latest.status in ("running", "failed"):
        raise ValueError(NO_DRAFT)
    raw = json.loads(latest.output_json)
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError(NO_DRAFT)
    if proposal.membership_id is not None:
        raise ValueError("Generated layout is unavailable for private drafts")
    if not engine_pricing.standard_template(session, proposal, parse_draft(raw)):
        raise ValueError(NOT_STANDARD)
    for queued in session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal_id, AgentRun.agent_name == AGENT_NAME,
                                                      AgentRun.status == "queued")).all():
        queued.status = "superseded"
        session.add(queued)
    run = AgentRun(proposal_id=proposal_id, agent_name=AGENT_NAME, status="queued", output_json="{}",
                   model_used="hermes/layout-editor",
                   input_json=canonical({"reason": reason, "base_run_id": str(latest.id), "draft_hash": draft_hash(raw, _offer_row_id(proposal))}))
    session.add(run)
    session.flush()
    run.completed_at = None  # the column's insert default is "now"; a queued job has not completed
    session.add(run)
    session.flush()
    return run


def try_enqueue(session: Session, proposal_id: UUID, *, reason: str) -> AgentRun | None:
    """The trigger sites' helper. The kit is optional and these sites run inside the panel-settle and answers-pass transactions,
    so nothing here may abort them: a proposal that cannot take a kit (Gov, no draft) is answered with None at INFO, any other
    failure with None at WARNING. The enqueue runs in a savepoint, so a failure leaves no half-flushed row in the transaction."""
    if reason not in REASONS:
        LOGGER.warning("no layout kit queued for %s: unknown reason %r", proposal_id, reason)
        return None
    try:
        with session.begin_nested():
            return enqueue_layout_kit(session, proposal_id, reason=reason)
    except ValueError as exc:
        LOGGER.info("no layout kit queued for %s (%s): %s", proposal_id, reason, exc)
    except Exception:
        LOGGER.warning("layout kit trigger failed for %s (%s); no kit queued", proposal_id, reason, exc_info=True)
    return None


# -- reading it back -----------------------------------------------------------------------------------------------------------

def _resolve(session: Session, proposal_id: UUID, draft_raw: dict) -> tuple[LayoutKit | None, KitState, AgentRun | None, AgentRun | None]:
    """(kit, state, the run the state came from, the newest run). Ready-first: the newest completed run bound to this very draft
    wins whatever was queued or failed after it. A kit is bound to the draft's hash and to the Upwork-safe flag it was accepted
    under (F8): acceptance stores masked text when the flag is on, so a kit accepted under the other flag is stale."""
    if not draft_raw:
        return None, "absent", None, None
    runs = _runs(session, proposal_id)
    newest = runs[0] if runs else None
    proposal = session.get(Proposal, proposal_id)
    expected = draft_hash(draft_raw, _offer_row_id(proposal))
    upwork_safe = bool(proposal.upwork_safe) if proposal is not None else False
    for run in runs:
        output = _output(run)
        if (run.status == "completed" and output.get("draft_hash") == expected
                and bool(output.get("upwork_safe", False)) == upwork_safe):
            try:
                kit = LayoutKit.model_validate(output["kit"])
            except (KeyError, ValueError):
                continue
            # A kit stored before the vendor check may still name Hoyack in another workspace's document.
            client = session.get(Client, proposal.client_id) if proposal is not None and proposal.client_id else None
            source = "\n".join([*_cells(draft_raw), (client.company_name or "") if client else "", (proposal.title or "") if proposal else ""])
            with identity_scope(identity_for(session, proposal=proposal)):
                return own_vendor_only(kit, source), "ready", run, newest
    if newest is None:
        return None, "absent", None, None
    state: KitState = "running" if newest.status in ("queued", "running") else "failed" if newest.status == "failed" else "stale"
    return None, state, newest, newest


def latest_kit(session: Session, proposal_id: UUID, draft_raw: dict) -> tuple[LayoutKit | None, KitState]:
    kit, state, _, _ = _resolve(session, proposal_id, draft_raw)
    return kit, state


def kit_status(session: Session, proposal_id: UUID) -> dict:
    latest = pws._latest_writer_run(session, proposal_id)
    draft_raw = json.loads(latest.output_json) if latest is not None else {}
    kit, state, source, newest = _resolve(session, proposal_id, draft_raw)
    counts = ({"candidates": len(kit.candidates), "tightened": len(kit.tightened), "fillers": len(kit.fillers),
               "pull_lines": len(kit.pull_lines)} if kit else {"candidates": 0, "tightened": 0, "fillers": 0, "pull_lines": 0})
    return {"state": state, "run_id": str(source.id) if source else None,
            "prepared_at": source.completed_at.isoformat() if source is not None and source.completed_at else None,
            "counts": counts, "declined": _output(source).get("declined", []) if source else [],
            "error": newest.error_message if newest is not None and newest.status == "failed" else None}


# -- the prompt ----------------------------------------------------------------------------------------------------------------

def offered_kinds(exclude: frozenset[str] = frozenset()) -> list[dict]:
    """Renderable section-fitting kinds, with the contract for every authored row."""
    offered = []
    for kind in registry.REGISTRY.values():
        if not kind.renderer or not kind.fits_sections or kind.key in chart_data.ENGINE_KINDS or kind.key in exclude:
            continue
        entry = {"key": kind.key, "label": kind.label, "fits_sections": list(kind.fits_sections),
                 "needs_rows": not registry.computes_own_data(kind)}
        if entry["needs_rows"]:
            entry.update(row_fields=registry.row_fields(kind),
                         rows={"min": kind.min_rows, "max": kind.data_schema.model_json_schema()["properties"]["rows"].get("maxItems")},
                         min_text=kind.min_text, claim=kind.claim)
        if kind.key == "kpi_before_after":
            entry["candidate_fields"] = {"assumption": "required, one sentence restating the draft"}
        offered.append(entry)
    return offered


def excluded_kinds(basis: Literal["engine", "model"], schedule, *, glance: bool) -> frozenset[str]:
    from app.services import charts as chart_service

    drawn = {k for k in chart_service.kinds_for(basis, schedule) if k in chart_data.SCHEDULE_KINDS} if schedule is not None else set()
    hidden = {"pricing_bar", "investment"} if schedule is not None and schedule.prices_hidden else set()  # they draw amounts
    return (frozenset(chart_data.ENGINE_KINDS) | drawn | ({"hours"} if "phases" in drawn else frozenset())
            | ({"investment"} if glance else set()) | hidden)


KIT_ROWS_SENTENCE = "source_quotes is a field of the candidate, not of a row; rows use exactly the listed field names."
KIT_QUOTES_SENTENCE = ("source_quotes may come from any section of the draft. Every word of every cell must appear in one of the quotes "
                       "or in the candidate's section. You may shorten by dropping words. Never add a word, reorder words into a new claim, or swap a "
                       "word for a synonym: 'not included' stays 'not included', never 'excluded'. A quote never spans two bullets.")
KIT_CONDITIONS_SENTENCE = ("When shortening, preserve the complete approval or conditional clause verbatim, including its actor, "
                           "date, polarity and qualifiers such as before, after, when, if, unless, only and until. Never turn a "
                           "conditional action into an unconditional commitment. If a row cannot retain these conditions, "
                           "use another supported candidate rather than drop them.")
KIT_COVERAGE_SENTENCE = ("Graph-first coverage: consider every supplied section for the listed kinds whose fits_sections include it. "
                        "Nominate supported chart or table candidates, including supported alternatives when available, before "
                        "considering pull lines. Every nomination must meet the listed row count, density and quoted backing. "
                        "The app chooses what fits the page; do not omit a supported candidate because a pull line is easier, "
                        "and never invent facts to fill a section.")
KIT_ASSUMPTION_SENTENCE = "assumption restates a draft sentence about what the targets depend on"
KIT_KPI_SENTENCE = ("When kpi_before_after is listed, search across all sections for at least two quoted current/target pairs "
                   "for the same measures and matching units. If those pairs and a draft sentence about the targets' dependencies "
                   "are present, nominate kpi_before_after in one of its fits_sections, with source_quotes for each current "
                   "figure, each target figure and the assumption. Current and target may be stated in separate sentences or "
                   "sections. Preserve target qualifiers and dependencies in the assumption; targets are not achieved results "
                   "or guarantees. If the required pairs or assumption are missing, omit this kind rather than invent values "
                   "or infer a target from another measure.")
PROPOSED_MAX_ITEMS, PROPOSED_MAX_BYTES = 20, 8192


def vendor_sentence() -> str | None:
    """Who the vendor is, for a workspace that is not Hoyack: the request must say it, or the model fills in a name of its
    own (a risk's owner). None for the Hoyack workspace, whose prompt stays as it was."""
    name = vendor_name()
    if name == SEED_VENDOR:
        return None
    who = "our team" if name == NEUTRAL_VENDOR else name
    return (f"The vendor that wrote this proposal is {who}. A risk the vendor owns has the owner {who}, or the role the draft "
            "names. Never name a vendor or company that the section texts do not name.")


def kit_prompt(section_texts: dict[str, str], kinds: list[dict], *, draft_hash: str) -> str:
    fillers = {key: {"heading": FILLER_HEADINGS[key], "row_fields": registry.row_fields(registry.REGISTRY[kind])}
               for key, kind in FILLER_ROW_KINDS.items()}
    fillers["risk_management"] = {"heading": FILLER_HEADINGS["risk_management"],
                                  "risk_fields": registry.row_fields(registry.REGISTRY["risk_register"]),
                                  "risks": {"min": chart_data.MIN_RISKS, "max": chart_data.MAX_RISKS}}
    return "\n".join([
        f"Set draft_hash to exactly {draft_hash} in your answer.",
        "You prepare the layout kit for this finished proposal draft. Use only the listed kinds and the section texts below.",
        *([vendor] if (vendor := vendor_sentence()) else []),
        KIT_COVERAGE_SENTENCE,
        "Chart and table candidates: name the section and a kind. Give rows only for kinds marked needs_rows true: between rows.min "
        "and rows.max of them, each with exactly the kind's row_fields; every row cell restates its source quotes or its section "
        "(a table prints without the proposed-approach label, so it never adds detail the draft does not state); replaces holds prose "
        "spans of that section quoted verbatim, or is empty. For kinds marked needs_rows false give no rows and no number in the title: "
        "the app computes them.",
        KIT_ROWS_SENTENCE, KIT_QUOTES_SENTENCE, KIT_CONDITIONS_SENTENCE,
        "kpi_before_after also takes assumption, a field of the candidate: " + KIT_ASSUMPTION_SENTENCE + ".",
        KIT_KPI_SENTENCE,
        "Tightened sections: for a prose section, one version at about 70 percent of its length that keeps every number, money amount, "
        "percent, date and name, with must_keep listing the sentences that must survive verbatim. The text shown is the section's prose.",
        "Fillers: at most two filler sections, key one of engagement_cadence, risk_management, phase_gates, 120 to 220 words each. "
        "engagement_cadence and phase_gates rows use exactly the row_fields listed under Filler fields; "
        f"risk_management carries {chart_data.MIN_RISKS} to {chart_data.MAX_RISKS} risks with the listed risk_fields, likelihood and impact "
        "rated Low, Medium or High and never a numeric score. Write no label line; the app prints it.",
        "Pull lines: optional fallbacks, at most one per section and at most 18 words, unattributed, about that section's point, "
        "never a quotation of a person. They do not replace supported graph nominations; the app decides whether a fallback may print.",
        "Use only facts in the draft for prices, hours, dates and commitments.",
        "Kinds:", json.dumps(kinds, ensure_ascii=False),
        "Filler fields:", json.dumps(fillers, ensure_ascii=False),
        "Sections:", json.dumps(section_texts, ensure_ascii=False)])


# -- processing ----------------------------------------------------------------------------------------------------------------

def lease_key(proposal_id: UUID) -> str:
    return f"layout:{proposal_id}"


def _settle_interrupted(engine) -> None:
    """A job left running by a dead worker (its lease expired) fails as interrupted; a job whose worker still holds the lease is left alone."""
    with Session(engine) as s:
        found = [(r.id, r.proposal_id) for r in s.exec(select(AgentRun).where(AgentRun.agent_name == AGENT_NAME,
                                                                               AgentRun.status == "running")).all()]
    for job_id, proposal_id in found:
        owner, key = str(uuid4()), lease_key(proposal_id)
        if not store.acquire(engine, key, owner, 30):
            continue
        try:
            with Session(engine) as s:
                run = s.get(AgentRun, job_id)
                if run is not None and run.status == "running":
                    run.status, run.error_message, run.completed_at = "failed", INTERRUPTED, _now()
                    s.add(run)
                    s.commit()
        finally:
            store.release(engine, key, owner)


def process_layout_jobs(engine) -> int:
    """Run the oldest queued kit job that may run, and answer how many it took off the queue (0 or 1). Kits run on their own
    thread (run_layout_worker), serial across proposals, so a kit no longer waits for other proposals' panels (spec B2). A job
    whose own proposal has a review or owner-answer pass in progress stays queued for a later call (service.review_in_progress),
    and the review worker does not start a panel or pass on a proposal while its kit runs: one proposal never has two of these
    at once."""
    _settle_interrupted(engine)
    with Session(engine) as s:
        jobs = [(r.id, r.proposal_id) for r in s.exec(select(AgentRun).where(AgentRun.agent_name == AGENT_NAME, AgentRun.status == "queued")
                                                      .order_by(AgentRun.created_at)).all()]
    for job_id, proposal_id in jobs:
        if _process(engine, job_id, proposal_id):
            return 1
    return 0


def kit_running_proposals(session) -> set:
    """The proposals whose layout kit is running now."""
    return set(session.exec(select(AgentRun.proposal_id).where(AgentRun.agent_name == AGENT_NAME,
                                                                AgentRun.status == "running")).all())


def run_layout_worker(engine, stop_event, *, poll_seconds: float = 2) -> None:
    """The layout-worker thread: one kit at a time, oldest first, until stopped. A kit call is budgeted at up to 1500 s."""
    while not stop_event.is_set():
        took = 0
        try:
            took = process_layout_jobs(engine)
        except Exception:
            # DB outage or incomplete startup migration: queued kits remain durable.
            LOGGER.exception("Layout worker iteration failed; queued kits retained")
        if not took:
            stop_event.wait(poll_seconds)


def _process(engine, job_id: UUID, proposal_id: UUID) -> bool:
    from app.services import runtime_resolver

    with runtime_resolver.bind_proposal(proposal_id):  # its owner's Hermes runtime (staging 04)
        return _process_bound(engine, job_id, proposal_id)


def _process_bound(engine, job_id: UUID, proposal_id: UUID) -> bool:
    with Session(engine) as s:
        run = s.get(AgentRun, job_id)
        if run is None or run.status != "queued":
            return False
        if service.review_in_progress(s, proposal_id):
            LOGGER.info("layout job %s waits: the proposal's review is in progress", job_id)
            return False
    key, owner = lease_key(proposal_id), str(uuid4())
    if not store.acquire(engine, key, owner, LEASE_SECONDS):
        return False
    stop, lease_lost = threading.Event(), threading.Event()

    def heartbeat() -> None:
        while not stop.wait(15):
            try:
                if not store.renew(engine, key, owner, LEASE_SECONDS):
                    lease_lost.set()
                    return
            except Exception:
                lease_lost.set()
                return

    threading.Thread(target=heartbeat, daemon=True, name="layout-heartbeat").start()
    try:
        # The kit splits each section's prose from its signature block: the proposal's identity knows which blocks those are.
        with bound_for_proposal(engine, proposal_id):
            return _run_job(engine, job_id, lease_lost)
    finally:
        stop.set()
        store.release(engine, key, owner)


def _finish(engine, job_id: UUID, status: str, *, output: dict | None = None, error: str | None = None, model_used: str | None = None) -> None:
    with Session(engine) as s:
        run = s.get(AgentRun, job_id)
        if run is None:  # F10: the proposal was deleted during the kit call and its runs went with it; nothing is left to settle
            LOGGER.info("layout job %s no longer exists (its proposal was deleted); %s result dropped", job_id, status)
            return
        run.status, run.completed_at, run.error_message = status, _now(), error
        if output is not None:
            run.output_json = canonical(output)
        if model_used:
            run.model_used = model_used
        if status in ("completed", "failed"):
            run.tokens_used = llm_ledger.total_tokens(agent_run_id=job_id)[0]
        s.add(run)
        s.commit()


def _section_texts(draft) -> dict[str, str]:
    """The six sections as the editor reads them: prose only (ruling P72: template blocks are never shown), the scope bullets one
    per line, Pricing as bound."""
    texts = {heading: in_export_voice(split_prose_template(getattr(draft, key) or "")[0]) for heading, key in SECTION_KEYS.items()}
    texts[SCOPE_HEADING] = "\n".join(in_export_voice(item) for item in draft.scope_limitations)
    texts[PRICING_HEADING] = in_export_voice(draft.pricing or "")
    return texts


def _run_job(engine, job_id: UUID, lease_lost: threading.Event) -> bool:
    """One job; True when it left the queue (completed, failed or superseded), False when it was left queued."""
    from app.services import document_service as docs
    from app.services import engagement_binding, engine_pricing
    from app.services.document_profiles import parse_draft

    with Session(engine, expire_on_commit=False) as s:
        run = s.get(AgentRun, job_id)
        if service.review_in_progress(s, run.proposal_id):  # a panel may have started since the batch was chosen
            return False
        proposal_id = run.proposal_id
        base_run_id = json.loads(run.input_json or "{}").get("base_run_id")
        run.status = "running"
        s.add(run)
        s.commit()
        latest = pws._latest_writer_run(s, proposal_id)
        if latest is None or str(latest.id) != base_run_id:
            run.status, run.completed_at = "superseded", _now()
            s.add(run)
            s.commit()
            return True
        try:
            raw = json.loads(latest.output_json)
            proposal = s.get(Proposal, proposal_id)
            expected = draft_hash(raw, _offer_row_id(proposal))
            client = s.get(Client, proposal.client_id) if proposal.client_id else None
            qa = writer_qa_records(s, proposal_id, latest)  # a source-backed draft's snapshot, not meeting_notes
            pricing = newest_price(s, proposal_id)
            upwork_safe = bool(proposal.upwork_safe)
            # The draft as the review packet binds it, and the Markdown the reviewers (and the export) read: the provenance corpus.
            draft = engagement_binding.bind(s, proposal, engine_pricing.bind_standard(s, proposal, parse_draft(raw)), charts=False)
            corpus = docs._render_markdown(proposal, client, qa, pricing, draft, Path(tempfile.gettempdir()),
                                           prepared_at=latest.created_at, glance_always=True)
            section_texts = _section_texts(draft)
            schedule = (draft.engagement or {}).get("schedule")
            exclude = excluded_kinds(schedule.basis if schedule is not None else "model", schedule,
                                     glance=docs.glance_wanted(proposal, draft))
            request = pws._writer_request_from_run(pws._origin_writer_run(s, latest))
            config = pws._resolve_llm_config(request, role=ROLE, session=s)
        except Exception as exc:
            return _fail(engine, job_id, exc)
    kit, parse_declined, invalid = None, [], []
    try:
        pws._prepare_hermes(config)
        with llm_ledger.scope(caller=CALLER, proposal_id=proposal_id, agent_run_id=job_id):
            prompt = (kit_prompt(section_texts, offered_kinds(exclude), draft_hash=expected)
                      + "\nJSON schema:\n" + json.dumps(LayoutKit.model_json_schema()))
            raw_kit = hermes_client.chat_json_raw(str(config["hermes_profile"]), gov_writer_service.GOV_JSON_SYSTEM, prompt,
                                                  timeout=get_settings().hermes_timeout_seconds, reasoning_effort=EFFORT)
        kit, parse_declined, invalid = parse_kit(raw_kit, draft_hash=expected)
        accepted, declined = accept_kit(kit, raw, corpus, upwork_safe=upwork_safe)
        declined = parse_declined + declined
    except KitRejected as exc:
        if not lease_lost.is_set():
            _finish(engine, job_id, "failed", error=KIT_REJECTED, model_used=pws._llm_model_used(config),
                    output={"kit": None, "declined": [d.model_dump() for d in parse_declined + exc.declined], "draft_hash": expected,
                            "upwork_safe": upwork_safe, "proposed": _proposed(invalid, kit, None)})
        return True
    except Exception as exc:
        return _fail(engine, job_id, exc, lost=lease_lost)
    if lease_lost.is_set():
        return True  # nothing is saved: the next loop settles the run as interrupted
    _finish(engine, job_id, "completed", model_used=pws._llm_model_used(config),
            output={"kit": accepted.model_dump(mode="json"), "declined": [d.model_dump() for d in declined], "draft_hash": expected,
                    "upwork_safe": upwork_safe, "proposed": _proposed(invalid, kit, accepted)})
    return True


def _fail(engine, job_id: UUID, exc: Exception, *, lost: threading.Event | None = None) -> bool:
    if lost is None or not lost.is_set():
        _finish(engine, job_id, "failed", error=f"{type(exc).__name__}: {hermes_client.redact(str(exc))[:300]}")
    return True
