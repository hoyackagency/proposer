"""WS14 Task 8: app logging configuration, the redacting filter and the timing lines."""

import logging
import re
import json
import subprocess
from types import SimpleNamespace

import pytest

import app.services.document_service as docs_module
from app.core import logging as app_logging
from app.services.charts import render
from app.services.charts.data import timeline_spec
from tests.test_charts_data import build
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.test_adversarial import env, writer  # noqa: F401
from tests.test_ledger_attribution import LedgeredTransport, gateway, panel_env, seed, standard_reply  # noqa: F401
from tests.test_visuals_worker import world  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401

SECRET = "sk-live-123"


def record(msg, args=None, exc_info=None):
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, args, exc_info)


def flush():
    for handler in logging.getLogger().handlers:
        handler.flush()


def test_redacting_filter_message() -> None:
    rec = record("Authorization: Bearer %s sent", (SECRET,))
    assert app_logging.RedactingFilter().filter(rec) is True
    assert SECRET not in logging.Formatter("%(message)s").format(rec)


def test_redacting_filter_never_raises_on_odd_records() -> None:
    flt = app_logging.RedactingFilter()
    assert flt.filter(record({"not": "a string"})) is True
    broken = record("two %s %s", ("only-one",))
    assert flt.filter(broken) is True
    assert "only-one" in broken.getMessage()


def test_redacting_filter_exc_text(tmp_path) -> None:
    app_logging.configure()
    log = logging.getLogger("app.test_logging")
    try:
        raise RuntimeError(f"upstream said Authorization: Bearer {SECRET}")
    except RuntimeError:
        log.exception("call failed")
    flush()
    text = app_logging.APP_LOG_PATH.read_text()
    assert "call failed" in text and "RuntimeError" in text and SECRET not in text


def test_configure_writes_file_and_stderr_at_info() -> None:
    app_logging.configure()
    logging.getLogger("app.anything").info("hello %s", "file")
    flush()
    assert "INFO app.anything hello file" in app_logging.APP_LOG_PATH.read_text()
    kinds = {type(h).__name__ for h in logging.getLogger().handlers if getattr(h, "_proposer_app_log", False)}
    assert kinds == {"StreamHandler", "RotatingFileHandler"}


def test_configure_leaves_uvicorn_alone() -> None:
    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    before = {n: (logging.getLogger(n).level, list(logging.getLogger(n).handlers), logging.getLogger(n).propagate) for n in names}
    app_logging.configure()
    after = {n: (logging.getLogger(n).level, list(logging.getLogger(n).handlers), logging.getLogger(n).propagate) for n in names}
    assert after == before


def test_configure_idempotent() -> None:
    app_logging.configure()
    first = list(logging.getLogger().handlers)
    app_logging.configure()
    second = list(logging.getLogger().handlers)
    assert len(second) == len(first) == len(set(second))
    assert sum(1 for h in second if getattr(h, "_proposer_app_log", False)) == 2
    for handler in second:
        assert sum(isinstance(f, app_logging.RedactingFilter) for f in handler.filters) == 1


def test_configure_keeps_foreign_root_handlers() -> None:
    foreign = logging.NullHandler()
    logging.getLogger().addHandler(foreign)
    app_logging.configure()
    assert foreign in logging.getLogger().handlers


def test_lifespan_configures_logging_first(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app import main

    order = []
    monkeypatch.setattr(main, "configure_logging", lambda: order.append("configure"))
    monkeypatch.setattr(main, "init_db", lambda: order.append("init_db"))
    with TestClient(main.app):
        pass
    assert order[:2] == ["configure", "init_db"]


# --- timing lines ------------------------------------------------------------------------------------------------

def test_export_timing_line(bound, tmp_path, monkeypatch, caplog) -> None:
    http, s, proposal, draft, _ = bound
    monkeypatch.setattr(docs_module, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(tmp_path / "out")))
    with caplog.at_level(logging.INFO, logger="app.api.routes.documents"):
        assert http.post(f"/api/v1/proposals/{proposal.id}/documents/markdown").status_code == 200
    lines = [m for m in caplog.messages if m.startswith("documents.export ")]
    assert len(lines) == 1
    assert re.fullmatch(rf"documents\.export format=markdown proposal={proposal.id} check_ms=\d+ render_ms=\d+ findings=\d+", lines[0])


def fake_chromium(monkeypatch):
    def run(args):
        if "--dump-dom" in args:
            return subprocess.CompletedProcess(args, 0, b'<html><body data-ready="1"><svg><title>t</title></svg></body></html>', b"")
        shot = next(a for a in args if a.startswith("--screenshot=")).split("=", 1)[1]
        open(shot, "wb").write(b"png")
        return subprocess.CompletedProcess(args, 0, b"", b"")
    monkeypatch.setattr(render, "_chromium", run)


