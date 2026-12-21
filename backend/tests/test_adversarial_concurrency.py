"""Concurrent review panels (spec B2, Task 7): run_worker keeps up to pipeline_concurrency panels in flight, each reviewer
profile has that many lease slots, a quarantine on one slot stops every panel's use of the profile, and layout kits run
on their own thread instead of waiting behind panels.

Every wait is an Event or Barrier with a bounded timeout; the tests never sleep for correctness. The worker loops poll
with poll_seconds=0 and the main thread waits on a bounded deadline for the database to show the outcome."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

import json
import threading
import time

import pytest
from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import AgentRun, Proposal, QARecord
from app.models.adversarial import ReviewAttempt, ReviewJob, ReviewPanel, ReviewRound
from app.schemas.adversarial import PanelConfig, RevisionEdit
from app.services import hermes_client
from app.services import proposal_writer_service as pws
from app.services.adversarial import store
from app.services.adversarial import worker
from app.services.adversarial.packet import canonical
from app.services.adversarial.service import ACTIVE, TERMINAL
from app.services.adversarial.transport import UncertainExecution
from app.services.layout import editor
from app.services.layout.kit import LayoutKit, PullLine
from tests.layout.test_editor import SHORT, scripted_call, settle_dispatch
from tests.test_adversarial import CLEAN, FakeTransport, concern, env, launch, reset, writer  # noqa: F401

WAIT = 10.0      # the longest any test thread waits on an event
DEADLINE = 60.0  # the longest a test waits for the database to settle
PROFILE = "adversary-ceo-sol"
BASE = "profile:" + PROFILE


@pytest.fixture
def cap(monkeypatch):
    def set_cap(value):
        monkeypatch.setattr(get_settings(), "pipeline_concurrency", value)
    return set_cap


def add_proposal(engine, pid, title):
    """Another proposal with the fixture proposal's discovery record and latest draft (its review dispatch stays queued)."""
    with Session(engine) as s:
        a = s.get(Proposal, pid)
        b = Proposal(client_id=a.client_id, title=title, msa_template="none")
        s.add(b)
        s.flush()
        for record in s.exec(select(QARecord).where(QARecord.proposal_id == pid)).all():
            s.add(QARecord(proposal_id=b.id, section=record.section, question_key=record.question_key,
                           question=record.question, answer=record.answer))
        latest = pws._latest_writer_run(s, pid)
        s.add(AgentRun(proposal_id=b.id, agent_name="proposal_writer", output_json=latest.output_json, input_json="{}",
                       model_used="test-writer"))
        s.commit()
        return b.id


def panels_for(env, count):
    """`count` proposals (the fixture's and copies), each with a launched panel, oldest first: [(proposal_id, panel_id)]."""
    engine, pid = env
    out = [(pid, launch(env))]
    for n in range(1, count):
        other = add_proposal(engine, pid, f"Acme pilot {n}")
        out.append((other, launch((engine, other))))
    return out


def statuses(engine, panel_ids):
    with Session(engine) as s:
        return [s.get(ReviewPanel, p).status for p in panel_ids]


def wait_for(condition, what):
    """Wait on the database (bounded): the worker threads do the work, the main thread only reads."""
    deadline = time.monotonic() + DEADLINE
    pause = threading.Event()
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        pause.wait(0.02)


def run_workers(engine, done, what, *, loops=1, layout=False, **kwargs):
    """Start `loops` run_worker threads (and the layout worker when asked), wait for `done`, stop and join them."""
    stop = threading.Event()
    kwargs = dict(dict(transport_factory=FakeTransport, poll_seconds=0), **kwargs)
    threads = [threading.Thread(target=worker.run_worker, args=(engine, stop), kwargs=kwargs, daemon=True,
                                name=f"test-review-loop-{n}") for n in range(loops)]
    if layout:
        threads.append(threading.Thread(target=editor.run_layout_worker, args=(engine, stop), kwargs={"poll_seconds": 0},
                                        daemon=True, name="test-layout-loop"))
    for thread in threads:
        thread.start()
    try:
        wait_for(done, what)
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=WAIT)
    assert not any(t.is_alive() for t in threads), "a worker loop did not stop"


class Probe:
    """Shared state the per-panel transports report into."""

    def __init__(self, need=0):
        self.lock = threading.Lock()
        self.need = need                  # panels that must be inside a review call at once
        self.all_in = threading.Event()
        self.timed_out = False
        self.inside = {}                  # panel id -> reviewer calls now in flight
        self.peak = 0                     # most panels with a call in flight at once
        self.first_entry = []             # panel ids in the order their first review call started
        self.calls = []                   # (panel id, profile)
        self.factories = 0

    def enter(self, panel):
        with self.lock:
            self.inside[panel] = self.inside.get(panel, 0) + 1
            if panel not in self.first_entry:
                self.first_entry.append(panel)
            self.peak = max(self.peak, sum(1 for n in self.inside.values() if n))
            if self.need and len(self.first_entry) >= self.need:
                self.all_in.set()

    def leave(self, panel):
        with self.lock:
            self.inside[panel] -= 1

    def wait_all_in(self):
        if self.need and not self.all_in.wait(WAIT):
            with self.lock:
                self.timed_out = True
            self.all_in.set()  # fail fast: the rest of the calls stop waiting


