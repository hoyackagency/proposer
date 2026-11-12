"""The check a generated Jira plan must pass before it is stored: an engine dry run.

The plan is turned into the engine input the same way a reviewed plan is (``engine_input_from_plan``), stamped the way
``engine_runs.service.create_run`` stamps a real run, and run through the pure ``run_engines`` without persisting
anything. Whatever would stop the real run (a coverage key outside the catalog, a requirement with no or two owners, the
hour cap, a role tie, a title with a figure in it, ...) goes back to the model as the correction, in the engine's own
words. Only ``ValueError`` leaves this check."""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal

from pydantic import ValidationError
from sqlmodel import Session

from app.estimation.methods.catalog_loader import load_catalog
from app.models import Proposal
from app.services.planning_documents.schemas import JiraPlan, with_engine_roles


def readable(exc: ValidationError) -> str:
    """A pydantic validation error as plain lines: the rule's own message, with the location when a field is named
    (no `input_value=...`, no documentation links, no `Value error,` prefix)."""
    lines = []
    for error in exc.errors(include_url=False, include_input=False):
        message = " ".join(str(error["msg"]).split()).removeprefix("Value error, ")
        location = ".".join(str(part) for part in error["loc"])
        lines.append(f"{location}: {message}" if location else message)
    return "\n".join(lines)


def _in_block_ids(reason: str, package_blocks: dict[str, str]) -> str:
    """The run's reason names work packages (WP-001); the model only knows delivery blocks, so say which block."""
    return re.sub(r"\bWP-\d{3,}\b", lambda m: f"{package_blocks.get(m.group(0), m.group(0))} ({m.group(0)})", reason)


def dry_run(session: Session, proposal: Proposal, plan: JiraPlan) -> None:
    """Raise ValueError (with the engine's reason) unless the engine would price this plan as a complete run."""
    from app.services.engine_runs.pipeline import run_engines
    from app.services.engine_runs.service import current_commercial, current_labor_cost
    from app.services.planning_documents.service import engine_input_from_plan

    package_blocks: dict[str, str] = {}
    try:
        inputs = engine_input_from_plan(
            plan.model_dump(mode="json"), proposal.max_block_hours, source_id="dry-run",
            maturity_evidence="Dry run of a generated Jira plan before it is stored.",
        )
        package_blocks = {block.package_id: block.id for block in inputs.delivery_blocks or []}
        stamped = inputs.model_copy(update={
            "commercial": current_commercial(session, proposal),
            "labor_cost": current_labor_cost(session) if inputs.packages else None,
            "delivery_block_cap_hours": (
                Decimal(proposal.max_block_hours) if proposal.max_block_hours is not None
                else inputs.delivery_block_cap_hours
            ),
        })
        result = run_engines(stamped)
    except ValidationError as exc:
        raise ValueError(readable(exc)) from None
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"the engine input could not be built from this plan: {type(exc).__name__}: {exc}") from None
    if result.status != "complete":
        reason = _in_block_ids(result.reason or f"the engine run ended {result.status}", package_blocks)
        if "is not in the catalog" in reason:
            reason += f". coverage_key must be exactly one of: {', '.join(load_catalog().keys)}"
        raise ValueError(reason)


def plan_check(session: Session, proposal: Proposal) -> Callable[[JiraPlan], None]:
    """The ``chat_json(check=...)`` hook for a Jira plan of this proposal."""
    return lambda plan: dry_run(session, proposal, plan)
