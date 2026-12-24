"""The preview HTML cache, its ETag and the warm-up after writes (FB-32, Phase 12 plan 05).

GET /proposals/{id}/documents/preview (the web, MCP get_document_preview and the sales funnel) answers from an HTML file
on this container's disk when nothing the render reads has changed. The file is named by a fingerprint of every input of
``document_service.render_preview_html``, found by reading the render path and by capturing the SQL it runs:

Rows (their columns hashed, so a change is seen whether or not a column like updated_at moved):
  1. ``proposal``: every column (title, status, template, quote terms, engine offer, MSA choice and fields, payment terms,
     rate override, defaults snapshot, campaigns, ...).
  2. ``client``: every column (names, legal fields, logo path, ...).
  3. ``qarecord`` rows of the proposal (the discovery answers, used by the deterministic summary).
  4. ``pricingmodel`` rows of the proposal.
  5. ``agentrun``: the latest ``proposal_writer`` run of the proposal, every column (the draft, so a new write, a draft
     edit, a section regeneration and a master revision are all a new or changed latest run).
  6. ``engine_run`` rows of the proposal: id, status, adopted, reason, schema and the inputs, outputs and artifacts
     sha256 (the run payloads are immutable; the offer itself is on the proposal row).
  7. ``quote_line`` rows of the proposal, every column.
  8. ``quote_version`` rows of the proposal: id, number, content hash, draft run, created_at.
  9. ``proposal_visual_slot``, ``proposal_visual_candidate`` and ``proposal_visual_request`` rows of the proposal, every
     column (approvals, picks, skips, captions, statuses).
  10. ``org_settings``: the proposal's organization's row and the null (seed) row, every column (identity, signature,
     logos, document and contract defaults, commercial terms, validity: every settings group), and the name the cover
     prints: the workspace's own, from ``core.organizations``, until somebody types one.
  11. ``contract_template``: the ordered proposal_contract rows and their library entries, or the legacy MSA.
Files (size and modification time; the render may fetch them from the bucket, so they are read again after a render):
  12. the identity's light and dark logo, the client's logo, and every MSA template file in the organization's template
      directory (the file chain used when no library contract matches).
Code and time:
  13. ``CACHE_SCHEMA`` (this module), charts ``RENDER_VERSION`` and ``STATIC_VERSION``, and ``PROPOSER_GIT_COMMIT`` (the
      image's commit), so a release never serves HTML an older build rendered.
  14. the workspace's day and the UTC date (validity dates and the cover date), and the ``fonts`` mode (``url`` or ``data``).

Anything missed is bounded by ``preview_cache_ttl_seconds`` (30 minutes by default): an older entry is rendered again
and logged ``stale``. Entries live under ``<preview_cache_dir or client_assets_dir/preview>/<organization>/<proposal>/
<fingerprint>.html``, at most three per proposal, none older than seven days. A preview whose chart drawing failed is
never stored, so a chart lost to a Chromium timeout is drawn again on the next request.

The ETag is a hash of the HTML. A request whose If-None-Match names it is answered 304 from a fresh entry, without a
render.

``warm(organization_id, proposal_id)`` queues one background render of a proposal (with data fonts, the web's mode) on a
single thread, coalescing repeated requests for the same proposal, in a session held to the proposal's organization. A
failure is logged and never raised.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import or_
from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import Client, PricingModel, Proposal, QARecord
from app.models.contract_template import ContractTemplate
from app.models.engine_run import EngineRun
from app.models.org_settings import OrgSettingsRow
from app.models.quote import QuoteLine, QuoteVersion
from app.models.visual import ProposalVisualCandidate, ProposalVisualRequest, ProposalVisualSlot
from app.services.commercial import workspace_today

LOGGER = logging.getLogger(__name__)

Fonts = Literal["url", "data"]
State = Literal["hit", "miss", "stale"]
CACHE_SCHEMA = "preview-html-1"
MAX_ENTRIES_PER_PROPOSAL = 3
MAX_AGE_SECONDS = 7 * 24 * 3600
SWEEP_EVERY_SECONDS = 3600

_ENGINE_COLUMNS = (EngineRun.id, EngineRun.status, EngineRun.adopted, EngineRun.reason, EngineRun.schema_version,
                   EngineRun.created_at, EngineRun.inputs_sha256, EngineRun.outputs_sha256, EngineRun.artifacts_sha256,
                   EngineRun.baseline_id, EngineRun.legacy_evidence_status)
_QUOTE_VERSION_COLUMNS = (QuoteVersion.id, QuoteVersion.number, QuoteVersion.content_hash, QuoteVersion.draft_run_id,
                          QuoteVersion.created_at)


# ---- fingerprint -------------------------------------------------------------------------------------------------------

def _plain(value):
    if isinstance(value, (bytes, bytearray)):
        return hashlib.sha256(value).hexdigest()
    return value


def _row(obj) -> list:
    """Every mapped column of an ORM row, in table order."""
    return [_plain(getattr(obj, column.key)) for column in obj.__table__.columns]


def _rows(session: Session, model, *where, order_by) -> list:
    return [_row(obj) for obj in session.exec(select(model).where(*where).order_by(*order_by)).all()]


def _columns(session: Session, columns: tuple, *where, order_by) -> list:
    return [[_plain(value) for value in row] for row in session.exec(select(*columns).where(*where).order_by(*order_by)).all()]


def _digest(parts) -> str:
    blob = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _code_version() -> list:
    from app.services.charts import render

    return [CACHE_SCHEMA, render.RENDER_VERSION, render.STATIC_VERSION, os.environ.get("PROPOSER_GIT_COMMIT", "")]


def _database_part(session: Session, proposal: Proposal) -> list:
    """Sources 1 to 11 of the module docstring, read through the caller's (tenancy-scoped) session."""
    from app.services.company_profile import prepared_by
    from app.services.proposal_writer_service import _latest_writer_run

    pid = proposal.id
    client = session.get(Client, proposal.client_id)
    writer = _latest_writer_run(session, pid)
    organization = proposal.organization_id
    settings_rows = (or_(OrgSettingsRow.organization_id == organization, OrgSettingsRow.organization_id.is_(None))
                     if organization is not None else OrgSettingsRow.organization_id.is_(None))
    return [
        ["proposal", _row(proposal)],
        ["client", _row(client) if client is not None else None],
        ["qarecord", _rows(session, QARecord, QARecord.proposal_id == pid, order_by=(QARecord.id,))],
        ["pricingmodel", _rows(session, PricingModel, PricingModel.proposal_id == pid, order_by=(PricingModel.id,))],
        ["agentrun", _row(writer) if writer is not None else None],
        ["engine_run", _columns(session, _ENGINE_COLUMNS, EngineRun.proposal_id == pid, order_by=(EngineRun.id,))],
        ["quote_line", _rows(session, QuoteLine, QuoteLine.proposal_id == pid, order_by=(QuoteLine.id,))],
        ["quote_version", _columns(session, _QUOTE_VERSION_COLUMNS, QuoteVersion.proposal_id == pid,
                                   order_by=(QuoteVersion.id,))],
        ["proposal_visual_slot", _rows(session, ProposalVisualSlot, ProposalVisualSlot.proposal_id == pid,
                                       order_by=(ProposalVisualSlot.id,))],
        ["proposal_visual_candidate", _rows(session, ProposalVisualCandidate, ProposalVisualCandidate.proposal_id == pid,
                                            order_by=(ProposalVisualCandidate.id,))],
        ["proposal_visual_request", _rows(session, ProposalVisualRequest, ProposalVisualRequest.proposal_id == pid,
                                          order_by=(ProposalVisualRequest.id,))],
        ["org_settings", _rows(session, OrgSettingsRow, settings_rows, order_by=(OrgSettingsRow.id,))],
        ["prepared_by", prepared_by(proposal)],
        ["contract_template", _contract_rows(session, proposal)],
    ]


