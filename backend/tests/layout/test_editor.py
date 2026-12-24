"""The layout_editor sidecar run (Task 10): one queued AgentRun per proposal, superseded by a newer one, processed in the
review worker's loop, read back by the export as the kit bound to the current draft. No model call here: the structured
call patches hermes_client.chat_json_raw and returns unvalidated JSON objects."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

import json
import threading
import typing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import AgentRun, Proposal
from app.models.adversarial import ReviewDispatch
from app.services import gov_writer_service, hermes_client, llm_ledger
from app.services import proposal_writer_service as pws
from app.services.adversarial.packet import canonical
from app.services.adversarial.worker import process_panel, run_worker
from app.services.layout import editor, registry
from tests.layout import row_fixtures
from app.services import identity as identity_service
from app.services.identity import ExportIdentity
from app.services.layout.kit import (
    ChartCandidate, FillerSection, LayoutKit, PullLine, RiskRow, draft_hash, own_vendor_only,
)
from tests.identity_fixtures import other_identity
from tests.test_adversarial import FakeTransport, base_raw, env, launch, reset, writer  # noqa: F401

SHORT = "Clear scope early makes every later decision easier."  # 8 words: within the 18-word pull-line limit
LONG = " ".join(["word"] * 25)                                   # 25 words: over it, so acceptance drops it


def jobs(engine, pid):
    with Session(engine) as s:
        return list(s.exec(select(AgentRun).where(AgentRun.proposal_id == pid, AgentRun.agent_name == editor.AGENT_NAME)
                           .order_by(AgentRun.created_at)).all())


def completed_job(engine, pid, kit: LayoutKit, *, declined=()):
    """A finished job row as process_layout_jobs writes it."""
    with Session(engine) as s:
        run = AgentRun(proposal_id=pid, agent_name=editor.AGENT_NAME, status="completed", model_used="hermes/layout-editor",
                       input_json=canonical({"reason": "on_demand"}),
                       output_json=canonical({"kit": kit.model_dump(mode="json"), "declined": list(declined),
                                              "draft_hash": kit.draft_hash}))
        s.add(run)
        s.commit()
        return run.id


def settle_dispatch(engine, pid):
    """The fixture's fresh draft still has its automatic review dispatch queued, which already counts as in progress."""
    with Session(engine) as s:
        dispatch = s.get(ReviewDispatch, pws._latest_writer_run(s, pid).id)
        dispatch.status = "disabled"
        s.add(dispatch)
        s.commit()


def test_enqueue_supersedes_queued_job(env):
    engine, pid = env
    with Session(engine) as s:
        base_id = pws._latest_writer_run(s, pid).id
        first_id = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        second_id = editor.enqueue_layout_kit(s, pid, reason="owner_edit").id
        s.commit()
    first_row, second_row = jobs(engine, pid)
    assert (first_row.id, first_row.status) == (first_id, "superseded")
    assert (second_row.id, second_row.status, second_row.agent_name) == (second_id, "queued", "layout_editor")
    assert json.loads(second_row.input_json) == {"reason": "owner_edit", "base_run_id": str(base_id),
                                                 "draft_hash": draft_hash(base_raw(env))}
    assert second_row.completed_at is None
    with Session(engine) as s:
        running = s.get(AgentRun, second_id)
        running.status = "running"  # a job the worker holds is never superseded; the new one queues behind it
        s.add(running)
        editor.enqueue_layout_kit(s, pid, reason="on_demand")
        s.commit()
        assert pws._latest_writer_run(s, pid).id == base_id  # a sidecar run is never the draft
    assert [j.status for j in jobs(engine, pid)] == ["superseded", "running", "queued"]


def test_latest_kit_stale_hash_is_ignored(env):
    engine, pid = env
    raw = base_raw(env)
    current = LayoutKit(draft_hash=draft_hash(raw), pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)])
    with Session(engine) as s:
        assert editor.latest_kit(s, pid, raw) == (None, "absent")
    stale_id = completed_job(engine, pid, current.model_copy(update={"draft_hash": "0" * 64}))
    with Session(engine) as s:
        assert editor.latest_kit(s, pid, raw) == (None, "stale")
        status = editor.kit_status(s, pid)
        assert status["state"] == "stale" and status["run_id"] == str(stale_id)
    completed_job(engine, pid, current)
    with Session(engine) as s:
        assert editor.latest_kit(s, pid, raw) == (current, "ready")
        # The draft the owner then edits is another draft: the stored kit is ignored entirely, never half-applied.
        edited = {**raw, "issues_you_face": "Owner edit."}
        assert editor.latest_kit(s, pid, edited) == (None, "stale")
        # A job queued after that reads as running for the draft it will serve; the current draft keeps its ready kit.
        editor.enqueue_layout_kit(s, pid, reason="on_demand")
        s.commit()
        assert editor.latest_kit(s, pid, edited) == (None, "running")
        assert editor.latest_kit(s, pid, raw) == (current, "ready")


