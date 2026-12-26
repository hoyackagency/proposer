"""The part of "Undo all of it" that the newest read does not hold.

A read carries the one before it on, but not a value that a later source said something else about, and not a read that was
closed (carry.py). What such a read saved by itself is still set, and only its own row says so. An undo of everything takes
that out as well, as long as it stands as the read left it. For everything else that is still set, nobody can say from the
stored reads that we filled it in: the answer names it, and an undo of such a path clears it.

`work` is decide._Work on the newest read. All of it happens in its transaction, and it is all or nothing."""
import json

from fastapi import HTTPException
from sqlalchemy import func
from sqlmodel import select

from app.models import Campaign, SetupFill
from app.schemas.setup_fill import NotUndone, StillSet
from app.services import settings_store
from app.services.setup_fill import kinds
from app.services.setup_fill.sections import SECTIONS

LEFT = "left"  # in result_json: {path: why it is still set}, as StillSet says
KEY = "earlier"  # in result_json: {id of an earlier read: what of it was taken out}, for "Put it back"
_MOST = 20  # reads looked at, the newest first
_PERSON = "account.person"
_NAMES = {
    "business.identity.prepared_by": "business name", "business.identity.legal_name": "legal name", "business.identity.address_lines": "address",
    "business.identity.website": "website", "business.identity.footer": "text at the bottom of documents", "business.identity.colors": "colors",
    "account.person.full_name": "name of who signs", "account.person.title": "title of who signs", "account.person.email": "email of who signs",
    "account.person.phones": "phone number of who signs", "account.person.scheduling_url": "scheduling link of who signs",
    "services.commercial.default_billing_rate": "hourly rate", "services.commercial.payment_terms": "payment terms",
    "services.commercial.validity_days": "days a proposal is valid", "services.commercial.quote_defaults": "terms of a quote",
    "contracts.details.governing_law_state": "law of your contracts", kinds.KIND: "kind of work", "proposal.visual_style": "cover style"}


def _single(path):
    return path in _NAMES


def _section(path):
    return next(section for key, section in SECTIONS.items() if path == key or path.startswith(key + "."))


def _mark(path, made):
    """What a saved value is known by in every read that holds it: an item has another path in each of them."""
    kept = {key: value for key, value in made.get("undo", {}).items() if key not in ("parent", "parts")}
    return (path if "[" not in path else path.partition("[")[0]) + json.dumps(kept, sort_keys=True, default=str)


def _rows(work, ids=None):
    query = select(SetupFill).where(SetupFill.organization_id == work.org, SetupFill.membership_id == work.fill.membership_id,
                                    SetupFill.path == "batch", SetupFill.status == "completed", SetupFill.id != work.fill.id)
    rows = work.writes.exec(query.order_by(SetupFill.finished_at.desc(), SetupFill.id.desc()).limit(_MOST).with_for_update()
                            .execution_options(populate_existing=True)).all()
    return [row for row in rows if ids is None or str(row.id) in ids]


def _open(work, row, principal):
    return type(work)(work.writes, row, principal, work.publication)


def _close(work, older):
    older.store()
    work.writes.add(older.fill)
    work.writes.commit()


def _theirs(made) -> bool:
    """A person saved it from a read, or typed a value of their own where a read offered another (17-50)."""
    return made["state"] == "saved" and not made["automatic"] or made.get("by") == "value"


def take_out(work, principal, mine, refused) -> list[NotUndone]:
    """After an undo of everything in the newest read, of which `mine` were the saved paths: the same for the earlier ones.
    Returns what is still set and may have been there before."""
    # A person's own answer to a place is not looked behind, and what a later read holds too is done.
    theirs = {path for path in work.decisions if path not in mine} | {one.path for one in refused}
    seen = {_mark(path, made) for path, made in work.decisions.items()}
    told = {field.path for _, field in work.fields()}
    taken = {}
    yours = {path for path, made in work.decisions.items() if _theirs(made)}
    lines = {_line(made) for path, made in work.decisions.items() if path in yours}
    for row in _rows(work):
        older = _open(work, row, principal)
        yours |= (his := {path for path, made in older.decisions.items() if made["state"] == "saved" and not made["automatic"]}) | {
            path for path, made in older.decisions.items() if _theirs(made)}
        lines |= {_line(older.decisions[path]) for path in his}
        told |= {field.path for _, field in older.fields()}
        saved = [path for path, made in older.decisions.items() if made["state"] == "saved" and made["automatic"] and "undo" in made
                 and "parent" not in made["undo"] and _mark(path, made) not in seen and not ("[" not in path and path in theirs)]
        theirs |= {path for path in older.decisions if "[" not in path and path not in saved}
        seen |= {_mark(path, made) for path, made in older.decisions.items()}
        if not saved:
            continue
        older.undo(saved, alone=True)
        if gone := [path for path in saved if older.state(path) == "undone"]:
            for path in gone:
                older.decisions[path]["automatic"] = True
            taken[str(row.id)] = gone
            _close(work, older)
    settings = work.settings()
    left = {path: "yours" if path in yours or path not in told else "before" for path in _NAMES if _is_set(path, settings)}
    for path, values in _lists(settings).items():
        left[path] = "yours" if values and lines.issuperset(values) else "before"
    work.fill.result_json = {**{key: value for key, value in work.fill.result_json.items() if key != KEY}, LEFT: left, **({KEY: taken} if taken else {})}
    return _there(work, told - {one.path for one in refused})


