"""Save, skip and undo single values of a batch. The signatures the routes use. Package P4 fills them in.

Every function gets a row of the signed-in member with path "batch", and commits its own transaction."""
from fastapi import HTTPException

from app.models import SetupFill
from app.schemas.setup_fill import ApplyResult, NotUndone
from app.services.setup_fill.batch import NOT_YET


def save_stated(session, fill, principal) -> SetupFill:
    """Save what is safe and has no decision yet. Repeating it changes nothing."""
    raise HTTPException(503, NOT_YET)


def accept(session, fill, paths, edits, principal) -> ApplyResult:
    """A yes on cards. "source:2" in paths means that source 2 is about this business."""
    raise HTTPException(503, NOT_YET)


def skip(session, fill, paths, everything, principal) -> SetupFill:
    """Skip the paths, or with everything each open question and guess. Never services that wait for a rate."""
    raise HTTPException(503, NOT_YET)


def undo(session, fill, paths, principal) -> tuple[SetupFill, list[NotUndone]]:
    """Put back the values from before. A value changed since stays, and is listed with the reason."""
    raise HTTPException(503, NOT_YET)