def test_kit_status_shape(env):
    engine, pid = env
    raw = base_raw(env)
    empty = {"candidates": 0, "tightened": 0, "fillers": 0, "pull_lines": 0}
    with Session(engine) as s:
        assert editor.kit_status(s, pid) == {"state": "absent", "run_id": None, "prepared_at": None, "counts": empty,
                                             "declined": [], "error": None}
    kit = LayoutKit(draft_hash=draft_hash(raw), candidates=[ChartCandidate(section="Pricing", kind="phases")],
                    pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)])
    dropped = {"item": "pull line Issues You Face", "reason": "25 words; a pull line has at most 18"}   # Task 8's Declined wording
    run_id = completed_job(engine, pid, kit, declined=[dropped])
    with Session(engine) as s:
        status = editor.kit_status(s, pid)
    assert set(status) == {"state", "run_id", "prepared_at", "counts", "declined", "error"}
    assert status["state"] == "ready" and status["run_id"] == str(run_id) and status["prepared_at"]
    assert status["counts"] == {"candidates": 1, "tightened": 0, "fillers": 0, "pull_lines": 1}
    assert status["declined"] == [dropped] and status["error"] is None


def scripted_call(kit, seen: list):
    """hermes_client.chat_json_raw's seam: records (profile, system, user, options, ledger caller) and answers the kit as raw JSON."""
    answer = kit if isinstance(kit, dict) else kit.model_dump(mode="json")

    def call(profile, system, user, **options):
        seen.append((profile, system, user, options, llm_ledger.current().caller))
        return answer
    return call


def test_process_job_stores_accepted_kit_and_declined(env, monkeypatch):
    engine, pid = env
    settle_dispatch(engine, pid)  # P39: no kit job runs while the review is in progress
    raw = base_raw(env)
    answered = LayoutKit(draft_hash="whatever-the-model-echoed",
                         candidates=[ChartCandidate(section="Pricing", kind="phases")],
                         pull_lines=[PullLine(section="Overview & Objectives", text=SHORT),
                                     PullLine(section="Issues You Face", text=LONG)])
    seen = []
    monkeypatch.setattr(hermes_client, "chat_json_raw", scripted_call(answered, seen))
    with Session(engine) as s:
        job_id = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        s.commit()
    assert editor.process_layout_jobs(engine) == 1
    ((profile, system, prompt, options, caller),) = seen
    assert profile == "layout-editor" and caller == "layout.kit" and system == gov_writer_service.GOV_JSON_SYSTEM
    assert options == {"timeout": get_settings().hermes_timeout_seconds, "reasoning_effort": "high"}
    assert json.loads(prompt.rsplit("\nJSON schema:\n", 1)[1])["title"] == "LayoutKit"
    for heading in ("Overview & Objectives", "Issues You Face", "Solutions That Define Success",
                    "Scope Limitations (Phase 1)", "Pricing", "Executive Summary"):
        assert heading in prompt, heading
    assert raw["issues_you_face"] in prompt and "18 words" in prompt and "70" in prompt and draft_hash(raw) in prompt
    assert "phases" in prompt and "engagement_cadence" in prompt
    with Session(engine) as s:
        run = s.get(AgentRun, job_id)
        assert (run.status, run.model_used) == ("completed", "hermes/layout-editor") and run.completed_at
        output = json.loads(run.output_json)
        assert output["draft_hash"] == draft_hash(raw)  # bound by the app from the stored draft, never by the model
        assert [c["kind"] for c in output["kit"]["candidates"]] == ["phases"]
        assert [p["text"] for p in output["kit"]["pull_lines"]] == [SHORT]
        assert len(output["declined"]) == 1
        kit, state = editor.latest_kit(s, pid, raw)
        assert state == "ready" and kit.pull_lines == [PullLine(section="Overview & Objectives", text=SHORT)]
        assert pws._latest_writer_run(s, pid).agent_name == "proposal_writer"  # the sidecar never becomes the draft
    assert editor.process_layout_jobs(engine) == 0

    # A kit with nothing usable is stored failed with its declined list (P41); the earlier kit still serves the same draft.
    nothing_usable = answered.model_copy(update={"candidates": [],
                                                 "pull_lines": [PullLine(section="Issues You Face", text=LONG)]})
    monkeypatch.setattr(hermes_client, "chat_json_raw", scripted_call(nothing_usable, seen))
    with Session(engine) as s:
        again_id = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        s.commit()
    assert editor.process_layout_jobs(engine) == 1
    with Session(engine) as s:
        failed = s.get(AgentRun, again_id)
        assert failed.status == "failed" and failed.error_message == editor.KIT_REJECTED
        assert len(json.loads(failed.output_json)["declined"]) == 1
        assert editor.latest_kit(s, pid, raw)[1] == "ready"
        status = editor.kit_status(s, pid)
        assert status["state"] == "ready" and status["run_id"] == str(job_id) and status["error"] == editor.KIT_REJECTED
    # P41: when the rejected run is the state source for the STORED draft (the owner edits the draft; the kit job for the new draft
    # is rejected), kit_status reports it failed with the declined reasons, not [].
    with Session(engine) as s:
        edited = pws.update_latest_proposal_draft(s, pid, pws.ProposalDraftUpdate(issues_you_face="Owner edit."))
        edited_raw = json.loads(edited.output_json)
        assert editor.latest_kit(s, pid, edited_raw) == (None, "running")
    assert editor.process_layout_jobs(engine) == 1
    with Session(engine) as s:
        rejected = jobs(engine, pid)[-1]
        assert rejected.status == "failed" and json.loads(rejected.input_json)["base_run_id"] == str(edited.id)
        status = editor.kit_status(s, pid)
    assert status["state"] == "failed" and status["run_id"] == str(rejected.id)
    assert status["error"] == editor.KIT_REJECTED and status["counts"] == {"candidates": 0, "tightened": 0, "fillers": 0, "pull_lines": 0}
    assert status["declined"] == json.loads(rejected.output_json)["declined"] != []
    assert "Issues You Face" in status["declined"][0]["item"] and status["declined"][0]["reason"]


