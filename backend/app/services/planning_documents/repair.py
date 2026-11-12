"""Deterministic repairs of model JSON, applied before validation, where the intent is unambiguous and nothing is
invented. Anything else stays invalid and goes back to the model as one correction request (hermes_client.chat_json)."""

from __future__ import annotations

import re
from copy import deepcopy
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


def _derive_block_dependencies(plan: dict) -> None:
    """A delivery block's dependencies are fully derived from the task dependencies, so when the reply is otherwise a
    valid plan its stated block dependencies are replaced by the derived ones; anything else is left as it is."""
    from app.services.planning_documents.jira import derived_block_dependencies
    from app.services.planning_documents.schemas import validate_content

    model = validate_content("jira_plan", plan)
    if not model.delivery_blocks:
        return
    derived = derived_block_dependencies(model)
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


def repair_content(kind: str, value: Any) -> Any:
    """The reply with its unambiguous slips fixed, or the original value: a repair never raises (a reply it cannot make
    sense of goes back to the model as an ordinary correction request)."""
    if not isinstance(value, dict) or kind not in ("jira_plan", "database", "frd"):
        return value
    try:
        fixed = deepcopy(value)
        if kind == "frd":
            _renumber_duplicate_acceptance_ids(fixed, ("requirements",))
        elif kind == "jira_plan":
            _renumber_duplicate_acceptance_ids(fixed, ("tasks", "delivery_blocks"))
            fixed = with_engine_roles(fixed)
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
