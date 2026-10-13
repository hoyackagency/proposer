# backend/app/services/export_check/gate.py
"""The one place an export becomes a saved GeneratedDocument: check, then block, force or save."""

from pathlib import Path

from sqlmodel import Session

from app.models import GeneratedDocument
from app.services.export_check.model import ExportBlocked, ExportFacts, ExportText
from app.services.export_check.runner import run


def finish(session: Session, *, proposal_id, fmt: str, path: Path, filename: str, version: str, text: ExportText,
           facts: ExportFacts, force: bool, persist: bool, cleanup: tuple[Path, ...] = ()) -> GeneratedDocument:
    from app.services.company_profile import get_profile

    report = run(text, facts, get_profile(session).check_severities)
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