def transport(probe, *, review=None, negative=False):
    """A transport factory: one instance per panel (process_panel builds one), answering CLEAN, or REVISE from the
    CFO seat when `negative`. Concurrent calls on one profile are allowed (FakeTransport asserts they never happen)."""

    class Concurrent(FakeTransport):
        def __init__(self, cfg):
            super().__init__(cfg)
            with probe.lock:
                probe.factories += 1

        def review(self, r, packet, attempt_id, attestation):
            panel = packet["panel_run_id"]
            probe.enter(panel)
            try:
                with probe.lock:
                    probe.calls.append((panel, r.profile))
                probe.wait_all_in()
                if review is not None:
                    review(r, packet)
                result = dict(CLEAN)
                if negative and r.profile == "adversary-cfo-astra":
                    result = dict(CLEAN, verdict="REVISE", findings=[concern(packet)])
                return canonical(result), r.expected_model, {"total_tokens": 100}, {"packet_sha256": packet["packet_sha256"]}
            finally:
                probe.leave(panel)

    return Concurrent


def test_three_panels_run_concurrently_at_cap_3(env, cap):
    cap(3)
    engine = env[0]
    pairs = panels_for(env, 3)
    ids = [p for _, p in pairs]
    probe = Probe(need=3)
    run_workers(engine, lambda: all(s in TERMINAL for s in statuses(engine, ids)), "three panels to settle",
                transport_factory=transport(probe))
    assert not probe.timed_out, "the three panels were never inside a review call at the same time"
    assert probe.peak == 3 and set(probe.first_entry) == {str(p) for p in ids}
    assert statuses(engine, ids) == ["completed"] * 3
    assert len(probe.calls) == 48  # 16 reviewers per panel, each once


def test_cap_1_is_serial(env, cap):
    """Today's behaviour: one panel at a time, oldest first."""
    cap(1)
    engine = env[0]
    pairs = panels_for(env, 2)
    ids = [p for _, p in pairs]
    probe = Probe()
    run_workers(engine, lambda: all(s in TERMINAL for s in statuses(engine, ids)), "two panels to settle",
                transport_factory=transport(probe))
    assert probe.peak == 1
    assert probe.first_entry == [str(p) for p in ids]
    assert statuses(engine, ids) == ["completed"] * 2


def test_same_panel_never_processed_twice(env, cap, monkeypatch):
    """Two run_worker loops share one engine (two processes, or a restart overlap). Each panel's first review call waits
    until the other loop has tried, and failed, to take that panel's coordinator lease: the lease is what keeps a panel
    to one worker, and every reviewer job still runs exactly once."""
    cap(3)
    engine = env[0]
    pairs = panels_for(env, 2)
    ids = [p for _, p in pairs]
    contested = {str(p): threading.Event() for p in ids}
    real_acquire = store.acquire

    def acquire(engine_, key, owner, seconds):
        got = real_acquire(engine_, key, owner, seconds)
        if key.startswith("panel:") and not got and key[len("panel:"):] in contested:
            contested[key[len("panel:"):]].set()
        return got

    monkeypatch.setattr(store, "acquire", acquire)
    # A loop skips a panel whose lease it already sees held, so a contest only happens when both loops look before
    # either claims. Make that certain rather than a matter of thread timing: each loop's first look at the held
    # leases waits for the other loop's, so both see nothing held and both try every panel.
    both_looked = threading.Barrier(2)
    looked = threading.local()
    real_held_keys = store.held_keys

    def held_keys(session, keys):
        held = real_held_keys(session, keys)
        if keys and not getattr(looked, "done", False):
            looked.done = True
            try:
                both_looked.wait(WAIT)
            except threading.BrokenBarrierError:
                pass  # the other loop never looked: the assertions below report it
        return held

    monkeypatch.setattr(store, "held_keys", held_keys)
    waited = []

    def hold_until_contested(r, packet):
        event = contested[packet["panel_run_id"]]
        if not event.is_set():
            waited.append(event.wait(WAIT))

    probe = Probe()
    run_workers(engine, lambda: all(s in TERMINAL for s in statuses(engine, ids)), "two panels to settle", loops=2,
                transport_factory=transport(probe, review=hold_until_contested))
    assert all(e.is_set() for e in contested.values()), "the second loop never tried a panel the first one held"
    assert all(waited)  # a call that waited saw the contest; one that started after it had nothing to wait for
    assert probe.factories == 2  # process_panel got past the coordinator lease once per panel
    assert len(probe.calls) == 32 and len(set(probe.calls)) == 32
    with Session(engine) as s:
        attempts = s.exec(select(ReviewAttempt.job_id)).all()
    assert len(attempts) == 32 and len(set(attempts)) == 32  # one attempt per reviewer job, never a second
    assert statuses(engine, ids) == ["completed"] * 2


