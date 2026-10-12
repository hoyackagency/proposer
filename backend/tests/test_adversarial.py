"""Acme acceptance tests: deterministic fake transport, real persistence and correction loop."""

import json
import threading
import time
from uuid import uuid4
import pytest
from pydantic import ValidationError
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select
from app.models import AgentConfig, AgentRun, Client, Proposal, QARecord
from app.models.adversarial import ReviewPanel, ReviewRound, ReviewJob
from app.schemas.adversarial import (
    PanelConfig,
    StartReview,
    ReviewResult,
    Redraft,
    ProseEdit,
)
from app.services.adversarial.packet import build_packet, canonical, validate_citations
from app.services.adversarial.report import consolidate
from app.services.adversarial.redraft import apply_edits
from app.services.adversarial.service import start, detail, delivery_guard
from app.services.adversarial.worker import process_panel
from app.services.adversarial.transport import TransportError
from app.services.adversarial import store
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
            executive_summary="We guarantee flawless delivery.",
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
    quote="We guarantee flawless delivery.",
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
            if self.behavior == "all_rounds":
                text = next(
                    d["text"]
                    for d in packet["documents"]
                    if d["document_id"] == "proposal"
                )
                quote = next(
                    t
                    for t in [
                        "We guarantee flawless delivery.",
                        "Proposed qualified approach.",
                        "Proposed tentative approach.",
                    ]
                    if t in text
                )
                severity = ["high", "medium", "high"][packet["round"] - 1]
                result = dict(
                    CLEAN, verdict="REVISE", findings=[concern(packet, quote, severity)]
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


@pytest.fixture(autouse=True)
def reset():
    FakeTransport.calls = []
    FakeTransport.behavior = "clean"
    FakeTransport.active = set()


def launch(env, **options):
    engine, pid = env
    with Session(engine) as s:
        p = start(s, pid, StartReview(**options))
        return p.id


def result(env, panel_id):
    with Session(env[0]) as s:
        return detail(s, s.get(ReviewPanel, panel_id))


def test_sixteen_complete_reviews_pass_and_gate_binds_edits(env):
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert data["verdict"] == "PASS" and data["approval_current"]
    assert len(FakeTransport.calls) == 16 and data["rounds"][0]["score"] == 100
    assert len({(r.role, r.expected_model) for r, _, _ in FakeTransport.calls}) == 16
    assert len({p["packet_sha256"] for _, p, _ in FakeTransport.calls}) == 1
    with Session(env[0]) as s:
        assert delivery_guard(s, env[1])
        q = s.exec(select(QARecord)).first()
        q.answer += " New buyer constraint."
        s.add(q)
        s.commit()
        with pytest.raises(ValueError):
            delivery_guard(s, env[1])


def test_three_shots_are_48_jobs_in_one_round(env):
    panel = launch(env, shots_per_role_model=3)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert len(FakeTransport.calls) == 48 and len(data["rounds"]) == 1
    assert len({a for _, _, a in FakeTransport.calls}) == 48


def test_minority_material_finding_blocks_without_retry(env):
    FakeTransport.behavior = "negative"
    panel = launch(env, auto_redraft=False)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert data["verdict"] == "BLOCKED" and data["status"] == "needs_review"
    assert len(FakeTransport.calls) == 16
    assert data["rounds"][0]["report"]["material_count"] == 1
    assert data["selected_run_id"]


def test_correction_fresh_panel_preserves_money_and_history(env):
    FakeTransport.behavior = "correctable"

    def redraft(raw, packet, report, request):
        assert report["findings"][0]["required_fix"]
        correction = Redraft(
            edits=[
                ProseEdit(
                    section="executive_summary",
                    content="Proposed approach with buyer acceptance.",
                )
            ],
            summary="Remove unsupported promise.",
        )
        return apply_edits(raw, correction), correction

    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, redraft)
    data = result(env, panel)
    assert (
        data["verdict"] == "PASS"
        and len(data["rounds"]) == 2
        and len(FakeTransport.calls) == 32
    )
    assert data["rounds"][0]["findings"] and data["rounds"][1]["score"] == 100
    with Session(env[0]) as s:
        rounds = s.exec(select(ReviewRound).order_by(ReviewRound.number)).all()
        assert (
            json.loads(rounds[0].draft_json)["pricing_model"]
            == json.loads(rounds[1].draft_json)["pricing_model"]
        )
        assert (
            json.loads(rounds[0].draft_json)["pricing"]
            == json.loads(rounds[1].draft_json)["pricing"]
        )


