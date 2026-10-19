# backend/app/services/export_check/gate.py
"""The one place an export becomes a saved GeneratedDocument: check, then block, force or save."""

import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from sqlmodel import Session

from app.models import GeneratedDocument
from app.services.export_check.model import ExportBlocked, ExportFacts, ExportText
from app.services.export_check.runner import run

# The export route sets a list here and reads the check's duration and finding count back for its timing line.
check_timing: ContextVar[list | None] = ContextVar("check_timing", default=None)


def finish(session: Session, *, proposal_id, fmt: str, path: Path, filename: str, version: str, text: ExportText,
           facts: ExportFacts, force: bool, persist: bool, cleanup: tuple[Path, ...] = ()) -> GeneratedDocument:
    from app.services.company_profile import get_profile

    check_started = time.perf_counter()
    report = run(text, facts, get_profile(session).check_severities)
    if (sink := check_timing.get()) is not None:
        sink[:] = [round((time.perf_counter() - check_started) * 1000), len(report.findings)]
    fields = dict(proposal_id=proposal_id, format=fmt, storage_key=str(path), filename=filename, version=version)
    if not persist:
        return GeneratedDocument(**fields, check_report_json=report.model_dump_json())
    blocking = report.blocking
    if blocking and not force:
        for item in (path, *cleanup):
            Path(item).unlink(missing_ok=True)
        raise ExportBlocked(report)
    if blocking:
        report = report.model_copy(update={"forced": True, "overridden": sorted({finding.id for finding in blocking})})
    record = GeneratedDocument(**fields, check_report_json=report.model_dump_json())
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


@contextmanager
def preserving(*paths: Path):
    """Set existing files aside while an export renders over them: restored if the export fails or is blocked."""
    saved = {}
    for path in paths:
        if path.exists():
            backup = path.with_name(f"{path.name}.bak-{uuid4().hex[:8]}")
            path.replace(backup)
            saved[path] = backup
    try:
        yield
    except BaseException:
        for path, backup in saved.items():
            backup.replace(path)
        raise
    for backup in saved.values():
        backup.unlink(missing_ok=True)
