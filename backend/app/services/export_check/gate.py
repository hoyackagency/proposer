# backend/app/services/export_check/gate.py
"""The one place an export becomes a saved GeneratedDocument: check, then block, force or save."""

import time
from contextvars import ContextVar
from pathlib import Path
from uuid import UUID

from sqlmodel import Session

from app.services import document_storage, file_store
from app.models import GeneratedDocument, Proposal
from app.services.export_check.model import ExportBlocked, ExportFacts, ExportText
from app.services.export_check.runner import run
from app.services.layout.report import LayoutReport

# The export route sets a list here and reads the check's duration and finding count back for its timing line.
check_timing: ContextVar[list | None] = ContextVar("check_timing", default=None)


def finish(session: Session, *, proposal_id, document_id: UUID, fmt: str, path: Path, filename: str, version: str,
           text: ExportText, facts: ExportFacts, force: bool, persist: bool,
           cleanup: tuple[Path, ...] = (), layout: LayoutReport | None = None) -> GeneratedDocument:
    """Check the rendered file at path and save its row (id document_id, storage_key the bare file name).

    persist=False is the dry run: the unsaved row comes back with its report. A blocked export that is not forced
    removes its file and raises ExportBlocked. The cleanup files (an export's intermediate by-products) go on every
    outcome, and the file itself goes with any failure before its row is saved. layout (a PDF export's layout report) is
    attached to the report as data: it is never a finding, so it neither blocks nor changes the checks.
    """
    from app.services.company_profile import get_profile, prepared_by

    saved = False
    try:
        check_started = time.perf_counter()
        proposal = session.get(Proposal, proposal_id)
        report = run(text, facts, get_profile(session, proposal.organization_id if proposal else None).check_severities)
        if layout is not None:
            report = report.model_copy(update={"layout": layout})
        if (sink := check_timing.get()) is not None:
            sink[:] = [round((time.perf_counter() - check_started) * 1000), len(report.findings)]
        fields = dict(id=document_id, proposal_id=proposal_id, format=fmt, storage_key=document_storage.key_for(path), filename=filename,
                      version=version, created_by=prepared_by(proposal))
        if not persist:
            saved = True  # the dry run's caller owns its directory
            return GeneratedDocument(**fields, check_report_json=report.model_dump_json())
        blocking = report.blocking
        # A price a person still has to type cannot be passed over: the document would state none at all.
        if blocking and (not force or any(finding.id == "typed_price_missing" for finding in blocking)):
            raise ExportBlocked(report)
        if blocking:
            report = report.model_copy(update={"forced": True, "overridden": sorted({finding.id for finding in blocking})})
        if proposal is not None and not facts.is_gov:
            from app.services.quote_view import file_price_words, prices_mark
            from app.services.visuals.placement import cover_mark

            report = report.model_copy(update={"prices": prices_mark(session, proposal), "price_words": file_price_words(session, proposal),
                                               "cover": cover_mark(session, proposal) if fmt in ("pdf", "docx") else None})
        record = GeneratedDocument(**fields, check_report_json=report.model_dump_json())
        file_store.publish(path)  # before the row is saved: a row never names a file the bucket does not hold
        try:
            if proposal is not None and not facts.is_gov:
                from app.services.proposal_contracts import freeze_snapshots
                from app.services.quote_view import freeze_for_export

                freeze_snapshots(session, proposal)
                freeze_for_export(session, proposal)
            session.add(record)
            session.commit()
        except BaseException:
            file_store.discard(path)
            raise
        saved = True
        session.refresh(record)
        return record
    finally:
        for item in (cleanup if saved else (path, *cleanup)):
            Path(item).unlink(missing_ok=True)