def test_chart_timing_line_miss_then_hit(tmp_path, monkeypatch, caplog) -> None:
    fake_chromium(monkeypatch)
    view, _ = build()
    spec = timeline_spec(view)
    with caplog.at_level(logging.INFO, logger="app.services.charts.render"):
        render.render_chart(spec, cache_dir=tmp_path / "cache")
        render.render_chart(spec, cache_dir=tmp_path / "cache")
    lines = [m for m in caplog.messages if m.startswith("charts.render kind=")]
    assert [re.fullmatch(rf"charts\.render kind={spec['kind']} cache=(hit|miss) ms=\d+ png=1", m).group(1) for m in lines] == ["miss", "hit"]


# --- JSON-quoted credentials and odd records -----------------------------------------------------------------------

JSON_BODY = 'body {"api_key": "sk-json-1", "token": "tok-json-2", "secret": "sec-json-3", "model": "m"}'
JSON_SECRETS = ("sk-json-1", "tok-json-2", "sec-json-3")


def test_redact_json_quoted_credentials() -> None:
    from app.services.hermes_client import redact

    out = redact(JSON_BODY)
    assert not any(s in out for s in JSON_SECRETS) and '"model": "m"' in out
    assert "token=abc123" not in redact("token=abc123") and "Bearer abc" not in redact("Bearer abc")


def test_json_body_redacted_in_file_and_stderr(capsys) -> None:
    app_logging.configure()
    logging.getLogger("openai.client").info(JSON_BODY)
    flush()
    file_text, stderr = app_logging.APP_LOG_PATH.read_text(), capsys.readouterr().err
    for text in (file_text, stderr):
        assert "openai.client" in text and not any(s in text for s in JSON_SECRETS)


def test_non_string_msg_gets_no_trailing_none() -> None:
    rec = record({"a": 1})
    app_logging.RedactingFilter().filter(rec)
    assert rec.getMessage() == "{'a': 1}"


# --- timing line formats (binding in the spec) -----------------------------------------------------------------------

def lines(caplog, prefix):
    return [m for m in caplog.messages if m.startswith(prefix)]


def test_writer_run_line_regular_and_section(gateway, caplog) -> None:
    from sqlmodel import Session

    from app.core import db
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest, ProposalWriterRequest
    from app.services import proposal_writer_service as pws

    gateway["respond"] = standard_reply
    with caplog.at_level(logging.INFO, logger="app.proposal_writer"):
        with Session(db.engine, expire_on_commit=False) as session:
            proposal = seed(session)
            run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True))
            pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
    found = lines(caplog, "writer.run ")
    assert len(found) == 2
    assert re.fullmatch(rf"writer\.run run={run.id} caller=writer\.draft ms=\d+ tokens=6", found[0])
    assert re.fullmatch(r"writer\.run run=[0-9a-f-]{36} caller=writer\.section ms=\d+ tokens=\d+", found[1])


def test_review_attempt_and_panel_lines(panel_env, caplog) -> None:
    from tests.test_adversarial import launch
    from app.services.adversarial.worker import process_panel

    panel = launch(panel_env)
    with caplog.at_level(logging.INFO, logger="app.services.adversarial.worker"):
        process_panel(panel_env[0], panel, LedgeredTransport)
    attempts = lines(caplog, "review.attempt ")
    assert len(attempts) == 16
    assert all(re.fullmatch(rf"review\.attempt panel={panel} profile=\S+ ms=\d+ tokens=(\d+|unknown)", m) for m in attempts)
    done = lines(caplog, "review.panel ")
    assert len(done) == 1 and re.fullmatch(rf"review\.panel panel={panel} ms=\d+ attempts=16 revision=\S+", done[0])


def test_visuals_scenes_and_images_lines(world, caplog) -> None:
    from sqlmodel import select, Session

    from app.models.visual import ProposalVisualRequest
    from app.services.visuals import service, worker

    worker._BATCHES.clear()
    db, comfy, clock, deps = world
    with caplog.at_level(logging.INFO, logger="app.services.visuals.worker"):
        service.start_generation(db.session, db.proposal)
        worker.tick(db.engine, deps)
        assert lines(caplog, "visuals.images ") == []  # candidates are still in flight
        clock.advance(seconds=11)
        worker.tick(db.engine, deps)
    with Session(db.engine) as s:
        request = s.exec(select(ProposalVisualRequest)).one()
    scenes = lines(caplog, "visuals.scenes ")
    assert len(scenes) == 1 and re.fullmatch(rf"visuals\.scenes request={request.id} ms=\d+", scenes[0])
    images = lines(caplog, "visuals.images ")
    assert len(images) == 1
    assert re.fullmatch(rf"visuals\.images request={request.id} count=2 ms=11000", images[0])