def test_try_enqueue_failure_never_aborts_the_panel_settle(env, monkeypatch):
    """P88: the kit trigger runs inside the panel-settle transaction; an unexpected failure in it is logged and swallowed, the panel
    still settles and commits, and no half-flushed layout_editor run is left."""
    from app.models.adversarial import ReviewPanel
    engine, pid = env
    panel = launch(env)

    def boom(session, proposal_id, *, reason):
        session.add(AgentRun(proposal_id=proposal_id, agent_name=editor.AGENT_NAME, status="queued"))
        session.flush()  # a half-flushed row the savepoint must take back
        raise RuntimeError("boom")

    monkeypatch.setattr(editor, "enqueue_layout_kit", boom)
    process_panel(engine, panel, FakeTransport, writer([]))
    with Session(engine) as s:
        assert s.get(ReviewPanel, panel).status in ("completed", "failed", "cancelled")
    assert jobs(engine, pid) == []
    with Session(engine) as s:
        assert editor.try_enqueue(s, pid, reason="bogus") is None
        assert editor.try_enqueue(s, pid, reason="on_demand") is None
        s.commit()
    assert jobs(engine, pid) == []


def test_kit_prompt_omits_template_blocks_and_keeps_prose():
    """P72/P89: the editor is shown a section's prose only: the signature block and the chart marker lines are template."""
    from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE as EXECUTIVE_SIGNATURE_BLOCK
    from app.services.layout.kit import SECTION_KEYS
    from app.services.layout.overrides import split_prose_template

    body = f"Prose that stays.\n\n<!-- chart:phases -->\n\nMore prose.\n\n{EXECUTIVE_SIGNATURE_BLOCK}\n\n---"
    draft = type("D", (), {**{key: body for key in SECTION_KEYS.values()}, "scope_limitations": ["One."], "pricing": "P."})()
    prompt = editor.kit_prompt(editor._section_texts(draft), editor.offered_kinds(), draft_hash="h")
    assert "Prose that stays." in prompt and "More prose." in prompt
    assert "<!-- chart:" not in prompt and "---" not in prompt
    for line in split_prose_template(body)[1].splitlines():
        if line.strip():
            assert line.strip() not in prompt
    assert "at most two filler sections" in prompt


def test_layout_jobs_wait_while_a_panel_is_active(env, monkeypatch):
    """A kit never starts while its own proposal's review is in progress: the queued job waits (stays queued, is not failed)
    while the proposal's panel is active, and runs once the panel has settled."""
    engine, pid = env
    seen = []
    monkeypatch.setattr(hermes_client, "chat_json_raw", scripted_call(
        LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)]), seen))
    with Session(engine) as s:
        job_id = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        s.commit()
    panel = launch(env)                                   # a queued panel on the latest draft: the review is in progress
    assert editor.process_layout_jobs(engine) == 0 and seen == []
    with Session(engine) as s:
        assert s.get(AgentRun, job_id).status == "queued"   # left for the next loop iteration, never failed or superseded
    process_panel(engine, panel, FakeTransport, writer([]))   # the panel settles (finish() queues the review_terminal job behind ours)
    assert editor.process_layout_jobs(engine) >= 1 and len(seen) >= 1
    with Session(engine) as s:
        assert s.get(AgentRun, job_id).status in ("completed", "superseded")   # ours ran, or the newer review_terminal job replaced it


def test_review_terminal_enqueues_kit(env, monkeypatch):
    """finish() queues the kit in the transaction that settles the panel, for the draft that is final afterwards (here
    the master revision); the layout-worker thread then runs layout jobs (spec B2: no longer the review loop)."""
    engine, pid = env
    FakeTransport.behavior = "negative"
    panel = launch(env)
    process_panel(engine, panel, FakeTransport, writer([("executive_summary", "Proposed approach with buyer acceptance.")]))
    with Session(engine) as s:
        latest = pws._latest_writer_run(s, pid)
        assert json.loads(latest.input_json).get("master_revision_of")
        latest_id = latest.id
    (job,) = jobs(engine, pid)
    assert job.status == "queued"
    assert json.loads(job.input_json)["reason"] == "review_terminal"
    assert json.loads(job.input_json)["base_run_id"] == str(latest_id)

    stop, calls = threading.Event(), []

    def fake_process(engine_):
        calls.append(engine_)
        stop.set()
        return 0

    monkeypatch.setattr(editor, "process_layout_jobs", fake_process)
    editor.run_layout_worker(engine, stop, poll_seconds=0)
    assert calls == [engine]
    from app.services.adversarial import worker as review_worker
    review_stop = threading.Event()
    monkeypatch.setattr(review_worker, "process_passes", lambda *a, **k: review_stop.set())  # one full iteration
    run_worker(engine, review_stop, transport_factory=FakeTransport, poll_seconds=0)
    assert calls == [engine]   # the review loop runs no kit


