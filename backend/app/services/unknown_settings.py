"""What a stored settings document holds that this version of the app does not know.

A newer version may add a group, or a key at any depth of a known group, and then be rolled back. The settings models
stay strict (the save route refuses a key a caller sends that they do not have), so a stored document is parted before
it is read: ``known`` gives the part the models have and names the rest, and ``keep`` puts the rest back into the
document a write stores. The unknown part is never returned to a caller of the API, given to a model or logged; only
the names of its keys are.

Keys are covered, and the entries of a list of names (the graphs a proposal shows): a name this version does not have
is left out of what is read and goes back at the end of a list that is saved. Any other new *value* of a setting this
version has (a fourth proposal format, say) is still refused.
"""

import re
from collections.abc import Mapping
from functools import cache
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel

_PLAIN_KEY = re.compile(r"[\w.-]{1,80}")
_IDENTITY = ("id", "key", "kind")  # what tells one entry of a list from another, in the models that have one


def _arms(annotation) -> list:
    """The alternatives of an annotation, out of Annotated, Optional and unions."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return _arms(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return [arm for part in get_args(annotation) for arm in _arms(part)]
    return [annotation]


def _is_model(arm) -> bool:
    return isinstance(arm, type) and issubclass(arm, BaseModel)


def _arm(annotation, value):
    """The alternative that describes a JSON object or list; None for a plain value."""
    for arm in _arms(annotation):
        origin = get_origin(arm) or arm
        if isinstance(value, Mapping) and (_is_model(origin) or origin is dict):
            return arm
        if isinstance(value, list) and origin is list:
            return arm
    return None


@cache
def _fields(model: type[BaseModel]) -> dict[str, Any]:
    fields = {name: field.annotation for name, field in model.model_fields.items()}
    if "check_severities" in fields:  # its keys are checked by a validator (known_checks), not by its type
        from app.services.export_check.checks import REGISTRY

        fields["check_severities"] = dict[Literal[tuple(REGISTRY)], Any]
    return fields


def _children(arm, *values: Mapping) -> dict[str, Any]:
    """The known keys of an object, each with its annotation. A dict knows every key, unless its type lists them."""
    if _is_model(arm):
        return _fields(arm)
    key_type, item_type = get_args(arm) or (str, Any)
    allowed = [name for part in _arms(key_type) if get_origin(part) is Literal for name in get_args(part)]
    return {key: item_type for value in values for key in value if not allowed or key in allowed}


def _item_type(arm):
    return (get_args(arm) or (Any,))[0]


def _names(arm) -> tuple:
    """The names a list may hold, when its type lists them."""
    return tuple(name for part in _arms(_item_type(arm)) if get_origin(part) is Literal for name in get_args(part))


def _split(annotation, value, path: str, unknown: list[str]):
    arm = _arm(annotation, value)
    if arm is None:
        return value
    if isinstance(value, list):
        if names := _names(arm):
            part = [item for item in value if item in names]
            unknown += [f"{path}[]"] if len(part) < len(value) else []
            return part
        return [_split(_item_type(arm), item, f"{path}[]", unknown) for item in value]
    children = _children(arm, value)
    part = {}
    for key, item in value.items():
        name = key if _PLAIN_KEY.fullmatch(key) else "?"
        where = f"{path}.{name}" if path else name
        if key in children:
            part[key] = _split(children[key], item, where, unknown)
        else:
            unknown.append(where)
    if value and not part and not _is_model(arm) and type(None) in _arms(annotation):
        return None  # a map of which this version knows no entry reads as one nobody filled in
    return part


def known(annotation, stored) -> tuple[Any, list[str]]:
    """The part of a stored value that `annotation` (a model, or a field's type) has, and the paths of the keys it
    does not have, such as ``writer.past_performance[].case_study``. `stored` is not changed."""
    unknown: list[str] = []
    part = _split(annotation, stored, "", unknown)
    return part, sorted(set(unknown))


def known_field(model: type[BaseModel], name: str, value):
    """The known part of the value of one field of a group (no name: of the whole group)."""
    return known(_fields(model)[name] if name else model, value)[0]


def keep_field(model: type[BaseModel], name: str, stored, value):
    """``keep`` for the value of one field of a group."""
    return keep(_fields(model)[name], stored, value)


def _partners(item_type, stored: list, document: list, *, edited: bool) -> list:
    """For each entry of the list being saved, the stored entry it was; None for a new one. Entries are told apart by
    their id, key or kind. One that has none (a phone line) is the stored entry with the same content, else, when
    `edited` and the list is as long as it was, the one that stood in its place."""
    model = next((arm for arm in _arms(item_type) if _is_model(arm)), None)
    if model is None:
        return [None] * len(document)
    identity = next((name for name in _IDENTITY if name in model.model_fields), None)
    if identity is not None:
        by_identity = {item.get(identity): item for item in stored}
        return [by_identity.get(item.get(identity)) for item in document]
    content = [model.model_validate(known(model, item)[0]).model_dump(mode="json") for item in stored]
    left = list(range(len(stored)))
    found: list[int | None] = []
    for item in document:
        same = next((index for index in left if content[index] == item), None)
        found.append(same)
        if same is not None:
            left.remove(same)
    if edited and len(document) == len(stored):  # an entry added or removed moves the others: a place then says nothing
        found = [index if index is not None else place if place in left else None for place, index in enumerate(found)]
    return [None if index is None else stored[index] for index in found]


def keep(annotation, stored, document, *, edited: bool = True):
    """`document` (JSON values of what this version knows) with every key of `stored` that this version does not know
    put back where it was. A key inside an object or a list entry that is no longer there goes with it. A map (the
    labor rates by role) is no such object: None for one says that no entry this version knows is left in it."""
    if document is None:
        arm = _arm(annotation, stored)
        if arm is None or _is_model(arm) or isinstance(stored, list):
            return None
        return {key: item for key, item in stored.items() if key not in _children(arm, stored)} or None
    arm = _arm(annotation, document)
    if arm is None or _arm(annotation, stored) != arm:
        return document
    if isinstance(document, list):
        if names := _names(arm):
            if document == [item for item in stored if item in names]:
                return stored
            return [*document, *(item for item in stored if item not in names)]
        item_type = _item_type(arm)
        partners = _partners(item_type, stored, document, edited=edited)
        return [item if partner is None else keep(item_type, partner, item) for partner, item in zip(partners, document)]
    children = _children(arm, stored, document)
    # The server appends to a history and never edits it, so another entry in the same place is another entry.
    merged = {key: keep(children[key], stored[key], item, edited=not key.endswith("_history"))
              if key in children and key in stored else item for key, item in document.items()}
    return {**merged, **{key: item for key, item in stored.items() if key not in children}}
