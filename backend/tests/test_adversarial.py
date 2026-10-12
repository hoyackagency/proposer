"""Acme acceptance tests: deterministic fake transport, real persistence, ONE review round and
ONE writer master revision. Nothing is ever re-reviewed."""

import json
import re
import threading
import time
from uuid import uuid4
import pytest
from pydantic import ValidationError
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select
from app.models import AgentConfig, AgentRun, Client, Proposal, QARecord
from app.models.adversarial import (
    ReviewCorrection,
    ReviewDispatch,
    ReviewJob,
    ReviewPanel,
    ReviewRound,
)
from app.schemas.adversarial import (
    FindingDecision,
    MasterRevision,
    PanelConfig,
    ReviewResult,
    RevisionEdit,
    StartReview,
)
from app.services import proposal_writer_service as pws
from app.services.adversarial import revision as revision_module
from app.services.adversarial import store
from app.services.adversarial.packet import build_packet, canonical, validate_citations
from app.services.adversarial.report import consolidate
from app.services.adversarial.service import delivery_guard, detail, start
from app.services.adversarial.transport import TransportError
from app.services.adversarial.worker import process_panel
from app.services.proposal_writer_service import _latest_writer_run

CLEAN = dict(
    verdict="PASS",
    summary="Package matches supplied evidence.",
    findings=[],
    verified_checks=[
        "Compared scope, price arithmetic and delivery to Acme discovery."
    ],
    missing_evidence=[],
)
EXEC_CLAIM = "We guarantee flawless delivery."
NARRATIVE = revision_module.DEFAULT_FIELDS


@pytest.fixture
def env(tmp_path):
    engine = create_engine(
        "sqlite:///" + str(tmp_path / "review.db"),
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def pragmas(conn, _):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        client = Client(company_name="Acme (synthetic)")
        s.add(client)
        s.flush()
        p = Proposal(
            client_id=client.id, title="Acme intake pilot", msa_template="none"
        )
        s.add(p)
        s.flush()
        s.add(
            QARecord(
                proposal_id=p.id,
                section="discovery",
                question_key="meeting_notes",
                question="Acme RFP (synthetic)",
                answer="A proposed eight-week intake pilot. Human approval is required. Approved price: 100 hours at $150 per hour, $15,000 total. No uptime guarantee is supplied.",
            )
        )
        raw = dict(
            overview_objectives="Acme needs a controlled intake pilot.",
            issues_you_face="Manual entry delays purchasing.",
            solutions_that_define_success="Human approval precedes every ERP posting.",
            scope_limitations=["Buyer supplies mailbox access."],
            pricing="100 hours at $150/hour, total $15,000.",
            executive_summary=EXEC_CLAIM,
            adversarial_estimate_notes=[],
            pricing_model=dict(
                billing_rate=150,
                total_hours=100,
                total_budget=15000,
                milestones=[
                    dict(
                        milestone="Pilot",
                        scope="Controlled intake",
                        tasks=[dict(task="Build and test", hours=100)],
                        hours=100,
                        estimate=15000,
                    )
                ],
            ),
        )
        run = AgentRun(
            proposal_id=p.id,
            agent_name="proposal_writer",
            output_json=canonical(raw),
            input_json="{}",
            model_used="test-writer",
        )
        s.add(run)
        cfg = PanelConfig(
            enabled=True, token_budget=3000000, concurrency=3, job_timeout_seconds=5
        )
        s.add(
            AgentConfig(
                name="Panel",
                agent_key="proposal_adversarial_panel",
                settings_json=cfg.model_dump_json(),
            )
        )
        s.commit()
        pid = p.id
    return engine, pid


def concern(
    packet,
    quote=EXEC_CLAIM,
    severity="high",
    category="unsupported_claim",
):
    doc = next(d for d in packet["documents"] if d["document_id"] == "proposal")
    line = next(i for i, t in enumerate(doc["text"].splitlines(), 1) if quote in t)
    return dict(
        severity=severity,
        category=category,
        proposal_quote=quote,
        proposal_location=f"proposal:line {line}",
        source_quote=None,
        source_location=None,
        explanation="Acme supplied no supporting delivery guarantee.",
        client_impact="Creates an unsupported promise.",
        required_fix="Describe a proposed approach and acceptance criteria.",
        verification_step="Compare the revised summary to the original RFP.",
    )


# Four distinct concerns, one per editable target, for per-edit guard tests.
MULTI = [
    (EXEC_CLAIM, "high", "unsupported_claim"),
    ("Buyer supplies mailbox access.", "high", "scope_dependency"),
    ("Acme needs a controlled intake pilot.", "medium", "scope_clarity"),
    ("Manual entry delays purchasing.", "low", "clarity"),
]


class FakeTransport:
    calls = []
    behavior = "clean"
    lock = threading.Lock()
    active = set()

    def __init__(self, cfg):
        self.cfg = cfg

    def preflight(self, r):
        return {"model": r.expected_model, "config_sha256": "same"}

    def review(self, r, packet, attempt_id, attestation):
        with self.lock:
            assert r.profile not in self.active
            self.active.add(r.profile)
        try:
            time.sleep(0.002)
            self.calls.append((r, packet, attempt_id))
            assert "report" not in packet and "findings" not in packet
            result = dict(CLEAN)
            if self.behavior == "negative" or (
                self.behavior == "correctable" and packet["round"] == 1
            ):
                if r.profile == "adversary-cfo-astra":
                    result = dict(CLEAN, verdict="REVISE", findings=[concern(packet)])
            if self.behavior == "multi" and r.profile == "adversary-cfo-astra":
                result = dict(
                    CLEAN,
                    verdict="REVISE",
                    findings=[concern(packet, q, sev, cat) for q, sev, cat in MULTI],
                )
            if self.behavior == "invalid":
                return "{invalid", r.expected_model, 100, {}
            if self.behavior == "wrong":
                return canonical(result), "wrong-model", 100, {}
            if self.behavior == "missing":
                result = dict(
                    CLEAN,
                    verdict="UNVERIFIED",
                    missing_evidence=["Original credential evidence is missing."],
                )
            return (
                canonical(result),
                r.expected_model,
                100,
                {"packet_sha256": packet["packet_sha256"]},
            )
        finally:
            with self.lock:
                self.active.remove(r.profile)


WRITER_CALLS = []


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    FakeTransport.calls = []
    FakeTransport.behavior = "clean"
    FakeTransport.active = set()
    # Offline writer: no agent-config reads from the app database and no LLM call. The default
    # reviser still runs end to end through gov_writer_service._call_json.
    WRITER_CALLS.clear()
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: {})
    from app.services import gov_writer_service

    def offline_call_json(prompt, schema, request):
        WRITER_CALLS.append((prompt, schema, request))
        return schema(summary="No change fits the offer.")

    monkeypatch.setattr(gov_writer_service, "_call_json", offline_call_json)


def writer(edits=(), decide=None, summary="Revise within what Hoyack offers."):
    """A fake writer for process_panel's reviser seam. edits: (section, content) pairs that
    address every sent finding, or a callable(prepared) -> list[RevisionEdit]."""

    def reviser(prepared):
        reviser.calls.append(prepared)
        keys = [f["stable_key"] for f in prepared.findings]
        made = (
            edits(prepared)
            if callable(edits)
            else [
                RevisionEdit(section=section, content=content, finding_keys=keys)
                for section, content in edits
            ]
        )
        decisions = (
            decide(prepared)
            if decide
            else [
                FindingDecision(stable_key=k, decision="apply", rationale="Fits the offer.")
                for k in keys
            ]
        )
        return MasterRevision(decisions=decisions, edits=made, summary=summary)

    reviser.calls = []
    return reviser


def launch(env, **options):
    engine, pid = env
    with Session(engine) as s:
        p = start(s, pid, StartReview(**options))
        return p.id


def result(env, panel_id):
    with Session(env[0]) as s:
        return detail(s, s.get(ReviewPanel, panel_id))


def writer_runs(env):
    with Session(env[0]) as s:
        return list(
            s.exec(
                select(AgentRun)
                .where(AgentRun.agent_name == "proposal_writer")
                .order_by(AgentRun.created_at)
            ).all()
        )


def set_draft(env, raw, input_json=None):
    with Session(env[0]) as s:
        run = _latest_writer_run(s, env[1])
        run.output_json = canonical(raw)
        if input_json is not None:
            run.input_json = canonical(input_json)
        s.add(run)
        s.commit()


def base_raw(env):
    with Session(env[0]) as s:
        return json.loads(_latest_writer_run(s, env[1]).output_json)


def assert_protected_identical(before, after, allowed=NARRATIVE):
    assert set(before) == set(after)
    for key in before:
        if key not in allowed:
            assert canonical(before[key]) == canonical(after[key]), key


def keys_by_quote(prepared):
    return {f["proposal_quote"]: f["stable_key"] for f in prepared.findings}


def test_clean_pass_has_no_revision_and_no_duplicate_run(env):
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert data["verdict"] == "PASS" and data["status"] == "completed"
    assert len(FakeTransport.calls) == 16 and data["rounds"][0]["score"] == 100
    assert len({(r.role, r.expected_model) for r, _, _ in FakeTransport.calls}) == 16
    assert len({p["packet_sha256"] for _, p, _ in FakeTransport.calls}) == 1
    assert data["revision_status"] == "not_needed"
    assert data["revision"]["status"] == "not_needed" and data["revision"]["run_id"] is None
    assert not data["selected_run_id"] and not WRITER_CALLS
    assert "approval_current" not in data
    assert data["options"] == {"shots_per_role_model": 1, "master_revision": True}
    assert len(writer_runs(env)) == 1  # No duplicate of the reviewed draft.
    with Session(env[0]) as s:
        assert delivery_guard(s, env[1]) is None
        # There is no approval binding: later evidence changes never block export.
        q = s.exec(select(QARecord)).first()
        q.answer += " New buyer constraint."
        s.add(q)
        s.commit()
        assert delivery_guard(s, env[1]) is None


def test_three_shots_are_48_jobs_in_one_round(env):
    panel = launch(env, shots_per_role_model=3)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert len(FakeTransport.calls) == 48 and len(data["rounds"]) == 1
    assert len({a for _, _, a in FakeTransport.calls}) == 48
    assert data["revision_status"] == "not_needed"


@pytest.mark.parametrize("switch", ["request", "owner_config"])
def test_review_only_switch_skips_master_revision(env, switch):
    FakeTransport.behavior = "negative"
    if switch == "owner_config":
        with Session(env[0]) as s:
            c = s.exec(select(AgentConfig)).first()
            cfg = json.loads(c.settings_json)
            cfg["master_revision"] = False
            c.settings_json = canonical(cfg)
            s.add(c)
            s.commit()
        panel = launch(env)
    else:
        panel = launch(env, master_revision=False)
    reviser = writer([("executive_summary", "Proposed approach.")])
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert data["verdict"] == "BLOCKED" and data["status"] == "completed"
    assert data["revision_status"] == "skipped" and not reviser.calls
    assert data["options"]["master_revision"] is False
    assert len(FakeTransport.calls) == 16
    assert data["rounds"][0]["report"]["material_count"] == 1
    assert not data["selected_run_id"] and len(writer_runs(env)) == 1


def test_master_revision_applies_once_and_becomes_final_draft(env):
    FakeTransport.behavior = "correctable"
    reviser = writer([("executive_summary", "Proposed approach with buyer acceptance.")])
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    # Exactly one round of 16 reviewers, then one master revision.
    assert len(data["rounds"]) == 1 and len(FakeTransport.calls) == 16
    assert len(reviser.calls) == 1
    prepared = reviser.calls[0]
    assert prepared.findings[0]["required_fix"] and prepared.findings[0]["stable_key"]
    assert prepared.findings[0]["owner_evidence_required"] is False
    # Round-1 verdict is informational; the panel completes and the revision is final.
    assert data["status"] == "completed" and data["verdict"] == "BLOCKED"
    assert data["revision_status"] == "applied"
    assert data["selected_run_id"] == data["revision"]["run_id"]
    key = prepared.findings[0]["stable_key"]
    assert data["revision"]["edits_applied"] == [
        {"section": "executive_summary", "finding_keys": [key]}
    ]
    assert data["revision"]["edits_dropped"] == []
    assert [d["decision"] for d in data["revision"]["decisions"]] == ["apply"]
    assert data["revision"]["counts"] == {
        "applied": 1,
        "declined_outside_offer": 0,
        "owner_needed": 0,
        "not_sent": 0,
    }
    assert data["revision"]["summary"] == "Revise within what Hoyack offers."
    assert data["revision"]["tokens_used"] and data["revision"]["tokens_estimated"]
    # The stored record's prompt flags reach the panel detail the UI renders (I4).
    assert data["revision"]["context_truncated"] is False
    assert data["revision"]["prompt_over_cap"] is False
    # Writer usage is an estimate, so panel usage is not reported as measured.
    assert data["usage_complete"] is False and data["tokens_used"] is None
    base, revised = writer_runs(env)
    with Session(env[0]) as s:
        assert _latest_writer_run(s, env[1]).id == revised.id
        assert not s.get(ReviewDispatch, revised.id)  # The revision never queues a review.
        assert len(s.exec(select(ReviewRound)).all()) == 1
        correction = s.exec(select(ReviewCorrection)).one()
        record = json.loads(correction.correction_json)
        assert correction.status == "completed" and correction.tokens_used
        assert record["writer_output"]["edits"][0]["section"] == "executive_summary"
        assert record["usage"]["estimated"] is True
    assert str(revised.id) == data["selected_run_id"]
    meta = json.loads(revised.input_json)
    assert meta["adversarial_panel_id"] == str(panel)
    assert meta["master_revision_of"] == str(base.id) and meta["review_round"] == 1
    assert meta["revision"] == data["revision"]["counts"]
    assert revised.status == "completed" and revised.error_message is None
    assert revised.model_used == record["model_used"] and revised.model_used
    before, after = json.loads(base.output_json), json.loads(revised.output_json)
    assert after["executive_summary"] == "Proposed approach with buyer acceptance."
    assert_protected_identical(before, after)
    assert after["pricing"] == before["pricing"]
    assert after["pricing_model"] == before["pricing_model"]
    # No second round, ever: re-processing the settled panel does nothing.
    process_panel(env[0], panel, FakeTransport, reviser)
    assert len(FakeTransport.calls) == 16 and len(reviser.calls) == 1
    assert len(writer_runs(env)) == 2
    with Session(env[0]) as s:
        assert delivery_guard(s, env[1]) is None


def test_three_shots_negative_is_still_one_round_and_one_revision(env):
    FakeTransport.behavior = "negative"
    reviser = writer([("executive_summary", "Proposed approach.")])
    panel = launch(env, shots_per_role_model=3)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert len(FakeTransport.calls) == 48 and len(data["rounds"]) == 1
    assert len(reviser.calls) == 1 and data["revision_status"] == "applied"


@pytest.mark.parametrize("behavior", ["invalid", "wrong"])
def test_failure_retries_bounded_and_no_revision_without_valid_reviews(env, behavior):
    FakeTransport.behavior = behavior
    reviser = writer([("executive_summary", "Proposed approach.")])
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert len(FakeTransport.calls) == 32 and not data["selected_run_id"]
    assert data["verdict"] == "BLOCKED" and data["status"] == "failed"
    assert data["error"] and data["revision_status"] is None and not reviser.calls
    assert all(
        j["status"] == "failed" and len(j["attempts"]) == 2
        for j in data["rounds"][0]["jobs"]
    )
    assert len(writer_runs(env)) == 1
    with Session(env[0]) as s:
        assert delivery_guard(s, env[1]) is None  # A failed review never blocks export.


def test_missing_evidence_becomes_material_items(env):
    FakeTransport.behavior = "missing"
    panel = launch(env, master_revision=False)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert data["verdict"] == "BLOCKED"
    f = data["rounds"][0]["findings"][0]
    assert f["normalized_severity"] == "material" and len(f["provenance"]) == 16


