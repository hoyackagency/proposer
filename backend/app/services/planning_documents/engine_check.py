"""The check a generated Jira plan must pass before it is stored: an engine dry run.

The plan is turned into the engine input the same way a reviewed plan is (``engine_input_from_plan``), stamped the way
``engine_runs.service.create_run`` stamps a real run, and run through the pure ``run_engines`` without persisting
anything. Whatever would stop the real run (a coverage key outside the catalog, a requirement with no or two owners, the
hour cap, a role tie, a title with a figure in it, ...) goes back to the model as the correction. The engine stops at its
first failure, so the correction is built from everything that can be computed from the plan itself (``plan_problems``),
then the engine's own words. The plan must also leave the unattended chain something to offer: a priced, selectable row.

Only a ``ValueError`` (a pydantic ``ValidationError`` included) from building or evaluating the plan is a correction; any
other exception (the database, the catalog load) is an infrastructure fault and propagates."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from pydantic import ValidationError
from sqlmodel import Session

from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.packages import Basis, WorkPackageInput
from app.models import Proposal
from app.schemas.estimation_method import EstimationMethod
from app.services.planning_documents.schemas import JiraPlan

# The plan's field where the engine input says `requirements` (the engine input is built from functional_requirements).
_PLAN_FIELDS = {"requirements": "functional_requirements"}


def readable(exc: ValidationError) -> str:
    """A pydantic validation error as plain lines: the rule's own message, with the location when a field is named
    (no `input_value=...`, no documentation links, no `Value error,` prefix), in the plan's own field names."""
    lines = []
    for error in exc.errors(include_url=False, include_input=False):
        message = " ".join(str(error["msg"]).split()).removeprefix("Value error, ")
        parts = [str(part) for part in error["loc"]]
        if parts:
            parts[0] = _PLAN_FIELDS.get(parts[0], parts[0])
        location = ".".join(parts)
        lines.append(f"{location}: {message}" if location else message)
    return "\n".join(lines)


@dataclass(frozen=True)
class _Block:
    id: str
    title: str
    epic_id: str
    task_ids: tuple[str, ...]
    derived_from_epic: bool

    @property
    def label(self) -> str:
        return f"{self.id} (made from epic {self.epic_id})" if self.derived_from_epic else self.id


def _blocks(plan: JiraPlan) -> list[_Block]:
    """The delivery blocks the engine will see: the authored ones, or one per epic that has tasks (BLOCK-001, ...), as
    ``jira.build_delivery_blocks`` derives them."""
    if plan.delivery_blocks:
        return [_Block(b.id, b.title, b.epic_id, tuple(b.task_ids), False) for b in plan.delivery_blocks]
    blocks: list[_Block] = []
    for epic in plan.epics:
        task_ids = tuple(task.id for task in plan.tasks if task.epic_id == epic.id)
        if task_ids:
            blocks.append(_Block(f"BLOCK-{len(blocks) + 1:03d}", epic.title, epic.id, task_ids, True))
    return blocks


def _text_problem(model, field: str, value: str) -> str | None:
    """What the engine's own validator says about one text field (``None`` when it accepts it): the model is asked about
    that field alone, so the limits stay the engine's."""
    try:
        model.model_validate({field: value})
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_input=False):
            if error["loc"] == (field,) and error["type"] == "value_error":
                return " ".join(str(error["msg"]).split()).removeprefix("Value error, ")
    return None


def _arithmetic(tasks) -> str:
    """How the hours came about, in the model's own terms: the rate may be the owner's, written over the reply's."""
    points = sum((task.story_points for task in tasks), Decimal(0))
    rates = sorted({task.hours_per_story_point for task in tasks})
    if len(rates) != 1:
        return f" ({points} story points at the tasks' hours per point)"
    return f" ({points} story points x {rates[0]} hours per point)"


def plan_problems(plan: JiraPlan, max_block_hours) -> list[str]:
    """Everything the engine would refuse that can be read off the plan itself, in the order the model should fix it:
    the valid coverage keys and every task outside them, every requirement whose owning-block count is not one, every task
    and block over the cap, every note and title the engine's text rules refuse. Independent of the engine's order (it
    reports only the first)."""
    blocks = _blocks(plan)
    block_of = {task_id: block for block in blocks for task_id in block.task_ids}
    tasks = {task.id: task for task in plan.tasks}
    problems: list[str] = []

    catalog = load_catalog().keys
    outside = [task for task in plan.tasks if task.coverage_key not in catalog]
    if outside:
        problems.append(f"coverage_key must be exactly one of: {', '.join(catalog)}")
        for task in outside:
            where = f" in block {block_of[task.id].label}" if task.id in block_of else ""
            problems.append(f"task {task.id}{where} has coverage_key {task.coverage_key!r}, which is not in the catalog")

    for requirement in plan.functional_requirements:
        owners = [block.id for block in blocks
                  if any(requirement.id in tasks[task_id].requirement_ids for task_id in block.task_ids)]
        if len(owners) != 1:
            problems.append(f"requirement {requirement.id} must have exactly one functional owner; found {owners}: "
                            "tasks in exactly one delivery block must reference it through requirement_ids")

    if max_block_hours is not None:
        cap = Decimal(str(max_block_hours))
        for task in plan.tasks:
            if task.hours > cap:
                problems.append(f"task {task.id} has {task.hours} hours, exceeding the {cap}-hour cap{_arithmetic([task])}")
        for block in blocks:
            members = [tasks[task_id] for task_id in block.task_ids]
            hours = sum((task.hours for task in members), Decimal(0))
            if hours > cap:
                problems.append(
                    f"block {block.label} has {hours} hours, exceeding the {cap}-hour cap{_arithmetic(members)}")

    for task in plan.tasks:
        problem = _text_problem(Basis, "note", task.evidence_basis.note)
        if problem:
            problems.append(f"task {task.id}: evidence note: {problem}")
    for block in blocks:
        problem = _text_problem(WorkPackageInput, "title", block.title)
        if problem:
            problems.append(f"block {block.label}: {problem}")
    return problems