def test_after_three_rounds_selects_highest_not_latest(env):
    FakeTransport.behavior = "all_rounds"

    def redraft(raw, packet, report, request):
        content = ["Proposed qualified approach.", "Proposed tentative approach."][
            packet["round"] - 1
        ]
        fix = Redraft(
            edits=[ProseEdit(section="executive_summary", content=content)],
            summary="Qualify prose",
        )
        return apply_edits(raw, fix), fix

    panel = launch(env)
    process_panel(env[0], panel, FakeTransport, redraft)
    data = result(env, panel)
    assert len(data["rounds"]) == 3 and len(FakeTransport.calls) == 48
    assert (
        data["selected_round_id"] == data["rounds"][1]["id"]
        and data["verdict"] == "BLOCKED"
    )
    with Session(env[0]) as s:
        latest = _latest_writer_run(s, env[1])
        assert (
            json.loads(latest.output_json)["executive_summary"]
            == "Proposed qualified approach."
        )


@pytest.mark.parametrize("behavior", ["invalid", "wrong"])
def test_failure_retries_bounded_not_approval(env, behavior):
    FakeTransport.behavior = behavior
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert (
        len(FakeTransport.calls) == 32
        and not data["selected_run_id"]
        and data["verdict"] == "BLOCKED"
    )
    assert all(
        j["status"] == "failed" and len(j["attempts"]) == 2
        for j in data["rounds"][0]["jobs"]
    )


def test_missing_evidence_becomes_material_items(env):
    FakeTransport.behavior = "missing"
    panel = launch(env, auto_redraft=False)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert data["verdict"] == "BLOCKED"
    f = data["rounds"][0]["findings"][0]
    assert f["normalized_severity"] == "material" and len(f["provenance"]) == 16


def test_unavailable_gateway_has_no_inference(env):
    class Unavailable(FakeTransport):
        def preflight(self, r):
            raise TransportError("Reviewer route returned HTTP 404.")

    panel = launch(env)
    process_panel(env[0], panel, Unavailable)
    data = result(env, panel)
    assert len(FakeTransport.calls) == 0 and data["verdict"] == "BLOCKED"
    assert all("404" in j["error"] for j in data["rounds"][0]["jobs"])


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
    panel2 = launch(env)
    process_panel(env[0], panel2, FakeTransport)
    assert result(env, panel2)["verdict"] == "BLOCKED" and not FakeTransport.calls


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

    panel = launch(env)
    process_panel(env[0], panel, Editing)
    data = result(env, panel)
    assert not data["selected_run_id"] and data["verdict"] == "BLOCKED"
    with Session(env[0]) as s:
        assert (
            json.loads(_latest_writer_run(s, env[1]).output_json)["executive_summary"]
            == "User edit wins."
        )


def test_contract_citations_and_protected_redraft(env):
    with pytest.raises(ValidationError):
        ReviewResult.model_validate(dict(CLEAN, verified_checks=[]))
    with pytest.raises(ValidationError):
        PanelConfig(max_rounds=4)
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
    with pytest.raises(ValueError):
        apply_edits(
            raw,
            Redraft(
                edits=[ProseEdit(section="pricing", content="Free")], summary="bad"
            ),
        )
    with pytest.raises(ValueError):
        apply_edits(
            raw,
            Redraft(
                edits=[
                    ProseEdit(
                        section="executive_summary",
                        content="Guaranteed in 3 days for $10",
                    )
                ],
                summary="bad",
            ),
        )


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
    with Session(env[0]) as s:
        cfg = s.exec(select(AgentConfig)).first()
        c = json.loads(cfg.settings_json)
        c["max_packet_bytes"] = 1000
        cfg.settings_json = canonical(c)
        s.add(cfg)
        s.commit()
    with pytest.raises(ValueError, match="capacity"):
        launch(env)