def test_owner_evidence_findings_are_forced_owner_needed(env):
    raw = base_raw(env)
    raw["pricing_model"]["total_budget"] = 12000  # deterministic_guard findings
    set_draft(env, raw)
    FakeTransport.behavior = "missing"  # missing_evidence findings
    qualified = EXEC_CLAIM + " Delivery assumptions are listed in scope."
    reviser = writer([("executive_summary", qualified)])
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    prepared = reviser.calls[0]
    categories = {f["category"] for f in prepared.findings}
    assert categories == {"deterministic_guard", "missing_evidence"}
    assert all(f["owner_evidence_required"] for f in prepared.findings)
    decisions = data["revision"]["decisions"]
    assert decisions and all(d["decision"] == "owner_needed" for d in decisions)
    assert all(d["source"] == "owner_evidence" for d in decisions)
    assert all(d["rationale"].startswith("Owner evidence required") for d in decisions)
    # The writer may still qualify wording (append only); money stays protected.
    assert data["revision_status"] == "applied"
    assert data["revision"]["counts"]["owner_needed"] == len(decisions)
    base, revised = writer_runs(env)
    after = json.loads(revised.output_json)
    assert after["executive_summary"] == qualified
    assert after["pricing_model"]["total_budget"] == 12000
    assert_protected_identical(json.loads(base.output_json), after)


def test_unavailable_gateway_has_no_inference(env):
    class Unavailable(FakeTransport):
        def preflight(self, r):
            raise TransportError("Reviewer route returned HTTP 404.")

    reviser = writer([("executive_summary", "Proposed approach.")])
    panel = launch(env)
    process_panel(env[0], panel, Unavailable, reviser)
    data = result(env, panel)
    assert len(FakeTransport.calls) == 0 and data["verdict"] == "BLOCKED"
    assert data["status"] == "failed" and "preflight" in data["error"]
    assert all("404" in j["error"] for j in data["rounds"][0]["jobs"])
    assert not reviser.calls and data["revision_status"] is None


def test_cancel_and_budget_never_pass(env):
    panel = launch(env)
    with Session(env[0]) as s:
        p = s.get(ReviewPanel, panel)
        p.cancel_requested = True
        s.add(p)
        s.commit()
    process_panel(env[0], panel, FakeTransport)
    assert result(env, panel)["status"] == "cancelled" and not FakeTransport.calls
    with Session(env[0]) as s:
        c = s.exec(select(AgentConfig)).first()
        cfg = json.loads(c.settings_json)
        cfg["token_budget"] = 1000
        c.settings_json = canonical(cfg)
        s.add(c)
        s.commit()
    # The base draft never had a second review; start one on a fresh draft.
    with Session(env[0]) as s:
        old = _latest_writer_run(s, env[1])
        s.add(
            AgentRun(
                proposal_id=env[1],
                agent_name="proposal_writer",
                output_json=old.output_json,
            )
        )
        s.commit()
    panel2 = launch(env)
    process_panel(env[0], panel2, FakeTransport)
    data = result(env, panel2)
    assert data["verdict"] == "BLOCKED" and data["status"] == "failed"
    assert not FakeTransport.calls


def _backdate(env, panel, field, seconds):
    from datetime import timedelta
    from app.models.adversarial import now as utc_now

    with Session(env[0]) as s:
        p = s.get(ReviewPanel, panel)
        setattr(p, field, utc_now() - timedelta(seconds=seconds))
        s.add(p)
        s.commit()


def test_queue_wait_does_not_consume_the_panel_time_budget(env):
    """C04: max_duration_seconds counts from when the worker starts the panel, not creation."""
    panel = launch(env)
    _backdate(env, panel, "created_at", 3601)  # An hour behind other panels in the queue.
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert len(FakeTransport.calls) == 16 and data["status"] == "completed", data["error"]
    assert data["started_at"] and not data["error"]


def test_time_exhausted_with_no_reviews_says_so_and_allows_a_manual_restart(env):
    panel = launch(env)
    # A worker claimed this panel an hour ago and died; the budget is gone.
    _backdate(env, panel, "started_at", 3601)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert not FakeTransport.calls and data["status"] == "failed"
    assert "before any review completed" in data["error"]
    assert "results reflect" not in data["error"]
    # The draft was never reviewed, so the owner may start its one-time review again.
    panel2 = launch(env)
    process_panel(env[0], panel2, FakeTransport)
    assert result(env, panel2)["status"] == "completed" and len(FakeTransport.calls) == 16
    with pytest.raises(ValueError, match="already had its one-time review"):
        launch(env)


class LastCallHook(FakeTransport):
    """Runs hook() inside the 16th reviewer call (after the other 15 have started)."""

    hook = None

    def review(self, r, packet, *args):
        out = super().review(r, packet, *args)
        if len(self.calls) == 16 and LastCallHook.hook:
            LastCallHook.hook()
        return out


def hung_writer():
    release = threading.Event()

    def reviser(prepared):
        reviser.calls.append(prepared)
        release.wait(30)
        return MasterRevision(summary="Too late.")

    reviser.calls = []
    reviser.release = release
    return reviser


def _panel_status(env, panel):
    with Session(env[0]) as s:
        return s.get(ReviewPanel, panel).status


def _wait_for(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_hung_writer_times_out_and_export_is_released(env, monkeypatch):
    """C16 (R6): a writer that never answers cannot hold export beyond the revision timeout."""
    from app.services.adversarial import worker

    monkeypatch.setattr(worker, "REVISION_POLL_SECONDS", 0.1)
    FakeTransport.behavior = "negative"
    panel = launch(env)
    # Leave about two seconds of panel time once the review round completes.
    LastCallHook.hook = lambda: _backdate(env, panel, "started_at", 3598)
    reviser = hung_writer()
    try:
        thread = threading.Thread(
            target=process_panel, args=(env[0], panel, LastCallHook, reviser), daemon=True
        )
        thread.start()
        assert _wait_for(lambda: _panel_status(env, panel) == "revising")
        with Session(env[0]) as s:
            with pytest.raises(ValueError, match="in progress"):
                delivery_guard(s, env[1])
        thread.join(15)
        assert not thread.is_alive()
    finally:
        LastCallHook.hook = None
        reviser.release.set()
    data = result(env, panel)
    assert data["status"] == "completed" and data["revision_status"] == "failed"
    assert "did not answer within" in data["error"]
    assert len(reviser.calls) == 1 and len(writer_runs(env)) == 1
    with Session(env[0]) as s:
        assert delivery_guard(s, env[1]) is None


def test_hermes_writer_revision_timeout_never_exceeds_the_transport_timeout(env, monkeypatch):
    """G2: with a Hermes writer the worker waits no longer than HERMES_TIMEOUT_SECONDS."""
    from app.services.adversarial import worker

    monkeypatch.setattr(worker, "REVISION_POLL_SECONDS", 0.1)
    monkeypatch.setattr(
        pws,
        "_resolve_llm_config",
        lambda request: dict(
            provider="hermes",
            model_string="openai/hermes-agent",
            model_used="hermes/ceo",
            timeout=1.5,
        ),
    )
    FakeTransport.behavior = "negative"
    reviser = hung_writer()
    panel = launch(env)
    started = time.monotonic()
    try:
        process_panel(env[0], panel, FakeTransport, reviser)
    finally:
        reviser.release.set()
    assert time.monotonic() - started < 10
    data = result(env, panel)
    assert reviser.calls[0].transport_timeout == 1.5
    assert data["revision_status"] == "failed"
    assert "did not answer within 1.5 seconds" in data["error"]
    field = PanelConfig.model_fields["revision_timeout_seconds"]
    assert "HERMES_TIMEOUT_SECONDS" in (field.description or "")


def test_cancel_while_revising_releases_export_promptly(env, monkeypatch):
    """C08: Cancel during the master revision stops waiting for the writer and frees export."""
    from app.services.adversarial import worker

    monkeypatch.setattr(worker, "REVISION_POLL_SECONDS", 0.1)
    FakeTransport.behavior = "negative"
    reviser = hung_writer()
    panel = launch(env)
    try:
        thread = threading.Thread(
            target=process_panel, args=(env[0], panel, FakeTransport, reviser), daemon=True
        )
        thread.start()
        assert _wait_for(lambda: _panel_status(env, panel) == "revising")
        with Session(env[0]) as s:
            p = s.get(ReviewPanel, panel)
            p.cancel_requested = True
            s.add(p)
            s.commit()
            assert delivery_guard(s, env[1]) is None  # Export is released at once.
        thread.join(5)
        assert not thread.is_alive()  # The worker stopped waiting for the hung writer.
    finally:
        reviser.release.set()
    data = result(env, panel)
    assert data["status"] == "cancelled" and data["revision_status"] is None
    assert len(writer_runs(env)) == 1
    with Session(env[0]) as s:
        correction = s.exec(select(ReviewCorrection)).one()
        assert correction.status == "failed" and "Cancelled" in correction.error


def test_time_limit_after_full_coverage_reports_why_no_revision_ran(env):
    """C15: a panel out of time before the master revision says so instead of a silent skip."""
    FakeTransport.behavior = "negative"
    panel = launch(env)
    LastCallHook.hook = lambda: _backdate(env, panel, "started_at", 3601)
    reviser = writer([("executive_summary", "Proposed approach.")])
    try:
        process_panel(env[0], panel, LastCallHook, reviser)
    finally:
        LastCallHook.hook = None
    data = result(env, panel)
    assert data["rounds"][0]["report"]["coverage_complete"] is True
    assert data["status"] == "completed" and not reviser.calls
    assert data["revision_status"] is None
    assert data["error"] == (
        "Review time limit reached before the master revision; the reviewed draft stays final."
    )


def test_incomplete_coverage_still_gets_one_master_revision(env):
    """C17 (R1): losing reviewers does not skip the revision; it uses the available findings."""
    broken = [
        r.profile for r in PanelConfig().reviewers if r.profile != "adversary-cfo-astra"
    ][:4]

    class PartlyBroken(FakeTransport):
        def review(self, r, packet, *args):
            out = super().review(r, packet, *args)
            if r.profile in broken:
                return ("{invalid",) + tuple(out[1:])
            return out

    FakeTransport.behavior = "negative"  # The CFO on astra answers REVISE.
    reviser = writer([("executive_summary", "Proposed approach with buyer acceptance.")])
    panel = launch(env)
    process_panel(env[0], panel, PartlyBroken, reviser)
    data = result(env, panel)
    report = data["rounds"][0]["report"]
    assert report["coverage_complete"] is False and report["valid_reviews"] == 12
    assert len(FakeTransport.calls) == 12 + 4 * 2
    assert len(reviser.calls) == 1 and data["revision_status"] == "applied"
    assert data["status"] == "completed" and len(writer_runs(env)) == 2


def test_cancel_during_the_review_round_never_revises(env):
    """C18 (R1): a panel cancelled while reviewers run finishes without a master revision."""

    def cancel():
        with Session(env[0]) as s:
            p = s.exec(select(ReviewPanel)).one()
            p.cancel_requested = True
            s.add(p)
            s.commit()

    FakeTransport.behavior = "negative"
    LastCallHook.hook = cancel
    reviser = writer([("executive_summary", "Proposed approach.")])
    panel = launch(env)
    try:
        process_panel(env[0], panel, LastCallHook, reviser)
    finally:
        LastCallHook.hook = None
    data = result(env, panel)
    assert len(FakeTransport.calls) == 16
    assert data["status"] == "cancelled" and data["revision_status"] is None
    assert not data["error"]
    assert not reviser.calls and not WRITER_CALLS
    assert len(writer_runs(env)) == 1 and not data["selected_run_id"]
    with Session(env[0]) as s:
        assert not s.exec(select(ReviewCorrection)).all()
        assert delivery_guard(s, env[1]) is None


def test_concurrent_user_edit_never_overwritten(env):
    class Editing(FakeTransport):
        def review(self, r, packet, *args):
            if r.profile == "adversary-ceo-sol":
                with Session(env[0]) as s:
                    old = _latest_writer_run(s, env[1])
                    raw = json.loads(old.output_json)
                    raw["executive_summary"] = "User edit wins."
                    s.add(
                        AgentRun(
                            proposal_id=env[1],
                            agent_name="proposal_writer",
                            output_json=canonical(raw),
                            status="edited",
                        )
                    )
                    s.commit()
            return super().review(r, packet, *args)

    FakeTransport.behavior = "negative"
    reviser = writer([("executive_summary", "Proposed approach.")])
    panel = launch(env)
    process_panel(env[0], panel, Editing, reviser)
    data = result(env, panel)
    assert not data["selected_run_id"] and data["verdict"] == "BLOCKED"
    assert "changed" in data["error"] and not reviser.calls
    with Session(env[0]) as s:
        assert (
            json.loads(_latest_writer_run(s, env[1]).output_json)["executive_summary"]
            == "User edit wins."
        )


def test_edit_during_master_revision_is_never_overwritten(env):
    FakeTransport.behavior = "negative"
    inner = writer([("executive_summary", "Proposed approach.")])

    def reviser(prepared):
        with Session(env[0]) as s:
            pws.update_latest_proposal_draft(
                s,
                env[1],
                pws.ProposalDraftUpdate(executive_summary="Owner edit during revision."),
            )
        return inner(prepared)

    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert data["revision_status"] == "failed" and not data["selected_run_id"]
    assert "changed during the master revision" in data["error"]
    with Session(env[0]) as s:
        latest = _latest_writer_run(s, env[1])
        assert json.loads(latest.output_json)["executive_summary"].startswith(
            "Owner edit during revision."
        )
        assert latest.status == "edited"


def test_owner_edit_racing_the_revision_save_is_never_hidden(env, monkeypatch):
    """C07: an owner edit that commits while finish() saves the revision stays the latest."""
    from app.services.adversarial import worker

    real_unchanged = worker.unchanged
    state = {"armed": False, "thread": None, "error": None}

    def owner_edit():
        try:
            with Session(env[0]) as s:
                pws.update_latest_proposal_draft(
                    s, env[1], pws.ProposalDraftUpdate(issues_you_face="OWNER EDIT.")
                )
        except Exception as exc:  # pragma: no cover - surfaced below
            state["error"] = exc

    def racing_unchanged(session, panel):
        ok = real_unchanged(session, panel)
        if state["armed"] and state["thread"] is None:
            # finish() has checked the draft; the owner saves an edit right now.
            state["thread"] = threading.Thread(target=owner_edit, daemon=True)
            state["thread"].start()
            time.sleep(0.5)
        return ok

    monkeypatch.setattr(worker, "unchanged", racing_unchanged)
    inner = writer([("executive_summary", "Proposed approach with buyer acceptance.")])

    def reviser(prepared):
        state["armed"] = True  # The next unchanged() call is finish()'s.
        return inner(prepared)

    FakeTransport.behavior = "negative"
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    state["thread"].join(30)
    assert state["error"] is None
    data = result(env, panel)
    assert data["revision_status"] == "applied"
    base, revised, edited = writer_runs(env)
    assert str(revised.id) == data["revision"]["run_id"] and edited.status == "edited"
    with Session(env[0]) as s:
        latest = _latest_writer_run(s, env[1])
        assert latest.id == edited.id
        after = json.loads(latest.output_json)
    # The edit was serialized after the revision, so it carries both changes.
    assert after["issues_you_face"] == "OWNER EDIT."
    assert after["executive_summary"] == "Proposed approach with buyer acceptance."


@pytest.mark.parametrize("failure", ["raise", "invalid_output"])
def test_revision_failure_keeps_base_draft_final_and_exportable(env, failure):
    from app.services.adversarial.dispatch import automatic_result

    FakeTransport.behavior = "negative"

    def reviser(prepared):
        if failure == "raise":
            raise RuntimeError("writer unavailable: secret upstream text")
        return {"edits": "not a list", "summary": ""}

    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert data["status"] == "completed" and data["revision_status"] == "failed"
    assert "Master revision failed" in data["error"]
    assert "secret upstream text" not in data["error"]
    assert data["revision"]["status"] == "failed" and data["revision"]["error"]
    assert not data["selected_run_id"] and len(writer_runs(env)) == 1
    with Session(env[0]) as s:
        correction = s.exec(select(ReviewCorrection)).one()
        assert correction.status == "failed" and correction.candidate_json is None
        assert delivery_guard(s, env[1]) is None
        signal = automatic_result(s, env[1])
        assert signal["terminal"] and signal["revision_status"] == "failed"
        assert signal["finalized_run_id"] == signal["writer_run_id"]
        assert signal["finalized_is_current"]


@pytest.mark.parametrize("interrupted", ["after_writer_answered", "during_writer_call"])
def test_worker_restart_resumes_or_fails_the_revision_without_replay(env, interrupted):
    FakeTransport.behavior = "negative"
    reviser = writer([("executive_summary", "Proposed approach.")])
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    # Simulate a worker that died before finish(): no revision run, panel still revising.
    with Session(env[0]) as s:
        p = s.get(ReviewPanel, panel)
        s.delete(s.get(AgentRun, p.selected_run_id))
        p.status, p.selected_run_id, p.revision_status, p.error = "revising", None, None, None
        s.add(p)
        if interrupted == "during_writer_call":
            c = s.exec(select(ReviewCorrection)).one()
            c.status, c.candidate_json, c.correction_json = "running", None, None
            s.add(c)
        s.commit()
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert len(FakeTransport.calls) == 16 and len(reviser.calls) == 1  # Nothing replayed.
    assert data["status"] == "completed"
    if interrupted == "after_writer_answered":
        assert data["revision_status"] == "applied" and not data["error"]
        assert len(writer_runs(env)) == 2
    else:
        assert data["revision_status"] == "failed" and "interrupted" in data["error"]
        assert data["revision"]["error"].startswith("Interrupted")
        assert len(writer_runs(env)) == 1


def test_writer_with_no_applicable_change_writes_no_duplicate_run(env):
    FakeTransport.behavior = "negative"
    reviser = writer([("executive_summary", EXEC_CLAIM)])  # Same text: no change.
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert data["revision_status"] == "no_applicable_changes"
    assert not data["selected_run_id"] and len(writer_runs(env)) == 1
    # "apply" without any applied change is not counted as applied.
    assert [d["decision"] for d in data["revision"]["decisions"]] == ["owner_needed"]
    assert data["revision"]["decisions"][0]["source"] == "no_change"


def test_per_edit_guards_drop_bad_edits_and_flag_owner_needed(env):
    FakeTransport.behavior = "multi"

    def edits(prepared):
        k = keys_by_quote(prepared)
        return [
            # Protected section: pricing is never editable.
            RevisionEdit(section="pricing", content="Free", finding_keys=[k[MULTI[2][0]]]),
            # New money figure.
            RevisionEdit(
                section="executive_summary",
                content="Proposed pilot for $9,999 with buyer acceptance.",
                finding_keys=[k[EXEC_CLAIM]],
            ),
            # Drops the original scope limitation.
            RevisionEdit(
                section="scope_limitations",
                content=["Acme provides test data."],
                finding_keys=[k["Buyer supplies mailbox access."]],
            ),
            # A good edit that applies.
            RevisionEdit(
                section="issues_you_face",
                content="Manual entry delays purchasing approvals.",
                finding_keys=[k["Manual entry delays purchasing."]],
            ),
            # Duplicate section: the first edit was kept.
            RevisionEdit(section="issues_you_face", content="Second version.", finding_keys=[]),
        ]

    reviser = writer(edits)
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    revision = data["revision"]
    assert data["revision_status"] == "applied"
    assert [e["section"] for e in revision["edits_applied"]] == ["issues_you_face"]
    reasons = {e["section"]: e["reason"] for e in revision["edits_dropped"][:3]}
    assert reasons["pricing"].startswith("Protected section")
    assert reasons["executive_summary"].startswith(
        "Would author a commercial term or figure: Proposed pilot for $9,999"
    )
    assert "scope limitation was dropped" in reasons["scope_limitations"]
    assert revision["edits_dropped"][3]["reason"].startswith("Duplicate edit")
    decisions = {d["summary"].split(":")[0]: d for d in revision["decisions"]}
    assert decisions["clarity"]["decision"] == "apply"
    for category in ("unsupported_claim", "scope_dependency", "scope_clarity"):
        assert decisions[category]["decision"] == "owner_needed"
        assert decisions[category]["source"] == "edit_dropped"
        assert decisions[category]["rationale"].startswith("Edit to ")
    assert revision["counts"] == {
        "applied": 1,
        "declined_outside_offer": 0,
        "owner_needed": 3,
        "not_sent": 0,
    }
    base, revised = writer_runs(env)
    before, after = json.loads(base.output_json), json.loads(revised.output_json)
    assert after["issues_you_face"] == "Manual entry delays purchasing approvals."
    for unchanged_key in ("executive_summary", "scope_limitations", "pricing"):
        assert after[unchanged_key] == before[unchanged_key]
    assert_protected_identical(before, after)


def _prepared(raw, findings=(), not_sent=()):
    return revision_module.RevisionInput(
        panel_id="p",
        base_run_id="b",
        origin_run_id="b",
        template=revision_module.template_of(raw),
        raw=raw,
        request=pws.ProposalWriterRequest(),
        model_used="test-writer",
        prompt="prompt",
        findings=list(findings),
        not_sent=list(not_sent),
        allowed=sorted(revision_module.allowed_sections(raw)),
    )


def _finding(key, severity="high", category="unsupported_claim", owner=False):
    return dict(
        stable_key=key,
        severity=severity,
        category=category,
        location="proposal:line 1",
        proposal_quote="quote " + key,
        explanation="explanation " + key,
        client_impact="impact",
        required_fix="fix",
        owner_evidence_required=owner,
    )


def _figure_raw(env):
    """The Acme draft plus client-facing counts, so the draft holds 48000, 30 and 100."""
    raw = base_raw(env)
    raw["issues_you_face"] = "Acme has 48000 records across 30 sites. Manual entry delays purchasing."
    return raw


# Controller ruling H1: every residual form the re-reviewer found is a commercial sentence.
RESIDUAL_COMMERCIAL = [
    "A 100-percent uptime guarantee.",
    "Payment is 100-percent due at signing.",
    "A 100 per-cent guarantee.",
    "We offer a 100-pct rebate.",
    "Price (USD): 48,000 for the rollout.",
    "Total in USD - 48000.",
    "Fee of 48000 (USD).",
    "A fee of fifteen thousand for the pilot.",
    "₹48,000",
    "a 50-percent deposit",
    "₹48,000 for the rollout.",
    "Rollout fee 48.000,00 €.",
    "We discount 30 points off list.",
    "Saves 100 per cent of rework.",
]


@pytest.mark.parametrize("text", RESIDUAL_COMMERCIAL)
def test_commercial_sentences_cannot_be_authored(env, text):
    """H1 A: a commercial sentence is refused unless the reviewed draft already says it word for
    word, even when every number in it (48000, 30, 100) is already in the draft."""
    raw = _figure_raw(env)
    original = revision_module.original_text(raw)
    assert revision_module.is_commercial(text)
    commercial, _ = revision_module.figure_problems(text, original)
    assert commercial == [" ".join(text.split())]
    prepared = _prepared(raw, [_finding("k1")])
    revision = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="executive_summary",
                content="Proposed approach with buyer acceptance. " + text,
                finding_keys=["k1"],
            )
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert not applied and candidate == raw
    assert dropped[0]["reason"].startswith("Would author a commercial term or figure: ")
    decisions, _ = revision_module.normalise_decisions(
        prepared,
        MasterRevision(
            summary="x",
            decisions=[FindingDecision(stable_key="k1", decision="apply", rationale="ok")],
        ),
        dropped,
        applied,
    )
    assert decisions[0]["decision"] == "owner_needed"
    assert "Would author a commercial term or figure" in decisions[0]["rationale"]


