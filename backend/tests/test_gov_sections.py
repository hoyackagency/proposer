"""Gov section definitions, the outline slot on the draft, the prompt builders and the per-section writer (Phase A:
outline, budgets, model-written ids; one outline call, then one call per section in parallel)."""
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from os.path import commonprefix
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.config import get_settings
from app.models import AgentRun, Campaign, Client
from app.schemas.gov import (
    GovDraftUpdate, GovNarrative, GovOutline, GovProposalDraft, GovSection, GovTable, OutlineDeliverable, OutlineMilestone,
    OutlineRole, OutlineWorkPackage, ReviewItem,
)
from app.schemas.proposal_writer import PricingCostModel, ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services import gov_writer_service as gov, hermes_client, llm_ledger, proposal_writer_service as pws
from app.services.document_profiles import (
    GOV_BY_ID, GOV_MODEL_SECTION_IDS, GOV_RULES, GOV_SECTIONS, TABLE_CELL_BUDGET_CHARS, parse_draft,
)
from app.services.gov_writer_service import outline_prompt, section_tail, shared_prefix, write_outline
from app.services.hermes_client import HermesError
from app.services.variants.registry import RetiredVariantError
from tests.test_gov import acme_narrative, acme_outline, generate, seed

# The inputs of the prompt builders and the section calls, in the shapes the writer passes them.
EVIDENCE = {
    "proposal": "Synthetic Acme RFP Response", "buyer": "Acme Manufacturing (synthetic)", "notes": "",
    "discovery": [{"source": "QA:1", "question": "Synthetic RFP", "answer": "Read PDF attachments from one shared mailbox."}],
    "bid_context": {"reference": "ACME-2026-017"}, "campaign_scope": [], "constraints": None, "target_budget": None,
    "engagement_kind": "implementation",
}
_PRICE_COLUMNS = list(GOV_BY_ID["price_cost"].columns)
PRICE = GovSection(
    id="price_cost", title=GOV_BY_ID["price_cost"].title, content="Pricing basis: fixed price. Total: $18,000.00.",
    table=GovTable(columns=_PRICE_COLUMNS, rows=[dict(zip(_PRICE_COLUMNS, ["P1", "Intake and review pilot", "1 milestone", "$18,000.00", "$18,000.00", "Fixed price", ""]))]),
)
OUTLINE = GovOutline(
    deliverables=[OutlineDeliverable(id="D1", name="Intake and review pilot", requirement_ids=["ACME-R1", "ACME-R2"], milestone="M1")],
    work_packages=[OutlineWorkPackage(name="Intake", summary="Read the shared mailbox into a review queue", requirement_ids=["ACME-R1"])],
    roles=[OutlineRole(role="Delivery lead", responsibility="Owns the schedule")],
    milestones=[OutlineMilestone(id="M1", name="Pilot accepted", timing="Week 6")],
    key_assumptions=["Acme provides mailbox access"],
)


def old_draft_json() -> str:
    """A stored Gov draft from before the outline slot existed: every field the draft had, none for the outline."""
    narrative = acme_narrative()
    draft = GovProposalDraft(
        sections=narrative.sections, assumptions=narrative.assumptions,
        commercial_variant="t_and_m", engagement_kind="implementation", cover={"title": "Synthetic Acme RFP Response"},
    )
    stored = json.loads(draft.model_dump_json())
    stored.pop("outline", None)
    return json.dumps(stored)


def test_the_models_schema_for_a_section_call_does_not_mention_the_outline():
    assert "outline" not in json.dumps(GovNarrative.model_json_schema())


def test_old_drafts_without_an_outline_still_parse_and_new_ones_keep_it():
    old = json.loads(old_draft_json())  # a stored draft from before: no "outline" key
    assert "outline" not in old
    assert parse_draft(old).outline is None
    draft = parse_draft({**old, "outline": GovOutline(deliverables=[OutlineDeliverable(id="D1", name="Pilot")], work_packages=[]).model_dump()})
    assert draft.outline.deliverables[0].id == "D1" and "outline" in json.loads(draft.model_dump_json())


def test_every_model_written_section_has_a_budget_and_the_rest_have_none():
    assert [s.id for s in GOV_SECTIONS if s.budget_chars] == list(GOV_MODEL_SECTION_IDS)
    assert GOV_BY_ID["technical_approach"].budget_chars == 9000 and GOV_BY_ID["price_cost"].budget_chars == 0


def test_the_agreed_budgets_are_in_place():
    assert {s.id: s.budget_chars for s in GOV_SECTIONS if s.budget_chars} == {
        "executive_summary": 3500, "requirements_understanding": 5000, "requirements_matrix": 1500, "technical_approach": 9000,
        "management_staffing": 5000, "schedule_deliverables": 3000, "quality_risk": 3500, "assumptions_exceptions": 4000,
    }
    assert TABLE_CELL_BUDGET_CHARS == 300