def _contract_rows(session: Session, proposal: Proposal) -> list:
    """Source 11: list order, snapshots and all included library entries, else the legacy MSA."""
    from app.services.proposal_contracts import rows

    listed = rows(session, proposal)
    if listed:
        return [[_row(link), _row(contract)] for link, contract in listed]
    if not proposal.msa_template:
        return []
    from app.services.contract_library import _of_organization

    return _rows(session, ContractTemplate, _of_organization(proposal.organization_id),
                 ContractTemplate.filename == proposal.msa_template, order_by=(ContractTemplate.id,))


def _stat(path: Path | None) -> list | None:
    if path is None:
        return None
    try:
        info = path.stat()
    except OSError:
        return [str(path), None]
    return [str(path), info.st_size, info.st_mtime_ns]


def _files_part(session: Session, proposal: Proposal) -> list:
    """Source 12: the files the render reads, by size and modification time."""
    from app.services import client_assets
    from app.services.identity import identity_for, logo_paths
    from app.services.msa_template_service import template_directory

    paths: list[Path | None] = []
    try:
        paths.extend(logo_paths(identity_for(session, proposal=proposal)))
    except Exception:  # noqa: BLE001 - a fingerprint never fails a preview; the TTL bounds what it misses
        LOGGER.warning("preview_cache.logo_paths_failed", exc_info=True)
    client = session.get(Client, proposal.client_id)
    if client is not None:
        try:
            paths.append(client_assets.logo_path(client))
        except Exception:  # noqa: BLE001
            LOGGER.warning("preview_cache.client_logo_failed", exc_info=True)
    templates: Iterable[Path] = ()
    try:
        directory = template_directory(proposal.organization_id)
        templates = sorted(directory.glob("*.md")) if directory.is_dir() else ()
    except OSError:
        templates = ()
    return [_stat(path) for path in paths] + [_stat(path) for path in templates]