def test_commercial_sentences_already_in_the_draft_and_counts_with_their_words_pass(env):
    """H1: keeping an original sentence that carries $12,000 word for word, and reusing
    "100 hours" next to the same word, are legitimate edits."""
    raw = _figure_raw(env)
    raw["executive_summary"] = (
        "We guarantee flawless delivery. The pilot budget is $12,000 for the first phase."
    )
    prepared = _prepared(raw, [_finding("k1"), _finding("k2")])
    revision = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="executive_summary",
                content="Proposed approach with buyer acceptance.\n\n"
                "The pilot  budget is $12,000 for the first phase.",
                finding_keys=["k1"],
            ),
            RevisionEdit(
                section="overview_objectives",
                content="Acme needs a controlled intake pilot. We provide 100 hours of support.",
                finding_keys=["k2"],
            ),
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert not dropped
    assert [a["section"] for a in applied] == ["executive_summary", "overview_objectives"]
    assert candidate["executive_summary"].endswith("The pilot  budget is $12,000 for the first phase.")
    assert candidate["overview_objectives"].endswith("We provide 100 hours of support.")


def test_numbers_need_the_same_neighbouring_word_in_the_draft(env):
    """H1 B: a number in new text must already be in the draft next to the same word on its
    left or right; packet evidence and JSON keys never license a number."""
    raw = _figure_raw(env)
    original = revision_module.original_text(raw)
    check = lambda text: revision_module.figure_problems(text, original)  # noqa: E731
    assert check("We provide 100 hours of support.") == ([], [])
    assert check("Acme keeps 48,000 records.") == ([], [])  # thousands separator removed
    assert check("The 30 sites go live first.") == ([], [])
    assert check("Phase 7 begins.") == ([], ["7"])
    assert check("Phase ７ begins.") == ([], ["7"])  # full-width digit
    assert check("Acme has 30 records.") == ([], ["30"])  # 30 never sits next to has/records
    assert check("Starts in 2026 over 8 weeks.") == ([], ["2026", "8"])  # evidence licenses nothing
    assert check("FY2029 rollout.") == ([], ["2029"])
    assert check("Phase 150 begins.") == ([], ["150"])  # 150 is a rate, never a phase
    assert check("Phase 15000 begins.") == ([], ["15000"])  # numeric JSON values are not text
    # Internal notes are not client-facing text and license nothing.
    raw["adversarial_estimate_notes"] = ["Phase 7 begins after 12 weeks."]
    original = revision_module.original_text(raw)
    assert check("Phase 7 begins.") == ([], ["7"])


def _edit_overview(raw, text, key="k1"):
    """Apply one overview edit that appends `text` to an ordinary opening sentence."""
    prepared = _prepared(raw, [_finding(key)])
    revision = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="overview_objectives",
                content="Acme needs a controlled intake pilot. " + text,
                finding_keys=[key],
            )
        ],
    )
    return revision_module.apply_edits(prepared, revision)


# Round-3 ruling I1: invisible format characters and look-alike letters are folded away before
# any commercial, figure or review-vocabulary check.
DISGUISED_COMMERCIAL = [
    "Acme has 48000 do\u00adllars in annual savings.",  # soft hyphen
    "Acme has 48000 do\u200bllars in annual savings.",  # zero-width space
    "Acme has 48000 d\u043ellars in annual savings.",  # Cyrillic o
    "Acme has 48000 U\u200bSD in annual savings.",  # zero-width space inside a code
    "Errors drop across 30 perc\u00adent of sites.",  # soft hyphen
    "Errors drop across 30 per\u2060cent of sites.",  # word joiner
    "Acme has 48000 do\u200cll\u200dars in annual savings.",  # zero-width non-joiner and joiner
    "Acme has 48000 \ufeffdollars in annual savings.",  # byte-order mark
    "Acme has 48000 dol\u200elars in annual savings.",  # left-to-right mark
    "Acme has 48000 dol\u202elars in annual savings.",  # bidi override
    "Acme has 48000 \u0501\u043ellars in annual savings.",  # Cyrillic komi de and o
    "Acme has 48000 d\u03bfllars in annual savings.",  # Greek omicron
    "Acme has 48000 U\u0405D in annual savings.",  # Cyrillic DZE
    "Acme has 48000 do\u0301llars in annual savings.",  # combining accent
    "Acme has 48000 do\u200allars in annual savings.",  # hair space inside the word
    "Errors drop across 30 \u0440\u0435rcent of sites.",  # Cyrillic er and ie
    "Training is fr\u0435\u0435.",  # Cyrillic ie in a numberless commitment
    "Acme has 48000 do\u3164llars in annual savings.",  # Hangul filler
    "Hoyack gu\u0430r\u0430ntees a money-back pilot.",
]


@pytest.mark.parametrize("text", DISGUISED_COMMERCIAL)
def test_invisible_characters_and_look_alike_letters_cannot_hide_a_commercial_term(env, text):
    raw = _figure_raw(env)
    assert revision_module.is_commercial(text), repr(text)
    candidate, applied, dropped = _edit_overview(raw, text)
    assert not applied and candidate == raw
    assert dropped[0]["reason"].startswith(revision_module.COMMERCIAL_REASON), dropped


@pytest.mark.parametrize(
    "text",
    [
        "As noted in the adver\u200bsarial review, the scope stays the same.",
        "As noted by the adver\u00adsarial pass, the scope stays the same.",
        "As noted by the \u0430dversarial pass, the scope stays the same.",  # Cyrillic a
        "As noted by the r\u0435vi\u0435w\u0435rs, the scope stays the same.",  # Cyrillic ie
        "As noted by the reviewer\u0455, the scope stays the same.",  # Cyrillic dze
        "Th\u0435 r\u0435d t\u0435am asked for buyer acceptance.",
        "The v\u0435rdict asked for buyer acceptance.",
        "The fin\u200bdings asked for buyer acceptance.",
        "The r\u03c5bric asked for buyer acceptance.",  # Greek upsilon
    ],
)
def test_invisible_characters_and_look_alike_letters_cannot_hide_review_vocabulary(env, text):
    raw = _figure_raw(env)
    candidate, applied, dropped = _edit_overview(raw, text)
    assert not applied and candidate == raw
    assert dropped[0]["reason"].startswith("Mentions the review in client-facing text ("), dropped


def test_normalisation_removes_format_characters_and_folds_look_alikes():
    norm = revision_module._normalise
    assert norm("do\u00adllars") == "dollars"
    assert norm("do\u200b\u200c\u200d\u2060\ufeff\u200e\u200f\u202a\u202cllars") == "dollars"
    assert norm("d\u043ell\u0430rs") == "dollars"  # Cyrillic o and a
    assert norm("\u0405\u0415\u0410") == "sea"  # Cyrillic capitals
    assert norm("\u03c1\u03b5\u03c1 \u03bf\u03bd\u03b5") == "pep ove"  # Greek rho, epsilon, omicron, nu
    assert norm("\u0456\u0458") == "ij"  # Cyrillic i and je
    assert norm("caf\u00e9 do\u0301llars") == "cafe dollars"  # marks dropped
    assert norm("48\u2009000") == "48000"  # thin space as a thousands separator
    assert norm("do\u3164llars do\u115fllars") == "dollars dollars"  # fillers
    assert norm("\uff44\uff4f\uff4c\uff4c\uff41\uff52\uff53") == "dollars"  # full width
    # A real space between words is kept.
    assert norm("Acme  has 48,000 records") == "acme has 48000 records"
    original = revision_module.original_text({"issues_you_face": "Acme has 48000 records."})
    assert revision_module.figure_problems("Acme has 48\u200b000 records.", original) == ([], [])


# Round-3 ruling I2: commitments without a number are commercial sentences too.
NUMBERLESS_COMMERCIAL = [
    "Training is free.",
    "Training is gratis.",
    "Training costs nothing.",
    "Hoyack will not bill for training.",
    "Hoyack covers half the cost of the pilot.",
    "Acme pays half of the amount below.",
    "The price will not increase.",
    "Hoyack will reimburse Acme if the pilot fails.",
    "Hoyack guarantees a money-back pilot.",
    "Hoyack will match any competing quote.",
    "Unlimited support is included.",
    # The rest of the ruling's list.
    "Training is provided for free.",
    "Training is free of charge.",
    "Training is complimentary.",
    "Training is included at no extra cost.",
    "Training comes at no additional cost.",
    "There is no charge for training.",
    "Training is provided without charge.",
    "Hoyack will not charge for training.",
    "Hoyack will not invoice the pilot.",
    "Hoyack won't bill Acme for the pilot.",
    "Training is not billed.",
    "Hoyack waives the onboarding fee.",
    "The setup fee is waived.",
    "Acme is reimbursed for travel.",
    "Hoyack refunds the pilot if it fails.",
    "Acme gets its money back if the pilot fails.",
    "Hoyack will match any other offer.",
    "Hoyack will match any competing price.",
    "Acme gets a price lock.",
    "The pilot includes a price freeze.",
    "The price stays the same next year.",
    "Pricing is locked for the pilot.",
    "Hoyack halves the pilot.",
    "The pilot is halved for Acme.",
    "Acme gets double the support.",
    "Acme gets twice the support.",
    "Acme pays a quarter of the cost.",
    "Acme pays a third of the price.",
    "Acme pays a third of the fee.",
    "Delivery is guaranteed.",
    "Hoyack offers a guarantee on the pilot.",
    "The pilot carries a warranty.",
    "A penalty applies to late delivery.",
    "Acme earns credits toward the rollout.",
    "Acme receives a credit toward the rollout.",
    "Travel is at our expense.",
    "Travel is at Hoyack's expense.",
    "Hoyack will absorb the cost of travel.",
    "Hoyack absorbs travel expenses.",
    "Acme owes nothing for the pilot.",
    "Hoyack caps total spend at the pilot amount.",
    "Training is cost-free.",
    "Training is provided on the house.",
    "Training is on us.",
    "Hoyack throws in extra support.",
    "Acme gets 100 hours thrown in.",
    "Acme gets bonus support hours.",
]