def test_a_stored_outline_round_trips_through_the_draft_json():
    outline = GovOutline(
        deliverables=[OutlineDeliverable(id="D1", name="Pilot", requirement_ids=["ACME-R1"], milestone="M1")],
        work_packages=[OutlineWorkPackage(name="Intake", summary="Read the mailbox", requirement_ids=["ACME-R1"])],
        roles=[OutlineRole(role="Delivery lead", responsibility="Owns the schedule")],
        milestones=[OutlineMilestone(id="M1", name="Pilot accepted", timing="Week 6")],
        key_assumptions=["Acme provides mailbox access"],
    )
    stored = json.loads(parse_draft({**json.loads(old_draft_json()), "outline": outline.model_dump()}).model_dump_json())
    assert parse_draft(stored).outline == outline


@pytest.mark.parametrize("model, valid", [
    (OutlineDeliverable, {"id": "D1", "name": "Pilot"}),
    (OutlineWorkPackage, {"name": "Intake", "summary": "Read the mailbox"}),
    (OutlineRole, {"role": "Delivery lead", "responsibility": "Owns the schedule"}),
    (OutlineMilestone, {"id": "M1", "name": "Pilot accepted"}),
    (GovOutline, {"deliverables": [], "work_packages": []}),
])
def test_every_outline_model_forbids_unknown_keys(model, valid):
    model.model_validate(valid)
    with pytest.raises(ValidationError):
        model.model_validate({**valid, "invented": "x"})


def test_all_section_prompts_share_one_prefix_and_differ_only_in_the_tail():
    prefix = shared_prefix(EVIDENCE, PRICE, OUTLINE)
    tails = {sid: section_tail(sid, None) for sid in GOV_MODEL_SECTION_IDS}
    assert all(t.startswith(f"\nSection: {sid}\nReturn only section {sid}.") for sid, t in tails.items())
    assert "Keep content within 9000 characters" in tails["technical_approach"]
    assert "Keep each table cell within 300 characters" in tails["requirements_matrix"] and "table cell" not in tails["executive_summary"]
    assert "Authoritative shared plan" in prefix and '"D1"' in prefix


def test_the_eight_section_prompts_agree_byte_for_byte_up_to_the_marker_line():
    prefix = shared_prefix(EVIDENCE, PRICE, OUTLINE)
    assert shared_prefix(EVIDENCE, PRICE, OUTLINE) == prefix  # the same inputs give the same bytes, so a prompt cache can reuse them
    prompts = {sid: prefix + section_tail(sid, None) for sid in GOV_MODEL_SECTION_IDS}
    assert len(prompts) == 8 and len(set(prompts.values())) == 8
    # Character by character the eight prompts part ways only after "Section: ": nothing per call sits inside the prefix.
    assert commonprefix(list(prompts.values())) == prefix + "\nSection: "
    assert not any(text in prefix for text in ("\nSection: ", "Return only section", "Operator instruction", "Keep content within"))


def test_the_shared_prefix_is_rules_definitions_plan_evidence_price_in_that_order_and_the_plan_is_optional():
    prefix = shared_prefix(EVIDENCE, PRICE, OUTLINE)
    plan = "\nAuthoritative shared plan (cite its ids and names):\n" + OUTLINE.model_dump_json()
    parts = [GOV_RULES + "\nSection definitions:\n", plan, "\nEvidence:\n" + json.dumps(EVIDENCE),
             "\nAuthoritative price section (do not repeat amounts elsewhere):\n" + PRICE.model_dump_json()]
    assert prefix.startswith(parts[0]) and prefix.endswith(parts[3])
    assert [prefix.index(p) for p in parts] == sorted(prefix.index(p) for p in parts)
    definitions = json.loads(prefix[len(parts[0]):prefix.index(plan)])
    assert [d["id"] for d in definitions] == [s.id for s in GOV_SECTIONS]
    assert all(set(d) == {"id", "title", "guidance", "columns"} for d in definitions)  # budgets are per call, so they live in the tail
    bare = shared_prefix(EVIDENCE, PRICE, None)
    assert "Authoritative shared plan" not in bare and bare == prefix.replace(plan, "")


def test_a_section_tail_ends_with_the_operator_instruction_only_when_one_is_given():
    plain = section_tail("technical_approach", None)
    assert "Operator instruction" not in plain and section_tail("technical_approach", "") == plain
    assert section_tail("technical_approach", "Stress the audit trail") == plain + " Operator instruction: Stress the audit trail"


