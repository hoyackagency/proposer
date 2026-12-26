"""What an owner says about their business fills in their setup, the same way as on the setup page: the whole text is read
for every part, what no person had set is saved, and the rest is held back for them to decide. Nothing asks for a yes."""
import re
from datetime import UTC, datetime
from time import monotonic, sleep
from typing import Any
from uuid import UUID

from ..client import ProposerClient, ProposerError

# The assistant in the app waits 120 seconds for a tool, and its credential lasts as long. What is left is for the save.
SECONDS = 90  # a read takes about two minutes when it is long: then it goes on, and get_filled_setup has the result
_PLAIN = (400, 402, 409, 413, 422, 429)  # refused with a sentence that is written for people


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def fill_setup_from_text(text: str = "", websites: list[str] | None = None, section: str | None = None,
                             own_words: bool = False) -> dict:
        """Fill in the workspace setup from what the owner wrote about their own business, or from their website.

        Use it only when the owner gave this for setup: an answer, a long text or up to 3 web addresses. Pass their
        words whole and unchanged, also when they name an address. Pass an address in websites only when the owner said
        that it is their own website. Ask first when it could be anybody else's, such as a client's or a competitor's.
        Never pass the scope of a proposal or anything about a client.

        The text is read for every part of setup, whatever was asked last, so never tell the owner that it belongs
        elsewhere. section is the one of your open question, if there is one. It only helps with an answer that says
        nothing on its own, such as a bare name.

        own_words: true only when text is one short plain statement that the owner just typed in this conversation, such as
        "Our hourly rate is 130 dollars". It then counts more than what an earlier text, file or website said. Never for a
        pasted text, a quote or what somebody else says.

        It saves by itself what no person had set yet, so ask for no yes before or after it. filled lists what was
        saved. held lists what was not, with the reason: the owner decides on those on the setup page. Say both.
        found and saved, on a row of held, are what was read and what the workspace has instead, in words: name both.
        needed lists what the setup still misses, by the names of the setup page. An empty list: nothing is missing.
        status reading: it goes on by itself. Use get_filled_setup later. status refused: say what message says.
        """
        # fill_in: the server saves what it finds when the read ends, also when nobody looks on.
        sources = {"texts": [text] if text.strip() else [], "urls": websites or [], "fill_in": True,
                   "chat": "words" if own_words and not websites else "message"}
        until = monotonic() + SECONDS
        told = _read(client, sources, until)
        if section and told["status"] == "completed" and not told["filled"] and not told["held"] and until - monotonic() > 20:
            # "Pine Mill" says nothing on its own. As the answer to the question about the business it is a name.
            again = _read(client, {**sources, "scope": [section]}, until)
            told = told if again["status"] == "refused" else again
        return told

    @mcp.tool()
    def get_filled_setup() -> dict:
        """What the newest read for the workspace setup filled in and held back, or that it is still reading."""
        try:
            fill = client.get("/setup/autofill/latest")
        except ProposerError as exc:
            if exc.status != 404:
                raise
            return {"status": "none"}
        return _told(client, fill)

    @mcp.tool()
    def undo_filled_setup(fill_id: str, paths: list[str]) -> dict:
        """Take back what one read for setup saved, when the owner asks to undo it: a value from before is there again, and
        what went into an empty place or a list is taken out. Pass the id and the paths from filled, and those that were
        applied. Nothing that an earlier read saved is touched. undone lists what was put back. refused says why the others were
        not: a value that somebody changed since stays."""
        done = client.post(f"/setup/autofill/{UUID(fill_id)}/undo", json={"paths": paths, "own": True})
        kept = {row["path"] for row in done["refused"]}
        now = {field["path"]: field.get("decision") or {} for part in done["fill"]["sections"] for field in part["fields"]}
        return {"undone": [path for path in paths if path not in kept and now.get(path, {}).get("state") == "undone"],
                "refused": done["refused"]}


def _read(client, sources, until):
    try:
        fill = client.request("POST", "/setup/autofill/batch", data=sources, timeout=max(1, until - monotonic() - 10))
    except ProposerError as exc:
        if exc.status not in _PLAIN or not exc.said:
            raise
        return {"status": "refused", "message": re.sub(r" \(\w+\)$", "", exc.said)}
    while fill["status"] in ("queued", "waiting", "running") and until - monotonic() > 3:
        sleep(2)
        fill = client.request("GET", f"/setup/autofill/{UUID(fill['id'])}", timeout=max(1, until - monotonic()))
    return _told(client, fill, len(sources["texts"]) + len(sources["urls"]))


def _told(client, fill, sent=None):
    """What a read did, in short. `sent`: how many sources it was given. They have the first numbers in it, and only what
    they say is told as held back: the review carries the open questions of earlier reads on, which were told before."""
    if fill["status"] in ("queued", "waiting", "running"):
        return {"id": fill["id"], "status": "reading"}
    if fill["status"] != "completed":
        return {"id": fill["id"], "status": "refused", "message": fill.get("error") or "This could not be read."}
    # The server saves a read with fill_in by itself. This asks for the same once more, as the setup page does: a server
    # from before does not know fill_in, and what is saved is never saved twice.
    fill = client.post(f"/setup/autofill/{UUID(fill['id'])}/save-stated", params={"own": True})
    own = fill.get("own_sources")

    def brought(field):
        return own is None or not set(own).isdisjoint(field.get("source_ids") or ())

    since, filled, held = _time(fill["created_at"]), [], []
    for source in fill.get("sources") or []:
        if source.get("asks") and (sent is None or source["id"] <= sent):
            held.append({"path": f"source:{source['id']}", "label": source["name"], "why": "whose"})
    for part in fill["sections"]:
        for field in part["fields"]:
            made, row = field.get("decision"), {"path": field["path"], "label": field["label"], "value": _short(field)}
            if made:
                # Only what was saved since this read began is news.
                if made["state"] == "saved" and made.get("automatic") and _time(made["at"]) >= since and brought(field):
                    filled.append(row)
            elif field["status"] != "same" and field.get("hold") not in (None, "guess", "whose") and (
                    sent is None or any(one <= sent for one in field.get("source_ids") or ())):
                both = {"found": field.get("words"), "saved": field.get("saved_words")} if field.get("saved_words") else {}
                held.append({**row, "why": field["hold"], **both})
    needed = {"needed": fill["needed"]} if fill.get("needed") is not None else {}
    return {"id": fill["id"], "status": "completed", "began": fill["created_at"], "filled": filled, "held": held, **needed}


def _time(value):
    at = datetime.fromisoformat(value)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _short(field):
    """A value that fits on one line, or the name of an item. Everything else is looked at on the setup page."""
    value = field.get("proposed")
    if isinstance(value, dict):
        value = value.get("name") or value.get("title")
    return value if isinstance(value, (bool, int, float)) or isinstance(value, str) and len(value) <= 200 else None