@pytest.mark.parametrize("text", NUMBERLESS_COMMERCIAL)
def test_numberless_commercial_commitments_cannot_be_authored(env, text):
    raw = _figure_raw(env)
    assert revision_module.is_commercial(text), text
    candidate, applied, dropped = _edit_overview(raw, text)
    assert not applied and candidate == raw
    assert dropped[0]["reason"].startswith(revision_module.COMMERCIAL_REASON), dropped


def test_numberless_commercial_sentences_already_in_the_draft_are_kept(env):
    """Removing or keeping a commitment is fine; only authoring a new one is refused."""
    raw = _figure_raw(env)
    raw["overview_objectives"] = (
        "Acme needs a controlled intake pilot. We guarantee flawless delivery. Training is free."
    )
    keep = "Acme needs a controlled intake pilot. We guarantee flawless delivery. Training is free."
    removed = "Acme needs a controlled intake pilot with buyer acceptance."
    for content in (keep + " Buyer supplies mailbox access.", removed):
        prepared = _prepared(raw, [_finding("k1")])
        revision = MasterRevision(
            summary="x",
            edits=[RevisionEdit(section="overview_objectives", content=content, finding_keys=["k1"])],
        )
        candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
        assert not dropped and applied and candidate["overview_objectives"] == content


@pytest.mark.parametrize(
    "text",
    [
        "Hoyack will confirm data access in week one.",
        "The pilot covers 30 sites.",
        "Manual entry delays purchasing today.",
        "The pilot will free up the purchasing team.",
        "Feel free to add approvers during the pilot.",
        "Double entry delays purchasing approvals.",
        "Buyers double-check each posting today.",
        "Paper-free intake replaces manual entry.",
        "Acme reviews credit memos by hand.",
        "Approvals happen at the expense of buyer time.",
        "Half the approvals wait on one buyer.",
        "A third of the sites go live first.",
        "Hoyack will review each posting with Acme staff.",
    ],
)
def test_ordinary_prose_still_applies(env, text):
    raw = _figure_raw(env)
    assert not revision_module.is_commercial(text), text
    candidate, applied, dropped = _edit_overview(raw, text)
    assert not dropped and applied, dropped
    assert candidate["overview_objectives"].endswith(text)


def test_writer_instructions_state_the_round3_rules():
    text = " ".join(revision_module.INSTRUCTIONS.split())
    assert "a commercial commitment, even without a number (free, no charge, will not bill" in text
    assert "next to the same word (a, the, at, of, per and similar words do not count)" in text


def test_function_words_never_license_a_number(env):
    """I3: Rule B ignores stop-word neighbours. The draft has '100 hours at $150/hour', so 'at 150'
    is no licence for 150; '100 hours' is."""
    raw = _figure_raw(env)
    assert "100 hours at $150/hour" in raw["pricing"]
    original = revision_module.original_text(raw)
    assert revision_module.figure_problems("Support is capped at 150 hours.", original) == (
        [],
        ["150"],
    )
    assert revision_module.figure_problems("We provide 100 hours of support.", original) == ([], [])
    for word in revision_module.FUNCTION_WORDS:
        assert not any(word in pair for pair in original.bigrams), word
    candidate, applied, dropped = _edit_overview(raw, "Support is capped at 150 hours.")
    assert not applied and candidate == raw
    assert dropped[0]["reason"].startswith("New figure not in the original draft: 150")
    candidate, applied, dropped = _edit_overview(raw, "We provide 100 hours of support.")
    assert not dropped and applied
    assert candidate["overview_objectives"].endswith("We provide 100 hours of support.")
    # Every listed function word is ignored, on either side of the number.
    raw["issues_you_face"] = "Acme spends 40 of every 60 hours on manual entry."
    original = revision_module.original_text(raw)
    assert revision_module.figure_problems("Approvals take 40 hours.", original) == ([], ["40"])
    assert revision_module.figure_problems("Buyers wait every 60 days.", original) == ([], [])
    assert revision_module.figure_problems("Acme spends 40 days.", original) == ([], [])


@pytest.mark.parametrize(
    "text",
    [
        "We offer a ten percent discount and a fifty thousand dollar cap.",
        "Payment is 100 percent due at signing.",
        "Total investment: USD 150 per month for 15,000 users.",
        "The engagement is $15,000 per month.",
        "Hoyack will deliver the full rollout for USD 48,000 with 100 percent uptime.",
        "Blended rate: $150-175 per hour; total USD99,999.",
        "USD 48,000",
        "48,000 USD",
        "48,000 dollars",
        "175 dollars per hour",
        "$150–175/hour",
        "Between $15,000 and 48,000",
        "15 percent",
        "100 percent uptime",
        "twenty percent",
        "Fifty thousand dollars",
        "USD48,000",
        "EUR9,600",
        "approx.48%",
        "FY2029",
        "SOC2",
        "ISO27001",
        "\uff14\uff18\uff05 faster",  # full-width 48%
        "\uff04\uff14\uff18,000",  # full-width $48,000
        "The pilot costs 100 dollars per hour.",
        "Total: USD 150 for the pilot.",
        "Offered at 9,000 dollars, within your budget.",
        "Offered at 9,000, within your budget.",
        "$48,000",
        "30%",
        "A $2.5M program.",
        "We bill 150 a month for the pilot.",
        "Hoyack waives the deposit.",
        "No retainer is required.",
        "Support is provided free of charge.",
        "The pilot is a fixed-price engagement.",
        "Acme pays 2 installments.",
        "The pilot runs 100 hours per month.",
        "Expect 48k in savings.",
        "Hoyack charges 15000 for the pilot.",
        "The 15,000 total is fixed.",
    ],
)
def test_figure_guard_refuses_new_money_percent_and_glued_figures(env, text):
    """C01/H1: currency symbols, codes and words, percent terms, magnitudes and k/M suffixes,
    rate and price words with a number, always-commercial terms, glued tokens and full-width
    digits are refused unless the reviewed draft already says the sentence word for word."""
    raw = _figure_raw(env)
    original = revision_module.original_text(raw)
    commercial, numbers = revision_module.figure_problems(text, original)
    assert commercial or numbers, text


def test_figure_guard_flags_exactly_the_new_sentences_and_numbers(env):
    raw = _figure_raw(env)
    original = revision_module.original_text(raw)
    check = lambda text: revision_module.figure_problems(text, original)  # noqa: E731
    assert check(
        "Acme keeps 48000 records. Blended rate: $150-175 per hour. Phase 9 follows."
    ) == (["Blended rate: $150-175 per hour."], ["9"])
    # The pricing sentence is in the draft word for word, so it may be repeated.
    assert check("100 hours at $150/hour, total $15,000.") == ([], [])
    assert check("100 hours at $150/hour, total $15,000 .") == (
        ["100 hours at $150/hour, total $15,000 ."],
        [],
    )
    # A whole sentence, never a fragment: clipping a condition changes the commercial term.
    raw["solutions_that_define_success"] = "Hoyack adds $15,000 only if Acme adds a second phase."
    original = revision_module.original_text(raw)
    assert check("Hoyack adds $15,000 only if Acme adds a second phase.") == ([], [])
    assert check("Hoyack adds $15,000") == (["Hoyack adds $15,000"], [])
    # Commercial words without a number are ordinary prose; with one they are commercial.
    assert not revision_module.is_commercial("Manual entry delays invoice processing.")
    assert revision_module.is_commercial("Acme processes 4,000 invoices.")
    assert not revision_module.is_commercial("We provide 100 hours of support.")
    assert not revision_module.is_commercial("Weekly checkpoints keep the 8-week pilot on track.")
    # Clause labels and b2b are not magnitudes; a bare k/M/bn suffix is.
    assert not revision_module.is_commercial("Section L.3b covers b2b intake.")
    assert revision_module.is_commercial("Expect approx.48k in savings.")
    assert revision_module.is_commercial("A 2.5m rollout.")


def test_non_gov_edits_may_quote_only_pricing_amounts(env):
    """C01: like planning's unexpected_amounts, a default draft's narrative may quote only the
    pricing section's amounts (or money its own section already carried), even when the
    sentence itself is already in the draft (H1)."""
    raw = base_raw(env)
    raw["issues_you_face"] = "Manual entry costs Acme about $50,000 a year in rework."
    prepared = _prepared(raw, [_finding("k1")])
    revision = MasterRevision(
        summary="x",
        edits=[
            # Word for word from issues_you_face, but not a pricing amount.
            RevisionEdit(
                section="executive_summary",
                content="Proposed approach. Manual entry costs Acme about $50,000 a year in rework.",
                finding_keys=["k1"],
            ),
            # Its own section already carried the amount.
            RevisionEdit(
                section="issues_you_face",
                content="Manual entry costs Acme about $50,000 a year in rework. Approvals wait.",
                finding_keys=["k1"],
            ),
            # The pricing sentence, word for word.
            RevisionEdit(
                section="overview_objectives",
                content="Acme needs a controlled intake pilot. 100 hours at $150/hour, total $15,000.",
                finding_keys=["k1"],
            ),
            # A reworded commercial sentence is refused before the amount check.
            RevisionEdit(
                section="solutions_that_define_success",
                content="Acme needs a controlled intake pilot for $15,000 at $150/hour.",
                finding_keys=["k1"],
            ),
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert [d["section"] for d in dropped] == ["executive_summary", "solutions_that_define_success"]
    assert dropped[0]["reason"].startswith("Unexpected amount: $50,000 a year")
    assert dropped[1]["reason"].startswith("Would author a commercial term or figure")
    assert [a["section"] for a in applied] == ["issues_you_face", "overview_objectives"]


def test_owner_evidence_gaps_are_never_filled_by_the_writer(env):
    """C11: an edit for owner-evidence findings may only append a qualification, and no edit
    may remove an [Input needed: ...] gap."""
    raw = base_raw(env)
    raw["solutions_that_define_success"] = (
        "Human approval precedes every ERP posting. "
        "[Input needed: named project manager and active security clearance level]"
    )
    prepared = _prepared(
        raw,
        [_finding("own", category="missing_evidence", owner=True), _finding("k2")],
    )
    revision = MasterRevision(
        summary="x",
        edits=[
            # Replaces the gap with an invented fact (and addresses an ordinary finding too).
            RevisionEdit(
                section="solutions_that_define_success",
                content="Human approval precedes every ERP posting. Our named project manager "
                "holds an active Top Secret clearance.",
                finding_keys=["own", "k2"],
            ),
            # Owner-evidence-only edit that rewrites instead of qualifying.
            RevisionEdit(
                section="executive_summary",
                content="We deliver with full credentials on file.",
                finding_keys=["own"],
            ),
            # Owner-evidence-only edit that keeps the text and appends an assumption: allowed.
            RevisionEdit(
                section="issues_you_face",
                content="Manual entry delays purchasing. Volumes are assumed from the discovery call.",
                finding_keys=["own"],
            ),
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    reasons = {d["section"]: d["reason"] for d in dropped}
    assert reasons["solutions_that_define_success"].startswith(
        "Would remove an owner input gap ([Input needed: named project manager"
    )
    assert reasons["executive_summary"].startswith("Owner evidence required")
    assert applied == [{"section": "issues_you_face", "finding_keys": ["own"]}]
    assert candidate["solutions_that_define_success"] == raw["solutions_that_define_success"]


def test_revision_text_is_sanitized_and_never_mentions_the_review(env):
    """C12: revised prose goes through the writer's internal-language sanitizer, and edits that
    talk about the review, reviewers, findings, scores or stable keys are dropped."""
    raw = base_raw(env)
    prepared = _prepared(raw, [_finding("k1"), _finding("abc123def456")])
    revision = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="overview_objectives",
                content="The existing pricing record conflicts with the discovery budget and "
                "should not be sent. Acme needs a controlled, human-approved intake pilot.",
                finding_keys=["k1"],
            ),
            RevisionEdit(
                section="executive_summary",
                content="As the CFO reviewer noted in the adversarial review, the guarantee was removed.",
                finding_keys=["k1"],
            ),
            RevisionEdit(
                section="issues_you_face",
                content="Manual entry delays purchasing (abc123def456).",
                finding_keys=["abc123def456"],
            ),
            RevisionEdit(
                section="scope_limitations",
                content=[
                    "Buyer supplies mailbox access.",
                    "This addresses the finding with a score of ninety.",
                ],
                finding_keys=["k1"],
            ),
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert [a["section"] for a in applied] == ["overview_objectives"]
    leaked = revision.edits[0].content
    assert candidate["overview_objectives"] == pws._remove_internal_language(leaked)
    assert "should not be sent" not in candidate["overview_objectives"]
    assert candidate["overview_objectives"].endswith(
        "Acme needs a controlled, human-approved intake pilot."
    )
    reasons = {d["section"]: d["reason"] for d in dropped}
    assert set(reasons) == {"executive_summary", "issues_you_face", "scope_limitations"}
    assert all(r.startswith("Mentions the review") for r in reasons.values())
    # Vocabulary the draft already used is not review meta.
    raw2 = dict(raw, issues_you_face="Approvals wait for the review step.")
    ok = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="issues_you_face",
                content="Approvals wait for the review step, which delays purchasing.",
            )
        ],
    )
    _, applied, dropped = revision_module.apply_edits(_prepared(raw2), ok)
    assert not dropped and applied


REVIEW_META_SENTENCES = [
    "As flagged in the adversarial review, the uptime guarantee was removed.",
    "We took an adversarial look at the scope.",  # "adversarial" is only a JSON key name
    "Our internal review panel of executives approved this approach.",
    "A red-team exercise validated the approach.",
    "The verdict was to remove the guarantee.",
    "The rubric favours a controlled pilot.",
    "The approach scored well.",
    "The review removed the uptime guarantee.",
    "Seen through the CFO lens, the pilot is controlled.",
    "These findings shaped the pilot.",
    "Reviewers asked for buyer acceptance.",
]


@pytest.mark.parametrize("sentence", REVIEW_META_SENTENCES)
def test_review_vocabulary_is_licensed_only_by_client_facing_text(env, sentence):
    """H2: the allowed vocabulary comes from the draft's client-facing text values, never from
    JSON key names (adversarial_estimate_notes) or internal notes."""
    raw = base_raw(env)
    assert "adversarial_estimate_notes" in raw
    if "adversarial look" not in sentence:
        raw["adversarial_estimate_notes"] = [
            "Adversarial reviewers flagged the guarantee; the review panel verdict and rubric "
            "scores came from the red team and the CFO lens findings."
        ]
        raw["research_plan"] = ["The review removed the uptime guarantee."]
    prepared = _prepared(raw, [_finding("k1")])
    revision = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="executive_summary",
                content="Proposed approach with buyer acceptance. " + sentence,
                finding_keys=["k1"],
            )
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert not applied and candidate["executive_summary"] == raw["executive_summary"]
    assert dropped[0]["reason"].startswith("Mentions the review in client-facing text (")


def test_review_vocabulary_the_client_facing_draft_already_uses_is_allowed(env):
    raw = base_raw(env)
    raw["issues_you_face"] = "Invoices flagged as exceptions wait for the review step."
    prepared = _prepared(raw, [_finding("k1")])
    revision = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="issues_you_face",
                content="Invoices flagged as exceptions wait for the review step, which delays "
                "purchasing.",
                finding_keys=["k1"],
            )
        ],
    )
    _, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert not dropped and applied