@pytest.mark.parametrize("section_id", GOV_MODEL_SECTION_IDS)
def test_every_model_written_tail_carries_its_own_guidance_and_budget_and_the_cell_sentence_only_with_columns(section_id):
    definition = GOV_BY_ID[section_id]
    tail = section_tail(section_id, None)
    assert f"Preserve the supplied scope and pricing. {definition.guidance}" in tail
    assert f" Keep content within {definition.budget_chars} characters." in tail
    cell = f" Keep each table cell within {TABLE_CELL_BUDGET_CHARS} characters"
    assert (cell in tail) == bool(definition.columns)
    # Only the matrix has a Requirement column to copy; the other tables keep just the cell limit.
    copied = cell + "; the Requirement text is copied, not rewritten."
    assert (copied in tail) == (section_id == "requirements_matrix")
    assert (cell + "." in tail) == (bool(definition.columns) and section_id != "requirements_matrix")


def test_a_section_the_model_does_not_write_has_no_budget_sentence():
    # Reachable through a single-section write; "within 0 characters" would tell the model to write nothing.
    assert "Keep content within" not in section_tail("qualifications_past_performance", None)
    assert "Keep each table cell within 300 characters" in section_tail("qualifications_past_performance", None)
    assert "Keep content within" not in section_tail("appendices", None) and "table cell" not in section_tail("appendices", None)


def test_the_outline_prompt_asks_for_the_shared_plan_from_the_rules_evidence_and_price():
    prompt = outline_prompt(EVIDENCE, PRICE)
    ask = ("Write the shared plan for this proposal: deliverables with ids, work packages, proposed roles (never named people), "
           "milestones and key assumptions, consistent with the evidence and the price section.")
    assert prompt.startswith(GOV_RULES + "\n" + ask + "\n")
    assert "\nSection definitions:\n" in prompt and "\nEvidence:\n" + json.dumps(EVIDENCE) in prompt
    assert prompt.endswith("\nAuthoritative price section (do not repeat amounts elsewhere):\n" + PRICE.model_dump_json())
    assert "Return only section" not in prompt and "Authoritative shared plan" not in prompt


def test_the_outline_call_uses_the_gov_role_the_outline_caller_and_the_requested_effort(monkeypatch):
    seen = []
    monkeypatch.setattr(gov, "_call_json", lambda prompt, model, request, **kw: (seen.append((llm_ledger.current().caller, kw)), OUTLINE)[1])
    out = write_outline(EVIDENCE, PRICE, ProposalWriterRequest(), config={"hermes_profile": "gov-writer"}, reasoning_effort="high")
    assert out is OUTLINE and seen[0][0] == "gov.outline" and seen[0][1]["reasoning_effort"] == "high" and seen[0][1]["role"] == "gov"


def test_the_outline_call_sends_the_outline_prompt_for_the_outline_model_and_leaves_no_scope_behind(monkeypatch):
    seen = []
    monkeypatch.setattr(gov, "_call_json", lambda prompt, model, request, **kw: (seen.append((prompt, model, kw)), OUTLINE)[1])
    write_outline(EVIDENCE, PRICE, ProposalWriterRequest(), config={"hermes_profile": "gov-writer"}, reasoning_effort=None)
    [(prompt, model, kw)] = seen
    assert prompt == outline_prompt(EVIDENCE, PRICE) and model is GovOutline
    assert kw == {"role": "gov", "config": {"hermes_profile": "gov-writer"}, "reasoning_effort": None}
    assert llm_ledger.current().caller == llm_ledger.UNATTRIBUTED


def test_call_json_hands_the_requested_effort_to_the_gateway_call(monkeypatch):
    seen = []
    monkeypatch.setattr(pws, "_prepare_hermes", lambda config: None)
    monkeypatch.setattr(hermes_client, "chat_json", lambda profile, system, user, model_cls, **kw: (seen.append((profile, kw)), model_cls.model_construct())[1])
    call = dict(role="gov", config={"hermes_profile": "gov-writer"})
    gov._call_json("Plan.", GovOutline, ProposalWriterRequest(), reasoning_effort="high", **call)
    gov._call_json("Plan.", GovOutline, ProposalWriterRequest(), reasoning_effort=None, **call)
    gov._call_json("Plan.", GovOutline, ProposalWriterRequest(), **call)
    assert [profile for profile, _ in seen] == ["gov-writer"] * 3
    assert [kw["reasoning_effort"] for _, kw in seen] == ["high", None, None]


@dataclass(frozen=True)
class Seen:
    """One gov._call_json call fake_calls answered."""
    caller: str
    proposal_id: object
    agent_run_id: object
    thread: str
    section: str | None  # the "Section: <id>" marker of a section call; None for the outline call
    prompt: str
    model: type
    kw: dict
    prepare_count: int  # pws._prepare_hermes calls made before this call


class Calls(list):
    """The calls in call order, and the knobs a test turns before the write."""

    def __init__(self):
        super().__init__()
        self.prepared = []  # the configs pws._prepare_hermes ran with
        self.outline = OUTLINE  # the answer to the outline call
        self.replies = {}  # section id -> the GovNarrative to answer instead of that section of acme_narrative
        self.fail = {}  # "outline" or a section id -> exceptions to raise, one per call, before answering
        self.delay = {}  # section id -> seconds that call takes
        self.gate = None  # a threading.Barrier every section call waits at

    def sections(self):
        return [c.section for c in self]


