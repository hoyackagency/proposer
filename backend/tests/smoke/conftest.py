"""Serve the pipeline app plus the built frontend on a real socket for the browser smoke."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import threading
import time

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import pytest

from app.main import app
from tests.smoke.support import skip_or_fail
from tests.pipeline.conftest import pipeline, pipeline_tmp  # noqa: F401  (re-exported fixtures)

REPO = Path(__file__).resolve().parents[3]
DIST = Path(os.environ.get("FRONTEND_DIST") or REPO / "frontend" / "dist")


@pytest.fixture
def served(pipeline):  # noqa: F811
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        skip_or_fail("playwright is not installed")
    if not (DIST / "index.html").exists():
        skip_or_fail(f"no frontend dist at {DIST}")
    import uvicorn
    shell = FastAPI()
    shell.router.routes.extend(app.router.routes)  # the real API routes (already under /api/v1) on the same origin as the SPA
    shell.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @shell.get("/{path:path}")
    def spa(path: str):
        return FileResponse(DIST / "index.html")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(shell, log_level="error", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        assert server.started
        yield f"http://127.0.0.1:{port}", pipeline
    finally:
        server.should_exit = True
        thread.join(10)