GOV_KEPT = (
    "The existing record-keeping system is paper based and must be digitized. "
    "We provide 100 hours of support in monthly blocks."
)


def test_gov_revision_text_is_never_run_through_the_default_sanitizer(env):
    """H2: the default writer's internal-language sanitizer is never applied to Gov sections."""
    raw = _gov_draft(env, unresolved=False)
    section = next(s for s in raw["sections"] if s["id"] == "technical_approach")
    section["content"] = GOV_KEPT
    prepared = _prepared(raw, [_finding("k1")])
    content = GOV_KEPT + " Integration testing precedes go-live."
    revision = MasterRevision(
        summary="x",
        edits=[RevisionEdit(section="technical_approach", content=content, finding_keys=["k1"])],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert not dropped and applied == [{"section": "technical_approach", "finding_keys": ["k1"]}]
    after = next(s for s in candidate["sections"] if s["id"] == "technical_approach")
    assert after["content"] == content


def test_default_sanitizer_keeps_sentences_already_in_the_draft(env):
    """The sanitizer cleans only new sentences: an owner-edited sentence it would otherwise
    strip survives a revision that keeps it, and new internal language is still removed."""
    raw = base_raw(env)
    raw["issues_you_face"] = GOV_KEPT
    prepared = _prepared(raw, [_finding("k1")])
    revision = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="issues_you_face",
                content=GOV_KEPT
                + " The prior estimate conflicts with the budget and should not be sent."
                + " Manual entry delays purchasing.",
                finding_keys=["k1"],
            )
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert not dropped and applied
    assert candidate["issues_you_face"].startswith(GOV_KEPT)
    assert "should not be sent" not in candidate["issues_you_face"]
    assert candidate["issues_you_face"].endswith("Manual entry delays purchasing.")