@pytest.fixture
def fake_calls(monkeypatch):
    """gov._call_json answered by schema: GovOutline with OUTLINE, a section prompt with that one section of acme_narrative,
    keyed on the prompt's "Section: <id>" marker. Each call is recorded with the ledger attribution it ran under and its
    thread. Four workers and "high" effort, whatever the environment says."""
    calls = Calls()

    def fake(prompt, model, request, **kw):
        now = llm_ledger.current()
        section = re.findall(r"\nSection: (\S+)\n", prompt)[-1] if model is GovNarrative else None
        calls.append(Seen(now.caller, now.proposal_id, now.agent_run_id, threading.current_thread().name, section, prompt,
                          model, kw, len(calls.prepared)))
        if section and calls.gate:
            calls.gate.wait()
        time.sleep(calls.delay.get(section, 0))
        if calls.fail.get(section or "outline"):
            raise calls.fail[section or "outline"].pop(0)
        if model is GovOutline:
            return calls.outline
        return calls.replies[section].model_copy(deep=True) if section in calls.replies else acme_narrative(section_id=section)

    monkeypatch.setattr(get_settings(), "gov_section_workers", 4)
    monkeypatch.setattr(get_settings(), "gov_section_reasoning_effort", "high")
    monkeypatch.setattr(pws, "_prepare_hermes", calls.prepared.append)
    monkeypatch.setattr(gov, "_call_json", fake)
    return calls


