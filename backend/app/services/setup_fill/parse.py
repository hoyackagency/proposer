"""Read setup JSON and CSV inside the shared resource-limited parser."""
import csv
import io
import json
import math
import re

_OPEN = re.compile(r"^[ \t]*(?:```|‘‘‘)(northstar-setup|json)[ \t]*\r?$", re.MULTILINE)
_CLOSE = re.compile(r"^[ \t]*(?:```|‘‘‘)[ \t]*\r?$", re.MULTILINE)
_MULTI = {"outcomes", "tags", "offerings", "deliverables", "exclusions", "win_themes"}
_CONSENT = {"yes": True, "true": True, "1": True, "no": False, "false": False, "0": False}


def _blocks(text):
    pos = 0
    while start := _OPEN.search(text, pos):
        end = _CLOSE.search(text, start.end())
        if not end:
            raise ValueError("Expected a complete block.")
        yield start[1], text[start.end():end.start()]
        pos = end.end()


def _decode(block):
    """Remove trailing commas outside quoted strings, then allow one extra trailing brace."""
    chars = list(block)
    quoted = escaped = False
    for i, char in enumerate(block):
        if escaped:
            escaped = False
        elif char == '"':
            quoted = not quoted
        elif quoted and char == "\\":
            escaped = True
        elif not quoted and char == ",":
            j = i + 1
            while j < len(block) and block[j] in " \t\r\n":
                j += 1
            if j < len(block) and block[j] in "]}":
                chars[i] = " "
    text = "".join(chars).strip()
    document, end = json.JSONDecoder(object_pairs_hook=_object).raw_decode(text)
    if text[end:].strip() not in ("", "}") or not isinstance(document, dict):
        raise ValueError
    return document


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs) or any(len(key) > 100 for key in obj):
        raise ValueError
    return obj


def _check(value, depth=0):
    if depth > 12:
        raise ValueError
    if isinstance(value, dict):
        return 1 + sum(_check(key, depth + 1) + _check(item, depth + 1) for key, item in value.items())
    if isinstance(value, list):
        if len(value) > 500:
            raise ValueError
        return 1 + sum(_check(item, depth + 1) for item in value)
    if isinstance(value, str):
        if "\0" in value:
            raise ValueError
        value.encode("utf-8")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError
    return 1


def fits(value, example):
    """Whether a value has the shape of the example. What the shape holds is checked later."""
    if value is None:
        return True
    if isinstance(value, int) and value.bit_length() > 1000:
        return False  # too large to reckon with, and no other value may be lost for it
    if isinstance(example, dict):
        return isinstance(value, dict) and all(fits(part, example[key]) for key, part in value.items() if key in example)
    if isinstance(example, list):
        return isinstance(value, list) and all(item is not None and fits(item, example[0]) for item in value)
    if isinstance(example, (int, float)) and not isinstance(example, bool):
        return isinstance(value, (int, float, str)) and not isinstance(value, bool)
    if isinstance(example, bool):
        return isinstance(value, (bool, int, float, str))
    return isinstance(value, str)


def _tidy(value, example):
    """A detail without the entries of its lists that are not of the kind the list holds. When no other is left it stays as
    it is, and the review says that it could not be read."""
    if isinstance(example, dict) and isinstance(value, dict):
        return {key: _tidy(part, example.get(key)) for key, part in value.items()}
    if isinstance(example, list) and example and isinstance(value, list):
        whole = [one for one in value if one is not None and fits(one, example[0]) and not (
            isinstance(one, dict) and any(one.get(key) in (None, "") for key in example[0] if key in ("milestone", "estimate", "number")))]
        return whole or value
    return value


def _structured(text):
    merged = {}
    nodes = 0
    for language, block in _blocks(text):
        doc = _decode(block)
        if doc.get("format") != "northstar-setup" and language == "json":
            continue
        nodes += _check(doc)
        if nodes > 15_000 or doc.get("format") != "northstar-setup" or type(doc.get("version")) is not int:
            raise ValueError
        if not merged:
            merged = {"format": doc["format"], "version": doc["version"]}
        if merged["version"] != doc["version"]:
            raise ValueError
        for step, sections in doc.items():
            if step in {"format", "version"}:
                continue
            if not isinstance(sections, dict):
                return {"error": "invalid"}
            group = merged.setdefault(step, {})
            for key, value in sections.items():
                if key in group:
                    return {"error": "overlap", "section": f"{step}.{key}"}
                group[key] = value
    if not merged:
        return {"error": "no_structured_reply"}
    return {"document": merged, "chars": len(text)}