def test_http_scope_export_invalidation_and_deletion(env):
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
        resp = client.post(f"/api/v1/proposals/{pid}/adversarial-reviews", json={})
        assert resp.status_code == 202
        panel = __import__("uuid").UUID(resp.json()["id"])
        assert (
            client.get(
                f"/api/v1/proposals/{uuid4()}/adversarial-reviews/{panel}"
            ).status_code
            == 404
        )
        assert (
            client.post(f"/api/v1/proposals/{pid}/documents/markdown").status_code
            == 409
        )
        assert client.delete(f"/api/v1/proposals/{pid}").status_code == 409
        process_panel(engine, panel, FakeTransport)
        assert (
            client.get(
                f"/api/v1/proposals/{pid}/adversarial-reviews/{panel}/report"
            ).status_code
            == 200
        )
        response = client.post(f"/api/v1/proposals/{pid}/documents/markdown")
        assert response.status_code == 200, response.text
        doc = response.json()["id"]
        assert client.get(f"/api/v1/proposals/{pid}/documents/{doc}").status_code == 200
        with Session(engine) as s:
            p = s.get(Proposal, pid)
            p.notes = "Updated source"
            s.add(p)
            s.commit()
        assert client.get(f"/api/v1/proposals/{pid}/documents/{doc}").status_code == 409
        assert client.delete(f"/api/v1/proposals/{pid}").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_registry_change_invalidates_approval(env):
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)
    with Session(env[0]) as s:
        c = s.exec(select(AgentConfig)).first()
        cfg = json.loads(c.settings_json)
        for r in cfg["reviewers"]:
            if r["expected_model"] == "gpt-6-astra":
                r["expected_model"] = "replacement-model"
        c.settings_json = canonical(cfg)
        s.add(c)
        s.commit()
        with pytest.raises(ValueError):
            delivery_guard(s, env[1])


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
    from app.schemas.gov import GovProposalDraft, GovSection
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
                    content="Proposed Acme approach."
                    if d.id != "price_cost"
                    else "$15,000 authoritative total.",
                )
                for d in GOV_SECTIONS
            ],
            commercial_variant="t_and_m",
            engagement_kind="implementation",
            cover={
                "title": "Acme (synthetic)",
                "buyer": "Acme",
                "prepared_by": "Synthetic Vendor",
                "date": "2026-10-11",
                "version": "1",
            },
            pricing_snapshot={
                "cost_model": json.loads(_latest_writer_run(s, env[1]).output_json)[
                    "pricing_model"
                ]
            },
            attach_msa=True,
            msa_text="Synthetic supplied contract attachment.",
        )
        raw = draft.model_dump()
        run = _latest_writer_run(s, env[1])
        run.output_json = canonical(raw)
        s.add(run)
        s.commit()
    panel = launch(env)
    process_panel(env[0], panel, FakeTransport)
    data = result(env, panel)
    assert data["verdict"] == "PASS"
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

    panel = launch(env, auto_redraft=False)
    process_panel(env[0], panel, Technical)
    data = result(env, panel)
    assert data["verdict"] != "PASS"
    assert len(FakeTransport.calls) == 16
    assert data["rounds"][0]["score"] == 88
    assert data["rounds"][0]["report"]["dimensions"]["delivery"] == 8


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


def test_live_acceptance_script_reports_saved_panel(tmp_path, monkeypatch):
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
        ],
    )
    FakeTransport.behavior = "negative"
    monkeypatch.setattr(
        live,
        "process_panel",
        lambda engine, panel_id: process_panel(engine, panel_id, FakeTransport),
    )
    live.main()
    summary = json.loads((tmp_path / "live-report/summary.json").read_text())
    assert summary["completed"] == 16 and summary["errors"] == []
    assert summary["verdict"] == "BLOCKED" and summary["selected_run_id"] != "None"
