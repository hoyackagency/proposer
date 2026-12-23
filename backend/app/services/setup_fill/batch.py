"""Several sources read as one job (path "batch"). The signatures and limits the routes use. Package P1 fills them in."""
from fastapi import HTTPException

from app.models import SetupFill

ENABLED = False  # what /setup/schema reports. True once start and the decide functions work.
MAX_ITEMS = 10  # files and pasted texts together
MAX_URLS = 3
MAX_BYTES = 25 * 1024 * 1024  # the whole request
MAX_CHARS = 240_000  # read by the model, all sources together
NOT_YET = "Reading several sources at once is not available yet."


def start(session, principal, membership_id, *, files, texts, urls, scope) -> SetupFill:
    """Take in every source and queue or finish one row. The route commits. files are UploadFile."""
    raise HTTPException(503, NOT_YET)


def latest(session) -> SetupFill | None:
    """The member's newest batch that is being read or has open cards."""
    return None
