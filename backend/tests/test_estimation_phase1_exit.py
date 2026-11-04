"""Phase 1 exit gate (spec 14): a run bound to a frozen baseline is replayable, its quotes resolve, tampering is
detected and its trace reconciles. Runs over the synthetic acceptance fixtures in tests/fixtures/estimation/pilots.py."""

import json
import socket
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import make_engine
from app.estimation.canonical import canonical_json
from app.estimation.engine.sizing import _normalise_ws
from app.estimation.trace import reconcile
from app.models import Client, Proposal
from app.models.engine_run import EngineRun
from app.models.estimation_evidence import EngineRunTrace
from app.services.engine_runs import service
from app.services.engine_runs.pipeline import run_engines
from app.services.estimation_evidence.replay import replay_run, verify_run
from tests.engine_run_fixtures import synthetic_input
from tests.fixtures.estimation.pilots import PILOTS, snapshot_text
from tests.test_engine_run_baseline_binding import _baseline
from tests.test_estimation_canonical import FIXTURE


@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Pilot")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        yield session, proposal


def _completing_pilots():
    """Pilots whose size the PDR tables cover; one outside every table would stop owner_judgment / needs_review."""
    out = {}
    for name, build in PILOTS.items():
        result = run_engines(build())
        if result.status == "complete":
            out[name] = build
        else:
            assert result.status in ("owner_judgment", "needs_review"), f"{name}: {result.status} {result.reason}"
    return out


def test_at_least_two_pilots_complete():
    assert len(_completing_pilots()) >= 2


@pytest.mark.parametrize("name", list(PILOTS))
def test_phase1_exit_gate(db, monkeypatch, name):
    session, proposal = db
    if name not in _completing_pilots():
        pytest.skip(f"{name} is outside every PDR table and stops for the owner")
    data = PILOTS[name]()
    text_ = snapshot_text(data)
    baseline, snap = _baseline(session, proposal, data, text_)
    run = service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": baseline.id}))
    assert run.status == "complete" and run.baseline_id == baseline.id

    # (a) replay reproduces the recorded outputs with the network closed
    def no_network(*a, **k):
        raise AssertionError("replay touched the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "reproduced"
    assert result.recorded_sha256 == result.replayed_sha256 == run.outputs_sha256
    assert verify_run(run).status == "intact"

    # (b) every quote locator resolves into the baseline snapshot
    locators = json.loads(run.artifacts_json)["quote_locators"]
    items = {i.item_id: i for i in data.runs[0].items()}
    assert set(locators) == set(items)
    norm = _normalise_ws(text_)
    for item_id, loc in locators.items():
        assert loc["snapshot_id"] == str(snap.id)
        assert norm[loc["offset"]:loc["offset"] + loc["length"]] == _normalise_ws(items[item_id].quote)

    # (d) the trace reconciles with the outputs; rounding is shown in display, not hidden
    trace = session.get(EngineRunTrace, run.id)
    nodes = json.loads(trace.nodes_json)
    assert reconcile(nodes, run.outputs) == []
    rounded = [n for n in nodes if n.get("display") and Decimal(n["display"]["value"]) != Decimal(n["output"]["value"])]
    assert rounded, "rounding must be visible in display fields"
    for node in rounded:  # the full-precision value stays beside the displayed one
        assert node["output"]["value"] != node["display"]["value"]

    # (c) a raw edit of the stored outputs is detected
    outputs = json.loads(run.outputs_json)
    outputs["estimate"]["hours"]["P70"] = "1"
    session.connection().execute(text("UPDATE engine_run SET outputs_json = :o WHERE id = :i"),
                                 {"o": json.dumps(outputs), "i": run.id.hex})
    session.commit()
    session.expire_all()
    altered = session.get(EngineRun, run.id)
    assert verify_run(altered).status == "altered"


def test_legacy_totals_unchanged():
    assert canonical_json(run_engines(synthetic_input()).outputs) == FIXTURE.read_text(encoding="utf-8")