def test_revision_lands_on_its_own_proposal(env, cap):
    """Three panels revise at once; each master revision is saved on the panel's own proposal, from its own findings."""
    cap(3)
    engine = env[0]
    pairs = panels_for(env, 3)
    tags = {str(panel): name for (_, panel), name in zip(pairs, ("alpha", "bravo", "charlie"))}
    reviser = writer(lambda prepared: [RevisionEdit(
        section="executive_summary", content=f"Proposed approach with buyer acceptance for the {tags[prepared.panel_id]} pilot.",
        cluster_keys=[f["cluster_key"] for f in prepared.findings])])
    probe = Probe(need=3)
    ids = [p for _, p in pairs]
    run_workers(engine, lambda: all(s in TERMINAL for s in statuses(engine, ids)), "three panels to settle",
                transport_factory=transport(probe, negative=True), reviser=reviser)
    assert not probe.timed_out and len(reviser.calls) == 3
    with Session(engine) as s:
        for proposal_id, panel_id in pairs:
            panel = s.get(ReviewPanel, panel_id)
            assert panel.revision_status == "applied", panel.revision_status
            selected = s.get(AgentRun, panel.selected_run_id)
            assert selected.proposal_id == proposal_id
            latest = pws._latest_writer_run(s, proposal_id)
            assert latest.id == selected.id
            summary = json.loads(latest.output_json)["executive_summary"]
            own = tags[str(panel_id)]
            assert f"the {own} pilot" in summary, summary
            assert not any(f"the {t} pilot" in summary for t in tags.values() if t != own), summary


def test_quarantined_slot_fails_other_panels_fast(env, cap, monkeypatch):
    """Review Focus 5. Slots 1 and 2 of one profile are held elsewhere, so two panels race for slot 0. The panel that
    gets it has an uncertain call, which quarantines slot 0. The other panel, waiting for a slot, fails that seat at its
    next poll with the unchanged message, well inside its time budget; a later panel fails the seat before it waits."""
    cap(3)
    engine = env[0]
    for slot in (1, 2):
        assert store.acquire(engine, f"{BASE}:{slot}", "elsewhere", 600)
    waiting = threading.Event()
    real_slot = store.acquire_slot

    def acquire_slot(engine_, base, owner, seconds, slots):
        key = real_slot(engine_, base, owner, seconds, slots)
        if base == BASE and key is None:
            waiting.set()
        return key

    monkeypatch.setattr(store, "acquire_slot", acquire_slot)
    seen_waiting = []

    def uncertain_once_other_waits(r, packet):
        if r.profile == PROFILE:
            seen_waiting.append(waiting.wait(WAIT))
            raise UncertainExecution("upstream still executing")

    pairs = panels_for(env, 2)
    ids = [p for _, p in pairs]
    probe = Probe()
    started = time.monotonic()
    run_workers(engine, lambda: all(s in TERMINAL for s in statuses(engine, ids)), "two panels to settle",
                transport_factory=transport(probe, review=uncertain_once_other_waits))
    elapsed = time.monotonic() - started
    assert seen_waiting == [True], "exactly one panel called the profile, after the other was waiting for a slot"
    with Session(engine) as s:
        errors = sorted(j.error for j in s.exec(select(ReviewJob).join(ReviewRound)
                                                 .where(ReviewJob.profile == PROFILE, ReviewRound.panel_id.in_(ids))).all())
        others = s.exec(select(ReviewJob).join(ReviewRound).where(ReviewJob.profile != PROFILE,
                                                                   ReviewRound.panel_id.in_(ids))).all()
        budget = min(PanelConfig.model_validate_json(s.get(ReviewPanel, p).config_json).max_duration_seconds for p in ids)
    assert errors == ["Profile quarantined after an uncertain request.",
                      "Reviewer request outcome is unknown; profile quarantined pending operator recovery."]
    assert all(j.status == "completed" for j in others) and len(others) == 30
    assert elapsed < WAIT * 2 < budget  # failed within a poll of the quarantine, not at budget expiry
    assert store.quarantined(engine, BASE + ":0") and store.quarantined_any(engine, BASE, 3)
    assert not store.quarantined(engine, BASE + ":1")  # the other slots stay as they were

    # A later panel fails the seat at once, before it ever waits for a slot.
    later = add_proposal(engine, env[1], "Acme later pilot")
    panel = launch((engine, later))
    worker.process_panel(engine, panel, transport(Probe()))
    with Session(engine) as s:
        (job,) = s.exec(select(ReviewJob).join(ReviewRound).where(ReviewJob.profile == PROFILE,
                                                                   ReviewRound.panel_id == panel)).all()
        assert job.error == "Profile has an unknown in-flight request; operator recovery is required."
        assert s.exec(select(ReviewAttempt).where(ReviewAttempt.job_id == job.id)).all() == []


