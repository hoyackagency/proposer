"""Capture FRESH writer generations in the same transaction as the draft (one-time review).

Only a fresh writer generation queues the one-time adversarial review. Derived drafts never do:
owner or Hermes edits (edited_from_run_id), section regenerations (regenerated_from_run_id),
imports (source="import") and the review's own master revision (adversarial_panel_id,
master_revision_of). Edits after finalization therefore never start another review.

The second flush runs after the writer row exists. Rollbacks remove both records.
No network calls or review configuration reads occur in the writer transaction.
"""

import json
from contextlib import contextmanager
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session
from app.models.agent_run import AgentRun
from app.models.adversarial import ReviewDispatch

# input_json keys that mark a writer run as derived from an earlier draft or from the review.
DERIVED_DRAFT_KEYS = (
    "adversarial_panel_id",
    "master_revision_of",
    "edited_from_run_id",
    "regenerated_from_run_id",
    "answers_pass_of",
)


def fresh_generation(metadata: dict) -> bool:
    """True only for a fresh writer generation (not an edit, regeneration, import or revision)."""
    if any(metadata.get(key) for key in DERIVED_DRAFT_KEYS):
        return False
    return metadata.get("source") != "import"


@contextmanager
def intermediate_draft(session):
    previous = session.info.get("suppress_review_dispatch", False)
    session.info["suppress_review_dispatch"] = True
    try:
        yield
    finally:
        session.info["suppress_review_dispatch"] = previous


@event.listens_for(Session, "before_flush")
def collect_drafts(session, *_):
    pending = []
    if not session.info.get("suppress_review_dispatch"):
        for run in session.new.union(session.dirty):
            if not isinstance(run, AgentRun) or run.agent_name != "proposal_writer":
                continue
            if run.status in {"running", "failed"} or not run.completed_at:
                continue
            state = inspect(run)
            if run not in session.new and not any(
                state.attrs[key].history.has_changes()
                for key in ("status", "output_json", "completed_at")
            ):
                continue
            try:
                metadata = json.loads(run.input_json)
                output = json.loads(run.output_json)
            except (TypeError, ValueError):
                continue
            if (
                not isinstance(metadata, dict)
                or not isinstance(output, dict)
                or not output
            ):
                continue
            if not fresh_generation(metadata):
                continue  # One review per fresh generation; derived drafts never re-trigger it.
            pending.append((run.id, run.proposal_id))
    session.info["review_dispatch_pending"] = pending


@event.listens_for(Session, "after_flush_postexec")
def enqueue_drafts(session, *_):
    for run_id, proposal_id in session.info.pop("review_dispatch_pending", []):
        if not session.get(ReviewDispatch, run_id):
            session.add(ReviewDispatch(writer_run_id=run_id, proposal_id=proposal_id))
