"""Several sources read as one job (path "batch").

What `result_json` of a batch row holds. Every write merges into it and assigns a new dictionary.
- sources: a SourceRead each. `ours` is True from the start for pasted text and for a CSV with our headers.
- sections: the combined findings as SetupSectionRead, filled when the read ends. `hold` is what is known then.
- reads: how many model reads the row counts as.
- decisions: {path: {"state", "automatic", "at", and whatever decide.py keeps to undo}}. "source:2" is a path too.
  Only decide.py writes it. jobs.read puts the three named keys on the field with that path.
- about: what decide.py needs once the texts are gone, per source id as a string:
  {"2": {"domain": host of a web address or None, "structured": a block found in an uploaded file,
         "business": [business and legal names the source gives], "mentions": [known names found in its text]}}.
  Known names are the workspace, the saved company and signer, the owner, and every business name in the read.
- near: {path: [{"source_id", "value", "names": [names of a business, or of a person, within 500 characters of the
  quote in that source]}]} for the fields of business.identity and account.person, one entry per source and value.
- found, done, known, started: only while the read runs.
"""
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
