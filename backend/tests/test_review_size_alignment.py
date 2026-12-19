"""One size measure for review admission and the transport (phase 10, D-17; phase 6 plan 16, defect 2).

`HermesTransport.review` refuses a request whose UTF-8 bytes (the canonical JSON body it sends) plus the output tokens
it asks for exceed the verified reviewer context. `service.start` used to admit a packet by its own measure, the
worker's token-budget reservation, which counts the packet's JSON once while the transport counts it again escaped
inside the user message string: on staging a packet admitted at 32,555 was refused at transport at 29,008 + 6,000
against 32,768. Admission now uses the transport's own measure for the largest seat, so a packet that is admitted is
never refused at transport for size, and a packet the transport would refuse is refused at admission."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.models import AgentConfig, QARecord
from app.models.adversarial import ReviewRound
from app.schemas.adversarial import PanelConfig, ReviewResult, StartReview
from app.services import hermes_client
from app.services.adversarial import transport as t
from app.services.adversarial.packet import build_packet, canonical, numbered_packet
from app.services.adversarial.service import round_packet, start
from app.services.adversarial.worker import reserve_size
from app.services.proposal_writer_service import _latest_writer_run
from sqlmodel import Session, select
from tests.test_adversarial import CLEAN, env, reset  # noqa: F401  (fixtures: env, and the autouse reset)

ALIAS = "hermes-agent"
CONTEXT_REFUSAL = "exceed the configured reviewer context"


def _quoted_notes(lines: int) -> str:
    """Discovery notes full of quotes and line breaks: the characters JSON escapes once in the packet and again in
    the user message string, which is where the two measures parted."""
    return "\n".join(f'Line {i}: the buyer said "approve each posting" and "keep the audit trail".' for i in range(lines))


@pytest.fixture
def settings(monkeypatch):
    """The transport's settings (gateway alias "hermes-agent") and a message cap that never interferes."""
    monkeypatch.setattr(
        t,
        "get_settings",
        lambda: SimpleNamespace(hermes_api_base="http://gateway", hermes_model_alias=ALIAS, hermes_review_manifest_file=""),
    )
    monkeypatch.setattr(t, "get_hermes_api_key", lambda: "test-bearer-do-not-store")
    monkeypatch.setattr(hermes_client, "message_cap", lambda: (10_000_000, "override"))


def _notes(env, lines):
    with Session(env[0]) as s:
        record = s.exec(select(QARecord)).first()
        record.answer = _quoted_notes(lines)
        s.add(record)
        s.commit()


def _set_context(env, context):
    with Session(env[0]) as s:
        row = s.exec(select(AgentConfig)).first()
        cfg = json.loads(row.settings_json)
        cfg.update(context_window_tokens=context, max_packet_bytes=500000)
        row.settings_json = canonical(cfg)
        s.add(row)
        s.commit()


def _admission_packet(env):
    """The round packet service.start measures (the panel run id stands in as 36 zeros, round 1)."""
    from app.models import Proposal

    engine, pid = env
    with Session(engine) as s:
        proposal = s.get(Proposal, pid)
        latest = _latest_writer_run(s, pid)
        packet = build_packet(s, proposal, json.loads(latest.output_json), str(latest.id))
    return packet, round_packet(packet, "0" * 36, 1)


def _transport(cfg, monkeypatch, alias=ALIAS):
    """A transport whose gateway answers every review cleanly; `sent` records each body that left it."""
    transport = t.HermesTransport(cfg)
    attestation = {
        "alias": alias,
        "config_sha256": "config-hash",
        "persona_sha256": "persona-hash",
        "configured_model": "model",
        "reasoning_effort": None,
        "max_turns": None,
    }
    monkeypatch.setattr(transport, "preflight", lambda reviewer: attestation)
    sent = []

    def call(url, body=None, headers=None):
        sent.append(body)
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": canonical(CLEAN)}}],
            "runtime": {"model": "model"},
            "usage": {"total_tokens": 150},
        }, {}

    monkeypatch.setattr(transport, "_request", call)
    transport.sent = sent
    return transport, attestation


def _transport_admits(cfg, packet, reviewer, alias, monkeypatch) -> bool:
    """Whether HermesTransport.review sends this seat's request, or refuses it for size before sending."""
    transport, attestation = _transport(cfg, monkeypatch, alias)
    try:
        transport.review(reviewer, packet, str(uuid4()), attestation)
    except t.TransportError as exc:
        assert "exceeds the verified reviewer context" in str(exc), exc
        assert not transport.sent
        return False
    assert len(transport.sent) == 1
    return True