def test_layout_kit_runs_while_panel_runs(env, cap, monkeypatch):
    """Proposal A's panel is inside a review call; proposal B (no review of its own) has a queued kit. The layout worker
    runs B's kit then, instead of waiting for A's panel to settle."""
    cap(1)
    engine, pid = env
    other = add_proposal(engine, pid, "Acme kit pilot")
    settle_dispatch(engine, other)
    kit_called = threading.Event()
    seen = []
    answer = scripted_call(LayoutKit(draft_hash="x", pull_lines=[PullLine(section="Overview & Objectives", text=SHORT)]), seen)

    def call(profile, system, user, **options):
        kit_called.set()
        return answer(profile, system, user, **options)

    monkeypatch.setattr(hermes_client, "chat_json_raw", call)
    with Session(engine) as s:
        kit_id = editor.enqueue_layout_kit(s, other, reason="on_demand").id
        s.commit()
    panel = launch(env)
    during = []

    def hold_for_kit(r, packet):
        if not during:
            during.append(kit_called.wait(WAIT))
            with Session(engine) as s:
                during.append(s.get(ReviewPanel, panel).status in ACTIVE)

    def done():
        with Session(engine) as s:
            return s.get(ReviewPanel, panel).status in TERMINAL and s.get(AgentRun, kit_id).status == "completed"

    run_workers(engine, done, "the panel to settle and the kit to complete", layout=True,
                transport_factory=transport(Probe(), review=hold_for_kit))
    assert during == [True, True], "the kit did not run while the panel was inside a review call"
    with Session(engine) as s:
        assert s.get(ReviewPanel, panel).status == "completed"


def test_status_reads_the_last_pass_before_the_finalized_draft(env, monkeypatch):
    """The automatic-review status reads the answers (and so the last pass) before the finalized draft. On Postgres each
    statement sees what was committed when it ran; read the other way round, a pass completing between the two reads
    showed completed beside the older finalized draft (the intermittent tests/pipeline/test_standard.py failure)."""
    from app.services.adversarial import answers
    from app.services.adversarial.dispatch import automatic_result

    engine, pid = env
    panel = launch(env)
    worker.process_panel(engine, panel, FakeTransport)
    order = []
    real_summary, real_finalized = answers.summary, answers.finalized_run_id
    monkeypatch.setattr(answers, "summary", lambda *a, **k: order.append("summary") or real_summary(*a, **k))
    monkeypatch.setattr(answers, "finalized_run_id", lambda *a, **k: order.append("finalized") or real_finalized(*a, **k))
    with Session(engine) as s:
        data = automatic_result(s, pid)
    assert data["terminal"] and data["finalized_run_id"]
    assert order.index("summary") < order.index("finalized"), order


def test_operator_recovery_clears_every_quarantined_slot(env, monkeypatch, capsys):
    """scripts/recover_adversarial_profile.py clears the profile's quarantined slots (and a bare pre-slot key), and
    leaves a held, unquarantined slot alone."""
    import importlib.util
    import sys
    from pathlib import Path

    engine = env[0]
    scoped = store.seat_base(PROFILE, "runtime-a") + ":0"  # 10.1-10: a runtime-scoped seat is recovered too
    for key in (BASE + ":0", BASE + ":2", BASE, scoped):
        assert store.acquire(engine, key, "hung", 600)
        store.quarantine(engine, key, "hung")
    assert store.acquire(engine, BASE + ":1", "busy", 600)
    path = Path(__file__).resolve().parents[1] / "scripts" / "recover_adversarial_profile.py"
    spec = importlib.util.spec_from_file_location("recover_adversarial_profile", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "engine", engine)
    monkeypatch.setattr(script, "configure", lambda: None)
    monkeypatch.setattr(sys, "argv", ["recover", "--profile", PROFILE, "--reason", "upstream checked", "--confirm-upstream-idle"])
    script.main()
    assert "quarantine cleared" in capsys.readouterr().out
    assert not store.quarantined_any(engine, BASE, 3)
    assert not store.quarantined(engine, scoped)
    assert not store.acquire(engine, BASE + ":1", "other", 600)  # the held slot is still held


def test_three_shot_panels_never_wait_at_cap_3(env, cap, monkeypatch):
    """Three panels with 3 shots per seat at cap 3. A panel's shots of one profile are serialized by their own lease, so a
    panel holds at most one slot of a profile and no panel ever waits for a slot another panel holds. The first seat's
    three shots start together (dispatch orders 1-3, inner concurrency 3): its first shot waits until a second shot of
    the same panel and profile has either entered a review call (an overlap) or been refused the shot lease."""
    cap(3)
    engine = env[0]
    first_profile = PanelConfig().reviewers[0].profile
    pid = env[1]
    pairs = [(pid, launch(env, shots_per_role_model=3))]
    for n in (1, 2):
        other = add_proposal(engine, pid, f"Acme shot pilot {n}")
        pairs.append((other, launch((engine, other), shots_per_role_model=3)))
    ids = [p for _, p in pairs]
    lock = threading.Lock()
    inside, overlaps, slot_waits = {}, [], []
    second = {str(p): threading.Event() for p in ids}
    real_acquire, real_slot = store.acquire, store.acquire_slot

    def acquire(engine_, key, owner, seconds):
        got = real_acquire(engine_, key, owner, seconds)
        if not got and key.startswith(f"profile:{first_profile}:panel:"):
            second[key.rsplit(":", 1)[1]].set()
        return got

    def acquire_slot(engine_, base, owner, seconds, slots):
        key = real_slot(engine_, base, owner, seconds, slots)
        if key is None:
            with lock:
                slot_waits.append(base)
        return key

    monkeypatch.setattr(store, "acquire", acquire)
    monkeypatch.setattr(store, "acquire_slot", acquire_slot)
    waited = []

    def review(r, packet):
        panel = packet["panel_run_id"]
        with lock:
            n = inside.get((panel, r.profile), 0) + 1
            inside[(panel, r.profile)] = n
            if n > 1:
                overlaps.append((panel, r.profile))
                second[panel].set()
        try:
            if r.profile == first_profile and not second[panel].is_set():
                waited.append(second[panel].wait(WAIT))
        finally:
            with lock:
                inside[(panel, r.profile)] -= 1

    probe = Probe(need=3)
    run_workers(engine, lambda: all(s in TERMINAL for s in statuses(engine, ids)), "three 3-shot panels to settle",
                transport_factory=transport(probe, review=review))
    assert not probe.timed_out and probe.peak == 3
    assert overlaps == [], overlaps
    assert slot_waits == [], slot_waits
    assert all(waited)  # a first shot that waited saw its second shot refused (or overlap, caught above)
    assert all(e.is_set() for e in second.values()), "a second shot of the first seat never contended"
    assert len(probe.calls) == 144 and statuses(engine, ids) == ["completed"] * 3


