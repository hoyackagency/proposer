import csv
import io
import json
from decimal import Decimal
from typing import Any

import yaml
from pydantic import BaseModel

from app.services.planning_documents.catalog import DOCUMENT_CATALOG, DocumentKind
from app.services.planning_documents.erd import render_erd_svg
from app.services.planning_documents.schemas import (
    CONTENT_MODELS,
    NOT_PROVIDED,
    DeliveryBlock,
    JiraPlan,
    JiraRegister,
    JiraRegisterRow,
    JiraTask,
    MAX_FIXED_POINT_CHARS,
    OpenApiSpecification,
    validate_content,
)


JIRA_CSV_FIELDS = (
    "id",
    "epic_id",
    "requirement_ids",
    "title",
    "prd_description",
    "acceptance_criteria",
    "dependencies",
    "primary_role",
    "coverage_key",
    "story_points",
    "hours_per_story_point",
    "hours",
    "evidence_status",
    "evidence_note",
    "evidence_sources",
    "delivery_block_id",
)


def render_markdown(kind: DocumentKind, content: Any, title: str | None = None) -> str:
    """Markdown headed with ``title`` (the document's own title, which a planning template may set) or the catalog's."""
    model = _validated(kind, content)
    lines = [f"# {title or DOCUMENT_CATALOG[kind]['title']}", ""]
    if isinstance(model, JiraRegister):
        _render_jira_register(lines, model.rows)
    elif isinstance(model, JiraPlan):
        _render_jira_plan(lines, model)
    else:
        _render_model_fields(lines, model, 2)
    return "\n".join(lines).rstrip() + "\n"


def render_json(kind: DocumentKind, content: Any) -> str:
    model = _validated(kind, content)
    value: Any = model.rows if isinstance(model, JiraRegister) else model
    return _json_text(value, pretty=True, exclude_none=isinstance(model, OpenApiSpecification))


def render_openapi_yaml(content: OpenApiSpecification | dict[str, Any]) -> str:
    model = _validated("openapi", content)
    value = model.model_dump(mode="json", by_alias=True, exclude_none=True)
    return yaml.safe_dump(
        value,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=True,
        width=1000,
    )


def render_jira_csv(content: JiraPlan | JiraRegister | dict[str, Any]) -> str:
    if isinstance(content, dict):
        content = validate_content("jira_register" if "plan" in content else "jira_plan", content)
    if isinstance(content, JiraRegister):
        rows = content.rows
    elif isinstance(content, JiraPlan):
        rows = JiraRegister(plan=content).rows
    else:
        raise TypeError("Jira CSV content must be a JiraPlan or JiraRegister")

    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=JIRA_CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                "id": row.id,
                "epic_id": row.epic_id,
                "requirement_ids": _compact_json(row.requirement_ids),
                "title": row.title,
                "prd_description": row.prd_description,
                "acceptance_criteria": _compact_json(
                    [criterion.model_dump(mode="json") for criterion in row.acceptance_criteria]
                ),
                "dependencies": _compact_json(row.dependencies),
                "primary_role": row.primary_role,
                "coverage_key": row.coverage_key,
                "story_points": _decimal_text(row.story_points),
                "hours_per_story_point": _decimal_text(row.hours_per_story_point),
                "hours": _decimal_text(row.hours),
                "evidence_status": row.evidence_basis.status,
                "evidence_note": row.evidence_basis.note,
                "evidence_sources": _compact_json(
                    [source.model_dump(mode="json") for source in row.evidence_basis.sources]
                ),
                "delivery_block_id": row.delivery_block_id,
            }
        )
    return output.getvalue()


def _validated(kind: DocumentKind, content: Any) -> BaseModel:
    expected = CONTENT_MODELS[kind]
    if isinstance(content, expected):
        return content
    return validate_content(kind, content)


def _render_model_fields(lines: list[str], model: BaseModel, level: int) -> None:
    for name, field in type(model).model_fields.items():
        label = field.alias if field.alias and not field.alias.startswith("$") else name
        value = getattr(model, name)
        lines.extend([f"{'#' * level} {_label(label)}", ""])
        _render_value(lines, value, level + 1)


