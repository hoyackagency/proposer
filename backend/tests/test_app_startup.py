"""What starting the app does: the visuals worker leaves a trace in the log, and tests never start a real worker."""

import logging
import threading

from fastapi.testclient import TestClient

from app import main


def test_the_visuals_worker_logs_its_start_where_uvicorn_shows_it(monkeypatch, caplog) -> None:
    """The app has no logging config, so INFO lines from app loggers are dropped. uvicorn gives uvicorn.error a handler
    at INFO, so that is the logger whose line reaches `docker compose logs backend` (spec ops step 4)."""
    started = []
    monkeypatch.setattr(main, "init_db", lambda: None)  # no database work
    monkeypatch.setattr("app.services.visuals.worker.run_worker", lambda engine, stop: started.append(stop))
    monkeypatch.setattr(main.settings, "visuals_worker_enabled", True)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with TestClient(main.app):
            pass
    lines = [r for r in caplog.records if r.name == "uvicorn.error" and "visuals-worker" in r.getMessage()]
    assert [r.levelno for r in lines] == [logging.INFO] and "started" in lines[0].getMessage()


def test_no_log_line_when_the_visuals_worker_is_off(monkeypatch, caplog) -> None:
    monkeypatch.setattr(main, "init_db", lambda: None)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with TestClient(main.app):
            pass
    assert not [r for r in caplog.records if "visuals-worker" in r.getMessage()]


# --- tests/conftest.py: a test that starts the app must never start a real worker or hold the .env Comfy key ---


def test_the_app_settings_have_both_workers_off_and_no_comfy_key() -> None:
    """main.settings is the object the lifespan reads. (get_settings() can be a fresh object after a test clears its
    cache, so it is main.settings that must be guarded.)"""
    settings = main.settings
    assert (settings.visuals_worker_enabled, settings.adversarial_worker_enabled, settings.comfy_cloud_api_key) == (False, False, None)


def test_starting_the_app_under_test_starts_no_worker_thread(monkeypatch) -> None:
    monkeypatch.setattr(main, "init_db", lambda: None)
    before = {thread.name for thread in threading.enumerate()}
    with TestClient(main.app):
        started = {thread.name for thread in threading.enumerate()} - before
    assert not started & {"visuals-worker", "adversarial-worker"}