def test_cap_1_skips_a_panel_another_worker_holds(env, cap):
    """Head of line: at cap 1 the oldest panel's coordinator lease is held by another worker; the loop moves on and runs
    the next panel instead of retrying the held one."""
    cap(1)
    engine = env[0]
    (_, held), (_, nxt) = panels_for(env, 2)
    assert store.acquire(engine, "panel:" + str(held), "another-process", 600)
    probe = Probe()
    run_workers(engine, lambda: statuses(engine, [nxt]) == ["completed"], "the next panel to complete",
                transport_factory=transport(probe))
    assert probe.first_entry == [str(nxt)]
    assert statuses(engine, [held]) == ["queued"]


def test_quarantine_found_right_after_the_claim_gives_the_slot_back(env, cap, monkeypatch):
    """A quarantine set between the last check and the slot claim: the job gives the slot back and fails with the waiting
    message, without calling the profile."""
    cap(3)
    engine = env[0]
    real_slot = store.acquire_slot

    def acquire_slot(engine_, base, owner, seconds, slots):
        key = real_slot(engine_, base, owner, seconds, slots)
        if base == BASE and key is not None:
            assert store.acquire(engine_, BASE + ":2", "hung", 600)
            store.quarantine(engine_, BASE + ":2", "hung")
        return key

    monkeypatch.setattr(store, "acquire_slot", acquire_slot)
    probe = Probe()
    panel = launch(env)
    worker.process_panel(engine, panel, transport(probe))
    with Session(engine) as s:
        (job,) = s.exec(select(ReviewJob).join(ReviewRound).where(ReviewJob.profile == PROFILE,
                                                                   ReviewRound.panel_id == panel)).all()
        assert job.error == "Profile quarantined after an uncertain request."
        assert s.exec(select(ReviewAttempt).where(ReviewAttempt.job_id == job.id)).all() == []
    assert (str(panel), PROFILE) not in probe.calls
    assert store.acquire(engine, BASE + ":0", "next", 600)  # slot 0 was given back


def test_panels_run_on_daemon_threads(env, cap, monkeypatch):
    """Interpreter exit (a container stop) never joins a running panel: the loop starts each panel on a daemon thread."""
    cap(2)
    engine = env[0]
    ids = [p for _, p in panels_for(env, 2)]
    seen, both = [], threading.Event()

    def fake_process(engine_, panel_id, *args):
        seen.append((panel_id, threading.current_thread().daemon))
        if len({p for p, _ in seen}) == 2:
            both.set()
        both.wait(WAIT)

    monkeypatch.setattr(worker, "process_panel", fake_process)
    run_workers(engine, both.is_set, "both panels to start")
    assert {p for p, _ in seen} == set(ids)  # the fake leaves them active, so the loop starts them again: fine here
    assert all(daemon for _, daemon in seen)


class LoopCounter:
    """Counts run_worker iterations (each reads the running kits once), so a test can wait for N full loops."""

    def __init__(self, monkeypatch):
        self.lock = threading.Lock()
        self.count = 0
        real = worker.editor.kit_running_proposals

        def counted(s):
            with self.lock:
                self.count += 1
            return real(s)

        monkeypatch.setattr(worker.editor, "kit_running_proposals", counted)

    def wait_more(self, n, what):
        with self.lock:
            target = self.count + n
        wait_for(lambda: self.count >= target, what)


def _settle(engine, panel_id):
    with Session(engine) as s:
        panel = s.get(ReviewPanel, panel_id)
        panel.status = "completed"
        s.add(panel)
        s.commit()