def _render_value(lines: list[str], value: Any, level: int) -> None:
    if isinstance(value, BaseModel):
        _render_model_fields(lines, value, level)
        return
    if value is None or value == "":
        lines.extend([NOT_PROVIDED, ""])
        return
    if isinstance(value, Decimal):
        lines.extend([_decimal_text(value), ""])
        return
    if isinstance(value, (str, int, float, bool)):
        lines.extend([_inline(value), ""])
        return
    if isinstance(value, (list, tuple)):
        if not value:
            lines.extend([NOT_PROVIDED, ""])
            return
        if all(not isinstance(item, (BaseModel, dict, list, tuple)) for item in value):
            for item in value:
                lines.append(f"- {_inline(item)}")
            lines.append("")
            return
        for index, item in enumerate(value, 1):
            if isinstance(item, BaseModel):
                lines.extend([f"{'#' * level} {_item_title(item, index)}", ""])
                _render_model_fields(lines, item, level + 1)
            elif isinstance(item, dict):
                lines.extend([f"{'#' * level} Item {index}", ""])
                _render_mapping(lines, item, level + 1)
            else:
                _render_value(lines, item, level)
        return
    if isinstance(value, dict):
        if not value:
            lines.extend([NOT_PROVIDED, ""])
            return
        _render_mapping(lines, value, level)
        return
    lines.extend([_inline(str(value)), ""])


def _render_mapping(lines: list[str], value: dict[Any, Any], level: int) -> None:
    for key in sorted(value, key=lambda item: str(item)):
        item = value[key]
        if isinstance(item, (BaseModel, dict, list, tuple)):
            lines.extend([f"{'#' * level} {_inline(key)}", ""])
            _render_value(lines, item, level + 1)
        else:
            lines.append(f"- **{_inline(key)}:** {_inline(item)}")
    if lines[-1] != "":
        lines.append("")


def _render_jira_plan(lines: list[str], plan: JiraPlan) -> None:
    for name in ("methodology", "functional_requirements", "epics", "complexity_drivers"):
        lines.extend([f"## {_label(name)}", ""])
        _render_value(lines, getattr(plan, name), 3)

    lines.extend(["## Tasks", ""])
    rows = JiraRegister(plan=plan).rows
    _render_jira_table(lines, rows)
    for task, row in zip(plan.tasks, rows, strict=True):
        lines.extend([f"### {task.id} — {task.title}", ""])
        _render_task_detail(lines, task, row)

    lines.extend(["## Delivery Blocks", ""])
    if not plan.delivery_blocks:
        lines.extend([NOT_PROVIDED, ""])
    else:
        lines.extend(
            [
                "| ID | Title | Epic | Primary role | Tasks | Story points | Hours | Dependencies |",
                "| --- | --- | --- | --- | --- | ---: | ---: | --- |",
            ]
        )
        for block in plan.delivery_blocks:
            lines.append(
                "| "
                + " | ".join(
                    (
                        _cell(block.id),
                        _cell(block.title),
                        _cell(block.epic_id),
                        _cell(block.primary_role),
                        _cell(", ".join(block.task_ids)),
                        _decimal_text(block.story_points),
                        _decimal_text(block.hours),
                        _cell(", ".join(block.dependencies) or NOT_PROVIDED),
                    )
                )
                + " |"
            )
        lines.append("")
        for block in plan.delivery_blocks:
            lines.extend([f"### {block.id} Acceptance Criteria", ""])
            _render_value(lines, block.acceptance_criteria, 4)

    lines.extend(["## Sources", ""])
    _render_value(lines, plan.sources, 3)


