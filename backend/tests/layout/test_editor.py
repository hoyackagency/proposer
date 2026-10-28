"""The layout_editor sidecar run (Task 10): one queued AgentRun per proposal, superseded by a newer one, processed in the
review worker's loop, read back by the export as the kit bound to the current draft. No model call here: the structured
call is patched the way tests/test_adversarial.py patches gov_writer_service._call_json."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

import json
import threading
import typing

import pytest
from sqlmodel import Session, select

from app.models import AgentRun
from app.models.adversarial import ReviewDispatch
from app.services import gov_writer_service, llm_ledger
from app.services import proposal_writer_service as pws
from app.services.adversarial.packet import canonical
from app.services.adversarial.worker import process_panel, run_worker
from app.services.layout import editor, registry
from tests.layout import row_fixtures
from app.services.layout.kit import ChartCandidate, LayoutKit, PullLine, draft_hash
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


def scripted_call(kit: LayoutKit, seen: list):
    """gov_writer_service._call_json's seam, as tests/test_adversarial.py:241-263 patches it: records the prompt, the
    schema, the call options and the ledger caller in force, then answers the kit."""
    def call_json(prompt, schema, request, **options):
        seen.append((prompt, schema, options, llm_ledger.current().caller))
        return kit
    return call_json


def test_process_job_stores_accepted_kit_and_declined(env, monkeypatch):
    engine, pid = env
    settle_dispatch(engine, pid)  # P39: no kit job runs while the review is in progress
    raw = base_raw(env)
    answered = LayoutKit(draft_hash="whatever-the-model-echoed",
                         candidates=[ChartCandidate(section="Pricing", kind="phases")],
                         pull_lines=[PullLine(section="Overview & Objectives", text=SHORT),
                                     PullLine(section="Issues You Face", text=LONG)])
    seen = []
    monkeypatch.setattr(gov_writer_service, "_call_json", scripted_call(answered, seen))
    with Session(engine) as s:
        job_id = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        s.commit()
    assert editor.process_layout_jobs(engine) == 1
    ((prompt, schema, options, caller),) = seen
    assert schema is LayoutKit and caller == "layout.kit"
    assert options["role"] == "layout" and options["retries"] == 0 and options["reasoning_effort"] == "high"
    assert options["config"]["hermes_profile"] == "layout-editor"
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
    monkeypatch.setattr(gov_writer_service, "_call_json", scripted_call(nothing_usable, seen))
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
    from app.services.proposal_writer_service import EXECUTIVE_SIGNATURE_BLOCK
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
    """Spec §5.5: the layout editor never starts while a panel or answers pass is active. The worker loop is one thread, so a
    queued job waits (stays queued, is not failed) while any panel is active, and runs once the panel has settled."""
    engine, pid = env
    seen = []
    monkeypatch.setattr(gov_writer_service, "_call_json", scripted_call(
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
    the master revision); the worker loop then runs layout jobs after the answer passes, every iteration."""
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
    run_worker(engine, stop, transport_factory=FakeTransport, poll_seconds=0)
    assert calls == [engine]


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


def test_one_kit_job_per_call_so_a_new_panel_runs_first(env, monkeypatch):
    """F2 (design §5.5: a kit never starts while a panel or answers pass is active): two queued kits for proposals A and B; a review
    panel on A starts during A's kit call (the reviewer's probe). The call takes one job off the queue and returns, so B's kit does not
    start while that panel is active (B's own per-proposal check would not stop it), and the worker loop runs the panel first."""
    from app.models.adversarial import ReviewPanel
    from app.services.adversarial import service as review_service
    engine, pid = env
    settle_dispatch(engine, pid)
    other = second_proposal(engine, pid)
    seen, started = [], []
    answer = LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)])

    def call_json(prompt, schema, request, **options):
        seen.append(prompt)
        if not started:
            started.append(launch(env))   # a review on proposal A starts while kit A runs: B has no review of its own
        return answer

    monkeypatch.setattr(gov_writer_service, "_call_json", call_json)
    with Session(engine) as s:
        first = editor.enqueue_layout_kit(s, pid, reason="on_demand").id
        second = editor.enqueue_layout_kit(s, other, reason="on_demand").id
        s.commit()
    assert editor.process_layout_jobs(engine) == 1 and len(seen) == 1
    with Session(engine) as s:
        assert s.get(AgentRun, first).status == "completed" and s.get(AgentRun, second).status == "queued"
        assert s.get(ReviewPanel, started[0]).status in review_service.ACTIVE
    assert editor.process_layout_jobs(engine) == 0 and len(seen) == 1   # the panel is active: the second kit waits
    with Session(engine) as s:
        assert s.get(AgentRun, second).status == "queued"


def test_upwork_safe_toggle_makes_the_kit_stale(env, monkeypatch):
    """F8: a kit is bound to the Upwork-safe flag it was accepted under. Masked text from an Upwork-safe kit must never print in a
    direct-client PDF, so turning the flag off (or on) after the kit leaves it stale until it is prepared again."""
    from app.models import Proposal
    engine, pid = env
    settle_dispatch(engine, pid)
    raw = base_raw(env)
    monkeypatch.setattr(gov_writer_service, "_call_json", scripted_call(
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

    def call_json(prompt, schema, request, **options):
        with Session(engine) as s:
            s.delete(s.get(Proposal, pid))
            s.commit()
        return LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)])

    monkeypatch.setattr(gov_writer_service, "_call_json", call_json)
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