def test_owner_edit_enqueues_kit(env):
    engine, pid = env
    with Session(engine) as s:
        edited = pws.update_latest_proposal_draft(s, pid, pws.ProposalDraftUpdate(issues_you_face="Owner edit."))
        (job,) = jobs(engine, pid)
        assert job.status == "queued"
        assert json.loads(job.input_json) == {"reason": "owner_edit", "base_run_id": str(edited.id),
                                              "draft_hash": draft_hash(json.loads(edited.output_json))}
        again = pws.update_latest_proposal_draft(s, pid, pws.ProposalDraftUpdate(issues_you_face="Second edit."))
        again_id = again.id
    first, second = jobs(engine, pid)
    assert first.status == "superseded" and second.status == "queued"
    assert json.loads(second.input_json)["base_run_id"] == str(again_id)


# --- final fix wave (F2, F8, F10) ----------------------------------------------------------------------------------------------

def second_proposal(engine, pid):
    """Proposal B: a copy of the fixture's proposal and its latest draft, its automatic review dispatch settled (no review in progress)."""
    from app.models import Proposal
    with Session(engine) as s:
        a = s.get(Proposal, pid)
        b = Proposal(client_id=a.client_id, title="Acme second pilot", msa_template="none")
        s.add(b)
        s.flush()
        latest = pws._latest_writer_run(s, pid)
        s.add(AgentRun(proposal_id=b.id, agent_name="proposal_writer", output_json=latest.output_json, input_json="{}",
                       model_used="test-writer"))
        s.commit()
        b_id = b.id
    settle_dispatch(engine, b_id)
    return b_id


def test_one_kit_job_per_call_and_other_panels_do_not_hold_a_kit(env, monkeypatch):
    """Two queued kits for proposals A and B; a review panel on A starts during A's kit call. Each call takes one job off the
    queue. Kits run on their own thread now (spec B2), so B's kit runs while A's panel is active: only a proposal's own review
    holds its kit. A queued kit on A waits for A's panel."""
    from app.models.adversarial import ReviewPanel
    from app.services.adversarial import service as review_service
    engine, pid = env
    settle_dispatch(engine, pid)
    other = second_proposal(engine, pid)
    seen, started = [], []
    answer = LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)])

    def call_json(profile, system, user, **options):
        seen.append(user)
        if not started:
            started.append(launch(env))   # a review on proposal A starts while kit A runs: B has no review of its own
        return answer.model_dump(mode="json")

    monkeypatch.setattr(hermes_client, "chat_json_raw", call_json)
    with Session(engine) as s:
        first = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        second = editor.enqueue_layout_kit(s, other, reason="on_demand").id
        s.commit()
    assert editor.process_layout_jobs(engine) == 1 and len(seen) == 1
    with Session(engine) as s:
        assert s.get(AgentRun, first).status == "completed" and s.get(AgentRun, second).status == "queued"
        assert s.get(ReviewPanel, started[0]).status in review_service.ACTIVE
        third = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        s.commit()
    assert editor.process_layout_jobs(engine) == 1 and len(seen) == 2   # B's kit runs beside A's panel
    with Session(engine) as s:
        assert s.get(AgentRun, second).status == "completed"
    assert editor.process_layout_jobs(engine) == 0 and len(seen) == 2   # A's own panel holds A's kit
    with Session(engine) as s:
        assert s.get(AgentRun, third).status == "queued"


def test_upwork_safe_toggle_makes_the_kit_stale(env, monkeypatch):
    """F8: a kit is bound to the Upwork-safe flag it was accepted under. Masked text from an Upwork-safe kit must never print in a
    direct-client PDF, so turning the flag off (or on) after the kit leaves it stale until it is prepared again."""
    from app.models import Proposal
    engine, pid = env
    settle_dispatch(engine, pid)
    raw = base_raw(env)
    monkeypatch.setattr(hermes_client, "chat_json_raw", scripted_call(
        LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)]), []))

    def set_flag(value):
        with Session(engine) as s:
            proposal = s.get(Proposal, pid)
            proposal.upwork_safe = value
            s.add(proposal)
            s.commit()

    for accepted_under in (True, False):
        with Session(engine) as s:   # each direction starts with no kit (a kit of the same draft and flag would serve again)
            for run in jobs(engine, pid):
                s.delete(s.get(AgentRun, run.id))
            s.commit()
        set_flag(accepted_under)
        with Session(engine) as s:
            job_id = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
            s.commit()
        assert editor.process_layout_jobs(engine) == 1
        with Session(engine) as s:
            assert json.loads(s.get(AgentRun, job_id).output_json)["upwork_safe"] is accepted_under
            assert editor.latest_kit(s, pid, raw)[1] == "ready"
        set_flag(not accepted_under)
        with Session(engine) as s:
            assert editor.latest_kit(s, pid, raw) == (None, "stale")
            assert editor.kit_status(s, pid)["state"] == "stale"


def test_finish_settles_quietly_when_the_proposal_was_deleted(env, monkeypatch, caplog):
    """F10: the owner deletes the proposal while its kit call runs; the job row cascades away and the job ends without an exception."""
    from app.models import Proposal
    engine, pid = env
    settle_dispatch(engine, pid)

    def call_json(profile, system, user, **options):
        with Session(engine) as s:
            s.delete(s.get(Proposal, pid))
            s.commit()
        return LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)]).model_dump(mode="json")

    monkeypatch.setattr(hermes_client, "chat_json_raw", call_json)
    with Session(engine) as s:
        editor.enqueue_layout_kit(s, pid, reason="on_demand")
        s.commit()
    with caplog.at_level("INFO", logger=editor.LOGGER.name):
        assert editor.process_layout_jobs(engine) == 1
    assert jobs(engine, pid) == [] and "no longer exists" in caplog.text