@pytest.fixture
def session(monkeypatch):
    """A database session set up as tests/test_gov.py sets one up, but with the real _generate_narrative."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {"hermes_profile": "test-profile"})
    monkeypatch.setattr(pws, "_proposal_campaigns", lambda _: [])
    with Session(engine) as db:
        yield db


def _write(session, **kw):
    return gov._generate_narrative(EVIDENCE, PRICE, ProposalWriterRequest(), session=session, **kw)


def test_a_full_write_makes_one_outline_call_then_eight_section_calls_in_section_order(fake_calls, session, monkeypatch):
    resolved, resolve = [], pws._resolve_llm_config
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda request, **kw: (resolved.append(kw), resolve(request, **kw))[1])
    monkeypatch.setattr(get_settings(), "gov_section_reasoning_effort", "max")
    # A reply may carry an outline of its own (validation accepts the key); the outline call's is the one kept.
    fake_calls.replies["executive_summary"] = acme_narrative(section_id="executive_summary").model_copy(
        update={"outline": GovOutline(deliverables=[], work_packages=[])})
    narrative = _write(session)
    assert [c.caller for c in fake_calls] == ["gov.outline"] + ["gov.narrative"] * 8
    assert [s.id for s in narrative.sections] == list(GOV_MODEL_SECTION_IDS) and narrative.outline == OUTLINE
    assert fake_calls[0].prepare_count == 1 and len(fake_calls.prepared) == 1  # _prepare_hermes once per write, before the first call
    assert resolved == [{"role": "gov", "session": session}]  # the gov config is resolved once, in this thread,
    assert all(c.kw == {"role": "gov", "config": fake_calls.prepared[0], "reasoning_effort": "max"} for c in fake_calls)  # and handed to every call
    assert (fake_calls[0].model, fake_calls[0].prompt) == (GovOutline, outline_prompt(EVIDENCE, PRICE))
    prefix = shared_prefix(EVIDENCE, PRICE, OUTLINE)  # the outline is the shared plan of every section call
    assert sorted(c.prompt for c in fake_calls[1:]) == sorted(prefix + section_tail(sid, None) for sid in GOV_MODEL_SECTION_IDS)
    assert not any("Return all core sections" in c.prompt for c in fake_calls)
    assert narrative.assumptions == ["Buyer supplies access and test data"]  # all eight replies carry it; the merge keeps one
    fake_calls.clear()
    monkeypatch.setattr(get_settings(), "gov_section_reasoning_effort", "")
    _write(session)
    assert {c.kw["reasoning_effort"] for c in fake_calls} == {None}  # empty: each call takes the profile's own effort


def test_section_calls_carry_the_writes_attribution_from_worker_threads(fake_calls, session):
    fake_calls.gate = threading.Barrier(4, timeout=10)  # four section calls in flight at once, or the write fails
    proposal_id, run_id = uuid4(), uuid4()
    with llm_ledger.scope(proposal_id=proposal_id, agent_run_id=run_id):
        _write(session)
    assert {(c.proposal_id, c.agent_run_id) for c in fake_calls} == {(proposal_id, run_id)}
    assert [c.caller for c in fake_calls] == ["gov.outline"] + ["gov.narrative"] * 8
    workers = {c.thread for c in fake_calls[1:]}
    assert len(workers) == 4 and fake_calls[0].thread == threading.current_thread().name and fake_calls[0].thread not in workers
    assert llm_ledger.current() == llm_ledger.Attribution()  # no scope left behind in the calling thread


def test_one_worker_and_four_workers_produce_the_same_narrative(fake_calls, session, monkeypatch):
    def item(explanation):
        return ReviewItem(id="r1", kind="evidence", section_id="requirements_matrix", explanation=explanation)

    summary, matrix = acme_narrative(section_id="executive_summary"), acme_narrative(section_id="requirements_matrix")
    summary.review_items, summary.assumptions = [item("Confirm the 25-document test set")], ["Acme supplies test data"]
    matrix.review_items = [item("confirm the 25-document  test set"), item("Confirm the ACME-R4 export format")]
    matrix.assumptions = ["ACME supplies  test data"]
    fake_calls.replies.update(executive_summary=summary, requirements_matrix=matrix)
    fake_calls.delay["executive_summary"] = 0.2  # with four workers the first section finishes last
    narratives, threads = {}, {}
    for workers in (1, 4):
        monkeypatch.setattr(get_settings(), "gov_section_workers", workers)
        fake_calls.clear()
        # With four workers each section call waits until four are in flight at once, so the write itself proves the
        # four ran concurrently (a broken barrier fails the write).
        fake_calls.gate = threading.Barrier(4, timeout=10) if workers == 4 else None
        narratives[workers] = _write(session)
        threads[workers] = {c.thread for c in fake_calls[1:]}
    assert narratives[1] == narratives[4] and len(threads[1]) == 1 and len(threads[4]) == 4
    assert [s.id for s in narratives[4].sections] == list(GOV_MODEL_SECTION_IDS)
    assert [(r.id, r.explanation) for r in narratives[4].review_items] == [
        ("r1", "Confirm the 25-document test set"), ("requirements_matrix-r1", "Confirm the ACME-R4 export format")]
    assert narratives[4].assumptions == ["Acme supplies test data", "Buyer supplies access and test data"]


def test_cross_section_review_items_are_kept_and_duplicates_dropped(caplog):
    def part(section_id, *items, assumptions=(), extra=()):
        return GovNarrative(
            sections=[s for s in acme_narrative().sections if s.id in (section_id, *extra)],
            review_items=[ReviewItem(id=i, kind="evidence", section_id=s, explanation=text) for i, s, text in items],
            assumptions=list(assumptions),
        )

    parts = {  # in the order the calls finished, not in section order
        "management_staffing": part("management_staffing", ("r1", "management_staffing", "Confirm the reporting line")),
        "technical_approach": part("technical_approach", ("r1", "management_staffing", "Confirm the  DELIVERY lead"),
                                   ("r2", "pricing_volume", "Points at no Gov section"),
                                   assumptions=["Acme provides  mailbox access"], extra=["executive_summary"]),
        "executive_summary": part("executive_summary", ("r1", "management_staffing", "Confirm the delivery lead"),
                                  ("r1", "executive_summary", "Confirm the buyer objective"),
                                  assumptions=["Acme provides mailbox access", "Pilot only"]),
    }
    with caplog.at_level(logging.WARNING, logger="app.gov_writer"):
        merged = gov.merge_narratives(parts)
    assert [s.id for s in merged.sections] == ["executive_summary", "technical_approach", "management_staffing"]
    assert merged.sections[0] is parts["executive_summary"].sections[0]  # the requested section, not another call's copy
    assert [(r.id, r.section_id, r.explanation) for r in merged.review_items] == [
        ("r1", "management_staffing", "Confirm the delivery lead"),  # a cross-section finding is kept; its duplicate is not
        ("r1", "executive_summary", "Confirm the buyer objective"),
        ("management_staffing-r1", "management_staffing", "Confirm the reporting line"),  # same id, other finding: kept apart
    ]
    assert merged.assumptions == ["Acme provides mailbox access", "Pilot only"] and merged.outline is None
    dropped = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("technical_approach" in m and "executive_summary" in m for m in dropped)


def test_a_gateway_error_is_retried_once_and_a_timeout_fails_at_once_naming_the_section(fake_calls, session):
    fake_calls.fail["technical_approach"] = [HermesError("The gateway gave up on the run.", outcome="gateway_error")]
    assert [s.id for s in _write(session).sections] == list(GOV_MODEL_SECTION_IDS)
    assert len(fake_calls) == 9 + 1 and fake_calls.sections().count("technical_approach") == 2
    fake_calls.clear()
    fake_calls.fail["requirements_matrix"] = [HermesError("Hermes did not answer before the timeout.", outcome="timeout")]
    with pytest.raises(HermesError, match=r"^Section requirements_matrix: Hermes did not answer before the timeout\.$"):
        _write(session)
    assert fake_calls.sections().count("requirements_matrix") == 1  # its first run may still be alive on the gateway


@pytest.mark.parametrize("failures, attempts", [
    ([HermesError("The gateway gave up.", outcome="gateway_error"), HermesError("Gave up again.", outcome="gateway_error")], 2),
    ([HermesError("At the concurrency limit.", outcome="rate_limited"), HermesError("Hermes is unreachable.", outcome="unreachable")], 2),
    ([HermesError("No JSON object in the reply.", outcome="bad_shape")], 1),
    ([HermesError("Refused.", outcome="refused")], 1),
    ([HermesError("Some other failure.")], 1),
    ([ValueError("Not a gateway failure.")], 1),
])
def test_a_section_call_is_made_at_most_twice_and_again_only_after_a_retryable_outcome(fake_calls, session, failures, attempts):
    fake_calls.fail["quality_risk"] = list(failures)
    with pytest.raises(HermesError, match="^Section quality_risk: " + re.escape(str(failures[attempts - 1])) + "$"):
        _write(session)
    assert fake_calls.sections().count("quality_risk") == attempts


def test_the_outline_call_has_the_same_retry_policy_and_its_failure_fails_the_write_before_any_section(fake_calls, session):
    fake_calls.fail["outline"] = [HermesError("The gateway gave up.", outcome="gateway_error")]
    assert _write(session).outline == OUTLINE
    assert [c.caller for c in fake_calls] == ["gov.outline"] * 2 + ["gov.narrative"] * 8
    fake_calls.clear()
    fake_calls.fail["outline"] = [HermesError("The gateway gave up.", outcome="gateway_error"), HermesError("Hermes is unreachable.", outcome="unreachable")]
    with pytest.raises(HermesError, match=r"^Outline: Hermes is unreachable\.$"):
        _write(session)
    fake_calls.fail["outline"] = [HermesError("Hermes did not answer before the timeout.", outcome="timeout")]
    with pytest.raises(HermesError, match=r"^Outline: Hermes did not answer before the timeout\.$"):
        _write(session)
    assert [c.caller for c in fake_calls] == ["gov.outline"] * 3  # two, then one; no section was asked for


@pytest.mark.parametrize("reply", [acme_narrative(section_id="executive_summary"), GovNarrative(sections=[])],
                         ids=["another-section", "no-section"])
def test_a_reply_without_the_section_fails_naming_it(fake_calls, session, reply):
    fake_calls.replies["quality_risk"] = reply  # Review Focus 1: a reply that lacks the requested id, or is empty
    proposal = seed(session)
    with pytest.raises(HermesError, match=r"^Section quality_risk: the writer did not return the requested section$"):
        generate(session, proposal)
    assert fake_calls.sections().count("quality_risk") == 1  # the gateway answered: nothing to retry
    run = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).one()
    assert (run.status, run.output_json) == ("failed", "{}")  # nothing partial is saved
    assert run.error_message == "HermesError: Section quality_risk: the writer did not return the requested section"


def test_an_outline_naming_unknown_requirement_ids_still_writes_and_refresh_review_adds_coverage_items(session, fake_calls):
    fake_calls.outline = OUTLINE.model_copy(update={"deliverables": [
        OutlineDeliverable(id="D1", name="Intake and review pilot", requirement_ids=["ACME-R1", "ACME-R404"], milestone="M1")]})
    matrix = acme_narrative(section_id="requirements_matrix")
    matrix.sections[0].table.rows = matrix.sections[0].table.rows[:3]  # the matrix call answers ACME-R1 to R3 only
    fake_calls.replies["requirements_matrix"] = matrix
    run, draft = generate(session, seed(session))
    assert run.status == "needs_review" and draft.outline == fake_calls.outline  # stored as written: nothing checks its ids
    rows = next(s for s in draft.sections if s.id == "requirements_matrix").table.rows
    assert {r["Requirement ID"]: r["Coverage"] for r in rows} == {
        "ACME-R1": "addressed", "ACME-R2": "addressed", "ACME-R3": "addressed", "ACME-R4": "missing", "ACME-R5": "missing"}
    coverage = {r.id for r in draft.review_items if r.kind == "coverage"}
    assert coverage == {"check:req:ACME-R4", "check:req:ACME-R5"}


def test_regenerating_a_section_reuses_the_stored_outline_and_an_old_draft_gets_one(session, fake_calls):
    proposal = seed(session)
    _, draft = generate(session, proposal)
    assert draft.outline == OUTLINE  # the full write stores its outline on the draft
    fake_calls.clear()
    again = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(
        section_key="technical_approach", instruction="Stress the audit trail"))
    assert [(c.caller, c.section) for c in fake_calls] == [("gov.narrative", "technical_approach")]  # no new outline call
    plan = "\nAuthoritative shared plan (cite its ids and names):\n" + OUTLINE.model_dump_json()
    assert plan in fake_calls[0].prompt and fake_calls[0].prompt.endswith(section_tail("technical_approach", "Stress the audit trail"))
    assert parse_draft(json.loads(again.output_json)).outline == OUTLINE
    # A draft stored before the outline existed: the regeneration makes one first and the new run's draft keeps it.
    stored = json.loads(again.output_json)
    stored.pop("outline")
    again.output_json = json.dumps(stored)
    session.add(again)
    session.commit()
    fake_calls.clear()
    fake_calls.outline = OUTLINE.model_copy(update={"key_assumptions": ["Acme names an acceptance owner"]})
    newest = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="quality_risk"))
    assert [(c.caller, c.section) for c in fake_calls] == [("gov.outline", None), ("gov.narrative", "quality_risk")]
    assert parse_draft(json.loads(newest.output_json)).outline == fake_calls.outline


@pytest.mark.parametrize("section_id", ["quality_risk", "price_cost"])
def test_an_edit_saved_while_a_section_is_written_stays(session, fake_calls, monkeypatch, section_id):
    proposal = seed(session)
    _, draft = generate(session, proposal)
    step = "_price" if section_id == "price_cost" else "_generate_narrative"
    price = next(s for s in draft.sections if s.id == "price_cost")
    real = getattr(gov, step) if step != "_price" else lambda *a, **k: (
        price, draft.pricing_snapshot, draft.pricing_source, draft.commercial_variant)

    def slow(*args, **kwargs):
        edited = next(s for s in draft.sections if s.id == "technical_approach").model_copy(update={"content": "Typed meanwhile."})
        sections = [edited if s.id == edited.id else s for s in draft.sections]
        pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=sections))
        return real(*args, **kwargs)

    monkeypatch.setattr(gov, step, slow)
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key=section_id))
    kept = next(s for s in parse_draft(json.loads(run.output_json)).sections if s.id == "technical_approach")
    assert kept.content == "Typed meanwhile."


def test_a_single_section_write_with_a_stored_outline_is_one_call_the_shared_prefix_then_the_section_tail(fake_calls, session):
    narrative = _write(session, section_id="technical_approach", instruction="Stress the audit trail", outline=OUTLINE)
    [call] = fake_calls
    assert call.prompt == shared_prefix(EVIDENCE, PRICE, OUTLINE) + section_tail("technical_approach", "Stress the audit trail")
    # The scripted test gateway reads the section id from the marker line, and from this phrase as a fallback.
    assert call.prompt.split("Return only section ", 1)[1].split(".", 1)[0].strip() == "technical_approach"
    assert (call.caller, call.model, call.kw["role"]) == ("gov.narrative", GovNarrative, "gov") and "session" not in call.kw
    assert [s.id for s in narrative.sections] == ["technical_approach"] and narrative.outline == OUTLINE


def test_a_write_and_a_section_regeneration_each_preflight_the_gateway_once_through_the_real_call_json(session, monkeypatch):
    """Only the gateway's answer is faked: _call_json is the real one, so a preflight it ran per call would be counted."""
    preflights, sent = [], []
    monkeypatch.setattr(pws, "_prepare_hermes", preflights.append)

    def chat_json(profile, system, user, model_cls, **kw):
        sent.append((profile, model_cls))
        if model_cls is GovOutline:
            return acme_outline()
        return acme_narrative(section_id=re.findall(r"\nSection: (\S+)\n", user)[-1])

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    assert [s.id for s in _write(session).sections] == list(GOV_MODEL_SECTION_IDS)
    assert sent == [("gov-writer", GovOutline)] + [("gov-writer", GovNarrative)] * 8
    assert [c["hermes_profile"] for c in preflights] == ["gov-writer"]  # once for the write, never per call
    proposal = seed(session)
    generate(session, proposal)
    preflights.clear(), sent.clear()
    pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="technical_approach"))
    assert sent == [("gov-writer", GovNarrative)]  # the stored outline is reused
    assert [c["hermes_profile"] for c in preflights] == ["gov-writer"]