def test_06_16_case_packet_the_old_measure_admitted_is_refused_at_admission_not_at_transport(env, settings, monkeypatch):
    """Test 1: the staging case. The old admission measure (reserve_size) fits the context; the request the transport
    would send does not. Admission now refuses it with the existing admission error, and nothing is created."""
    _notes(env, 400)
    packet, admitted = _admission_packet(env)
    cfg = PanelConfig()
    real = t.largest_request_size(admitted, cfg)
    old = reserve_size(packet, cfg)
    assert old < real - 1, (old, real)  # the two measures part on this packet, as on staging
    _set_context(env, real - 1)  # by the old measure (old <= context) this packet was admitted
    with Session(env[0]) as s, pytest.raises(ValueError, match=CONTEXT_REFUSAL):
        start(s, env[1], StartReview())
    with Session(env[0]) as s:
        assert s.exec(select(ReviewRound)).first() is None


def test_packet_exactly_at_the_limit_is_admitted_and_no_seat_is_refused_at_transport(env, settings, monkeypatch):
    """Test 2: at context == the shared measure the packet is admitted, every seat's request (with either alias the
    preflight may pick) is sent, and the largest one sits exactly on the limit; one token less refuses that seat."""
    _notes(env, 400)
    _, admitted = _admission_packet(env)
    real = t.largest_request_size(admitted, PanelConfig())
    _set_context(env, real)
    with Session(env[0]) as s:
        panel = start(s, env[1], StartReview())
        cfg = PanelConfig.model_validate_json(panel.config_json)
        round_ = s.exec(select(ReviewRound).where(ReviewRound.panel_id == panel.id)).one()
        stored = json.loads(round_.packet_json)
    assert cfg.context_window_tokens == real
    sizes = []
    for reviewer in cfg.reviewers:
        for alias in (ALIAS, reviewer.profile):
            assert _transport_admits(cfg, stored, reviewer, alias, monkeypatch)
            body = t.review_body(reviewer.role, alias, stored, str(uuid4()), cfg.max_output_tokens)
            sizes.append(t.request_size(body, cfg.max_output_tokens))
    assert max(sizes) == real  # the stored packet (real panel id) measures exactly what admission measured
    tighter = cfg.model_copy(update={"context_window_tokens": real - 1})
    worst = max(cfg.reviewers, key=lambda r: t.request_size(
        t.review_body(r.role, r.profile, stored, "0" * 36, cfg.max_output_tokens), cfg.max_output_tokens))
    assert not _transport_admits(tighter, stored, worst, worst.profile, monkeypatch)


@pytest.mark.parametrize("lines", [0, 5, 40, 150, 400])
def test_admission_and_transport_agree_on_every_generated_packet(lines, settings, monkeypatch):
    """Test 3: across packet sizes and contexts around each packet's size, admission (the measure service.start
    uses) admits exactly when the transport sends every seat's request, for both aliases."""
    cfg = PanelConfig()
    packet = round_packet(
        {
            "packet_sha256": "fixed",
            "content_sha256": "fixed",
            "proposal_revision_id": str(uuid4()),
            "documents": [
                {"document_id": "proposal", "text": _quoted_notes(lines)},
                {"document_id": "discovery", "text": "Ünïcode notes — “quoted” é" * lines},
            ],
        },
        str(uuid4()),
        1,
    )
    size = t.largest_request_size(packet, cfg)
    for context in (size - 200, size - 1, size, size + 1, size + 500):
        if context < 4096:
            continue
        local = cfg.model_copy(update={"context_window_tokens": context})
        admitted = t.largest_request_size(packet, local) <= context
        verdicts = [
            _transport_admits(local, packet, reviewer, alias, monkeypatch)
            for reviewer in local.reviewers
            for alias in (ALIAS, reviewer.profile)
        ]
        assert admitted == all(verdicts), (lines, context, size)
        if admitted:
            assert all(verdicts)  # admitted is never refused at transport
        else:
            assert not all(verdicts)  # refused at admission because a seat would be refused at transport


def test_budget_reservation_formula_is_unchanged_and_is_no_longer_the_admission_measure(env, settings, monkeypatch):
    """Test 4: the worker's token-budget reservation (reserve_size, its second caller) keeps its formula: a
    conservative byte count of the packet, policy and schema, plus output tokens and 1,000 slack. It is a budget
    amount, not the context measure: admission no longer consults it (the old admission did, and refused here)."""
    from app.services.adversarial import worker

    _notes(env, 40)
    packet, admitted = _admission_packet(env)
    cfg = PanelConfig()
    assert reserve_size(packet, cfg) == (
        len(canonical(numbered_packet(packet)).encode())
        + len(t.POLICY)
        + len(canonical(ReviewResult.model_json_schema()))
        + cfg.max_output_tokens
        + 1000
    )
    real = t.largest_request_size(admitted, cfg)
    _set_context(env, real)
    # A budget reservation far above any context: admission must not read it.
    monkeypatch.setattr(worker, "reserve_size", lambda packet, cfg: 10**9)
    with Session(env[0]) as s:
        panel = start(s, env[1], StartReview())
        assert panel.id is not None
