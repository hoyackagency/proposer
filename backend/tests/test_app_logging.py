"""WS14 Task 8: app logging configuration, the redacting filter and the timing lines."""

import logging
import re
import subprocess
from types import SimpleNamespace

import pytest

import app.services.document_service as docs_module
from app.core import logging as app_logging
from app.services.charts import render
from app.services.charts.data import timeline_spec
from tests.test_charts_data import build
from tests.test_msa_2026 import api, bound  # noqa: F401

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
            return subprocess.CompletedProcess(args, 0, b"<html><svg><title>t</title></svg></html>", b"")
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
    assert [re.fullmatch(rf"charts\.render kind={spec['kind']} cache=(hit|miss) ms=\d+", m).group(1) for m in lines] == ["miss", "hit"]
