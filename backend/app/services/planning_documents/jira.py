import re
from decimal import Decimal, DecimalException, InvalidOperation
from typing import Any

from app.services.planning_documents.schemas import (
    AcceptanceCriterion,
    DeliveryBlock,
    JiraPlan,
    JiraRegister,
    JiraRegisterRow,
    JiraTask,
    _exact_sum,
    validate_content,
)


def validate_jira_plan(jira_plan: JiraPlan | dict[str, Any]) -> JiraPlan:
    value = jira_plan.model_dump(mode="python") if isinstance(jira_plan, JiraPlan) else jira_plan
    plan = validate_content("jira_plan", value)
    if not isinstance(plan, JiraPlan):
        raise TypeError("Jira plan validation returned the wrong content type")
    if plan.delivery_blocks:
        expected = derived_block_dependencies(plan)
        for block in plan.delivery_blocks:
            if set(block.dependencies) != set(expected[block.id]):
                raise ValueError(
                    f"{block.id} dependencies do not match task dependencies: "
                    f"expected {expected[block.id]}, got {block.dependencies}"
                )
    return plan


def derived_block_dependencies(plan: JiraPlan) -> dict[str, list[str]]:
    """Each authored delivery block's dependencies, fully derived from the task dependencies."""
    return _block_dependencies(plan, _task_block_assignment(plan.delivery_blocks))


def build_delivery_blocks(
    jira_plan: JiraPlan | dict[str, Any], cap_hours: int | str | Decimal | None
) -> list[DeliveryBlock]:
    """Package blocks without deriving metadata from dependency order.

    Authored block primary roles are preserved. Derived blocks inherit their only role or the unique role with the
    greatest exact total task hours; a tie requires an explicitly authored block primary_role.
    """
    plan = validate_jira_plan(jira_plan)
    cap = _cap_value(cap_hours)
    if cap is not None:
        for task in plan.tasks:
            if task.hours > cap:
                raise ValueError(
                    f"{task.id} has {task.hours} hours, exceeding the {cap}-hour cap; "
                    "decompose the task explicitly instead of splitting it arbitrarily"
                )

    blocks = plan.delivery_blocks or _derive_epic_blocks(plan)
    assignment = _task_block_assignment(blocks)
    dependencies = _block_dependencies(plan, assignment)
    task_order = _topological_tasks(plan.tasks)
    task_map = {task.id: task for task in plan.tasks}
    packed: list[DeliveryBlock] = []
    for block in _topological_blocks(blocks, dependencies):
        tasks = [task_map[task_id] for task_id in task_order if assignment[task_id] == block.id]
        story_points = _exact_sum(task.story_points for task in tasks)
        hours = _exact_sum(task.hours for task in tasks)
        if cap is not None and hours > cap:
            raise ValueError(
                f"{block.id} has {hours} hours, exceeding the {cap}-hour cap; "
                "provide an explicit coherent decomposition instead of splitting the block arbitrarily"
            )
        packed.append(
            DeliveryBlock(
                id=block.id,
                title=block.title,
                epic_id=block.epic_id,
                primary_role=block.primary_role,
                task_ids=[task.id for task in tasks],
                acceptance_criteria=block.acceptance_criteria,
                dependencies=dependencies[block.id],
                story_points=story_points,
                hours=hours,
            )
        )
    return packed


def jira_register(jira_plan: JiraPlan | dict[str, Any]) -> list[JiraRegisterRow]:
    return JiraRegister(plan=validate_jira_plan(jira_plan)).rows