def _without_what_is_named(engine_lines: list[str], named: list[str]) -> list[str]:
    """The engine's own lines that the computed problems do not already say (its `loc: message` lines compare by message)."""
    kept = []
    for line in engine_lines:
        core = line.split(": ", 1)[1] if re.match(r"^[\w.]+: ", line) else line
        if not any(core in item for item in named):
            kept.append(line)
    return kept


def _annotated(text: str, blocks: list[_Block], package_blocks: dict[str, str]) -> str:
    """The run's reason names work packages (WP-001) and, without authored delivery blocks, blocks the model never wrote
    (BLOCK-001): say which delivery block, and which epic a derived block was made from."""
    text = re.sub(r"\bWP-\d{3,}\b", lambda m: f"{package_blocks[m.group(0)]} ({m.group(0)})"
                  if m.group(0) in package_blocks else m.group(0), text)
    derived = {block.id: block for block in blocks if block.derived_from_epic}
    if derived:
        text = re.sub(r"\bBLOCK-\d{3}\b(?! \(made from)",
                      lambda m: derived[m.group(0)].label if m.group(0) in derived else m.group(0), text)
    return text


def dry_run(session: Session, proposal: Proposal, plan: JiraPlan, sent_rate: float | None = None,
            method: EstimationMethod | None = None) -> None:
    """Raise ValueError (the correction) unless the engine would price this plan as a complete run that leaves a priced,
    selectable row for the chain to offer. The trial is priced at the rate of the run itself (`sent_rate`: the one sent with
    the write). With none it checks the plan all the same: a missing rate is not the model's to correct. `method`: the
    firm's own numbers the plan is made with."""
    from app.services.engine_runs.pipeline import run_engines
    from app.services.engine_runs.service import current_commercial, current_labor_cost
    from app.services.offering_planning_chain import select_offer_row
    from app.services.planning_documents.service import engine_input_from_plan

    package_blocks: dict[str, str] = {}
    failure: str | None = None
    stamped = result = None
    try:
        inputs = engine_input_from_plan(
            plan.model_dump(mode="json"), proposal.max_block_hours, source_id="dry-run",
            maturity_evidence="Dry run of a generated Jira plan before it is stored.", method=method,
        )
        package_blocks = {block.package_id: block.id for block in inputs.delivery_blocks or []}
        stamped = inputs.model_copy(update={
            "commercial": current_commercial(session, proposal, sent_rate),
            "labor_cost": current_labor_cost(session, proposal.organization_id) if inputs.packages else None,
            "delivery_block_cap_hours": (
                Decimal(proposal.max_block_hours) if proposal.max_block_hours is not None
                else inputs.delivery_block_cap_hours
            ),
        })
        result = run_engines(stamped)
        if result.status != "complete":
            failure = result.reason or f"the engine run ended {result.status}"
    except ValidationError as exc:
        failure = readable(exc)
    except ValueError as exc:
        failure = str(exc)
    # anything else (the database, the catalog load) is not the model's fault: it propagates

    if failure is None:
        client = result.outputs.get("client") or {}
        capacity = stamped.capacity
        offer, _ = select_offer_row(client, bool(capacity and capacity.target_date),
                                    stamped.commercial is not None and stamped.commercial.approved_rate is not None)
        if offer is not None:
            return
        total = sum((task.hours for task in plan.tasks), Decimal(0))
        raise ValueError(
            f"the plan prices no selectable row: its tasks total {total} hours, too few for the engine to price; "
            "story_points x hours_per_story_point must add up to the hours the work really takes"
        )

    blocks = _blocks(plan)
    named = plan_problems(plan, proposal.max_block_hours)
    engine_lines = _without_what_is_named(failure.splitlines() or [failure], named)
    raise ValueError(_annotated("; ".join([*named, *engine_lines]), blocks, package_blocks))


def plan_check(session: Session, proposal: Proposal, sent_rate: float | None = None,
               method: EstimationMethod | None = None) -> Callable[[JiraPlan], None]:
    """The ``chat_json(check=...)`` hook for a Jira plan of this proposal."""
    return lambda plan: dry_run(session, proposal, plan, sent_rate, method)
