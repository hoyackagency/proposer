"""The pipeline fixture: the real app with its worker threads, a scripted gateway, a fake Comfy, a temp database."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, text

import app.core.db as db
from app.core.config import get_settings
import app.main as app_main
from app.main import app
from app.schemas.adversarial import PanelConfig
from app.schemas.proposal_writer import ProposalDraft
import app.services.document_service as document_service
import app.services.msa_template_service as msa_template_service
import app.services.proposal_writer_service as pws
import app.services.visuals.service as visuals_service
import app.services.visuals.worker as visuals_worker
from tests.pipeline import flow, scripts
from tests.pipeline.gateway import ScriptedGateway, install_loopback_guard
from tests.visual_fixtures import FakeComfy, gradient_png

FIXTURES = Path(__file__).parent / "fixtures"
BACKEND = Path(__file__).resolve().parents[2]
REVIEWER_MODELS = {r.profile: r.expected_model for r in PanelConfig().reviewers}


def _snap_chromium() -> bool:
    return (shutil.which("chromium") or "").startswith("/snap/")


@pytest.fixture
def pipeline_tmp(tmp_path, monkeypatch):
    """tmp_path, except on a host whose Chromium is a snap: a snap cannot read /tmp, so the PDF export (and the dry-run
    check's tempfile.mkdtemp) would fail. There the run lives in a directory inside backend/, removed afterwards."""
    if not _snap_chromium():
        yield tmp_path
        return
    work = Path(tempfile.mkdtemp(prefix="pipeline-tmp-", dir=BACKEND))
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    try:
        yield work
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _engine(tmp: Path):
    url = os.environ.get("PIPELINE_DATABASE_URL")
    if url:
        schema = f"pipeline_{uuid.uuid4().hex[:8]}"
        admin = db.make_engine(url, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = db.make_engine(url, connect_args={"options": f"-csearch_path={schema}"})

        def drop():
            engine.dispose()
            with admin.connect() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()
        return engine, drop
    engine = db.make_engine(f"sqlite:///{tmp / 'pipeline.db'}", connect_args={"timeout": 30})

    @event.listens_for(engine, "connect")
    def wal(conn, _):
        conn.execute("PRAGMA journal_mode=WAL")  # make_engine has already switched foreign keys on
    return engine, engine.dispose


@pytest.fixture
def bare_engine(tmp_path):
    """An empty per-test database and nothing else (no schema, no app), on Postgres when PIPELINE_DATABASE_URL is set."""
    engine, teardown = _engine(tmp_path)
    try:
        yield engine
    finally:
        teardown()


@pytest.fixture
def pipeline(pipeline_tmp, monkeypatch):
    tmp = pipeline_tmp
    external_connections = install_loopback_guard(monkeypatch)
    engine, teardown = _engine(tmp)
    # No create_all here: the lifespan's init_db() builds the schema, by migration on Postgres (the revisions do not
    # apply over a schema create_all has already built) and by create_all on SQLite.
    monkeypatch.setattr(db, "engine", engine)          # lifespan init_db(), get_session and both workers use this
    app.dependency_overrides.clear()

    gateway = ScriptedGateway(scripts.standard_script(REVIEWER_MODELS), REVIEWER_MODELS)
    documents = tmp / "documents"
    # app.main keeps the Settings object from its import (it reads the worker flags); every other caller asks
    # get_settings() at run time, which the autouse hermes_test_gateway fixture has just rebuilt. Patch both.
    targets = {id(s): s for s in (get_settings(), app_main.settings)}.values()
    for name, value in dict(hermes_api_base=gateway.base,
                            hermes_review_manifest_file=str(flow.write_manifest(tmp, REVIEWER_MODELS)),
                            generated_documents_dir=str(documents), client_assets_dir=str(tmp / "assets"),
                            adversarial_worker_enabled=True, visuals_worker_enabled=True, write_worker_enabled=True,
                            comfy_cloud_api_key="fake").items():
        for settings in targets:
            monkeypatch.setattr(settings, name, value)

    docs_dir = tmp / "docs"
    docs_dir.mkdir()
    shutil.copyfile(FIXTURES / "MSA-2026.md", docs_dir / "MSA-2026.md")
    monkeypatch.setattr(msa_template_service, "DOCS_DIR", docs_dir)
    logo = tmp / "logo-light.png"
    logo.write_bytes(gradient_png(520, 160))
    monkeypatch.setattr(document_service, "LOGO_PATH", logo)

    comfy = FakeComfy()
    real_deps = visuals_worker.Deps
    monkeypatch.setattr(visuals_worker, "Deps", lambda: real_deps(comfy=lambda: comfy))
    monkeypatch.setattr(visuals_worker, "POLL_SECONDS", 0.2)
    monkeypatch.setattr(visuals_worker, "TICK_SECONDS", 0.2)
    # The scenarios pick their cover by hand. On Postgres migration 0010 records the judge cut-off before the scenario's
    # proposal exists, so the cover judge would race that pick; it is covered by tests/test_visuals_judge_worker.py.
    monkeypatch.setattr(visuals_service, "judge_since", lambda session: None)

    holder: dict = {"draft": None}

    def fake_writer(proposal, client, qa_records, pricing, request, run_id=None, engine_facts=None, *, session, today=None):
        assert holder["draft"] is not None, "scenario set no draft"
        return ProposalDraft.model_validate(holder["draft"])
    monkeypatch.setattr(pws, "_run_writer_tasks", fake_writer)

    try:
        with TestClient(app) as http:
            config = PanelConfig(enabled=True, token_budget=3_000_000, job_timeout_seconds=20, context_window_tokens=100000)
            assert http.put("/api/v1/adversarial/config", json=config.model_dump()).status_code == 200
            yield flow.Pipeline(http=http, gateway=gateway, tmp=tmp, documents_dir=documents, comfy=comfy,
                                set_draft=lambda d: holder.__setitem__("draft", d),
                                use_script=lambda script: gateway.script.update(script))
    finally:
        gateway.close()
        teardown()
        assert external_connections == [], external_connections