def _there(work, told):
    """The single values that a read said something about and that are set, whoever set them."""
    settings = work.settings()
    left = [path for path in _NAMES if path in told and _is_set(path, settings)]
    if not left:
        return []
    names = [_NAMES[path] for path in left]
    said = " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))
    message = f"{'This was' if len(left) == 1 else 'These were'} there before: {said}."
    return [NotUndone(path=path, message=message) for path in left]


def _live(path, settings):
    from app.services.setup_fill import decide

    return decide._live(_section(path), path, settings)


def _is_set(path, settings):
    return _live(path, settings) not in (None, "", []) and _live(path, settings) != _live(path, settings_store.NEUTRAL_SETTINGS)


def _line(made):
    """The fact or rule, or the project, that a decision saved."""
    undo = made.get("undo", {})
    return undo.get("line") or undo.get("id")


def _lists(settings):
    return {"facts.facts": settings.writer.facts, "facts.rules": settings.writer.policies, "experience.past_performance": [one.id for one in settings.writer.past_performance]}


_COUNTED = {"facts.facts": ("fact", "facts"), "facts.rules": ("rule for writing", "rules for writing"), "experience.past_performance": ("past project", "past projects")}


def still_set(session, row) -> list[StillSet] | None:
    """What is set now although everything was taken out, each with the reason. Worked out anew each time: what was typed
    since is the person's, and what was cleared is gone."""
    stored = row.result_json
    if not stored.get("out"):
        return None
    settings, left = settings_store.get_org_settings(session, row.organization_id), stored.get(LEFT, {})
    signed = _is_set(_PERSON + ".full_name", settings)
    result = [StillSet(path=path, label="who signs" if path == _PERSON + ".full_name" else label, why=left.get(path, "yours"), clear=True) for path, label in _NAMES.items()
              if _is_set(path, settings) and not (signed and path.startswith(_PERSON) and path != _PERSON + ".full_name")]
    for path, values in _lists(settings).items():
        if values:
            result.append(StillSet(path=path, label=f"{len(values)} {_COUNTED[path][len(values) != 1]}", why=left.get(path, "yours"), clear=False))
    if number := session.scalar(select(func.count()).select_from(Campaign).where(
            Campaign.organization_id == row.organization_id, Campaign.kind == "offering", Campaign.is_active.is_(True))):
        result.append(StillSet(path="services.offerings", label=f"{number} service{'' if number == 1 else 's'}", why="before", clear=False))
    return result


def put_back(work, principal):
    """What was taken out of earlier reads comes back with the rest. Where something stands now, that stays."""
    taken = work.fill.result_json.get(KEY)
    if not taken:
        return
    work.fill.result_json = {key: value for key, value in work.fill.result_json.items() if key != KEY}
    for row in _rows(work, taken):
        older = _open(work, row, principal)
        older.divide()
        wanted = older.put_back([path for path in taken[str(row.id)] if older.state(path) == "undone"], {})
        if wanted:
            older.accept(wanted, {})
            for path in wanted:
                if older.state(path) == "saved":
                    older.decisions[path]["automatic"] = True
        _close(work, older)


def clear(work, path) -> bool:
    """Empty a place that is still set after everything else was taken out. False when it is no such place."""
    if not work.out or not _single(path) or work.state(path) == "saved" and work.decisions[path]["automatic"]:
        return False
    if work.find(path):
        work.decide(path, "skipped", by="value")  # it does not come back with the rest
    section, neutral = _section(path), settings_store.NEUTRAL_SETTINGS
    if section.id == _PERSON:
        signature = work.settings().identity.signature
        leaf = path.removeprefix(_PERSON + ".")
        if signature is None:
            return True
        empty = {"title": "", "phones": []}.get(leaf)
        patch = {"signature": None if leaf == "full_name" else {**signature.model_dump(mode="json"), leaf: empty}}  # there is no signature without a name
    else:
        leaf, value = path.removeprefix(section.id + "."), _live(path, neutral)
        patch = {"contracts.details": {"msa_field_defaults": {leaf: value}}, "proposal.visual_style": {"style_prompt": value}}.get(section.id, {leaf: value})
    if message := work._put_back(section.target, patch, lambda _: True):
        raise HTTPException(422, message)
    return True