def _key(database: str, files: list, fonts: Fonts) -> str:
    today = datetime.now(timezone.utc).date().isoformat()
    return _digest([database, files, _code_version(), today, fonts])


def _parts(session: Session, proposal_id: UUID) -> tuple[Proposal, str, list]:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    return proposal, _digest([_database_part(session, proposal), workspace_today(session, proposal).isoformat()]), _files_part(session, proposal)


def fingerprint(session: Session, proposal_id: UUID, fonts: Fonts = "url") -> str:
    """The cache key of the proposal's preview in `fonts` mode: a sha256 over every input listed in the docstring."""
    _proposal, database, files = _parts(session, proposal_id)
    return _key(database, files, fonts)


# ---- disk cache --------------------------------------------------------------------------------------------------------

def cache_root() -> Path:
    settings = get_settings()
    return Path(settings.preview_cache_dir) if settings.preview_cache_dir else Path(settings.client_assets_dir) / "preview"


def entry_path(organization_id: UUID | None, proposal_id: UUID, key: str) -> Path:
    return cache_root() / (str(organization_id) if organization_id is not None else "none") / str(proposal_id) / f"{key}.html"


def etag_of(html: str) -> str:
    return '"' + hashlib.sha256(html.encode("utf-8")).hexdigest()[:32] + '"'


def _fresh(path: Path) -> tuple[str | None, State]:
    """The entry's HTML when it is younger than the TTL; else None and whether it was missing or stale."""
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return None, "miss"
    if age > get_settings().preview_cache_ttl_seconds:
        return None, "stale"
    try:
        return path.read_text(encoding="utf-8"), "hit"
    except OSError:
        return None, "miss"


