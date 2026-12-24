"""Discard transient website logos without deleting the member's other suggestions."""
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import load_only
from sqlmodel import Session, select

from app.models import SetupFill

LOGO = "business.identity.logo"
EXPIRED = "This logo preview has expired. Read the website again or leave the logo out."
LIFETIME = timedelta(days=7)
_BATCH = 8
_PATHS = ("website", "batch")  # the reads that can bring a logo


def expired(row):
    if row.path not in _PATHS or row.status != "completed" or row.applied_at or not row.finished_at:
        return False
    finished = row.finished_at
    if finished.tzinfo is None:  # SQLite drops timezone metadata.
        finished = finished.replace(tzinfo=UTC)
    return finished <= datetime.now(UTC) - LIFETIME


def discard(row, reason=None):
    row.attachment = row.attachment_type = None
    if row.path not in _PATHS:
        return
    result = deepcopy(row.result_json)
    for section in result.get("sections", []):
        for field in section.get("fields", []):
            if field["path"] == LOGO:
                field["preview"] = None
                if reason:
                    field.update(status="invalid", default_accept=False, invalid_reason=reason)
    row.result_json = result


def sweep(session):
    # The maintenance session has no tenant scope. Lock only a small batch and
    # leave the binary payload in the database until the UPDATE clears it.
    rows = session.exec(select(SetupFill).options(
        load_only(SetupFill.id, SetupFill.path, SetupFill.status, SetupFill.result_json)
    ).where(
        SetupFill.path.in_(_PATHS), SetupFill.attachment.is_not(None), SetupFill.applied_at.is_(None),
        (SetupFill.status == "failed") | ((SetupFill.status == "completed") &
                                         (SetupFill.finished_at <= datetime.now(UTC) - LIFETIME)),
    ).order_by(SetupFill.id).limit(_BATCH).with_for_update(skip_locked=True)).all()
    for row in rows:
        discard(row, EXPIRED if row.status == "completed" else None)
    session.commit()
    return len(rows)


def run_cleanup(engine, stop):
    while not stop.is_set():
        try:
            with Session(engine) as session:
                count = sweep(session)
            stop.wait(1 if count == _BATCH else 3600)
        except Exception:  # noqa: BLE001 -- keep private review contents out of logs
            logging.getLogger(__name__).warning("Website logo cleanup paused. Retrying shortly.")
            stop.wait(60)
