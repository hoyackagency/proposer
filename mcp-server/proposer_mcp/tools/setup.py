"""A setup answer produces a review, never a direct change."""
from time import monotonic, sleep
from typing import Any
from uuid import UUID

from ..client import ProposerClient


ONBOARD = """\
Help me finish setting up my NorthStar workspace. Call get_setup_status and tell me in one or two lines what is done \
and what is left. Then ask me one question at a time with next_setup_question. I may answer with a short reply, a long \
text or a document; pass it to answer_setup_question. Keep each of my services separate. Show me what would change, \
say clearly if anything is replaced, and call apply_setup_fill only after I say yes. Ask separately about prices, my \
kind of work and naming a client. I can skip any question, and you do not ask it again. At the end, tell me which \
starting values are still yours. If only an owner can change setup, tell me so and stop."""


def register(mcp: Any, client: ProposerClient) -> None:
    @mcp.tool()
    def get_setup_status() -> dict:
        """Check workspace setup first. Show completed steps and the details still needed.

        ready and needed answer "is it ready?": needed lists what is still missing of the four things that a proposal
        cannot do without, by the names of the setup page. The steps ask for more than that.
        held lists what was found but not saved because something else is saved there: name found and saved, both.
        can_set_up false: only an owner sets up the workspace. Say what message says, and stop.
        starting_values lists what proposals use that is still as we set it, such as the deposit and the days to pay.
        At the end of setup, read out starting_note and the list.
        """
        return client.get("/setup/status")

    @mcp.tool()
    def next_setup_question(passed_over: list[str] | None = None) -> dict:
        """Get the next setup question and example. Ask one question at a time.

        The example is made up. Say so when you show it, and never pass its names, prices or projects on as the person's
        answer.

        The person may skip any question. Pass the section of every question they skipped in this conversation in
        passed_over, for example ["services", "contracts"], and it does not come back. When only skipped questions are
        left there is no question, and message says so.
        """
        if not passed_over:
            return client.get("/setup/interview/next")
        return client.get("/setup/interview/next", params={"passed_over": passed_over})

    @mcp.tool()
    def answer_setup_question(section: str, answer: str) -> dict:
        """Turn an answer into proposed changes for one step. Show the review and wait for the owner to agree.

        A row whose status is invalid and that has missing_fields was read but cannot be saved yet: missing_fields
        lists the details to ask the owner for (each with a label, help and an example) and proposed holds what was
        read. Never guess a missing detail. Once the owner has given it, call this tool again with the fuller answer
        (what was read plus the detail) for a new review that can be applied, or complete the row through
        apply_setup_fill if you may send edits there. A row that is invalid without missing_fields cannot be used:
        invalid_reason says why.
        For services, pass "don't show prices" or 0 only when the owner says so in their own words. It is saved as an
        hourly rate of 0, which is not the same as no rate. Never choose it for them, and never read it from a file.
        A row with own_yes has a price, an offer, a promise or a permission, or says how the business works. Ask about each
        of them by itself.
        For contracts, pass only the approved duration or the owner's exact labelled text.
        Never draft, infer or rewrite a contract. Ask for confirmation even for unchanged terms.
        """
        data = client.post("/setup/interview/answer", json={"section": section, "text": answer})
        deadline = monotonic() + 90
        while data.get("status") in ("queued", "running", "waiting"):
            if deadline - monotonic() < 3:
                return {**data, "note": "Still reading. Use get_setup_fill with this id to check progress."}
            sleep(2)
            data = client.request("GET", f"/setup/autofill/{UUID(data['id'])}", timeout=max(1, deadline - monotonic()))
        return data

    @mcp.tool()
    def get_setup_fill(fill_id: str) -> dict:
        """Read a setup review by id, including proposed changes and anything needing attention.

        A row with missing_fields lists details to ask the owner for before that row can be saved; its proposed
        value is what was read. apply_setup_fill says how such a row is completed.
        """
        try:
            uid = UUID(fill_id)
        except ValueError:
            return {"error": "Use the fill id from the setup review."}
        return client.get(f"/setup/autofill/{uid}")

    @mcp.tool()
    def apply_setup_fill(fill_id: str, accept: list[str] | str, edits: dict | None = None) -> dict:
        """Change the workspace only after the owner explicitly agrees in this conversation.

        Pass the accepted field paths. Use "all" only if the owner approved every proposed change,
        including any replacements. Requires setup access.
        "all" leaves out rows with own_yes: prices, payment terms, offers and promises, permission to name a client, the
        kind of work and how prices are set. left_out names them. Ask the owner about each one, then pass its path. One yes to the kind
        of work also saves the planning method that belongs to it.
        "all" also leaves out rows that are invalid, including rows with missing_fields. To save a row with
        missing_fields, first ask the owner for each missing detail. Then, if you may send edits, pass the row's
        path in accept and the whole item in edits: {path: the row's proposed values plus every missing detail}.
        Not every connection may: the assistant inside the app applies only the rows of its last review, as they
        were shown, and a call with edits or with such a row's path is answered by a request to confirm again.
        In that case do not ask the owner to confirm again. Pass the owner's fuller answer (what was read plus the
        missing detail) to answer_setup_question for a new review and apply that, or tell the owner the row can
        be completed in workspace setup.
        A selection that cannot be saved is refused with a sentence saying what to correct, and the review can be
        applied again. If a refusal comes without that sentence, nothing was saved either: do not repeat the same
        call. The usual causes are a new service with no rate of its own in a workspace with no hourly rate saved
        (get_setup_status lists the hourly rate while it is missing: save it first, or with the service) and
        more new business facts than the 50 a workspace keeps.
        """
        try:
            uid = UUID(fill_id)
        except ValueError:
            return {"error": "Use the fill id from the setup review."}
        url = f"/setup/autofill/{uid}"
        left_out = []
        if accept == "all":
            review = client.get(url)
            if review.get("status") != "completed":
                return {"error": "Wait until the review is complete."}
            fields = [field for section in review["sections"] for field in section["fields"]
                      if field["status"] != "invalid" and
                      (field["status"] != "same" or field["path"].startswith("contracts.details."))]
            left_out = [{key: field.get(key) for key in ("path", "label", "proposed")}
                        for field in fields if field.get("own_yes")]
            accept = [field["path"] for field in fields if not field.get("own_yes")]
            edits = {path: value for path, value in (edits or {}).items()
                     if path not in {item["path"] for item in left_out}}
            if left_out and not accept:
                return {"error": "Ask the owner about each of these by itself, then pass its path.", "left_out": left_out}
        if not isinstance(accept, list) or not accept:
            return {"error": "Provide the paths the owner agreed to change."}
        result = client.post(url + "/apply", json={"accept": accept, "edits": edits or {}, "own": True})
        return {**result, "left_out": left_out} if left_out else result

    @mcp.tool()
    def get_setup_prompt(scope: str = "master") -> dict:
        """Get the instructions for preparing a structured reply for all setup steps or just one."""
        return client.get("/setup/prompts", params={"scope": scope})

    @mcp.prompt(name="onboard", title="Set up my workspace",
                description="Finish setting up your NorthStar workspace, one question at a time.")
    def onboard() -> str:
        return ONBOARD