def _render_jira_register(lines: list[str], rows: list[JiraRegisterRow]) -> None:
    _render_jira_table(lines, rows)
    for row in rows:
        lines.extend([f"### {row.id} — {row.title}", ""])
        lines.extend(
            [
                f"- **PRD description:** {_inline(row.prd_description)}",
                f"- **Coverage key:** {_inline(row.coverage_key)}",
                f"- **Evidence status:** {_inline(row.evidence_basis.status)}",
                f"- **Evidence note:** {_inline(row.evidence_basis.note)}",
                "",
                "#### Acceptance Criteria",
                "",
            ]
        )
        _render_value(lines, row.acceptance_criteria, 5)
        lines.extend(["#### Evidence Sources", ""])
        _render_value(lines, row.evidence_basis.sources, 5)


def _render_jira_table(lines: list[str], rows: list[JiraRegisterRow]) -> None:
    lines.extend(
        [
            "| ID | Epic | Title | Requirements | Story points | Hours / point | Hours | Primary role | Dependencies | Delivery block |",
            "| --- | --- | --- | --- | ---: | ---: | ---: | --- | --- | --- |",
        ]
    )
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                (
                    _cell(row.id),
                    _cell(row.epic_id),
                    _cell(row.title),
                    _cell(", ".join(row.requirement_ids) or NOT_PROVIDED),
                    _decimal_text(row.story_points),
                    _decimal_text(row.hours_per_story_point),
                    _decimal_text(row.hours),
                    _cell(row.primary_role),
                    _cell(", ".join(row.dependencies) or NOT_PROVIDED),
                    _cell(row.delivery_block_id),
                )
            )
            + " |"
        )
    lines.append("")


def _render_task_detail(lines: list[str], task: JiraTask, row: JiraRegisterRow) -> None:
    lines.extend(
        [
            f"- **PRD description:** {_inline(task.prd_description)}",
            f"- **Primary role:** {_inline(task.primary_role)}",
            f"- **Coverage key:** {_inline(task.coverage_key)}",
            f"- **Story points:** {_decimal_text(task.story_points)}",
            f"- **Hours per story point:** {_decimal_text(task.hours_per_story_point)}",
            f"- **Hours:** {_decimal_text(row.hours)}",
            f"- **Evidence status:** {_inline(task.evidence_basis.status)}",
            f"- **Evidence note:** {_inline(task.evidence_basis.note)}",
            "",
            "#### Acceptance Criteria",
            "",
        ]
    )
    _render_value(lines, task.acceptance_criteria, 5)
    lines.extend(["#### Evidence Sources", ""])
    _render_value(lines, task.evidence_basis.sources, 5)


def _item_title(item: BaseModel, index: int) -> str:
    for field in ("id", "name", "title"):
        value = getattr(item, field, None)
        if value:
            return str(value)
    return f"Item {index}"


def _json_text(value: Any, pretty: bool, exclude_none: bool = False) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", by_alias=True, exclude_none=exclude_none)
    elif isinstance(value, list):
        value = [
            item.model_dump(mode="json", by_alias=True, exclude_none=exclude_none)
            if isinstance(item, BaseModel)
            else item
            for item in value
        ]
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        indent=2 if pretty else None,
        separators=None if pretty else (",", ":"),
    ) + "\n"


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _decimal_text(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("cannot render a nonfinite decimal")
    parts = value.as_tuple()
    digits = len(parts.digits)
    exponent = parts.exponent
    if exponent >= 0:
        output_length = digits + exponent
    elif digits + exponent > 0:
        output_length = digits + 1
    else:
        output_length = 2 - exponent
    output_length += int(parts.sign)
    if output_length > MAX_FIXED_POINT_CHARS:
        raise ValueError(f"fixed-point decimal output exceeds {MAX_FIXED_POINT_CHARS} characters")
    return format(value, "f")


def _inline(value: Any) -> str:
    if value is None or value == "":
        return NOT_PROVIDED
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        return _decimal_text(value)
    return str(value).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _cell(value: Any) -> str:
    return _inline(value).replace("|", "\\|")


def _label(value: str) -> str:
    return value.replace("_", " ").strip().capitalize()


__all__ = [
    "JIRA_CSV_FIELDS",
    "render_erd_svg",
    "render_jira_csv",
    "render_json",
    "render_markdown",
    "render_openapi_yaml",
]
