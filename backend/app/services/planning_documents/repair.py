"""Deterministic repairs of model JSON, applied before validation, where the intent is unambiguous and nothing is
invented. Anything else stays invalid and goes back to the model as one correction request (hermes_client.chat_json)."""

from __future__ import annotations

import re
from copy import deepcopy
from decimal import Decimal
from typing import Any

from app.services.planning_documents.schemas import with_engine_roles


def _renumber_duplicate_acceptance_ids(document: dict, owner_fields: tuple[str, ...]) -> None:
    """Acceptance-criterion ids are unique across a document's owners (a Jira plan's tasks and delivery blocks, the FRD's
    requirements): a repeated id keeps its first holder, and each later holder takes the next unused number."""
    holders = [criterion for field in owner_fields for owner in document.get(field) or []
               if isinstance(owner, dict) for criterion in owner.get("acceptance_criteria") or []
               if isinstance(criterion, dict)]
    numbers = [int(m.group(1)) for c in holders if (m := re.fullmatch(r"AC-(\d+)", str(c.get("id"))))]
    next_number = max(numbers, default=0) + 1
    seen: set[Any] = set()
    for criterion in holders:
        if criterion.get("id") in seen:
            criterion["id"] = f"AC-{next_number:03d}"
            next_number += 1
        seen.add(criterion["id"])


def _derive_block_totals(plan: dict) -> None:
    """A delivery block's story_points and hours are the sums over its tasks, so they are written from the tasks (a block
    naming a task that is not there or one whose numbers are unreadable is left as it is)."""
    from app.services.planning_documents.schemas import JiraTask, _exact_sum

    tasks: dict[str, JiraTask] = {}
    for task in plan.get("tasks") or []:
        try:
            tasks[task["id"]] = JiraTask.model_validate(task)
        except Exception:
            continue
    for block in plan.get("delivery_blocks") or []:
        if not isinstance(block, dict) or not isinstance(block.get("task_ids"), list):
            continue
        members = [tasks.get(task_id) if isinstance(task_id, str) else None for task_id in block["task_ids"]]
        if not members or None in members:
            continue
        block["story_points"] = format(_exact_sum(task.story_points for task in members), "f")
        block["hours"] = format(_exact_sum(task.hours for task in members), "f")


def _derive_block_dependencies(plan: dict) -> None:
    """A delivery block's dependencies are fully derived from the task dependencies, so when the rest of the reply is a
    valid plan its stated block dependencies (even an unknown block, a cycle or itself) are replaced by the derived ones;
    anything else is left as it is."""
    from app.services.planning_documents.jira import derived_block_dependencies
    from app.services.planning_documents.schemas import validate_content

    blocks = plan.get("delivery_blocks") or []
    if not blocks:
        return
    probe = deepcopy(plan)
    for block in probe["delivery_blocks"]:
        block["dependencies"] = []
    derived = derived_block_dependencies(validate_content("jira_plan", probe))
    for block in plan["delivery_blocks"]:
        block["dependencies"] = derived[block["id"]]


def _single_primary_key(entity: dict) -> None:
    """One primary key per entity. A key entry that restates the attributes already flagged primary_key, or repeats an
    earlier primary entry, is the same key declared twice; a different second key is a real conflict and is left."""
    if "keys" in entity and not isinstance(entity["keys"], list):
        return
    keys = [k for k in entity.get("keys") or [] if isinstance(k, dict)]
    flagged = [a.get("name") for a in entity.get("attributes") or []
               if isinstance(a, dict) and a.get("primary_key") is True]
    kept: list[dict] = []
    primary: list[dict] = []
    for key in entity.get("keys") or []:
        if isinstance(key, dict) and key.get("kind") == "primary":
            if any(set(key.get("attributes") or []) == set(other.get("attributes") or []) for other in primary):
                continue
            primary.append(key)
        kept.append(key)
    if flagged and len(primary) == 1 and set(primary[0].get("attributes") or []) == set(flagged):
        kept = [key for key in kept if key is not primary[0]]
    if keys or "keys" in entity:
        entity["keys"] = kept


def _set_hours_per_story_point(plan: dict, rate: Decimal) -> None:
    """Every task of a plan with a task list carries the owner's rate (a task that is not an object is left alone)."""
    tasks = plan.get("tasks")
    if not isinstance(tasks, list):
        return
    for task in tasks:
        if isinstance(task, dict):
            task["hours_per_story_point"] = format(rate.normalize(), "f")


def repair_content(kind: str, value: Any, *, engine_roles: bool = False,
                   hours_per_story_point: Decimal | None = None) -> Any:
    """The reply with its unambiguous slips fixed, or the original value: a repair never raises (a reply it cannot make
    sense of goes back to the model as an ordinary correction request). ``engine_roles`` maps a Jira plan's roles onto
    the engine's four: for a story-point proposal only, whose prompt asks for them; any other plan keeps its roles as
    written (the engine boundary maps a stored plan whenever one is priced). ``hours_per_story_point`` is the owner's rate
    for a story-point proposal: it replaces whatever rate the model wrote on every task, before block totals are derived."""
    if not isinstance(value, dict) or kind not in ("jira_plan", "database", "frd"):
        return value
    try:
        fixed = deepcopy(value)
        if kind == "frd":
            _renumber_duplicate_acceptance_ids(fixed, ("requirements",))
        elif kind == "jira_plan":
            _renumber_duplicate_acceptance_ids(fixed, ("tasks", "delivery_blocks"))
            if engine_roles:
                fixed = with_engine_roles(fixed)
            if hours_per_story_point is not None:
                _set_hours_per_story_point(fixed, hours_per_story_point)
            try:
                _derive_block_totals(fixed)
            except Exception:  # unreadable numbers: the model gets the problems
                pass
            try:
                _derive_block_dependencies(fixed)
            except Exception:  # not a valid plan yet: the model gets the problems
                pass
        else:
            for entity in fixed.get("entities") or []:
                if isinstance(entity, dict):
                    _single_primary_key(entity)
        return fixed
    except Exception:
        return value