def test_cap_1_answer_pass_never_overlaps_a_panel(env, cap, monkeypatch):
    """At cap 1 the loop is sequential, as before parallel panels: an owner-answer pass never runs while a panel does,
    and no panel starts while a pass runs."""
    cap(1)
    engine = env[0]
    (_, panel_id), = panels_for(env, 1)
    lock = threading.Lock()
    state = {"panel": 0, "pass": 0, "overlap": [], "passes": 0}
    entered, release = threading.Event(), threading.Event()
    pass_after, release_pass = threading.Event(), threading.Event()

    def fake_panel(engine_, pid, *args):
        with lock:
            if state["pass"]:
                state["overlap"].append("panel started during a pass")
            state["panel"] += 1
        entered.set()
        release.wait(WAIT)
        _settle(engine_, pid)
        with lock:
            state["panel"] -= 1

    def fake_passes(engine_, stop_event=None, *args):
        with lock:
            if state["panel"]:
                state["overlap"].append("pass during a panel")
            state["pass"] += 1
            state["passes"] += 1
        if release.is_set():
            pass_after.set()
            release_pass.wait(WAIT)
        with lock:
            state["pass"] -= 1

    monkeypatch.setattr(worker, "process_panel", fake_panel)
    monkeypatch.setattr(worker, "process_passes", fake_passes)
    loops = LoopCounter(monkeypatch)
    stop = threading.Event()
    loop = threading.Thread(target=worker.run_worker, args=(engine, stop),
                            kwargs={"transport_factory": FakeTransport, "poll_seconds": 0}, daemon=True)
    loop.start()
    try:
        assert entered.wait(WAIT), "the panel never started"
        loops.wait_more(5, "five loops while the panel runs")
        with lock:
            assert state["overlap"] == [] and state["passes"] == 0, state
        release.set()
        assert pass_after.wait(WAIT), "the answer pass never ran once the panel finished"
        # A second panel queued while the pass runs must wait for it.
        other = add_proposal(engine, env[1], "Acme pilot during a pass")
        launch((engine, other))
        release_pass.set()
        wait_for(lambda: _active_panels(engine) == [], "the second panel to settle")
    finally:
        release.set()
        release_pass.set()
        stop.set()
        loop.join(timeout=WAIT)
    assert not loop.is_alive()
    assert state["overlap"] == [], state["overlap"]


def _active_panels(engine):
    with Session(engine) as s:
        return list(s.exec(select(ReviewPanel.id).where(ReviewPanel.status.in_(ACTIVE))).all())


def test_no_panel_started_while_rotation_pending(env, cap, monkeypatch):
    """A queued model rotation holds new panels (and answer passes) until it is applied, so none starts on the old
    model and finishes on the new one."""
    from app.services import model_rotation

    cap(3)
    engine = env[0]
    ids = [p for _, p in panels_for(env, 2)]
    pending = {"value": True, "checks": 0}

    def rotation_pending():
        pending["checks"] += 1
        return pending["value"]

    monkeypatch.setattr(model_rotation, "rotation_pending", rotation_pending)
    started, passes = [], []
    monkeypatch.setattr(worker, "process_panel", lambda engine_, pid, *a: (started.append(pid), _settle(engine_, pid)))
    monkeypatch.setattr(worker, "process_passes", lambda *a, **k: passes.append(1))
    stop = threading.Event()
    loop = threading.Thread(target=worker.run_worker, args=(engine, stop),
                            kwargs={"transport_factory": FakeTransport, "poll_seconds": 0}, daemon=True)
    loop.start()
    try:
        wait_for(lambda: pending["checks"] >= 5, "five loops while a rotation is pending")
        assert started == [] and passes == []
        pending["value"] = False
        wait_for(lambda: all(s in TERMINAL for s in statuses(engine, ids)), "both panels once the rotation is done")
    finally:
        stop.set()
        loop.join(timeout=WAIT)
    assert sorted(started) == sorted(ids)


def _queue_pass(engine, proposal_id, panel_id):
    """A queued owner-answer pass on the panel (its own round), as apply_review_answers queues one."""
    from uuid import uuid4

    from app.models.adversarial import ReviewAnswerPass

    with Session(engine) as s:
        number = len(s.exec(select(ReviewRound.id).where(ReviewRound.panel_id == panel_id)).all()) + 100
        round_ = ReviewRound(panel_id=panel_id, number=number, revision_id="r", packet_json="{}", packet_hash="p",
                             content_hash="c", draft_json="{}", expected_jobs=0)
        s.add(round_)
        s.flush()
        item = ReviewAnswerPass(panel_id=panel_id, round_id=round_.id, proposal_id=proposal_id, base_run_id=uuid4(),
                                status="queued", answers_json="{}")
        s.add(item)
        s.commit()
        return item.id


def _pass_status(engine, pass_id):
    from app.models.adversarial import ReviewAnswerPass

    with Session(engine) as s:
        return s.get(ReviewAnswerPass, pass_id).status


class Gated:
    """Fake panels that each block on their own gate, and a fake pass runner, recording one shared event order."""

    def __init__(self, monkeypatch):
        self.lock = threading.Lock()
        self.events = []          # ("panel", id) when a panel starts, ("pass", id) when a pass runs
        self.running = 0          # panels in progress
        self.overlap = []
        self.gates = {}

    def gate(self, panel_id):
        with self.lock:
            return self.gates.setdefault(panel_id, threading.Event())

    def panel(self, engine_, pid, *args):
        with self.lock:
            self.events.append(("panel", pid))
            self.running += 1
        self.gate(pid).wait(WAIT)
        _settle(engine_, pid)
        with self.lock:
            self.running -= 1

    def run_pass(self, engine_, pass_id, *args):
        from app.models.adversarial import ReviewAnswerPass

        with self.lock:
            self.events.append(("pass", pass_id))
            self.overlap.append(self.running)
        with Session(engine_) as s:
            item = s.get(ReviewAnswerPass, pass_id)
            item.status = "completed"
            s.add(item)
            s.commit()

    def started(self, kind):
        with self.lock:
            return [i for k, i in self.events if k == kind]