def _csv(text, templates):
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    headers = [x.strip() for x in next(reader, [])]
    section = next((name for name, expected in templates.items() if sorted(expected) == sorted(headers)), None)
    if not section:
        return {"error": "headers"}
    items = []
    for number, row in enumerate(reader, 2):
        if number > 501:
            return {"error": "rows"}
        if len(row) != len(headers):
            return {"error": "columns", "row": number}
        item = {}
        for key, raw in zip(headers, row, strict=True):
            value = raw.strip()
            if not value:
                continue
            if key in _MULTI:
                item[key] = [part.strip() for part in value.split(";") if part.strip()]
            elif key == "may_name_client":
                if value.casefold() not in _CONSENT:
                    return {"error": "consent", "row": number}
                item[key] = _CONSENT[value.casefold()]
            elif key in ("pricing_method", "billing_rate"):
                item["default_" + key] = value
            else:
                item[key] = value
        items.append(item)
    if _check(items) > 15_000:
        raise ValueError
    return {"section": section, "items": items, "chars": len(text)}


def read_setup(data: bytes, templates=None) -> dict:
    """Child only. Bound the shape and size of the result before downstream validation in the API."""
    try:
        text = data.decode("utf-8-sig")
        return _csv(text, templates) if templates else _structured(text)
    except (ValueError, RecursionError, OverflowError, csv.Error):
        return {"error": "invalid"}


def _read(data, *, templates=None):
    from app.services.setup_fill.sources import MAX_CHARS
    from app.services.upload_guard import UploadRejected, run_parse_worker
    from fastapi import HTTPException

    try:
        return run_parse_worker(data, {"mode": "setup", "max_chars": MAX_CHARS, "templates": templates},
                                too_complex="This reply is too large or complex. Try one section at a time.",
                                not_now="Could not read this reply right now. Try again later.")
    except UploadRejected as exc:
        raise HTTPException(422, str(exc)) from None


def has_csv_header(text: str) -> bool:
    """Recognize either template in pasted text with a bounded look at its first line."""
    from app.services.setup_fill.sections import CSV_TEMPLATES

    first = text[:2048].splitlines()
    if not first:
        return False
    try:
        headers = [column.strip() for column in next(csv.reader([first[0]], strict=True))]
    except csv.Error:
        return False
    return any(sorted(template.headers) == sorted(headers) for template in CSV_TEMPLATES.values())


def parse_csv(data: bytes) -> tuple[dict, int]:
    from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION
    from app.services.setup_fill.sections import CSV_TEMPLATES
    from fastapi import HTTPException

    templates = {template.section: template.headers for template in CSV_TEMPLATES.values()}
    result = _read(data, templates=templates)
    error = result.get("error")
    if error == "headers":
        options = " or ".join(", ".join(headers) for headers in templates.values())
        raise HTTPException(422, "Use a CSV with these columns in the first row. Choose " + options + ".")
    if error == "rows":
        raise HTTPException(422, "Upload at most 500 CSV rows at a time.")
    if error == "columns":
        raise HTTPException(422, f"Row {result['row']} needs one cell for each column.")
    if error == "consent":
        raise HTTPException(422, f"Row {result['row']} needs yes, no, true, false, 1 or 0 for may_name_client.")
    if error or result.get("section") not in templates or not result.get("items"):
        raise HTTPException(422, "Use a valid CSV with a header and at least one row of data.")
    step, key = result["section"].split(".")
    return {"format": SETUP_FORMAT, "version": SETUP_VERSION, step: {key: result["items"]}}, result["chars"]


def parse_reply(data: bytes) -> tuple[dict, int]:
    from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION
    from app.services.setup_fill.sections import SECTIONS
    from fastapi import HTTPException

    result = _read(data)
    if result.get("error") == "overlap":
        section = result["section"]
        if section in SECTIONS:
            raise HTTPException(422, f"We found two answers for {section}. Paste one.")
    if result.get("error") == "no_structured_reply":
        raise HTTPException(422, {"code": "no_structured_reply", "message": "Paste a reply with a northstar-setup block."})
    document = result.get("document", {})
    if document.get("format") != SETUP_FORMAT or type(document.get("version")) is not int:
        raise HTTPException(422, "Use one complete northstar-setup block with valid JSON and a format version.")
    version = document["version"]
    if version != SETUP_VERSION:
        raise HTTPException(422, f"This reply is for setup format version {version}. This app reads version {SETUP_VERSION}.")
    for section in SECTIONS.values():  # the lists in one item. An item that is odd itself says so in the review
        if isinstance(step := document.get(section.step), dict) and section.key in step:
            items = step[section.key]
            step[section.key] = [_tidy(one, section.shape) for one in items] if isinstance(items, list) and isinstance(section.example, list) \
                else _tidy(items, section.shape)
    return document, result["chars"]