# --- rc.3 §3.1 P1, P5: the row contract the prompt names, generated from the registry --------------------------------------

MIN_ROWS = {"phase_gate": 3, "scope_table": 3, "capability_map": 8, "current_future": 4, "cadence": 3, "risk_register": 5,
            "risk_heatmap": 5, "commitments": 2, "phase_gates": 2, "kpi_before_after": 2}
OFFERED = ["phases", "milestone", "phase_gate", "scope_table", "capability_map", "current_future", "cadence", "risk_heatmap",
           "risk_register", "pricing_bar", "investment", "kpi_before_after", "hours", "commitments", "phase_gates"]


def _row_model(kind):
    return typing.get_args(kind.data_schema.model_fields["rows"].annotation)[0]


def test_offered_kinds_carry_the_row_contract():
    offered = {entry["key"]: entry for entry in editor.offered_kinds()}
    assert list(offered) == OFFERED
    for key, entry in offered.items():
        kind = registry.REGISTRY[key]
        assert "data_source" not in entry and entry["needs_rows"] is (not registry.computes_own_data(kind))
        if not entry["needs_rows"]:
            assert set(entry) == {"key", "label", "fits_sections", "needs_rows"}
            continue
        model = _row_model(kind)
        assert set(entry["row_fields"]) == set(model.model_fields)
        assert {n for n, f in entry["row_fields"].items() if f["required"]} == {n for n, f in model.model_fields.items() if f.is_required()}
        assert entry["rows"]["min"] == kind.min_rows == MIN_ROWS[key]
        assert (entry["min_text"], entry["claim"]) == (kind.min_text, kind.claim)
    assert set(MIN_ROWS) == {k for k, e in offered.items() if e["needs_rows"]}
    assert {k: offered[k]["rows"]["max"] for k in MIN_ROWS} == {
        "phase_gate": 6, "scope_table": 12, "capability_map": 12, "current_future": 12, "cadence": 6, "risk_register": 12,
        "risk_heatmap": 9, "commitments": 6, "phase_gates": 6, "kpi_before_after": 3}
    assert offered["phase_gate"]["row_fields"] == {"phase": {"type": "string", "required": True},
                                                   "exit_criteria": {"type": "list of strings", "required": True},
                                                   "weeks": {"type": "integer", "required": False},
                                                   "gate": {"type": "string", "required": False}}
    assert offered["risk_register"]["row_fields"]["likelihood"] == {"type": "string", "required": True, "enum": ["Low", "Medium", "High"]}
    assert offered["phase_gates"]["row_fields"]["exit_criteria"] == {"type": "list of strings or string", "required": True}
    assert offered["kpi_before_after"]["row_fields"]["current"] == {"type": "number", "required": True}
    assert offered["kpi_before_after"]["candidate_fields"] == {"assumption": "required, one sentence restating the draft"}
    assert [k for k, e in offered.items() if "candidate_fields" in e] == ["kpi_before_after"]


def test_offered_kinds_never_offer_engine_kinds_and_honour_exclude():
    keys = {entry["key"] for entry in editor.offered_kinds()}
    assert not keys & {"timeline", "cone", "heatmap"}
    assert {entry["key"] for entry in editor.offered_kinds(exclude=frozenset({"phases", "hours"}))} == keys - {"phases", "hours"}


def test_excluded_kinds_follow_the_bound_schedule():
    from app.schemas.payment_terms import PaymentTerms
    from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate
    from app.services import engagement

    two = PricingCostModel(billing_rate=150, recommended_weekly_hours=15, weekly_burn=2250, timeline_weeks=4, total_hours=60, total_budget=9000,
                           milestones=[PricingMilestoneEstimate(milestone=m, scope="s", hours=30, estimate=4500) for m in ("Build", "Launch")])
    one = two.model_copy(update={"milestones": two.milestones[:1], "total_hours": 30, "total_budget": 4500, "timeline_weeks": 2})
    engine_kinds = {"heatmap", "timeline", "cone"}
    assert editor.excluded_kinds("model", engagement.from_pricing_model(two, None), glance=False) == engine_kinds | {"phases", "hours"}
    deposit = PaymentTerms(type="deposit_monthly", advance_percent=20)   # two invoices: kinds_for adds investment
    assert editor.excluded_kinds("model", engagement.from_pricing_model(two, deposit), glance=False) == engine_kinds | {"phases", "hours", "investment"}
    assert editor.excluded_kinds("model", engagement.from_pricing_model(one, None), glance=True) == engine_kinds | {"investment"}
    assert editor.excluded_kinds("model", None, glance=False) == engine_kinds