def test_cap_1_queued_pass_runs_before_next_queued_panel(env, cap, monkeypatch):
    """N1: at cap 1 a queued owner-answer pass runs as soon as the current panel finishes, ahead of the next queued
    panel, so a steady stream of panels never starves it into expiry; it never overlaps a panel."""
    cap(1)
    engine = env[0]
    pairs = panels_for(env, 3)
    ids = [p for _, p in pairs]
    g = Gated(monkeypatch)
    monkeypatch.setattr(worker, "process_panel", g.panel)
    monkeypatch.setattr(worker, "process_pass", g.run_pass)
    stop = threading.Event()
    loop = threading.Thread(target=worker.run_worker, args=(engine, stop),
                            kwargs={"transport_factory": FakeTransport, "poll_seconds": 0}, daemon=True)
    loop.start()
    try:
        wait_for(lambda: g.started("panel") == ids[:1], "the first panel to start")
        pass_id = _queue_pass(engine, pairs[0][0], ids[0])
        g.gate(ids[0]).set()
        wait_for(lambda: g.started("pass") == [pass_id] or len(g.started("panel")) > 1,
                 "the pass or the next panel after the first panel")
        assert g.started("pass") == [pass_id], f"the next panel started ahead of the queued pass: {g.events}"
        wait_for(lambda: len(g.started("panel")) == 2, "the second panel after the pass")
        for pid in ids:
            g.gate(pid).set()
        wait_for(lambda: all(s in TERMINAL for s in statuses(engine, ids)), "every panel to settle")
    finally:
        for pid in ids:
            g.gate(pid).set()
        stop.set()
        loop.join(timeout=WAIT)
    assert not loop.is_alive()
    assert [k for k, _ in g.events] == ["panel", "pass", "panel", "panel"], g.events
    assert g.overlap == [0], "a pass ran while a panel was in progress at cap 1"
    assert _pass_status(engine, pass_id) == "completed"


def test_cap_3_pass_not_starved_by_panel_backlog(env, cap, monkeypatch):
    """N1 at cap 3: with more queued panels than slots, a freed slot goes to the queued pass before the next panel."""
    cap(3)
    engine = env[0]
    pairs = panels_for(env, 5)
    ids = [p for _, p in pairs]
    g = Gated(monkeypatch)
    monkeypatch.setattr(worker, "process_panel", g.panel)
    monkeypatch.setattr(worker, "process_pass", g.run_pass)
    stop = threading.Event()
    loop = threading.Thread(target=worker.run_worker, args=(engine, stop),
                            kwargs={"transport_factory": FakeTransport, "poll_seconds": 0}, daemon=True)
    loop.start()
    try:
        wait_for(lambda: g.started("panel") == ids[:3], "the first three panels to start")
        pass_id = _queue_pass(engine, pairs[0][0], ids[0])
        g.gate(ids[0]).set()
        wait_for(lambda: g.started("pass") == [pass_id] or len(g.started("panel")) > 3,
                 "the pass or a fourth panel after a slot frees")
        assert g.started("pass") == [pass_id], f"a queued panel took the freed slot ahead of the pass: {g.events}"
        wait_for(lambda: len(g.started("panel")) == 4, "the fourth panel after the pass")
        for pid in ids:
            g.gate(pid).set()
        wait_for(lambda: all(s in TERMINAL for s in statuses(engine, ids)), "every panel to settle")
    finally:
        for pid in ids:
            g.gate(pid).set()
        stop.set()
        loop.join(timeout=WAIT)
    assert not loop.is_alive()
    assert g.overlap == [2], "the pass should use the one freed slot while two panels run"
    assert _pass_status(engine, pass_id) == "completed"


def test_review_status_shows_held_while_rotation_pending(env, monkeypatch):
    """N2: a review queued and not started while a model rotation is pending reads held in the automatic review
    status; it is None once the rotation is applied."""
    from app.services import model_rotation
    from app.services.adversarial.dispatch import automatic_result

    engine, pid = env
    launch(env)
    pending = {"value": True}
    monkeypatch.setattr(model_rotation, "rotation_pending", lambda: pending["value"])
    with Session(engine) as s:
        body = automatic_result(s, pid)
    assert (body["status"], body["held"]) == ("queued", "model rotation pending")
    pending["value"] = False
    with Session(engine) as s:
        assert automatic_result(s, pid)["held"] is None