def _derive_epic_blocks(plan: JiraPlan) -> list[DeliveryBlock]:
    next_acceptance_id = max(
        (int(match.group(1)) for task in plan.tasks for criterion in task.acceptance_criteria
         if (match := re.fullmatch(r"AC-(\d+)", criterion.id))),
        default=0,
    ) + 1
    task_order = _topological_tasks(plan.tasks)
    task_map = {task.id: task for task in plan.tasks}
    blocks: list[DeliveryBlock] = []
    for epic in plan.epics:
        tasks = [task_map[task_id] for task_id in task_order if task_map[task_id].epic_id == epic.id]
        if not tasks:
            continue
        block_number = len(blocks) + 1
        block_id = f"BLOCK-{block_number:03d}"
        blocks.append(
            DeliveryBlock(
                id=block_id,
                title=epic.title,
                epic_id=epic.id,
                primary_role=_derived_primary_role(tasks, block_id),
                task_ids=[task.id for task in tasks],
                acceptance_criteria=[
                    AcceptanceCriterion(
                        id=f"AC-{next_acceptance_id + block_number - 1:03d}",
                        statement=epic.outcome,
                        verification=f"Demonstrate the accepted outcome for tasks: {', '.join(task.id for task in tasks)}",
                    )
                ],
                dependencies=[],
                story_points=_exact_sum(task.story_points for task in tasks),
                hours=_exact_sum(task.hours for task in tasks),
            )
        )
    return blocks


def _derived_primary_role(tasks: list[JiraTask], block_id: str) -> str:
    role_hours = {
        role: _exact_sum(task.hours for task in tasks if task.primary_role == role)
        for role in dict.fromkeys(task.primary_role for task in tasks)
    }
    greatest_hours = max(role_hours.values())
    leaders = [role for role, hours in role_hours.items() if hours == greatest_hours]
    if len(leaders) != 1:
        raise ValueError(
            f"{block_id} primary-role hours are tied at {greatest_hours} across {sorted(leaders)}; "
            "an explicitly authored block primary_role is required"
        )
    return leaders[0]


def _task_block_assignment(blocks: list[DeliveryBlock]) -> dict[str, str]:
    return {task_id: block.id for block in blocks for task_id in block.task_ids}


def _block_dependencies(plan: JiraPlan, assignment: dict[str, str]) -> dict[str, list[str]]:
    block_ids = [block.id for block in plan.delivery_blocks] or list(dict.fromkeys(assignment.values()))
    dependencies = {block_id: [] for block_id in block_ids}
    for task in plan.tasks:
        target = assignment[task.id]
        for dependency in task.dependencies:
            source = assignment[dependency]
            if source != target and source not in dependencies[target]:
                dependencies[target].append(source)
    return dependencies


def _topological_tasks(tasks: list[JiraTask]) -> list[str]:
    task_map = {task.id: task for task in tasks}
    remaining = [task.id for task in tasks]
    completed: set[str] = set()
    ordered: list[str] = []
    while remaining:
        for task_id in remaining:
            if all(dependency in completed for dependency in task_map[task_id].dependencies):
                break
        else:
            raise ValueError("Jira task dependency cycle prevents delivery-block ordering")
        remaining.remove(task_id)
        completed.add(task_id)
        ordered.append(task_id)
    return ordered


def _topological_blocks(
    blocks: list[DeliveryBlock], dependencies: dict[str, list[str]]
) -> list[DeliveryBlock]:
    block_map = {block.id: block for block in blocks}
    remaining = [block.id for block in blocks]
    completed: set[str] = set()
    ordered: list[DeliveryBlock] = []
    while remaining:
        for block_id in remaining:
            if all(dependency in completed for dependency in dependencies[block_id]):
                break
        else:
            raise ValueError("delivery block dependency cycle prevents packaging")
        remaining.remove(block_id)
        completed.add(block_id)
        ordered.append(block_map[block_id])
    return ordered


def _cap_value(cap_hours: int | str | Decimal | None) -> Decimal | None:
    if cap_hours is None:
        return None
    if isinstance(cap_hours, bool):
        raise ValueError("delivery-block cap must be a positive finite number")
    try:
        cap = Decimal(str(cap_hours))
    except (InvalidOperation, DecimalException, ValueError) as exc:
        raise ValueError("delivery-block cap must be a positive finite number") from exc
    if not cap.is_finite() or cap <= 0:
        raise ValueError("delivery-block cap must be a positive finite number")
    return cap


__all__ = ["build_delivery_blocks", "derived_block_dependencies", "jira_register", "validate_jira_plan"]
