import json
import logging
import threading
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

import math

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app.api.body_limit import BodyTooLarge, UploadBodyLimit, body_too_large_response
from app.api.deps import install_refusal_handler
from app.api.routes import api_router
from app.core import auth
from app.services import file_store, person_zone, runtime_resolver, upload_guard
from app.core.config import get_settings
from app.core.db import init_db
from app.core.logging import configure as configure_logging
from app import models  # noqa: F401

LOGGER = logging.getLogger(__name__)
settings = get_settings()


def _log_llm_status() -> None:
    """Log the status object once; off the event loop because it makes a network GET. The thread has no request, so
    it opens one short session of its own for the role-profile reads."""
    from sqlmodel import Session

    from app.core import db
    from app.services import llm_status

    try:
        with Session(db.engine) as session:
            status = llm_status.status(session)
        LOGGER.info("llm.status %s", json.dumps(status, default=str))
    except Exception:  # a status read must never affect the app
        LOGGER.warning("llm.status unavailable", exc_info=True)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    from app.core import db
    auth.check_configuration(db.engine)
    from app.services import msa_template_service
    file_store.check_configuration()
    from app.services import runtime_token
    runtime_token.check_configuration()
    pulled = file_store.pull_tree(msa_template_service.DOCS_DIR)  # templates are listed from disk
    if pulled:
        LOGGER.info("storage.pull msa_templates=%d", pulled)
    init_db()
    from app.services.integration_status import warn_comfy_route
    warn_comfy_route()  # COMFY_PROVIDER=local on Railway has no route yet (Phase 10.1, D-08 deferred)
    if not runtime_resolver.gateway_enabled():
        threading.Thread(target=_log_llm_status, daemon=True, name="llm-status-log").start()
    from app.core.db import engine
    from app.services.adversarial.worker import run_worker
    stop = threading.Event()
    # Previously fetched images must still expire when new website imports are disabled.
    from app.services.setup_fill.retention import run_cleanup
    threading.Thread(target=run_cleanup, args=(engine, stop), daemon=True, name="setup-logo-expiry").start()
    if settings.setup_fill_worker_enabled and runtime_resolver.gateway_enabled():
        from app.services.setup_fill.worker import run_worker as run_setup_worker
        threading.Thread(target=run_setup_worker, args=(engine, stop), daemon=True, name="setup-fill-worker").start()
    if settings.adversarial_worker_enabled:
        threading.Thread(target=run_worker, args=(engine, stop), daemon=True, name="adversarial-worker").start()
        # Layout kits run on their own thread, one at a time, so a kit never waits behind running panels (spec B2).
        from app.services.layout.editor import run_layout_worker
        layout = threading.Thread(target=run_layout_worker, args=(engine, stop), daemon=True, name="layout-worker")
        layout.start()
        logging.getLogger("uvicorn.error").info("%s thread started", layout.name)
    from app.services.visuals.worker import run_worker as run_visuals_worker
    from app.services.visuals.samples import run_samples
    # Retire past samples even if new generation is disabled.
    threading.Thread(target=run_samples, args=(engine, stop, settings.visuals_worker_enabled),
                     daemon=True, name="visual-samples").start()
    if settings.visuals_worker_enabled:
        visuals = threading.Thread(target=run_visuals_worker, args=(engine, stop), daemon=True, name="visuals-worker")
        visuals.start()
        # uvicorn.error keeps its own handler, so this line also shows under uvicorn's formatting in
        # `docker compose logs backend` (the spec's ops check that the worker started).
        logging.getLogger("uvicorn.error").info("%s thread started", visuals.name)
    from app.services import write_jobs
    if settings.write_recovery_on_startup:
        try:
            write_jobs.recover_at_startup(engine)
        except Exception:
            LOGGER.exception("write job recovery failed")
    if settings.write_worker_enabled:
        writes = threading.Thread(target=write_jobs.run_write_worker, args=(engine, stop), daemon=True,
                                  name="write-worker")
        writes.start()
        logging.getLogger("uvicorn.error").info("%s thread started", writes.name)
    if settings.conch_enabled and settings.conch_inbox_worker_enabled:
        from app.services import conch_inbox_worker
        conch = threading.Thread(target=conch_inbox_worker.run_worker, args=(engine, stop), daemon=True,
                                 name="conch-inbox-worker")
        conch.start()
        logging.getLogger("uvicorn.error").info("%s thread started", conch.name)
    try:
        yield
    finally:
        stop.set()


app = FastAPI(title=settings.project_name, lifespan=lifespan)
auth.install_error_handler(app)
install_refusal_handler(app)


@app.exception_handler(file_store.StorageError)
def _storage_unavailable(_request, error: file_store.StorageError) -> JSONResponse:
    """The bucket refused a write or a read: the caller can try again; nothing half-done was kept."""
    LOGGER.error("storage.unavailable %s", error)
    return JSONResponse({"detail": "File storage is unavailable; try again shortly"}, status_code=502)


@app.exception_handler(BodyTooLarge)
def _body_too_large(_request, error: BodyTooLarge) -> JSONResponse:
    """An upload route's body passed its cap while it was read (app.api.body_limit)."""
    return body_too_large_response(error)


@app.exception_handler(upload_guard.ParserBusy)
def _parser_busy(_request, error: upload_guard.ParserBusy) -> JSONResponse:
    """Every document-reading child process is busy (upload_guard.PARSE_MAX_CONCURRENT): try again shortly."""
    LOGGER.warning("upload.parser_busy")
    return JSONResponse({"detail": str(error)}, status_code=503,
                        headers={"Retry-After": str(upload_guard.PARSE_RETRY_AFTER_SECONDS)})


def _json_safe(value):
    """JSON cannot carry Infinity or NaN at any depth of an echoed input."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    """FastAPI echoes each failing input in the 422 body; JSON cannot carry Infinity or NaN, so that echo would be a 500.

    A request that sends such a number (a rejected price of Infinity, say) gets the 422 it earned, with the input shown
    as a string.
    """
    errors = [{**error, "input": _json_safe(error["input"])} if "input" in error else error for error in exc.errors()]
    return await request_validation_exception_handler(request, RequestValidationError(errors))

# Staging plan 4: a request under /proposals/<id>/ calls Hermes on that proposal owner's runtime (gateway mode only;
# without RUNTIME_GATEWAY_URL the binding is never read).
app.add_middleware(runtime_resolver.ProposalBindingMiddleware, prefix=settings.api_v1_prefix)
# "Today" is the day of the person who asks, where the workspace chose no time zone (the web sends X-Time-Zone).
app.add_middleware(person_zone.PersonZoneMiddleware)
# Upload routes refuse a body over their cap before it is spooled to disk (inside CORS, so a 413 carries its headers).
app.add_middleware(UploadBodyLimit, prefix=settings.api_v1_prefix)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=settings.cors_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
@app.get(f"{settings.api_v1_prefix}/health", include_in_schema=False)
def health() -> dict:
    """Open liveness. Also under the API prefix: the staging gateway only forwards /api/proposer/v1/* (plan 6)."""
    return {"status": "ok"}


app.include_router(api_router, prefix=settings.api_v1_prefix)