def test_scope_limitations_may_only_append_and_signature_is_kept(env):
    raw = base_raw(env)
    raw["executive_summary"] = pws._ensure_executive_signature(EXEC_CLAIM)
    prepared = _prepared(raw, [_finding("k1")])
    revision = MasterRevision(
        summary="Qualify",
        edits=[
            RevisionEdit(
                section="scope_limitations",
                content=["Buyer supplies mailbox access.", "Uptime targets are not included."],
                finding_keys=["k1", "unknown-key"],
            ),
            RevisionEdit(
                section="executive_summary",
                content="Proposed approach with buyer acceptance.",
                finding_keys=["k1"],
            ),
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert not dropped
    assert applied[0] == {"section": "scope_limitations", "finding_keys": ["k1"]}
    assert candidate["scope_limitations"] == [
        "Buyer supplies mailbox access.",
        "Uptime targets are not included.",
    ]
    # The executive signature (with its phone numbers) is kept, not flagged as new figures.
    assert candidate["executive_summary"] == pws._ensure_executive_signature(
        "Proposed approach with buyer acceptance."
    )
    assert candidate["executive_summary"].count("Brandon Cross") == 1
    assert_protected_identical(raw, candidate)
    # A writer that repeats the signature does not duplicate it.
    again = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(
                section="executive_summary",
                content=pws._ensure_executive_signature("Proposed approach."),
            )
        ],
    )
    candidate, _, dropped = revision_module.apply_edits(prepared, again)
    assert not dropped and candidate["executive_summary"].count("Brandon Cross") == 1
    # Text where a list is required, and a reworded limitation, are dropped.
    bad = MasterRevision(
        summary="x",
        edits=[
            RevisionEdit(section="scope_limitations", content="Buyer supplies access."),
            RevisionEdit(section="overview_objectives", content="  "),
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, bad)
    assert candidate == raw and not applied and len(dropped) == 2


def test_protected_change_is_refused_even_if_a_guard_is_bypassed(env):
    raw = base_raw(env)
    candidate = json.loads(canonical(raw))
    candidate["pricing_model"]["total_budget"] = 1
    with pytest.raises(revision_module.ProtectedChange):
        revision_module._assert_protected(
            raw, candidate, revision_module.DEFAULT_FIELDS, False
        )


def test_protected_change_fails_the_revision_end_to_end(env, monkeypatch):
    """C13 (R5): if a per-edit guard ever lets a protected change through, apply_edits' final
    assertion refuses the whole revision: no new run, the reviewed draft stays final."""
    real_set = revision_module._set_section

    def leaky_set(raw, section, content, gov):
        real_set(raw, section, content, gov)
        raw["pricing_model"]["total_budget"] = 1  # A guard bypass that touches pricing.

    monkeypatch.setattr(revision_module, "_set_section", leaky_set)
    FakeTransport.behavior = "negative"
    reviser = writer([("executive_summary", "Proposed approach with buyer acceptance.")])
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert len(reviser.calls) == 1 and data["status"] == "completed"
    assert data["revision_status"] == "failed"
    assert "protected change" in data["error"] and not data["selected_run_id"]
    assert len(writer_runs(env)) == 1
    with Session(env[0]) as s:
        assert json.loads(_latest_writer_run(s, env[1]).output_json)["pricing_model"][
            "total_budget"
        ] == 15000
        assert delivery_guard(s, env[1]) is None


def test_an_edit_that_fails_validation_is_dropped_and_the_rest_apply(env, monkeypatch):
    """C13 (R5): the per-edit parse_draft drops only the bad edit."""
    real_parse = revision_module.parse_draft

    def strict_parse(raw):
        if "BREAKS-VALIDATION" in str(raw.get("executive_summary")):
            raise ValueError("invalid draft")
        return real_parse(raw)

    monkeypatch.setattr(revision_module, "parse_draft", strict_parse)
    raw = base_raw(env)
    prepared = _prepared(raw, [_finding("k1"), _finding("k2")])
    revision = MasterRevision(
        summary="Two edits",
        edits=[
            RevisionEdit(
                section="executive_summary",
                content="Proposed approach BREAKS-VALIDATION.",
                finding_keys=["k1"],
            ),
            RevisionEdit(
                section="issues_you_face",
                content="Manual entry delays purchasing approvals.",
                finding_keys=["k2"],
            ),
        ],
    )
    candidate, applied, dropped = revision_module.apply_edits(prepared, revision)
    assert applied == [{"section": "issues_you_face", "finding_keys": ["k2"]}]
    assert dropped == [
        {
            "section": "executive_summary",
            "reason": "The edited draft does not validate.",
            "finding_keys": ["k1"],
        }
    ]
    assert candidate["executive_summary"] == raw["executive_summary"]
    assert candidate["issues_you_face"] == "Manual entry delays purchasing approvals."


def test_decisions_are_normalised_exactly_once():
    raw = dict(template_key="default")
    findings = [
        _finding("k1"),
        _finding("k2"),
        _finding("k3"),
        _finding("k4"),
        _finding("k5", category="deterministic_guard", owner=True),
    ]
    prepared = _prepared(raw, findings, not_sent=[_finding("k6", severity="low")])
    revision = MasterRevision(
        summary="Decisions",
        decisions=[
            FindingDecision(stable_key="k1", decision="apply", rationale="first"),
            FindingDecision(
                stable_key="k1",
                decision="decline_outside_offer",
                rationale="duplicate",
                offer_basis="x",
            ),
            FindingDecision(stable_key="zzz", decision="apply", rationale="unknown key"),
            FindingDecision(stable_key="k2", decision="decline_outside_offer", rationale="no basis"),
            FindingDecision(
                stable_key="k3",
                decision="decline_outside_offer",
                rationale="Uptime SLAs are excluded.",
                offer_basis="Campaign exclusion: no uptime guarantees.",
            ),
            FindingDecision(stable_key="k5", decision="apply", rationale="qualified"),
        ],
    )
    applied = [{"section": "executive_summary", "finding_keys": ["k1", "k5"]}]
    decisions, counts = revision_module.normalise_decisions(prepared, revision, [], applied)
    by_key = {d["stable_key"]: d for d in decisions}
    assert [d["stable_key"] for d in decisions] == ["k1", "k2", "k3", "k4", "k5", "k6"]
    assert by_key["k1"]["decision"] == "apply" and by_key["k1"]["rationale"] == "first"
    assert by_key["k2"]["decision"] == "owner_needed"
    assert by_key["k2"]["source"] == "decline_without_basis"
    assert by_key["k3"]["decision"] == "decline_outside_offer"
    assert by_key["k3"]["offer_basis"] == "Campaign exclusion: no uptime guarantees."
    assert by_key["k4"] == dict(
        by_key["k4"], decision="owner_needed", rationale="No decision from writer.", source="missing"
    )
    assert by_key["k5"]["decision"] == "owner_needed" and by_key["k5"]["source"] == "owner_evidence"
    assert by_key["k6"]["decision"] == "not_sent"
    assert counts == {
        "applied": 1,
        "declined_outside_offer": 1,
        "owner_needed": 3,
        "not_sent": 1,
    }
    # Without an applied change, "apply" cannot stand.
    decisions, counts = revision_module.normalise_decisions(prepared, revision, [], [])
    assert decisions[0]["decision"] == "owner_needed" and decisions[0]["source"] == "no_change"
    # Nor when the applied edits never reference the finding (C09).
    other = [{"section": "issues_you_face", "finding_keys": ["k3"]}]
    decisions, counts = revision_module.normalise_decisions(prepared, revision, [], other)
    assert decisions[0]["decision"] == "owner_needed" and decisions[0]["source"] == "no_edit"
    assert decisions[0]["rationale"].startswith("Marked apply, but no applied edit")
    assert counts["applied"] == 0


def test_apply_without_an_edit_for_that_finding_is_owner_needed(env):
    """C09: one edit for one finding never reports the other 'apply' findings as applied."""
    FakeTransport.behavior = "multi"

    def edits(prepared):
        k = keys_by_quote(prepared)
        return [
            RevisionEdit(
                section="issues_you_face",
                content="Manual entry delays purchasing approvals.",
                finding_keys=[k["Manual entry delays purchasing."]],
            )
        ]

    reviser = writer(edits)  # Marks every finding "apply".
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    revision = data["revision"]
    assert data["revision_status"] == "applied"
    assert revision["counts"]["applied"] == 1 and revision["counts"]["owner_needed"] == 3
    unedited = [d for d in revision["decisions"] if d["category"] != "clarity"]
    assert {d["source"] for d in unedited} == {"no_edit"}
    assert any(d["severity"] == "high" for d in unedited)


def test_prompt_cap_drops_lowest_severity_first_and_truncates():
    compact = revision_module.compact_findings(
        [
            dict(_finding("low", "low"), explanation="x" * 5000),
            _finding("crit", "critical"),
            _finding("med", "medium"),
            _finding("high", "high"),
            _finding("high", "high"),  # duplicate key ignored
        ]
    )
    assert [f["stable_key"] for f in compact] == ["crit", "high", "med", "low"]
    assert len(compact[-1]["explanation"]) <= revision_module.FIELD_LIMIT
    assert set(compact[0]) == {
        "stable_key",
        "severity",
        "category",
        "location",
        "proposal_quote",
        "explanation",
        "client_impact",
        "required_fix",
        "owner_evidence_required",
    }
    head, _, _ = revision_module.compose_prompt("ctx", {}, [], ["executive_summary"])
    one = len(revision_module.canonical(compact[0]).encode()) + 1
    two = one + len(revision_module.canonical(compact[1]).encode()) + 1
    cap = len(head.encode()) + 2 + two
    prompt, sent, not_sent = revision_module.compose_prompt(
        "ctx", {}, compact, ["executive_summary"], cap=cap
    )
    assert [f["stable_key"] for f in sent] == ["crit", "high"]
    assert [f["stable_key"] for f in not_sent] == ["med", "low"]
    assert len(prompt.encode()) <= cap
    # Critical and high findings are always sent, even past the cap (C10).
    _, sent, not_sent = revision_module.compose_prompt("ctx", {}, compact, [], cap=10)
    assert [f["stable_key"] for f in sent] == ["crit", "high"] and len(not_sent) == 2
    # Without critical or high findings, the most severe one is still sent.
    _, sent, _ = revision_module.compose_prompt("ctx", {}, compact[2:], [], cap=10)
    assert [f["stable_key"] for f in sent] == ["med"]


LONG_NOTES = "Transcript line from the discovery call. " * 2500  # ~100 KB
LONG_RFP = "RFP requirement text. " * 3000  # ~66 KB
OWNER_CONSTRAINT = "OWNER-CONSTRAINT-MARKER: never promise on-site staff or 24/7 support."
GOV_QUOTE = "Proposed Acme approach for Technical Approach."
PRICE_INSTRUCTION = (
    "Authoritative price section (do not change it; do not repeat amounts elsewhere):"
)
TRUNCATED_RE = re.compile(r"\[truncated \d+ chars\]")


class GovTechnicalReviewers(FakeTransport):
    """cfo-astra and every other reviewer raise one concern on the Gov technical approach."""

    def review(self, r, packet, *args):
        out, model, usage, metadata = super().review(r, packet, *args)
        finding = concern(packet, quote=GOV_QUOTE, category="technical_architecture")
        return (
            canonical(dict(CLEAN, verdict="REVISE", findings=[finding])),
            model,
            usage,
            metadata,
        )


def _long_default_inputs(env, monkeypatch):
    """~100 KB of proposal notes, a long transcript answer, a campaign and the owner boundary."""
    from app.models import Campaign

    campaign = Campaign(
        name="Intake pilots",
        description="Controlled intake pilots.",
        default_deliverables_json=json.dumps(["CAMPAIGN-DELIVERABLE-MARKER: intake workflow map"]),
        default_exclusions_json=json.dumps(["CAMPAIGN-EXCLUSION-MARKER: no 24/7 support desk"]),
        default_pricing_method="t_and_m",
    )
    # SQLite cannot look a Campaign up by its string id; pin the lookup.
    monkeypatch.setattr(pws, "_proposal_campaigns", lambda _proposal: [campaign])
    with Session(env[0]) as s:
        proposal = s.get(Proposal, env[1])
        proposal.notes = LONG_NOTES
        s.add(proposal)
        qa = s.exec(select(QARecord)).one()
        qa.answer = qa.answer + " " + "Long discovery transcript answer. " * 1000
        s.add(qa)
        s.commit()
    raw = base_raw(env)
    set_draft(
        env,
        raw,
        dict(adversarial_constraints=OWNER_CONSTRAINT, target_budget=15000, pricing_method="t_and_m"),
    )
    return raw


def _long_gov_inputs(env, notes="Evidence note from the site visit. " * 2000):
    """A Gov draft whose RFP is ~66 KB, with long evidence notes and the owner boundary."""
    raw = _gov_draft(env, unresolved=False)
    raw["bid_context"]["instructions"] = LONG_RFP
    evidence = dict(
        proposal="Acme intake pilot",
        buyer="Acme",
        notes=notes,
        discovery=[{"source": "QA:1", "question": "Scope?", "answer": "Intake pilot. " * 300}],
        bid_context={"instructions": LONG_RFP},
        campaign_scope=[
            {
                "description": "CAMPAIGN-SCOPE-MARKER: intake pilots only",
                "deliverables": json.dumps(["CAMPAIGN-DELIVERABLE-MARKER: intake workflow map"]),
            }
        ],
        constraints=OWNER_CONSTRAINT,
        target_budget=15000,
        engagement_kind="implementation",
    )
    set_draft(
        env,
        raw,
        dict(evidence=evidence, adversarial_constraints=OWNER_CONSTRAINT, target_budget=15000),
    )
    return raw


def _assert_offer_boundary(prompt, gov):
    """H3: the boundary parts are always sent whole."""
    assert OWNER_CONSTRAINT in prompt
    assert "CAMPAIGN-DELIVERABLE-MARKER: intake workflow map" in prompt
    if gov:
        assert revision_module.GOV_RULES in prompt
        assert "CAMPAIGN-SCOPE-MARKER: intake pilots only" in prompt
        assert '"target_budget": 15000' in prompt
        assert PRICE_INSTRUCTION in prompt and "$15,000 authoritative total." in prompt
    else:
        assert "CAMPAIGN-EXCLUSION-MARKER: no 24/7 support desk" in prompt
        assert "Target client budget: 15000" in prompt
        assert "Selected pricing method: t_and_m" in prompt
        assert "Client blended billing rate: $125.00/hour" in prompt
        assert "Writing rules:\n- Preserve Hoyack's founder-led, practical style." in prompt
        assert "Do not render internal adversarial debate, superseded estimates" in prompt
        assert "Discovery record:\n- Acme RFP (synthetic): A proposed eight-week intake pilot." in prompt


def _revision_record(env):
    with Session(env[0]) as s:
        return json.loads(s.exec(select(ReviewCorrection)).one().correction_json)


@pytest.mark.parametrize("gov", [False, True])
def test_prompt_cap_trims_free_text_never_the_offer_boundary(env, monkeypatch, gov):
    """H3 (C10): long free text (notes, Q&A answers, RFP) is cut to bounded excerpts with a
    "[truncated N chars]" marker; the offer boundary is sent whole and every critical and high
    finding is still sent."""
    long = "y" * 3000
    findings = [
        dict(_finding(f"k{i:02d}", sev), explanation=long, client_impact=long, required_fix=long)
        for i, sev in enumerate(["critical", "critical"] + ["high"] * 4 + ["medium"] * 6)
    ]
    compact = revision_module.compact_findings(findings)
    raw = _long_gov_inputs(env) if gov else _long_default_inputs(env, monkeypatch)
    allowed = revision_module.allowed_sections(raw)
    with Session(env[0]) as s:
        proposal = s.get(Proposal, env[1])
        client = s.get(Client, proposal.client_id)
        qa = list(s.exec(select(QARecord)).all())
        origin = _latest_writer_run(s, env[1])
        request = pws._writer_request_from_run(origin)

        def build(limit):
            return revision_module.writer_context(
                s, proposal, client, qa, None, request, raw, origin, excerpt_chars=limit
            )

        whole = build(None)
        context = revision_module.fit_context(build, raw, compact, allowed)
        prompt, sent, not_sent = revision_module.compose_prompt(context, raw, compact, allowed)
    assert len(whole.text.encode()) > 100_000 and not whole.truncated
    assert context.truncated and context.excerpt_chars is not None
    _assert_offer_boundary(prompt, gov)
    assert TRUNCATED_RE.search(prompt)
    assert {"k00", "k01", "k02", "k03", "k04", "k05"} <= {f["stable_key"] for f in sent}
    assert len(prompt.encode()) <= revision_module.PROMPT_CAP_BYTES
    if gov:
        # The RFP is an excerpt in the evidence, so the draft never points at it as present.
        assert revision_module.BID_CONTEXT_OMITTED not in prompt
        assert prompt.count("RFP requirement text.") < 3000


def test_context_excerpt_marks_what_it_cut():
    assert pws.context_excerpt("abcdef", None) == "abcdef"
    assert pws.context_excerpt("abcdef", 6) == "abcdef"
    assert pws.context_excerpt("abcdef", 2) == "ab [truncated 4 chars]"
    assert pws.context_excerpt(None, 2) is None


def test_gov_rfp_sent_whole_is_pointed_at_once(env):
    """The draft view replaces bid_context with a pointer only when the evidence carries it
    whole; otherwise the draft shows its own excerpt (H3)."""
    raw = _gov_draft(env, unresolved=False)
    raw["bid_context"]["instructions"] = "Short RFP requirement text."
    view_raw = dict(raw)
    whole = revision_module.WriterContext(text="ctx", bid_context_whole=True)
    view = revision_module._draft_view(view_raw, whole)
    assert view["bid_context"] == revision_module.BID_CONTEXT_OMITTED
    raw["bid_context"]["instructions"] = LONG_RFP
    cut = revision_module.WriterContext(text="ctx", excerpt_chars=1000, truncated=True)
    view = revision_module._draft_view(raw, cut)
    assert view["bid_context"]["instructions"].startswith(LONG_RFP[:1000])
    assert view["bid_context"]["instructions"].endswith(
        f" [truncated {len(LONG_RFP) - 1000} chars]"
    )
    plain = revision_module._draft_view(raw, "Evidence: " + json.dumps({"bid_context": {}}))
    assert plain["bid_context"]["instructions"] == LONG_RFP  # Never a pointer from a guess.


def test_long_gov_rfp_keeps_the_offer_boundary_end_to_end(env):
    """H3 pin: a Gov draft with a 66 KB RFP (and long evidence notes) is revised with the
    campaign scope, constraints, target budget, Gov rules and the price instruction."""
    _long_gov_inputs(env)
    reviser = writer([("technical_approach", "Proposed Acme approach with weekly buyer checkpoints.")])
    panel = launch(env)
    process_panel(env[0], panel, GovTechnicalReviewers, reviser)
    data = result(env, panel)
    prepared = reviser.calls[0]
    _assert_offer_boundary(prepared.prompt, gov=True)
    assert TRUNCATED_RE.search(prepared.prompt) and prepared.context_truncated
    assert revision_module.BID_CONTEXT_OMITTED not in prepared.prompt
    assert len(prepared.prompt.encode()) <= revision_module.PROMPT_CAP_BYTES
    assert data["revision_status"] == "applied"
    record = _revision_record(env)
    assert record["context_truncated"] is True and record["prompt_over_cap"] is False
    assert data["revision"]["context_truncated"] is True
    assert data["revision"]["prompt_over_cap"] is False


def test_gov_rfp_that_fits_is_sent_whole_end_to_end(env):
    """Without trimming the RFP is sent whole in the evidence and the draft points at it."""
    _long_gov_inputs(env, notes="Short note.")
    reviser = writer([("technical_approach", "Proposed Acme approach with weekly buyer checkpoints.")])
    panel = launch(env)
    process_panel(env[0], panel, GovTechnicalReviewers, reviser)
    prompt = reviser.calls[0].prompt
    _assert_offer_boundary(prompt, gov=True)
    assert LONG_RFP in prompt and prompt.count(LONG_RFP) == 1
    assert revision_module.BID_CONTEXT_OMITTED in prompt
    assert not TRUNCATED_RE.search(prompt) and not reviser.calls[0].context_truncated
    assert _revision_record(env)["context_truncated"] is False


def test_long_notes_keep_the_offer_boundary_end_to_end(env, monkeypatch):
    """H3 pin: a default draft with ~100 KB of notes is revised with the campaign scope,
    constraints, target budget, pricing method and rate, and the writing rules."""
    _long_default_inputs(env, monkeypatch)
    with Session(env[0]) as s:
        c = s.exec(select(AgentConfig)).first()
        cfg = json.loads(c.settings_json)
        # The notes are in the review packet too; raise the reviewer capacity for this case.
        cfg.update(max_packet_bytes=500000, context_window_tokens=1000000, token_budget=3000000)
        c.settings_json = canonical(cfg)
        s.add(c)
        s.commit()
    FakeTransport.behavior = "negative"
    reviser = writer([("executive_summary", "Proposed approach with buyer acceptance.")])
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    prepared = reviser.calls[0]
    _assert_offer_boundary(prepared.prompt, gov=False)
    assert TRUNCATED_RE.search(prepared.prompt) and prepared.context_truncated
    assert LONG_NOTES not in prepared.prompt
    assert len(prepared.prompt.encode()) <= revision_module.PROMPT_CAP_BYTES
    assert data["revision_status"] == "applied"
    assert _revision_record(env)["context_truncated"] is True
    assert data["revision"]["context_truncated"] is True


def test_not_sent_findings_are_reported_by_the_worker(env, monkeypatch):
    monkeypatch.setattr(revision_module, "PROMPT_CAP_BYTES", 1)
    FakeTransport.behavior = "multi"
    reviser = writer([("issues_you_face", "Manual entry delays purchasing approvals.")])
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    # Both high findings are always sent; the medium and low ones are not (C10).
    assert [f["severity"] for f in reviser.calls[0].findings] == ["high", "high"]
    assert data["revision"]["counts"]["not_sent"] == 2
    assert {d["decision"] for d in data["revision"]["decisions"][2:]} == {"not_sent"}
    with Session(env[0]) as s:
        record = json.loads(s.exec(select(ReviewCorrection)).one().correction_json)
        assert record["prompt_over_cap"] is True
    assert data["revision"]["prompt_over_cap"] is True


def _planning_draft(env):
    from app.schemas.planning import PlanningScopeInputs
    from app.services import planning_writer_service as planning
    from app.services.pricing.planning import price_planning_scope

    scope = PlanningScopeInputs(engagement_kind="greenfield", functional_areas=3)
    table = price_planning_scope(scope, 150)
    raw = base_raw(env)
    raw.update(
        pricing=planning.render_planning_pricing_markdown(table, pws.PRICING_PAYMENT_TERMS),
        pricing_model=None,
        research_plan=[],
        planning_table=table.model_dump(mode="json"),
        planning_scope=scope.model_dump(mode="json"),
    )
    return raw


def test_planning_revision_rests_per_planning_guard_and_keeps_the_table(env):
    raw = _planning_draft(env)
    set_draft(env, raw)
    FakeTransport.behavior = "correctable"
    reviser = writer(
        [
            ("executive_summary", "Proposed planning sprint with buyer acceptance."),
            # The rate row is in the draft word for word (H1 passes), but the billing rate is
            # not allowed in narrative planning text.
            ("overview_objectives", "Acme needs a controlled intake pilot.\n| Billing rate | $150/hr |"),
        ]
    )
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert reviser.calls[0].template == "planning"
    assert data["revision_status"] == "applied"
    assert [e["section"] for e in data["revision"]["edits_applied"]] == ["executive_summary"]
    assert data["revision"]["edits_dropped"][0]["reason"].startswith("Planning price guard")
    base, revised = writer_runs(env)
    before, after = json.loads(base.output_json), json.loads(revised.output_json)
    assert_protected_identical(before, after)
    assert after["planning_table"] == before["planning_table"]
    assert after["planning_scope"] == before["planning_scope"]
    assert revised.status == "completed" and revised.error_message is None
    assert json.loads(revised.input_json)["review_reasons"] == []


def test_planning_resting_status_is_the_planning_guard_result(env):
    from app.services import planning_writer_service as planning

    raw = _planning_draft(env)
    assert revision_module.resting_status(raw) == ("completed", None, {"review_reasons": []})
    raw["issues_you_face"] = "A $9,000 budget is assumed."
    status, error, fields = revision_module.resting_status(raw)
    assert status == "needs_review" and error.startswith(planning.UNEXPECTED_PRICE_REASON)
    assert fields["review_reasons"] == ["issues_you_face: $9,000"]


def _gov_draft(env, unresolved):
    from app.schemas.gov import GovProposalDraft, GovSection, ReviewItem
    from app.services.document_profiles import GOV_SECTIONS

    with Session(env[0]) as s:
        p = s.get(Proposal, env[1])
        p.proposal_template = "gov"
        s.add(p)
        s.commit()
    draft = GovProposalDraft(
        sections=[
            GovSection(
                id=d.id,
                title=d.title,
                content=f"Proposed Acme approach for {d.title}."
                if d.id != "price_cost"
                else "$15,000 authoritative total.",
            )
            for d in GOV_SECTIONS
        ],
        review_items=[
            ReviewItem(
                id="model:technical_approach:1",
                kind="missing_information",
                section_id="technical_approach",
                explanation="Confirm the buyer's ERP version.",
            )
        ]
        if unresolved
        else [],
        commercial_variant="t_and_m",
        engagement_kind="implementation",
        cover={
            "title": "Acme (synthetic)",
            "buyer": "Acme",
            "prepared_by": "Synthetic Vendor",
            "date": "2026-10-11",
            "version": "1",
        },
        pricing_snapshot={"cost_model": base_raw(env)["pricing_model"]},
        attach_msa=True,
        msa_text="Synthetic supplied contract attachment.",
    )
    return draft.model_dump()


@pytest.mark.parametrize("unresolved", [False, True])
def test_gov_revision_rests_per_review_items_and_guards_sections(env, unresolved):
    raw = _gov_draft(env, unresolved)
    set_draft(env, raw)
    quote = "Proposed Acme approach for Technical Approach."

    class GovReviewers(FakeTransport):
        def review(self, r, packet, *args):
            out, model, usage, metadata = super().review(r, packet, *args)
            finding = concern(packet, quote=quote, category="technical_architecture")
            return (
                canonical(dict(CLEAN, verdict="REVISE", findings=[finding])),
                model,
                usage,
                metadata,
            )

    reviser = writer(
        [
            ("technical_approach", "Proposed Acme approach with weekly buyer checkpoints."),
            ("price_cost", "Free."),
            # Word for word from price_cost (H1 passes); money outside price_cost is a Gov item.
            ("quality_risk", "$15,000 authoritative total."),
        ]
    )
    panel = launch(env)
    process_panel(env[0], panel, GovReviewers, reviser)
    data = result(env, panel)
    assert reviser.calls[0].template == "gov"
    assert "Authoritative price section" in reviser.calls[0].prompt
    assert data["revision_status"] == "applied"
    assert [e["section"] for e in data["revision"]["edits_applied"]] == ["technical_approach"]
    reasons = [e["reason"] for e in data["revision"]["edits_dropped"]]
    assert reasons[0].startswith("Protected section")
    assert reasons[1].startswith("Would add a Gov review item")
    base, revised = writer_runs(env)
    before, after = json.loads(base.output_json), json.loads(revised.output_json)
    sections = {s["id"]: s for s in after["sections"]}
    assert sections["technical_approach"]["content"] == (
        "Proposed Acme approach with weekly buyer checkpoints."
    )
    for old in before["sections"]:
        if old["id"] != "technical_approach":
            assert sections[old["id"]] == old
    for key in before:
        if key != "sections":
            assert canonical(before[key]) == canonical(after[key]), key
    assert after["review_items"] == before["review_items"]
    assert "Brandon Cross" not in sections["executive_summary"]["content"]
    assert revised.status == ("needs_review" if unresolved else "completed")
    if unresolved:
        decisions = data["revision"]["decisions"]
        guard = [d for d in decisions if d["category"] == "deterministic_guard"]
        assert guard and all(d["decision"] == "owner_needed" for d in guard)


def test_gov_pass_reviews_with_application_issues_are_valid_and_revised(env):
    """Controller ruling G1: a reviewer PASS is valid even when the packet carries
    deterministic issues; the application findings still block the round and reach the writer."""
    raw = _gov_draft(env, unresolved=True)
    set_draft(env, raw)
    base = next(s for s in raw["sections"] if s["id"] == "assumptions_exceptions")["content"]
    qualified = base + " The buyer's ERP version is assumed current until the buyer confirms it."
    reviser = writer([("assumptions_exceptions", qualified)])
    panel = launch(env)
    with Session(env[0]) as s:
        packet = json.loads(s.exec(select(ReviewRound)).one().packet_json)
    assert packet["deterministic_issues"]  # Gov-like packet with an unresolved review item.
    process_panel(env[0], panel, FakeTransport, reviser)  # All 16 reviewers answer PASS.
    data = result(env, panel)
    report = data["rounds"][0]["report"]
    assert len(FakeTransport.calls) == 16
    assert report["valid_reviews"] == 16 and report["coverage_complete"] is True
    assert data["verdict"] == "BLOCKED" and data["status"] == "completed"
    assert {f["category"] for f in report["findings"]} == {"deterministic_guard"}
    assert len(reviser.calls) == 1
    assert all(f["owner_evidence_required"] for f in reviser.calls[0].findings)
    assert data["revision_status"] == "applied"
    assert all(d["decision"] == "owner_needed" for d in data["revision"]["decisions"])
    revised = writer_runs(env)[-1]
    sections = {s["id"]: s for s in json.loads(revised.output_json)["sections"]}
    assert sections["assumptions_exceptions"]["content"] == qualified
    assert revised.status == "needs_review"


def test_thunderstaff_extras_survive_the_revision(env):
    raw = base_raw(env)
    raw["subscription_pricing"] = {"monthly_shown": 1250.0, "term_months": 12, "setup_fee": 0.0}
    raw["roi"] = {"payback_months": 6, "annual_hours_saved": 400}
    set_draft(env, raw)
    FakeTransport.behavior = "correctable"
    reviser = writer([("overview_objectives", "Acme needs a controlled, human-approved intake pilot.")])
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    assert reviser.calls[0].template == "thunderstaff"
    base, revised = writer_runs(env)
    before, after = json.loads(base.output_json), json.loads(revised.output_json)
    assert after["subscription_pricing"] == before["subscription_pricing"]
    assert after["roi"] == before["roi"]
    assert_protected_identical(before, after)
    assert revised.status == "completed"


def test_revision_uses_the_origin_writer_request_and_context(env):
    origin_input = dict(
        llm_provider="openai",
        llm_model="gpt-test-origin",
        adversarial_constraints="No deposit; invoice net 30.",
        target_budget=15000,
        pricing_method="t_and_m",
    )
    set_draft(env, base_raw(env), origin_input)
    with Session(env[0]) as s:
        origin_id = _latest_writer_run(s, env[1]).id
        edited = pws.update_latest_proposal_draft(
            s,
            env[1],
            pws.ProposalDraftUpdate(issues_you_face="Manual entry delays purchasing approvals."),
        )
        edited_id = edited.id
        assert not s.get(ReviewDispatch, edited_id)  # Edits never queue a review.
        assert pws._origin_writer_run(s, edited).id == origin_id
    FakeTransport.behavior = "negative"
    reviser = writer([("executive_summary", "Proposed approach with buyer acceptance.")])
    panel = launch(env)  # Manual start: the edited draft was never reviewed.
    process_panel(env[0], panel, FakeTransport, reviser)
    prepared = reviser.calls[0]
    assert prepared.origin_run_id == str(origin_id)
    assert prepared.base_run_id == str(edited_id)
    assert prepared.request.llm_model == "gpt-test-origin"
    assert prepared.request.adversarial_constraints == "No deposit; invoice net 30."
    assert "No deposit; invoice net 30." in prepared.prompt
    assert "Target client budget: 15000" in prepared.prompt
    assert "Discovery record:" in prepared.prompt
    assert prepared.model_used == "openai/gpt-test-origin"
    revised = writer_runs(env)[-1]
    meta = json.loads(revised.input_json)
    assert meta["llm_model"] == "gpt-test-origin"
    assert meta["master_revision_of"] == str(edited_id)
    assert "edited_from_run_id" not in meta
    assert revised.model_used == "openai/gpt-test-origin"
    assert json.loads(revised.output_json)["issues_you_face"] == (
        "Manual entry delays purchasing approvals."
    )
    with Session(env[0]) as s:
        request = pws._writer_request_from_run(s.get(AgentRun, revised.id))
        assert request.adversarial_constraints == "No deposit; invoice net 30."


def test_default_reviser_is_one_structured_writer_call(env):
    FakeTransport.behavior = "negative"
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert len(WRITER_CALLS) == 1
    prompt, schema, request = WRITER_CALLS[0]
    assert schema is MasterRevision
    assert isinstance(request, pws.ProposalWriterRequest) and request.force_llm
    assert prompt.startswith("MASTER REVISION")
    assert '"stable_key"' in prompt and '"owner_evidence_required":false' in prompt
    assert "Adversarial constraints:" in prompt and "Discovery record:" in prompt
    assert (
        "Edit only these sections: executive_summary, issues_you_face, "
        "overview_objectives, scope_limitations, solutions_that_define_success."
    ) in prompt
    # The offline writer decided nothing: findings become owner-needed; no duplicate run.
    assert data["revision_status"] == "no_applicable_changes"
    assert [d["rationale"] for d in data["revision"]["decisions"]] == [
        "No decision from writer."
    ]
    assert len(writer_runs(env)) == 1


def test_revision_never_reprices_or_runs_the_writer_crew(env, monkeypatch):
    from app.models import PricingModel
    from app.services import gov_writer_service

    def forbidden(*args, **kwargs):
        raise AssertionError("the master revision must not re-price or re-run the writer")

    for name in (
        "run_proposal_writer",
        "_run_crewai_writer",
        "_run_crewai_pricing_modeler",
        "_regenerate_pricing_section",
        "_finalize_client_facing_draft",
        "_save_ai_cost_model",
    ):
        monkeypatch.setattr(pws, name, forbidden)

    def writer_call(prompt, schema, request):
        WRITER_CALLS.append((prompt, schema, request))
        key = json.loads(prompt.rsplit("\n", 1)[-1])[0]["stable_key"]
        return schema(
            summary="Qualified the guarantee.",
            decisions=[dict(stable_key=key, decision="apply", rationale="Fits the offer.")],
            edits=[
                dict(
                    section="executive_summary",
                    content="Proposed approach with buyer acceptance.",
                    finding_keys=[key],
                )
            ],
        )

    monkeypatch.setattr(gov_writer_service, "_call_json", writer_call)
    FakeTransport.behavior = "negative"
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)  # Default reviser: the writer's own call.
    data = result(env, panel)
    assert data["revision_status"] == "applied" and len(WRITER_CALLS) == 1
    with Session(env[0]) as s:
        assert not s.exec(select(PricingModel)).all()
    base, revised = writer_runs(env)
    assert_protected_identical(json.loads(base.output_json), json.loads(revised.output_json))