def test_kit_prompt_names_every_row_field_and_the_risk_count():
    kinds = editor.offered_kinds()
    prompt = editor.kit_prompt({"Pricing": "P."}, kinds, draft_hash="h")
    for entry in kinds:
        for name in entry.get("row_fields", {}):
            assert f'"{name}"' in prompt, (entry["key"], name)
    fillers = json.loads(prompt.split("\nFiller fields:\n", 1)[1].split("\n", 1)[0])
    assert fillers["engagement_cadence"]["row_fields"] == registry.row_fields(registry.REGISTRY["cadence"])
    assert fillers["phase_gates"]["row_fields"] == registry.row_fields(registry.REGISTRY["phase_gates"])
    assert fillers["risk_management"]["risk_fields"] == registry.row_fields(registry.REGISTRY["risk_register"])
    assert fillers["risk_management"]["risks"] == {"min": 5, "max": 9}
    assert "5 to 9 risks" in prompt and "at most two filler sections" in prompt
    for sentence in (editor.KIT_ROWS_SENTENCE, editor.KIT_QUOTES_SENTENCE, editor.KIT_ASSUMPTION_SENTENCE):
        assert sentence in prompt
    assert "from that section in source_quotes" not in prompt and '"data_source"' not in prompt


@pytest.mark.parametrize("key", sorted(MIN_ROWS))
def test_dense_rows_from_the_advertised_fields_validate(key):
    kind = registry.REGISTRY[key]
    rows = row_fixtures.dense_rows(kind)
    assert len(rows) >= kind.min_rows and all(set(row) <= set(registry.row_fields(kind)) for row in rows)
    payload = {"rows": rows, **({"assumption": "The targets assume eight weeks of pilot use."} if key == "kpi_before_after" else {})}
    assert kind.min_density(kind.data_schema.model_validate(payload))


# --- rc.3 §3.1 P7, P8; §3.12: raw intake, the proposed store, the offer-bound hash, the regeneration trigger -----------------

def test_draft_hash_without_offer_is_unchanged():
    raw = {"overview_objectives": "Acme needs a controlled intake pilot.", "pricing": "100 hours at $150/hour, total $15,000.",
           "scope_limitations": ["Buyer supplies mailbox access."]}
    assert draft_hash(raw) == "c12a868206a4d6e32730412d474b1337a325e79ecc95546caa5203492f428c20"   # the da8fa99 hash
    assert draft_hash(raw, None) == draft_hash(raw)
    assert draft_hash(raw, "R1@30") == "d506b31f987c96bdf0b76fd5277774aa5f0ba13e24ce98a3e54e621ca4a438ed"
    assert draft_hash(raw, "R2@30") != draft_hash(raw, "R1@30")


def test_an_engine_offer_binds_the_kit(env):
    engine, pid = env
    raw = base_raw(env)
    plain = LayoutKit(draft_hash=draft_hash(raw), pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)])
    completed_job(engine, pid, plain)
    with Session(engine) as s:
        assert editor.latest_kit(s, pid, raw) == (plain, "ready")
        proposal = s.get(Proposal, pid)
        proposal.engine_offer_json = json.dumps({"run_id": "r", "row_id": "R1@30"})
        s.add(proposal)
        s.commit()
        assert editor.latest_kit(s, pid, raw) == (None, "stale")
        job = editor.enqueue_layout_kit(s, pid, reason="offer_changed")
        assert json.loads(job.input_json)["draft_hash"] == draft_hash(raw, "R1@30")
        s.commit()
    bound = plain.model_copy(update={"draft_hash": draft_hash(raw, "R1@30")})
    completed_job(engine, pid, bound)
    with Session(engine) as s:
        assert editor.latest_kit(s, pid, raw) == (bound, "ready")


def test_reasons_include_the_rc3_triggers():
    assert editor.REASONS == ("review_terminal", "owner_edit", "answers_pass", "section_regenerated", "on_demand",
                              "review_disabled", "offer_changed")


def test_parse_kit_declines_one_invalid_item_and_keeps_the_rest():
    raw = {"draft_hash": "model-echo",
           "candidates": [{"section": "Pricing", "kind": "pricing_bar"}, {"section": "Pricing"}],
           "tightened": "not a list",
           "fillers": [{"key": "risk_management", "heading": "How we manage risk", "text": "t", "risks": [{"risk": "r"}]}],
           "pull_lines": [{"section": "Overview & Objectives", "text": SHORT}]}
    kit, declined, invalid = editor.parse_kit(raw, draft_hash="h" * 64)
    assert kit.draft_hash == "h" * 64   # the app's binding, whatever the model echoed
    assert [c.kind for c in kit.candidates] == ["pricing_bar"] and kit.tightened == [] and kit.fillers == []
    assert [p.text for p in kit.pull_lines] == [SHORT]
    assert [(d.item, d.reason) for d in declined] == [
        ("candidates[1]", "candidates[1]: invalid: kind: Field required"),
        ("tightened", "tightened: invalid: not a list"),
        ("fillers[0]", "fillers[0]: invalid: risks.0.likelihood: Field required")]
    assert invalid == [{"section": "Pricing"}]


def test_proposed_store_is_capped():
    many = LayoutKit(draft_hash="h", candidates=[ChartCandidate(section="Pricing", kind=f"k{i}") for i in range(25)])
    assert len(editor._proposed([], many, None)) == editor.PROPOSED_MAX_ITEMS == 20
    big = [{"section": "x" * 5000}, {"section": "y" * 5000}]
    stored = editor._proposed(big, LayoutKit(draft_hash="h"), None)
    assert stored == [big[0]] and len(canonical(stored).encode()) <= editor.PROPOSED_MAX_BYTES