def test_review_hold_logs_once_on_start_and_end(env, monkeypatch, caplog):
    """N2: the review worker logs one WARNING when it starts holding for a pending rotation and one INFO when the hold
    ends, never once per poll."""
    import logging

    from app.services import model_rotation

    engine = env[0]
    state = {"pending": True, "checks": 0}

    def pending():
        state["checks"] += 1
        return state["pending"]

    monkeypatch.setattr(model_rotation, "rotation_pending", pending)
    monkeypatch.setattr(worker, "process_panel", lambda engine_, pid, *a: _settle(engine_, pid))
    caplog.set_level(logging.INFO, logger=worker.LOG.name)
    stop = threading.Event()
    loop = threading.Thread(target=worker.run_worker, args=(engine, stop),
                            kwargs={"transport_factory": FakeTransport, "poll_seconds": 0}, daemon=True)
    loop.start()
    try:
        wait_for(lambda: state["checks"] >= 10, "ten held loops")
        state["pending"] = False
        target = state["checks"] + 10
        wait_for(lambda: state["checks"] >= target, "ten loops after the hold")
    finally:
        stop.set()
        loop.join(timeout=WAIT)
    held = [r for r in caplog.records if "holding new work: a model rotation is pending" in r.getMessage()]
    ended = [r for r in caplog.records if "hold ended" in r.getMessage()]
    assert [r.levelno for r in held] == [logging.WARNING]
    assert [r.levelno for r in ended] == [logging.INFO]


# --- 10.1-10: the in-flight guard is scoped to the runtime the call goes to ------------------------------------------

REFUSED = "Profile has an unknown in-flight request; operator recovery is required."


def _quarantine_row(engine, key):
    from app.models.adversarial import ReviewLease

    with Session(engine) as s:
        s.add(ReviewLease(key=key, owner="earlier-run", expires_at=1e20))
        s.commit()


def _seat_job(engine, panel):
    with Session(engine) as s:
        (job,) = s.exec(select(ReviewJob).join(ReviewRound).where(ReviewJob.profile == PROFILE,
                                                                   ReviewRound.panel_id == panel)).all()
        attempts = s.exec(select(ReviewAttempt).where(ReviewAttempt.job_id == job.id)).all()
        return job, attempts


def test_a_quarantine_on_another_runtime_does_not_refuse_this_runtimes_seat(env, cap, monkeypatch):
    cap(1)
    engine, pid = env
    other = add_proposal(engine, pid, "Acme other workspace pilot")
    targets = {pid: "runtime-a", other: "runtime-b"}
    monkeypatch.setattr(worker, "_runtime_target", lambda proposal_id: targets[proposal_id])
    _quarantine_row(engine, store.seat_base(PROFILE, "runtime-a") + ":0")

    panel = launch((engine, other))
    worker.process_panel(engine, panel, transport(Probe()))
    job, attempts = _seat_job(engine, panel)
    assert job.status == "completed" and len(attempts) == 1

    # The quarantined runtime's own seat is still refused with the existing message.
    panel = launch(env)
    worker.process_panel(engine, panel, transport(Probe()))
    job, attempts = _seat_job(engine, panel)
    assert job.error == REFUSED and attempts == []


def test_an_environment_wide_quarantine_is_still_honored_on_every_runtime(env, cap, monkeypatch):
    cap(1)
    engine = env[0]
    monkeypatch.setattr(worker, "_runtime_target", lambda proposal_id: "runtime-b")
    _quarantine_row(engine, BASE + ":0")  # written before runtime scoping
    panel = launch(env)
    worker.process_panel(engine, panel, transport(Probe()))
    job, attempts = _seat_job(engine, panel)
    assert job.error == REFUSED and attempts == []
    assert store.seat_quarantined(engine, PROFILE, "runtime-x", 1)
    assert store.seat_quarantined(engine, PROFILE, None, 1)


def test_an_uncertain_call_quarantines_the_scoped_seat_and_status_and_recovery_see_it(env, cap, monkeypatch, capsys):
    cap(1)
    engine = env[0]
    monkeypatch.setattr(worker, "_runtime_target", lambda proposal_id: "runtime-a")

    def uncertain(r, packet):
        if r.profile == PROFILE:
            raise UncertainExecution("upstream still executing")

    panel = launch(env)
    worker.process_panel(engine, panel, transport(Probe(), review=uncertain))
    scoped = store.seat_base(PROFILE, "runtime-a")
    assert store.quarantined(engine, scoped + ":0")
    assert not store.quarantined_any(engine, BASE, 3)  # the environment-wide key is untouched
    assert not store.seat_quarantined(engine, PROFILE, "runtime-b", 1)
    with Session(engine) as s:
        seats = store.quarantined_profiles(s)
        assert [(x["profile"], x["slots"], x.get("runtimes")) for x in seats] == [(PROFILE, 1, 1)]
        assert "runtime-a" not in json.dumps(seats)  # no tenant's membership id in the status report
        assert store.scoped_quarantined_keys(s, PROFILE) == [scoped + ":0"]


def test_busy_logo_parser_keeps_panel_retryable(env, monkeypatch):
    engine, _ = env
    panel = launch(env)

    def busy(*_):
        raise worker.ParserBusy()

    with monkeypatch.context() as patch:
        patch.setattr(worker, "unchanged", busy)
        worker.process_panel(engine, panel, transport(Probe()))
    with Session(engine) as s:
        waiting = s.get(ReviewPanel, panel)
        assert waiting.status in ACTIVE
        started = waiting.started_at
    worker.process_panel(engine, panel, transport(Probe()))
    with Session(engine) as s:
        finished = s.get(ReviewPanel, panel)
        assert finished.status == "completed"
        assert finished.started_at == started