def test_manual_start_rules_one_review_per_draft(env):
    FakeTransport.behavior = "negative"
    panel = launch(env)
    with pytest.raises(ValueError, match="already active"):
        launch(env)
    process_panel(
        env[0], panel, FakeTransport, writer([("executive_summary", "Proposed approach.")])
    )
    with pytest.raises(ValueError, match="finalized master revision"):
        launch(env)
    # An edit after finalization never queues a review; it may be started manually once.
    with Session(env[0]) as s:
        edited = pws.update_latest_proposal_draft(
            s, env[1], pws.ProposalDraftUpdate(issues_you_face="Owner edit.")
        )
        assert not s.get(ReviewDispatch, edited.id)
    panel2 = launch(env)
    process_panel(env[0], panel2, FakeTransport)
    with pytest.raises(ValueError, match="already had its one-time review"):
        launch(env)


def test_config_backward_compatibility_and_single_round(env):
    from app.services.adversarial.service import review_options

    legacy = PanelConfig(
        enabled=True, token_budget=3000000, concurrency=3, job_timeout_seconds=5
    ).model_dump()
    legacy["max_rounds"] = 3
    legacy.pop("master_revision")
    legacy.pop("revision_timeout_seconds")
    with Session(env[0]) as s:
        record = s.exec(select(AgentConfig)).first()
        record.settings_json = canonical(legacy)
        s.add(record)
        s.commit()
        cfg = store.config(s)
        assert cfg.max_rounds == 3 and cfg.master_revision is True
        assert cfg.revision_timeout_seconds == 900
    with pytest.raises(ValidationError):
        PanelConfig(max_rounds=4)
    for bad in (29, 1801):
        with pytest.raises(ValidationError):
            PanelConfig(revision_timeout_seconds=bad)
    for legacy_option in (
        dict(max_rounds=3),
        dict(auto_redraft=False),
        dict(require_pass_for_export=True),
    ):
        with pytest.raises(ValidationError):
            StartReview(**legacy_option)
    FakeTransport.behavior = "negative"
    panel = launch(env)
    process_panel(
        env[0], panel, FakeTransport, writer([("executive_summary", "Proposed approach.")])
    )
    data = result(env, panel)
    assert len(data["rounds"]) == 1 and len(FakeTransport.calls) == 16
    assert data["config"]["max_rounds"] == 1 and data["revision_status"] == "applied"
    with Session(env[0]) as s:
        p = s.get(ReviewPanel, panel)
        p.request_json = canonical(
            dict(
                shots_per_role_model=1,
                max_rounds=3,
                auto_redraft=False,
                require_pass_for_export=True,
            )
        )
        assert review_options(p) == {"shots_per_role_model": 1, "master_revision": False}


def test_packet_hash_does_not_depend_on_the_wall_clock_date(env, monkeypatch):
    """C02: the rendered proposal carries a date; a review crossing midnight is not 'changed'."""
    from datetime import datetime as real_datetime, timedelta
    from app.services import document_service

    class Tomorrow(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.now(tz) + timedelta(days=1)

    with Session(env[0]) as s:
        run = _latest_writer_run(s, env[1])
        raw, run_id = json.loads(run.output_json), str(run.id)
        today = build_packet(s, s.get(Proposal, env[1]), raw, run_id)
        monkeypatch.setattr(document_service, "datetime", Tomorrow)
        tomorrow = build_packet(s, s.get(Proposal, env[1]), raw, run_id)
    assert today["content_sha256"] == tomorrow["content_sha256"]
    assert today["documents"][0]["text"] == tomorrow["documents"][0]["text"]
    monkeypatch.setattr(document_service, "datetime", real_datetime)
    # End to end: midnight passes while the writer is revising.
    FakeTransport.behavior = "negative"
    inner = writer([("executive_summary", "Proposed approach with buyer acceptance.")])

    def reviser(prepared):
        monkeypatch.setattr(document_service, "datetime", Tomorrow)
        return inner(prepared)

    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, reviser)
    data = result(env, panel)
    assert data["revision_status"] == "applied" and not data["error"], data["error"]
    assert len(writer_runs(env)) == 2


def test_contract_and_citations(env):
    with pytest.raises(ValidationError):
        ReviewResult.model_validate(dict(CLEAN, verified_checks=[]))
    with Session(env[0]) as s:
        raw = json.loads(_latest_writer_run(s, env[1]).output_json)
        packet = build_packet(s, s.get(Proposal, env[1]), raw, "rev")
    finding = concern(packet)
    finding["source_quote"] = "invented"
    finding["source_location"] = "missing:line 1"
    review = ReviewResult.model_validate(
        dict(CLEAN, verdict="REVISE", findings=[finding])
    )
    with pytest.raises(ValueError):
        validate_citations(review, packet)
    # The writer contract tolerates extra keys and clips over-long text instead of failing.
    revision = MasterRevision.model_validate(
        {
            "decisions": [
                {"stable_key": "k", "decision": "apply", "rationale": "r" * 3000, "extra": 1}
            ],
            "edits": [{"section": "scope_limitations", "content": ["a", "b"]}],
            "summary": "s" * 5000,
        }
    )
    assert len(revision.decisions[0].rationale) == 2000 and len(revision.summary) == 4000
    assert revision.edits[0].finding_keys == []
    with pytest.raises(ValidationError):
        MasterRevision.model_validate({"decisions": [], "edits": [], "summary": ""})


def test_low_suggestion_passes_and_score_does_not_vote(env):
    with Session(env[0]) as s:
        raw = json.loads(_latest_writer_run(s, env[1]).output_json)
        packet = build_packet(s, s.get(Proposal, env[1]), raw, "rev")
    low = ReviewResult.model_validate(
        dict(CLEAN, findings=[concern(packet, severity="low", category="clarity")])
    )
    report = consolidate([(str(i), low) for i in range(16)], 16, packet)
    assert (
        report["verdict"] == "PASS"
        and report["score"] == 99
        and len(report["findings"]) == 1
    )


def test_lease_and_duplicate_start(env):
    assert store.acquire(env[0], "profile:test", "one", 30)
    assert not store.acquire(env[0], "profile:test", "two", 30)
    store.release(env[0], "profile:test", "two")
    assert not store.acquire(env[0], "profile:test", "two", 30)
    store.release(env[0], "profile:test", "one")
    assert store.acquire(env[0], "profile:test", "two", 30)
    launch(env)
    with pytest.raises(ValueError, match="already active"):
        launch(env)


def test_arithmetic_and_capacity_block(env):
    with Session(env[0]) as s:
        run = _latest_writer_run(s, env[1])
        raw = json.loads(run.output_json)
        raw["pricing_model"]["total_budget"] = 12000
        run.output_json = canonical(raw)
        s.add(run)
        s.commit()
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert data["verdict"] == "BLOCKED"
    assert any(
        "sum" in f["claim"] or "hours" in f["claim"]
        for f in data["rounds"][0]["findings"]
    )
    # A reviewer PASS grants nothing, so it stays a valid review; the application's guard
    # findings keep the round BLOCKED and still go to the writer as owner-evidence findings.
    assert data["status"] == "completed" and data["rounds"][0]["report"]["valid_reviews"] == 16
    assert len(FakeTransport.calls) == 16  # PASS votes are not retried.
    assert data["revision_status"] == "no_applicable_changes"
    assert all(d["decision"] == "owner_needed" for d in data["revision"]["decisions"])
    with Session(env[0]) as s:
        cfg = s.exec(select(AgentConfig)).first()
        c = json.loads(cfg.settings_json)
        c["max_packet_bytes"] = 1000
        cfg.settings_json = canonical(c)
        s.add(cfg)
        s.commit()
        s.add(
            AgentRun(
                proposal_id=env[1],
                agent_name="proposal_writer",
                output_json=_latest_writer_run(s, env[1]).output_json,
            )
        )
        s.commit()
    with pytest.raises(ValueError, match="capacity"):
        launch(env)