def test_malformed_candidate_keeps_the_rest_and_is_stored_as_proposed(env, monkeypatch):
    engine, pid = env
    settle_dispatch(engine, pid)
    answer = {"draft_hash": "x",
              "candidates": [{"section": "Pricing", "kind": "phases"}, {"section": "Pricing", "rows": "oops"},
                             {"section": "Issues You Face", "kind": "no_such_kind"}],
              "pull_lines": [{"section": "Overview & Objectives", "text": SHORT}]}
    monkeypatch.setattr(hermes_client, "chat_json_raw", scripted_call(answer, []))
    with Session(engine) as s:
        job_id = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        s.commit()
    assert editor.process_layout_jobs(engine) == 1
    with Session(engine) as s:
        run = s.get(AgentRun, job_id)
        output = json.loads(run.output_json)
    assert run.status == "completed" and [c["kind"] for c in output["kit"]["candidates"]] == ["phases"]
    assert [d["reason"] for d in output["declined"]] == ["candidates[1]: invalid: kind: Field required", "unknown chart kind"]
    assert output["proposed"] == [{"section": "Pricing", "rows": "oops"},
                                  {"section": "Issues You Face", "kind": "no_such_kind", "rows": None, "source_quotes": [],
                                   "replaces": [], "title": None, "assumption": None}]


def test_a_reply_that_is_not_an_object_fails_the_run(env, monkeypatch):
    engine, pid = env
    settle_dispatch(engine, pid)

    def refuse(profile, system, user, **options):
        raise hermes_client.HermesError("Hermes profile layout-editor returned no JSON object: the reply contains no JSON object")
    monkeypatch.setattr(hermes_client, "chat_json_raw", refuse)
    with Session(engine) as s:
        job_id = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        s.commit()
    assert editor.process_layout_jobs(engine) == 1
    with Session(engine) as s:
        run = s.get(AgentRun, job_id)
    assert run.status == "failed" and run.error_message.startswith("HermesError: Hermes profile layout-editor returned no JSON object")


TWO_MILESTONES = [dict(milestone="Build", scope="Controlled intake", tasks=[dict(task="Build", hours=50)], hours=50, estimate=7500),
                  dict(milestone="Launch", scope="Pilot launch", tasks=[dict(task="Launch", hours=50)], hours=50, estimate=7500)]


def test_run_job_offers_no_kind_the_bound_schedule_draws(env, monkeypatch):
    """P5: computed from draft.engagement["schedule"] (bound with charts=False), never passed by hand."""
    engine, pid = env
    raw = base_raw(env)
    raw["pricing_model"] = {**raw["pricing_model"], "milestones": TWO_MILESTONES, "recommended_weekly_hours": 15, "timeline_weeks": 7}
    with Session(engine) as s:
        s.add(AgentRun(proposal_id=pid, agent_name="proposal_writer", output_json=canonical(raw), input_json="{}", model_used="test-writer"))
        s.commit()
    settle_dispatch(engine, pid)
    seen = []
    monkeypatch.setattr(hermes_client, "chat_json_raw", scripted_call(
        LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)]), seen))
    with Session(engine) as s:
        editor.enqueue_layout_kit(s, pid, reason="on_demand")
        s.commit()
    assert editor.process_layout_jobs(engine) == 1
    ((_, _, prompt, _, _),) = seen
    offered = {k["key"] for k in json.loads(prompt.split("\nKinds:\n", 1)[1].split("\n", 1)[0])}
    assert "pricing_bar" in offered and not offered & {"phases", "hours", "investment", "timeline", "cone", "heatmap"}


def test_regenerate_section_enqueues_a_kit(env, monkeypatch):
    """§3.12: both regeneration paths (PWS:769 narrative, PWS:934 pricing) queue a kit for the draft they save."""
    engine, pid = env
    raw = {**base_raw(env), "issues_you_face": "Regenerated issues."}
    fake = SimpleNamespace(id=uuid4(), output_json=json.dumps(raw), status="completed", model_used="test-writer", input_json="{}")
    monkeypatch.setattr(pws, "run_proposal_writer", lambda session, proposal_id, request: fake)

    def no_model(*args, **kwargs):
        raise RuntimeError("no model in this test")
    monkeypatch.setattr(pws, "_run_pricing_modeler", no_model)   # the deterministic fallback prices it
    for section in ("issues_you_face", "pricing"):
        with Session(engine) as s:
            run_id = pws.regenerate_proposal_section(s, pid, pws.ProposalSectionRegenerateRequest(section_key=section)).id
        job = jobs(engine, pid)[-1]
        assert job.status == "queued"
        assert {k: json.loads(job.input_json)[k] for k in ("reason", "base_run_id")} == {"reason": "section_regenerated", "base_run_id": str(run_id)}


# A risk and a cadence filler exactly as the round-3/4 kits store them (agentrun 9d72bffc..., 0359979a..., read 2026-10-27): the
# risks carry only {risk, likelihood, impact, mitigation, owner}; filler rows carry the model's guessed keys (FillerSection.rows
# stays list[dict], so they load; acceptance clears them only for new kits).
STORED_RISK = {"risk": "Vendor capability or approval blocks required payment functionality.", "owner": "Hoyack, Saltmarsh and the vendor",
               "impact": "High", "likelihood": "Medium",
               "mitigation": "Obtain written capability and permission confirmation during intake; require an explicit decision on "
                             "unsupported requirements."}
