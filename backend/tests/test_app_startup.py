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
    assert settings.write_worker_enabled is False


def test_starting_the_app_under_test_starts_no_worker_thread(monkeypatch) -> None:
    monkeypatch.setattr(main, "init_db", lambda: None)
    before = {thread.name for thread in threading.enumerate()}
    with TestClient(main.app):
        started = {thread.name for thread in threading.enumerate()} - before
    assert not started & {"visuals-worker", "adversarial-worker", "layout-worker", "write-worker"}


def test_the_write_worker_recovers_interrupted_writes_before_it_starts(monkeypatch) -> None:
    """With the write worker on, startup first settles writes a restart cut, then starts the worker thread."""
    from app.services import write_jobs

    order = []
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(write_jobs, "recover_interrupted", lambda engine: order.append("recover") or 0)
    monkeypatch.setattr(write_jobs, "run_write_worker", lambda engine, stop: order.append("worker"))
    monkeypatch.setattr(main.settings, "write_worker_enabled", True)
    with TestClient(main.app):
        pass
    for thread in threading.enumerate():
        if thread.name == "write-worker":
            thread.join(timeout=5)
    assert order == ["recover", "worker"]


def test_startup_recovers_interrupted_writes_even_with_the_worker_off(monkeypatch) -> None:
    from app.services import write_jobs

    order = []
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(write_jobs, "recover_interrupted", lambda engine: order.append("recover") or 0)
    monkeypatch.setattr(write_jobs, "run_write_worker", lambda engine, stop: order.append("worker"))
    assert main.settings.write_worker_enabled is False
    with TestClient(main.app):
        pass
    assert order == ["recover"]


def test_startup_recovery_skips_a_database_without_the_table(monkeypatch) -> None:
    import app.core.db as db
    from sqlalchemy.pool import StaticPool

    from app.services import write_jobs

    bare = db.make_engine("sqlite://", poolclass=StaticPool)
    monkeypatch.setattr(write_jobs, "recover_interrupted", lambda engine: (_ for _ in ()).throw(AssertionError("ran")))
    assert write_jobs.recover_at_startup(bare) == 0
    bare.dispose()


def test_the_review_worker_starts_the_layout_worker_beside_it(monkeypatch) -> None:
    """Spec B2: layout kits run on their own thread, started with the review worker, so a kit never waits behind panels."""
    import app.services.adversarial.worker as review_worker
    from app.services.layout import editor

    gate, both, lock, names = threading.Event(), threading.Event(), threading.Lock(), []

    def fake(engine, stop):
        with lock:
            names.append(threading.current_thread().name)
            if len(names) == 2:
                both.set()
        gate.wait(5)

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(review_worker, "run_worker", fake)
    monkeypatch.setattr(editor, "run_layout_worker", fake)
    monkeypatch.setattr(main.settings, "adversarial_worker_enabled", True)
    try:
        with TestClient(main.app):
            pass
        assert both.wait(5)
    finally:
        gate.set()
    assert sorted(names) == ["adversarial-worker", "layout-worker"]


def test_rolling_deploy_preserves_jobs_owned_by_other_processes(monkeypatch):
    from app.services import write_jobs

    called = []
    monkeypatch.setattr(main.settings, "write_recovery_on_startup", False)
    monkeypatch.setattr(write_jobs, "recover_at_startup", lambda _: called.append(True))
    with TestClient(main.app):
        assert called == []