def test_a_section_failure_cancels_the_sections_not_yet_started(session, monkeypatch):
    """Four workers, eight sections: the first section fails at once while the other calls in flight hold until the pool
    has cancelled what was queued. Four workers can hold at most five sections by then (the failed one, and one each),
    so no section past the first five is ever asked for, and the write fails naming the section."""
    asked, release = [], threading.Event()
    real_shutdown = ThreadPoolExecutor.shutdown

    def shutdown(self, wait=True, *, cancel_futures=False):
        real_shutdown(self, wait=False, cancel_futures=cancel_futures)  # the queued sections are cancelled here
        release.set()  # only then do the calls in flight answer
        real_shutdown(self, wait=wait)

    def fake(prompt, model, request, **kw):
        if model is GovOutline:
            return OUTLINE
        section = re.findall(r"\nSection: (\S+)\n", prompt)[-1]
        asked.append(section)
        if section == GOV_MODEL_SECTION_IDS[0]:
            raise HermesError("Refused.", outcome="refused")
        release.wait(10)
        return acme_narrative(section_id=section)

    monkeypatch.setattr(ThreadPoolExecutor, "shutdown", shutdown)
    monkeypatch.setattr(get_settings(), "gov_section_workers", 4)
    monkeypatch.setattr(pws, "_prepare_hermes", lambda config: None)
    monkeypatch.setattr(gov, "_call_json", fake)
    with pytest.raises(HermesError, match=rf"^Section {GOV_MODEL_SECTION_IDS[0]}: Refused\.$"):
        _write(session)
    assert GOV_MODEL_SECTION_IDS[0] in asked and set(asked) <= set(GOV_MODEL_SECTION_IDS[:5])
    assert not set(GOV_MODEL_SECTION_IDS[5:]) & set(asked)  # cancelled before they started