def test_http_start_export_gate_report_and_deletion(env):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.db import get_session

    engine, pid = env

    def sessions():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = sessions
    try:
        client = TestClient(app)
        base = f"/api/v1/proposals/{pid}"
        legacy = client.post(f"{base}/adversarial-reviews", json={"max_rounds": 3})
        assert legacy.status_code == 422
        resp = client.post(f"{base}/adversarial-reviews", json={})
        assert resp.status_code == 202
        body = resp.json()
        assert "approval_current" not in body and body["revision"]["status"] is None
        assert body["options"] == {"shots_per_role_model": 1, "master_revision": True}
        panel = __import__("uuid").UUID(body["id"])
        assert (
            client.get(
                f"/api/v1/proposals/{uuid4()}/adversarial-reviews/{panel}"
            ).status_code
            == 404
        )
        gate = client.post(f"{base}/documents/markdown")
        assert gate.status_code == 409
        assert gate.json()["detail"] == (
            "Automatic review in progress; the finalized draft will be ready shortly."
        )
        assert client.delete(base).status_code == 409
        assert client.post(
            f"{base}/adversarial-reviews/{panel}/retry-failed"
        ).status_code in {404, 405}
        FakeTransport.behavior = "correctable"
        process_panel(
            engine,
            panel,
            FakeTransport,
            writer([("executive_summary", "Proposed approach with buyer acceptance.")]),
        )
        report = client.get(f"{base}/adversarial-reviews/{panel}/report")
        assert report.status_code == 200
        text = report.text
        assert "Round-1 verdict (informational): BLOCKED" in text
        assert "## Master revision" in text and "Status: applied" in text
        assert "### Applied" in text and "### Edited sections" in text
        assert "- executive_summary" in text
        assert "Decisions: 1 applied, 0 declined outside the offer" in text
        status = client.get(f"{base}/automatic-review").json()
        assert status["revision_status"] == "applied" and status["finalized_is_current"]
        response = client.post(f"{base}/documents/markdown")
        assert response.status_code == 200, response.text
        doc = response.json()["id"]
        assert client.get(f"{base}/documents/{doc}").status_code == 200
        with Session(engine) as s:
            p = s.get(Proposal, pid)
            p.notes = "Updated source"
            s.add(p)
            s.commit()
        # No approval binding: evidence edits never block a download or a new export.
        assert client.get(f"{base}/documents/{doc}").status_code == 200
        assert client.post(f"{base}/documents/markdown").status_code == 200
        # The finalized master revision is never reviewed again.
        again = client.post(f"{base}/adversarial-reviews", json={})
        assert again.status_code == 409
        finding = result(env, panel)["rounds"][0]["findings"][0]["id"]
        answer = client.post(
            f"{base}/adversarial-reviews/{panel}/findings/{finding}/answer",
            json={"answer": "Owner confirmed the approach."},
        )
        assert answer.status_code == 200
        assert "does not start another review" in answer.json()["message"]
        assert client.delete(base).status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_http_cancel_returns_the_cancelled_panel_and_releases_export(env):
    """C19: the cancel route answered 500 after committing the cancel."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.db import get_session

    engine, pid = env

    def sessions():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = sessions
    try:
        client = TestClient(app)
        base = f"/api/v1/proposals/{pid}"
        panel = client.post(f"{base}/adversarial-reviews", json={}).json()["id"]
        assert client.post(f"{base}/documents/markdown").status_code == 409
        cancel = client.post(f"{base}/adversarial-reviews/{panel}/cancel")
        assert cancel.status_code == 200, cancel.text
        body = cancel.json()
        assert body["cancel_requested"] is True and body["id"] == panel
        assert "config" in body and body["revision"]["status"] is None
        # A cancelled review never holds export, even before the worker settles it.
        assert client.post(f"{base}/documents/markdown").status_code == 200
        process_panel(engine, __import__("uuid").UUID(panel), FakeTransport)
        assert client.get(f"{base}/adversarial-reviews/{panel}").json()["status"] == "cancelled"
        again = client.post(f"{base}/adversarial-reviews/{panel}/cancel")
        assert again.status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_registry_change_stops_a_queued_panel_and_never_blocks_export(env):
    panel = launch(env)
    with Session(env[0]) as s:
        c = s.exec(select(AgentConfig)).first()
        cfg = json.loads(c.settings_json)
        for r in cfg["reviewers"]:
            if r["expected_model"] == "gpt-6-astra":
                r["expected_model"] = "replacement-model"
        c.settings_json = canonical(cfg)
        s.add(c)
        s.commit()
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert not FakeTransport.calls and data["status"] == "failed"
    assert "registry changed" in data["error"]
    with Session(env[0]) as s:
        assert delivery_guard(s, env[1]) is None


def test_redelivery_keeps_completed_attempt_and_finishes_remaining(env):
    from app.services.adversarial.worker import execute_job

    panel = launch(env)
    with Session(env[0]) as s:
        cfg = PanelConfig.model_validate_json(s.get(ReviewPanel, panel).config_json)
        job = s.exec(select(ReviewJob)).first()
        jid = job.id
        r = next(r for r in cfg.reviewers if r.profile == job.profile)
    execute_job(
        env[0],
        jid,
        cfg,
        FakeTransport(cfg),
        {"model": r.expected_model, "config_sha256": "same"},
    )
    assert len(FakeTransport.calls) == 1
    process_panel(env[0], panel, FakeTransport)
    assert len(FakeTransport.calls) == 16 and result(env, panel)["verdict"] == "PASS"
    process_panel(env[0], panel, FakeTransport)
    assert len(FakeTransport.calls) == 16


def test_two_coordinators_never_double_dispatch_same_panel(env):
    from concurrent.futures import ThreadPoolExecutor

    panel = launch(env)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(process_panel, env[0], panel, FakeTransport) for _ in range(2)
        ]
        for f in futures:
            f.result()
    assert len(FakeTransport.calls) == 16


def test_unknown_usage_is_not_measured_zero(env):
    class Unknown(FakeTransport):
        def review(self, *args):
            raw, model, usage, meta = super().review(*args)
            return raw, model, None, meta

    panel = launch(env)
    process_panel(env[0], panel, Unknown)
    data = result(env, panel)
    assert (
        data["tokens_used"] is None
        and data["cost"] is None
        and data["reserved_tokens"] > 0
    )


def test_uncertain_gateway_timeout_quarantines_profile_without_retry(env):
    from app.services.adversarial.transport import UncertainExecution

    class Timeout(FakeTransport):
        count = 0

        def review(self, *args):
            self.count += 1
            raise UncertainExecution("upstream still executing")

    panel = launch(env)
    process_panel(env[0], panel, Timeout)
    data = result(env, panel)
    assert data["verdict"] == "BLOCKED"
    assert all(len(j["attempts"]) == 1 for j in data["rounds"][0]["jobs"])
    assert store.quarantined(env[0], "profile:adversary-ceo-sol")


@pytest.mark.parametrize(
    "identity",
    ["runtime", "session", "alias_only", "wrong_session", "tools_used", "no_inference"],
)
def test_transport_fresh_requests_profile_alias_and_server_identity(
    tmp_path, monkeypatch, identity
):
    from types import SimpleNamespace
    from app.services.adversarial import transport as t

    cfg = PanelConfig()
    reviewer = cfg.reviewers[0]
    manifest = tmp_path / "profiles.json"
    manifest.write_text(
        canonical(
            {
                "verified_at": time.time(),
                "profiles": {
                    reviewer.profile: dict(
                        model=reviewer.expected_model,
                        context_tokens=32768,
                        tools_enabled=False,
                        memory_enabled=False,
                        fallback_enabled=False,
                        config_sha256="config-hash",
                        persona_sha256="persona-hash",
                    )
                },
            }
        )
    )
    monkeypatch.setattr(
        t,
        "get_settings",
        lambda: SimpleNamespace(
            hermes_api_base="http://gateway",
            hermes_model_alias="hermes-agent",
            hermes_review_manifest_file=str(manifest),
        ),
    )
    monkeypatch.setattr(t, "get_hermes_api_key", lambda: "test-bearer-do-not-store")
    transport = t.HermesTransport(cfg)
    requests = []

    def call(url, body=None, headers=None):
        requests.append((url, body, headers))
        if url.endswith("/models"):
            return {"data": [{"id": "hermes-agent"}]}, {}
        if url.endswith("/toolsets"):
            return {"data": []}, {}
        if "/api/sessions/" in url:
            return {
                "session": {
                    "id": "wrong" if identity == "wrong_session" else "session-test",
                    "source": "api_server",
                    "model": reviewer.expected_model,
                    "api_call_count": 0 if identity == "no_inference" else 1,
                    "tool_call_count": 1 if identity == "tools_used" else 0,
                }
            }, {}
        return {
            "choices": [
                {"finish_reason": "stop", "message": {"content": canonical(CLEAN)}}
            ],
            "model": reviewer.expected_model,  # Never trusted as identity evidence.
            "runtime": {"model": reviewer.expected_model}
            if identity == "runtime"
            else {},
            "usage": {"total_tokens": 150},
        }, {} if identity == "alias_only" else {"X-Hermes-Session-Id": "session-test"}

    monkeypatch.setattr(transport, "_request", call)
    attestation = transport.preflight(reviewer)
    packet = {
        "packet_sha256": "fixed",
        "documents": [{"document_id": "proposal", "text": "Acme package"}],
    }
    a = transport.review(reviewer, packet, "first-attempt", attestation)
    b = transport.review(reviewer, packet, "second-attempt", attestation)
    calls = [r for r in requests if r[1] is not None]
    expected = reviewer.expected_model if identity in {"runtime", "session"} else None
    assert a[1] == expected and b[1] == expected and b[2] == 150
    if identity == "session":
        assert a[3]["identity_source"] == "hermes_session_record"
        assert any(
            url.endswith("/p/adversary-ceo-sol/api/sessions/session-test")
            for url, _, _ in requests
        )
    assert calls[0][0].endswith("/p/adversary-ceo-sol/v1/chat/completions")
    assert calls[0][1]["model"] == "hermes-agent" and calls[0][1]["tools"] == []
    assert calls[0][1]["messages"] != calls[1][1]["messages"]
    assert calls[0][2]["Idempotency-Key"] == "first-attempt"
    assert "test-bearer-do-not-store" not in t.redact(
        "Authorization: Bearer test-bearer-do-not-store"
    )


def test_gov_packet_includes_every_section_and_contract(env):
    raw = _gov_draft(env, unresolved=False)
    set_draft(env, raw)
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert data["verdict"] == "PASS" and data["revision_status"] == "not_needed"
    from app.services.document_profiles import GOV_SECTIONS

    packet = FakeTransport.calls[0][1]
    text = packet["documents"][0]["text"]
    assert "Synthetic supplied contract attachment." in text
    assert all(d.title in text for d in GOV_SECTIONS)


def test_four_by_four_registry_rejects_holes_and_duplicate_profiles():
    from app.schemas.adversarial import default_reviewers

    cfg = PanelConfig()
    assert cfg.schema_version == "2.0"
    assert {(r.role, r.expected_model) for r in cfg.reviewers} == {
        (role, model)
        for role in ("ceo", "cfo", "coo", "cto")
        for model in ("gpt-5.6-sol", "gpt-6-astra", "deepseek-v4.1-flash", "grok-4.6")
    }
    for mutation in ("missing", "duplicate_profile", "duplicate_pair"):
        reviewers = default_reviewers()
        if mutation == "missing":
            reviewers.pop()
        elif mutation == "duplicate_profile":
            reviewers[-1].profile = reviewers[0].profile
        else:
            reviewers[-1].role = "ceo"
        with pytest.raises(ValidationError):
            PanelConfig(reviewers=reviewers)


def test_legacy_registry_is_readable_but_requires_reenable(env):
    from app.services.adversarial import store
    from app.api.routes.adversarial import set_config
    from fastapi import HTTPException

    legacy = PanelConfig().model_dump()
    legacy.update(schema_version="1.0", enabled=True)
    legacy["reviewers"] = [
        r
        for r in legacy["reviewers"]
        if r["role"] != "cto" and not r["profile"].endswith("-grok")
    ]
    frozen = PanelConfig.model_validate(legacy)
    assert len(frozen.reviewers) == 9
    with Session(env[0]) as s:
        record = s.exec(select(AgentConfig)).first()
        record.settings_json = canonical(legacy)
        s.add(record)
        s.commit()
        upgraded = store.config(s)
        assert not upgraded.enabled and upgraded.schema_version == "2.0"
        assert len(upgraded.reviewers) == 16
        # History is not rewritten by reading/upgrading the active settings.
        assert json.loads(s.get(AgentConfig, record.id).settings_json) == legacy
        with pytest.raises(HTTPException) as exc:
            set_config(frozen, s)
        assert exc.value.status_code == 422


def test_cto_grok_minority_finding_blocks_pass(env):
    class Technical(FakeTransport):
        def review(self, r, packet, *args):
            raw, model, usage, metadata = super().review(r, packet, *args)
            if r.profile == "adversary-cto-grok":
                raw = canonical(
                    dict(
                        CLEAN,
                        verdict="REVISE",
                        findings=[concern(packet, category="technical_architecture")],
                    )
                )
            return raw, model, usage, metadata

    panel = launch(env, master_revision=False)
    process_panel(env[0], panel, Technical)
    data = result(env, panel)
    assert data["verdict"] != "PASS"
    assert len(FakeTransport.calls) == 16
    assert data["rounds"][0]["score"] == 88
    assert data["rounds"][0]["report"]["dimensions"]["delivery"] == 8
    assert data["revision_status"] == "skipped"


def test_reviewers_overlap_with_configured_concurrency(env):
    class Concurrent(FakeTransport):
        current = 0
        peak = 0
        counter_lock = threading.Lock()
        overlapped = threading.Event()

        def review(self, *args):
            with self.counter_lock:
                type(self).current += 1
                type(self).peak = max(self.peak, self.current)
                if self.current == 3:
                    self.overlapped.set()
            try:
                assert self.overlapped.wait(5), "Reviews never overlapped"
                return super().review(*args)
            finally:
                with self.counter_lock:
                    type(self).current -= 1

    panel = launch(env)
    process_panel(env[0], panel, Concurrent)
    assert Concurrent.peak == 3
    assert len(FakeTransport.calls) == 16
    assert result(env, panel)["verdict"] == "PASS"


def test_profile_provisioning_matches_registry_and_is_idempotent(tmp_path):
    import importlib.util
    from pathlib import Path
    import yaml

    def load_script(name):
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).parents[1] / "scripts" / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    extend = load_script("extend_adversarial_profiles").extend
    verify = load_script("verify_adversarial_profiles").verify
    (tmp_path / "config.yaml").write_text("{}")
    for reviewer in PanelConfig().reviewers:
        if reviewer.role == "cto" or reviewer.profile.endswith("-grok"):
            continue
        path = tmp_path / "profiles" / reviewer.profile
        path.mkdir(parents=True)
        (path / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "model": {"default": reviewer.expected_model},
                    "platform_toolsets": {"cli": [], "api_server": []},
                    "memory": {"memory_enabled": False, "user_profile_enabled": False},
                }
            )
        )
        (path / "SOUL.md").write_text(
            f"# Reviewer\n\nClient {reviewer.role.upper()}: test lens\n\nEvidence policy"
        )
        (path / ".env").write_text(
            "API_SERVER_KEY=synthetic\nOLLAMA_API_KEY=synthetic-ollama\nUNRELATED_SECRET=never-copy\n"
        )
    assert len(extend(tmp_path)) == 7
    assert len(list((tmp_path / "profiles").iterdir())) == 9  # Dry run
    assert len(extend(tmp_path, apply=True)) == 7
    assert extend(tmp_path, apply=True) == []
    manifest = verify(tmp_path, 32768)
    assert {name: info["model"] for name, info in manifest["profiles"].items()} == {
        r.profile: r.expected_model for r in PanelConfig().reviewers
    }
    for reviewer in PanelConfig().reviewers:
        if reviewer.role == "cto" or reviewer.profile.endswith("-grok"):
            env_path = tmp_path / "profiles" / reviewer.profile / ".env"
            assert env_path.stat().st_mode & 0o777 == 0o600
            assert "UNRELATED_SECRET" not in env_path.read_text()
    target = tmp_path / "profiles/adversary-cto-grok/config.yaml"
    cfg = yaml.safe_load(target.read_text())
    cfg["agent"]["disabled_toolsets"] = []
    target.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ValueError):
        verify(tmp_path, 32768)


@pytest.mark.parametrize(
    "location",
    ["proposal:line 1-2", "proposal:lines 1-2", "proposal:1-2", "proposal:2"],
)
def test_citation_line_ranges_accept_plural_without_weakening_evidence(location):
    packet = {
        "documents": [
            {
                "document_id": "proposal",
                "text": "Heading\nWe guarantee flawless delivery.\nOther text",
            }
        ]
    }
    finding = concern(packet)
    finding["proposal_location"] = location
    review = ReviewResult.model_validate(
        dict(CLEAN, verdict="REVISE", findings=[finding])
    )
    validate_citations(review, packet)
    review.findings[0].proposal_location = "proposal:lines 3-3"
    with pytest.raises(ValueError, match="does not resolve"):
        validate_citations(review, packet)


def _live_script(tmp_path, monkeypatch, *extra):
    import importlib
    from pathlib import Path
    import sys

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    live = importlib.import_module("validate_live_review_acme")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "validate_live_review_acme.py",
            "--output",
            str(tmp_path / "live-report"),
            "--concurrency",
            "4",
            *extra,
        ],
    )
    FakeTransport.behavior = "negative"
    monkeypatch.setattr(
        live,
        "process_panel",
        lambda engine, panel_id: process_panel(engine, panel_id, FakeTransport),
    )
    return live


def test_live_acceptance_script_is_one_review_only_round_by_default(tmp_path, monkeypatch):
    live = _live_script(tmp_path, monkeypatch)
    live.main()
    summary = json.loads((tmp_path / "live-report/summary.json").read_text())
    assert summary["completed"] == 16 and summary["errors"] == []
    assert summary["rounds"] == 1 and summary["status"] == "completed"
    assert summary["verdict"] == "BLOCKED" and summary["revision_status"] == "skipped"
    assert summary["writer_runs"] == 1 and summary["edits_applied"] == []
    assert len(FakeTransport.calls) == 16 and WRITER_CALLS == []


def test_live_acceptance_script_master_revision_uses_the_writer_call(tmp_path, monkeypatch):
    import importlib
    from app.services import gov_writer_service

    live = _live_script(tmp_path, monkeypatch, "--master-revision")
    scripted = importlib.import_module("validate_automatic_review_acme")
    calls = []

    def writer_call(prompt, schema, request):
        calls.append(request)
        return scripted.scripted_master_revision(prompt, schema, request)

    monkeypatch.setattr(live, "writer_unavailable", lambda request: None)
    monkeypatch.setattr(gov_writer_service, "_call_json", writer_call)
    live.main()
    summary = json.loads((tmp_path / "live-report/summary.json").read_text())
    assert summary["rounds"] == 1 and len(FakeTransport.calls) == 16 and len(calls) == 1
    assert summary["revision_status"] == "applied" and summary["writer_runs"] == 2
    assert summary["edits_applied"] == ["executive_summary", "scope_limitations"]
    assert summary["decisions"] == {
        "applied": 1,
        "declined_outside_offer": 0,
        "owner_needed": 0,
        "not_sent": 0,
    }
    panel = json.loads((tmp_path / "live-report/panel.json").read_text())
    assert panel["selected_run_id"] == summary["finalized_run_id"]


def test_live_acceptance_script_master_revision_needs_a_writer_config(tmp_path, monkeypatch):
    live = _live_script(tmp_path, monkeypatch, "--master-revision")
    monkeypatch.setattr(live, "writer_unavailable", lambda request: "no writer key")
    with pytest.raises(SystemExit) as stopped:
        live.main()
    assert stopped.value.code == 2
    assert FakeTransport.calls == [] and not (tmp_path / "live-report/summary.json").exists()