def _store(path: Path, html: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
        temporary.write_text(html, encoding="utf-8")
        os.replace(temporary, path)
        _prune(path.parent)
        _sweep()
    except OSError:
        LOGGER.warning("preview_cache.store_failed", exc_info=True)


def _prune(directory: Path) -> None:
    """At most MAX_ENTRIES_PER_PROPOSAL entries in a proposal's directory: the newest stay."""
    entries = sorted(directory.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in entries[MAX_ENTRIES_PER_PROPOSAL:]:
        old.unlink(missing_ok=True)


_SWEEP_LOCK = threading.Lock()
_LAST_SWEEP = 0.0


def _sweep() -> None:
    """Remove entries (and stray temporary files) older than seven days, at most once an hour per process."""
    global _LAST_SWEEP
    now = time.time()
    with _SWEEP_LOCK:
        if now - _LAST_SWEEP < SWEEP_EVERY_SECONDS:
            return
        _LAST_SWEEP = now
    for path in cache_root().rglob("*"):
        try:
            if path.is_file() and now - path.stat().st_mtime > MAX_AGE_SECONDS:
                path.unlink(missing_ok=True)
        except OSError:
            continue


_KEY_LOCKS_GUARD = threading.Lock()
_KEY_LOCKS: dict[Path, threading.Lock] = {}


def _key_lock(path: Path) -> threading.Lock:
    """One lock per entry, so a request that arrives while the warm-up renders the same entry waits for it instead of
    rendering it a second time."""
    with _KEY_LOCKS_GUARD:
        if len(_KEY_LOCKS) > 1024:
            for key in [k for k, lock in _KEY_LOCKS.items() if not lock.locked()]:
                del _KEY_LOCKS[key]
        return _KEY_LOCKS.setdefault(path, threading.Lock())


def lookup(session: Session, proposal_id: UUID, fonts: Fonts = "url") -> tuple[str | None, str, State]:
    """(fresh cached HTML or None, fingerprint, state) without rendering: the route answers 304 or a hit from it."""
    proposal, database, files = _parts(session, proposal_id)
    key = _key(database, files, fonts)
    html, state = _fresh(entry_path(proposal.organization_id, proposal.id, key))
    return html, key, state


def preview_html(session: Session, proposal_id: UUID, fonts: Fonts = "url") -> tuple[str, str, State]:
    """(HTML, ETag, cache state) of the proposal's preview: a fresh entry when the fingerprint matches one, else a render,
    stored when no chart failed to draw and nothing the render reads changed while it ran."""
    from app.services import document_service
    from app.services.charts import render

    proposal, database, files = _parts(session, proposal_id)
    organization_id = proposal.organization_id
    path = entry_path(organization_id, proposal.id, _key(database, files, fonts))
    html, state = _fresh(path)
    if html is not None:
        return html, etag_of(html), state
    with _key_lock(path):
        cached, _again = _fresh(path)  # another thread (the warm-up) may have rendered it while this one waited
        if cached is not None:
            return cached, etag_of(cached), "hit"
        failures = render.failure_count()
        html = document_service.render_preview_html(session, proposal_id, fonts=fonts)
        if render.failure_count() != failures:
            LOGGER.info("preview_cache.not_stored reason=chart_failed")
            return html, etag_of(html), state
        _proposal, database_after, files_after = _parts(session, proposal_id)
        if database_after != database:
            LOGGER.info("preview_cache.not_stored reason=changed_during_render")
            return html, etag_of(html), state
        # Stored under the fingerprint read after the render: the render may have fetched a logo or the MSA template
        # from the bucket, which changes the files part but not what the HTML shows.
        stored = entry_path(organization_id, proposal.id, _key(database, files_after, fonts))
        _store(stored, html)
    return html, etag_of(html), state


# ---- warm-up -----------------------------------------------------------------------------------------------------------

_WARM_LOCK = threading.Condition()
_PENDING: dict[UUID, UUID | None] = {}   # proposal -> organization, in arrival order; one entry per proposal
_RUNNING: set[UUID] = set()
_WARM_THREAD: threading.Thread | None = None


def warm(organization_id: UUID | None, proposal_id: UUID) -> bool:
    """Queue one background render of the proposal's preview (data fonts, the web's mode), to run after the caller's
    commit. A proposal already waiting is not queued twice (True only when this call queued it). Never raises."""
    global _WARM_THREAD
    try:
        if not get_settings().preview_warmup_enabled:
            return False
        with _WARM_LOCK:
            if proposal_id in _PENDING:
                return False
            _PENDING[proposal_id] = organization_id
            if _WARM_THREAD is None or not _WARM_THREAD.is_alive():
                _WARM_THREAD = threading.Thread(target=_warm_loop, daemon=True, name="preview-warm")
                _WARM_THREAD.start()
            _WARM_LOCK.notify_all()
        return True
    except Exception:  # noqa: BLE001 - a warm-up never fails the write that asked for it
        LOGGER.warning("documents.preview.warm enqueue_failed proposal_id=%s", proposal_id, exc_info=True)
        return False


def _warm_loop() -> None:
    while True:
        with _WARM_LOCK:
            while not _PENDING:
                _WARM_LOCK.wait()
            proposal_id = next(iter(_PENDING))
            organization_id = _PENDING.pop(proposal_id)
            _RUNNING.add(proposal_id)
        try:
            _warm_one(organization_id, proposal_id)
        finally:
            with _WARM_LOCK:
                _RUNNING.discard(proposal_id)
                _WARM_LOCK.notify_all()


def _warm_one(organization_id: UUID | None, proposal_id: UUID) -> str:
    """Render one preview into the cache in a session of its own, held to the proposal's organization (and, for a
    private proposal, to its member, as the write worker holds it). Logs one documents.preview.warm line."""
    from app.core import db, tenancy

    started, state = time.perf_counter(), "error"
    try:
        with Session(db.engine) as session:
            proposal = session.get(Proposal, proposal_id)
            if proposal is None:
                state = "gone"
            elif organization_id is not None and proposal.organization_id != organization_id:
                state = "skipped"  # never render one organization's proposal for another's request
            else:
                if proposal.organization_id is not None:
                    tenancy.scope(session, proposal.organization_id, proposal.membership_id,
                                  private_only=proposal.membership_id is not None)
                _html, _etag, state = preview_html(session, proposal_id, "data")
    except Exception:  # noqa: BLE001 - logged, never raised
        state = "error"
        LOGGER.warning("documents.preview.warm failed proposal_id=%s", proposal_id, exc_info=True)
    finally:
        LOGGER.info("documents.preview.warm cache=%s ms=%d proposal_id=%s", state,
                    round((time.perf_counter() - started) * 1000), proposal_id)
    return state


def wait_idle(timeout: float = 30.0) -> bool:
    """True once no warm-up is queued or running (tests and scripts)."""
    deadline = time.monotonic() + timeout
    with _WARM_LOCK:
        while _PENDING or _RUNNING:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            _WARM_LOCK.wait(left)
    return True