def test_the_price_steps_keep_the_profiles_effort_whatever_the_section_setting(session, monkeypatch):
    """Spec D5.5: the section effort reaches the outline and section calls only; gov.cost runs at
    its profile's own effort (owner decision O3 asks whether gov.cost should change; until then this pins it)."""
    monkeypatch.setattr(get_settings(), "gov_section_reasoning_effort", "max")
    seen = []
    estimate = PricingCostModel.model_validate({"billing_rate": 150, "recommended_weekly_hours": 20,
                                                "milestones": [{"milestone": "M1", "scope": "All", "hours": 120, "estimate": 0}]})

    def fake(prompt, model, request, **kw):
        seen.append((llm_ledger.current().caller, kw.get("reasoning_effort")))
        if model is PricingCostModel:
            return estimate
        raise AssertionError(f"unexpected model {model}")

    monkeypatch.setattr(gov, "_call_json", fake)
    proposal = seed(session)
    client = session.get(Client, proposal.client_id)
    gov._price(session, proposal, client, [], [], None, ProposalWriterRequest(pricing_method="fixed_price"), {})
    subscription = Campaign(name="Synthetic subscription", variant="thunderstaff_subscription")
    with pytest.raises(RetiredVariantError):
        gov._price(session, proposal, client, [], [subscription], None, ProposalWriterRequest(), {})
    assert seen == [("gov.cost", "high")]