STORED_CADENCE_ROW = {"focus": "Access, evidence dependencies, actions and decisions", "touchpoint": "Proposed weekly coordination review",
                      "participants": "Hoyack and credit-union participants confirmed at kickoff"}


def test_stored_risk_rows_load_under_forbid(env):
    """Review Focus 1: RiskRow forbids extra keys from rc.3 on; _resolve (editor.py:121-138) catches a ValidationError as a stale
    kit, so a stored risk with any other key would silently drop R0's nine ready kits. The live keys load and the kit stays ready."""
    engine, pid = env
    raw = base_raw(env)
    stored = {"draft_hash": draft_hash(raw), "candidates": [], "tightened": [], "pull_lines": [],
              "fillers": [{"key": "risk_management", "heading": "How we manage risk", "text": "risk " * 130, "rows": [],
                           "risks": [STORED_RISK] * 4},
                          {"key": "engagement_cadence", "heading": "How we run the engagement", "text": "cadence " * 130,
                           "rows": [STORED_CADENCE_ROW], "risks": []}]}
    with Session(engine) as s:
        s.add(AgentRun(proposal_id=pid, agent_name=editor.AGENT_NAME, status="completed", model_used="hermes/layout-editor",
                       input_json=canonical({"reason": "on_demand"}),
                       output_json=canonical({"kit": stored, "declined": [], "draft_hash": draft_hash(raw)})))
        s.commit()
    with Session(engine) as s:
        kit, state = editor.latest_kit(s, pid, raw)
    assert state == "ready"
    assert kit.fillers[0].risks[0].owner == "Hoyack, Saltmarsh and the vendor" and kit.fillers[1].rows == [STORED_CADENCE_ROW]


@pytest.mark.parametrize("short, expected", [(True, False), (False, True)])
def test_kit_offer_excludes_investment_only_when_the_glance_prints(env, monkeypatch, short, expected):
    engine, pid = env
    raw = {**base_raw(env), "short_bid": short}
    with Session(engine) as s:
        proposal = s.get(Proposal, pid)
        proposal.include_glance = True
        s.add(proposal)
        s.add(AgentRun(proposal_id=pid, agent_name="proposal_writer", output_json=canonical(raw), input_json="{}", model_used="test-writer"))
        s.commit()
    settle_dispatch(engine, pid)
    seen = []
    real = editor.excluded_kinds

    def excluded(basis, schedule, *, glance):
        seen.append(glance)
        return real(basis, schedule, glance=glance)

    monkeypatch.setattr(editor, "excluded_kinds", excluded)
    monkeypatch.setattr(hermes_client, "chat_json_raw", scripted_call(
        LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)]), []))
    with Session(engine) as s:
        editor.enqueue_layout_kit(s, pid, reason="on_demand")
        s.commit()
    assert editor.process_layout_jobs(engine) == 1
    assert seen == [expected]


def test_another_workspace_never_reads_hoyack_as_the_vendor(env, monkeypatch):
    """Live look 17-34: "Hoyack" owned four of five risks in another customer's PDF. The request names the workspace, and the
    name leaves both a kit the model answers and a kit stored before; the Hoyack workspace keeps its prompt and its kit."""
    engine, pid = env
    settle_dispatch(engine, pid)
    raw = base_raw(env)
    risk = {"likelihood": "Low", "impact": "High", "mitigation": "Hoyack checks the cables with the client first."}
    text = " ".join(["The team reviews each risk with the client every week and writes down what was decided."] * 8)
    answered = LayoutKit(draft_hash=draft_hash(raw), fillers=[FillerSection(
        key="risk_management", heading="How we manage risk", text=text,
        risks=[RiskRow(risk=f"Late delivery {word}", owner=owner, **risk) for word, owner in
               zip(("one", "two", "three", "four", "five"), ("Hoyack", "Hoyack LLC", "Client", None, "Hoyack"))])])
    completed_job(engine, pid, answered)
    with Session(engine) as s:
        assert editor.latest_kit(s, pid, raw) == (answered, "ready")  # the Hoyack workspace
    assert editor.vendor_sentence() is None

    other = ExportIdentity(other_identity(), None)
    monkeypatch.setattr(identity_service, "identity_for", lambda *a, **k: other)
    monkeypatch.setattr(editor, "identity_for", lambda *a, **k: other)
    name = "Northwind Consulting, LLC"

    def owners(kit):
        assert "hoyack" not in kit.model_dump_json().lower()
        return [r.owner for r in kit.fillers[0].risks]

    with Session(engine) as s:
        assert owners(editor.latest_kit(s, pid, raw)[0]) == [name, name, "Client", None, name]  # stored before the check
        # A proposal about Hoyack says the name itself: nothing is changed there.
        about = own_vendor_only(answered, "The work is for Hoyack.")
        assert about is answered
        editor.enqueue_layout_kit(s, pid, reason="on_demand")
        s.commit()
    seen = []
    monkeypatch.setattr(hermes_client, "chat_json_raw", scripted_call(answered, seen))
    assert editor.process_layout_jobs(engine) == 1
    assert f"The vendor that wrote this proposal is {name}." in seen[0][2] and "hoyack" not in seen[0][2].lower()
    stored = json.loads(jobs(engine, pid)[-1].output_json)["kit"]
    assert owners(LayoutKit.model_validate(stored)) == [name, name, "Client", None, name]
