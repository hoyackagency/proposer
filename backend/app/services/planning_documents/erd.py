import math
import xml.etree.ElementTree as ET
from typing import Any

from app.services.planning_documents.schemas import DatabaseSpecification, validate_content


SVG_NAMESPACE = "http://www.w3.org/2000/svg"


def render_erd_svg(content: DatabaseSpecification | dict[str, Any]) -> str:
    _validate_xml_content(content if isinstance(content, dict) else content.model_dump(mode="python"))
    model = content if isinstance(content, DatabaseSpecification) else validate_content("database", content)
    entities = list(model.entities)
    columns = max(1, math.ceil(math.sqrt(len(entities))))
    card_width = max(
        240,
        max(
            48 + 7 * max(
                len(entity.name),
                *(len(_entity_attribute_label(entity, attribute)) for attribute in entity.attributes),
            )
            for entity in entities
        ),
    )
    card_heights = [52 + 24 * len(entity.attributes) for entity in entities]
    row_heights = []
    for start in range(0, len(entities), columns):
        row_heights.append(max(card_heights[start : start + columns]))

    margin = 48
    column_gap = 96
    row_gap = 112
    width = margin * 2 + columns * card_width + (columns - 1) * column_gap
    height = margin * 2 + sum(row_heights) + max(0, len(row_heights) - 1) * row_gap
    positions: dict[str, tuple[float, float, float, float]] = {}
    y = margin
    for row_index, row_height in enumerate(row_heights):
        for column in range(columns):
            index = row_index * columns + column
            if index >= len(entities):
                break
            x = margin + column * (card_width + column_gap)
            entity = entities[index]
            positions[entity.name] = (x, y, card_width, card_heights[index])
        y += row_height + row_gap

    ET.register_namespace("", SVG_NAMESPACE)
    root = ET.Element(
        _tag("svg"),
        {
            "width": str(width),
            "height": str(height),
            "viewBox": f"0 0 {width} {height}",
            "role": "img",
            "aria-labelledby": "erd-title erd-description",
        },
    )
    ET.SubElement(root, _tag("title"), {"id": "erd-title"}).text = "Database entity relationship diagram"
    ET.SubElement(root, _tag("desc"), {"id": "erd-description"}).text = (
        "Entities, attributes, keys and relationships from the structured database specification."
    )
    ET.SubElement(
        root,
        _tag("rect"),
        {"x": "0", "y": "0", "width": str(width), "height": str(height), "fill": "#ffffff"},
    )
    relationships = ET.SubElement(root, _tag("g"), {"id": "relationships"})
    for relationship in model.relationships:
        _draw_relationship(relationships, relationship, positions)
    entity_group = ET.SubElement(root, _tag("g"), {"id": "entities"})
    for index, entity in enumerate(entities):
        _draw_entity(entity_group, entity, positions[entity.name], index)

    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True, short_empty_elements=True) + "\n"


def _draw_entity(parent: ET.Element, entity, position: tuple[float, float, float, float], index: int) -> None:
    x, y, width, height = position
    group = ET.SubElement(parent, _tag("g"), {"id": f"entity-{index}", "data-entity": entity.name})
    ET.SubElement(
        group,
        _tag("rect"),
        {
            "x": _number(x),
            "y": _number(y),
            "width": _number(width),
            "height": _number(height),
            "rx": "6",
            "fill": "#f8fafc",
            "stroke": "#334155",
            "stroke-width": "1.5",
        },
    )
    ET.SubElement(
        group,
        _tag("rect"),
        {
            "x": _number(x),
            "y": _number(y),
            "width": _number(width),
            "height": "36",
            "rx": "6",
            "fill": "#dbeafe",
        },
    )
    ET.SubElement(
        group,
        _tag("text"),
        {
            "x": _number(x + 12),
            "y": _number(y + 24),
            "font-family": "monospace",
            "font-size": "15",
            "font-weight": "700",
            "fill": "#0f172a",
        },
    ).text = entity.name
    markers = _entity_key_markers(entity)
    for attribute_index, attribute in enumerate(entity.attributes):
        ET.SubElement(
            group,
            _tag("text"),
            {
                "x": _number(x + 12),
                "y": _number(y + 60 + 24 * attribute_index),
                "font-family": "monospace",
                "font-size": "13",
                "fill": "#1e293b",
            },
        ).text = _attribute_label(attribute, **markers[attribute.name])


def _draw_relationship(parent: ET.Element, relationship, positions: dict[str, tuple[float, float, float, float]]) -> None:
    source = positions[relationship.from_entity]
    target = positions[relationship.to_entity]
    source_x = source[0] + source[2] / 2
    source_y = source[1] + source[3] / 2
    target_x = target[0] + target[2] / 2
    target_y = target[1] + target[3] / 2
    group = ET.SubElement(parent, _tag("g"), {"data-relationship": relationship.name})
    ET.SubElement(
        group,
        _tag("line"),
        {
            "x1": _number(source_x),
            "y1": _number(source_y),
            "x2": _number(target_x),
            "y2": _number(target_y),
            "stroke": "#475569",
            "stroke-width": "1.5",
        },
    )
    label_x = (source_x + target_x) / 2
    label_y = (source_y + target_y) / 2 - 8
    label = f"{relationship.name} ({relationship.cardinality})"
    ET.SubElement(
        group,
        _tag("rect"),
        {
            "x": _number(label_x - len(label) * 3.5 - 5),
            "y": _number(label_y - 14),
            "width": _number(len(label) * 7 + 10),
            "height": "20",
            "fill": "#ffffff",
            "fill-opacity": "0.9",
        },
    )
    ET.SubElement(
        group,
        _tag("text"),
        {
            "x": _number(label_x),
            "y": _number(label_y),
            "text-anchor": "middle",
            "font-family": "sans-serif",
            "font-size": "12",
            "fill": "#334155",
        },
    ).text = label


def _entity_key_markers(entity) -> dict[str, dict[str, bool]]:
    markers = {
        attribute.name: {
            "primary": attribute.primary_key,
            "foreign": bool(attribute.references),
            "unique": attribute.unique,
        }
        for attribute in entity.attributes
    }
    for key in entity.keys:
        for attribute_name in key.attributes:
            markers[attribute_name][key.kind] = True
    return markers


def _entity_attribute_label(entity, attribute) -> str:
    return _attribute_label(attribute, **_entity_key_markers(entity)[attribute.name])


def _attribute_label(attribute, primary: bool = False, foreign: bool = False, unique: bool = False) -> str:
    key = ("PK " if primary or attribute.primary_key else "") + (
        "FK " if foreign or attribute.references else ""
    )
    required = " required" if attribute.required else ""
    unique_text = " unique" if unique or attribute.unique else ""
    return f"{key}{attribute.name}: {attribute.data_type}{required}{unique_text}"


def _validate_xml_content(value: Any) -> None:
    if isinstance(value, str):
        for character in value:
            codepoint = ord(character)
            if not (
                codepoint in {0x09, 0x0A, 0x0D}
                or 0x20 <= codepoint <= 0xD7FF
                or 0xE000 <= codepoint <= 0xFFFD
                or 0x10000 <= codepoint <= 0x10FFFF
            ):
                raise ValueError(f"XML 1.0-invalid character U+{codepoint:04X} in database content")
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_xml_content(key)
            _validate_xml_content(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_xml_content(item)


def _tag(name: str) -> str:
    return f"{{{SVG_NAMESPACE}}}{name}"


def _number(value: float) -> str:
    return str(int(value)) if value.is_integer() else format(value, ".2f").rstrip("0").rstrip(".")