def test_each_outline_and_section_attempt_logs_its_section_attempt_outcome_and_seconds(fake_calls, session, caplog):
    """The eight section calls' ledger rows share one caller (gov.narrative) and carry no section: the backend log line
    of each attempt is what tells them apart."""
    fake_calls.fail["technical_approach"] = [HermesError("The gateway gave up.", outcome="gateway_error")]
    with caplog.at_level(logging.INFO, logger="app.gov_writer"):
        _write(session)
    lines = [r.getMessage() for r in caplog.records if r.name == "app.gov_writer" and r.levelno == logging.INFO]
    assert len(lines) == 1 + 8 + 1 and re.fullmatch(r"Outline: attempt 1 ok in \d+\.\d s", lines[0])
    assert any(re.fullmatch(r"Section technical_approach: attempt 1 gateway_error after \d+\.\d s", line) for line in lines)
    assert any(re.fullmatch(r"Section technical_approach: attempt 2 ok in \d+\.\d s", line) for line in lines)
    done = sorted(line.split(":")[0] for line in lines if line.startswith("Section ") and " ok in " in line)
    assert done == sorted(f"Section {sid}" for sid in GOV_MODEL_SECTION_IDS)


def test_a_draft_without_an_outline_is_stored_without_the_key_and_one_with_an_outline_keeps_it(session, fake_calls):
    """R10 (final review G3): the image before Phase A reads a Gov draft with a GovNarrative that forbids an `outline`
    key, even a null one. So a draft with no outline (written before Phase A, then edited) is stored without the key,
    and a rollback to that image only has to clean the drafts that really carry an outline."""
    proposal = seed(session)
    run, draft = generate(session, proposal)
    assert json.loads(run.output_json)["outline"] == json.loads(OUTLINE.model_dump_json())  # a new write stores its plan
    stored = json.loads(run.output_json)
    stored.pop("outline")  # as a draft from before Phase A
    run.output_json = json.dumps(stored)
    session.add(run)
    session.commit()
    edited = pws.update_latest_proposal_draft(session, proposal.id, GovDraftUpdate(template_key="gov", sections=draft.sections))
    assert "outline" not in json.loads(edited.output_json) and parse_draft(json.loads(edited.output_json)).outline is None
    old = parse_draft(json.loads(old_draft_json()))
    assert "outline" not in old.model_dump() and "outline" not in json.loads(old.model_dump_json())
