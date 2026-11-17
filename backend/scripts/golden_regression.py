"""Golden regression for the quote-lines change: a proposal with no stored quote lines must render exactly as before.

    python -m scripts.golden_regression snapshot <dir> --ids id1,id2,... | --ids-file ids.txt
    python -m scripts.golden_regression compare <dir>

`snapshot` is run with the application code from BEFORE the change and writes, per proposal, `<dir>/<id>.md` (the Markdown
`_render_markdown` produces from the bound draft: latest draft, `bind_standard`, `engagement_binding.bind`) and
`<dir>/totals.json` (the pricing model's `total_budget` and each milestone's `estimate` from the bound draft). `compare` is
run with the code AFTER the change against the same database and the same ids (the ones `totals.json` lists). Only that
Markdown and those totals are compared: the export-only post-processing `generate_markdown` applies afterwards (chart
image links and visual placement lines) is not, nor are DOCX or PDF files.

It is read-only: nothing is migrated, committed or exported (no GeneratedDocument row, no export file), and the session is
rolled back at the end. It imports only application modules that exist on both sides of the change and no quote module, so
one copy of this file runs under either code version.

Exit codes: 0 every proposal matches (or the snapshot was written); 1 `compare` found a difference; 2 usage error, an id
that does not exist, has no standard draft or fails to render, an unreadable snapshot, or no company profile row.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlmodel import Session, select

from app.core import db as app_db
from app.models import AgentConfig, Client, PricingModel, Proposal, QARecord
from app.schemas.proposal_writer import ProposalDraft
from app.services import document_service, engagement_binding
from app.services.company_profile import AGENT_KEY
from app.services.engine_pricing import bind_standard
from app.services.proposal_writer_service import latest_proposal_draft

# Fixed so asset links (relative to this directory) and the date stamps do not depend on where or when this runs.
RENDER_DIR = Path("/golden-regression")
PINNED_DATE = datetime(2000, 1, 1)
PREPARED = re.compile(r"^Prepared [A-Z][a-z]+ \d{1,2}, \d{4}$")


class NotRenderable(Exception):
    """An id that cannot be rendered; the message says why."""


def read_ids(ids: str | None, ids_file: str | None) -> list[str]:
    found = [part.strip() for part in (ids or "").split(",") if part.strip()]
    if ids_file:
        for line in Path(ids_file).read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                found.append(line)
    return list(dict.fromkeys(found))


def render(session: Session, proposal_id: str) -> tuple[str, dict]:
    """The Markdown and the money totals for one proposal, through the path generate_markdown uses and without writing."""
    try:
        uid = UUID(proposal_id)
    except ValueError:
        raise NotRenderable("not a valid id") from None
    proposal = session.get(Proposal, uid)
    if proposal is None:
        raise NotRenderable("no such proposal")
    stored = latest_proposal_draft(session, uid)
    if not isinstance(stored, ProposalDraft):
        raise NotRenderable("no standard draft")
    client = session.get(Client, proposal.client_id)
    qa = session.exec(select(QARecord).where(QARecord.proposal_id == uid)).all()
    pricing = session.exec(select(PricingModel).where(PricingModel.proposal_id == uid)).first()
    mask = document_service._chart_mask(proposal, client)
    draft = bind_standard(session, proposal, stored, charts=True, mask=mask)
    draft = engagement_binding.bind(session, proposal, draft, charts=True, mask=mask)
    visuals = document_service._export_visuals(session, proposal, client, draft)
    markdown = document_service._render_markdown(proposal, client, qa, pricing, draft, RENDER_DIR, prepared_at=PINNED_DATE, visuals=visuals)
    model = draft.pricing_model
    totals = {"total_budget": model.total_budget if model else None,
              "milestones": [{"milestone": m.milestone, "estimate": m.estimate} for m in model.milestones] if model else []}
    return markdown, totals


def render_all(ids: list[str]) -> tuple[dict[str, tuple[str, dict]], dict[str, str]]:
    """(rendered, failures) for every id, on one read-only session."""
    rendered: dict[str, tuple[str, dict]] = {}
    failures: dict[str, str] = {}
    with Session(app_db.engine) as session:
        def refuse_commit(*_args, **_kwargs):
            raise RuntimeError("golden_regression is read-only: a commit was attempted")

        session.commit = refuse_commit  # type: ignore[method-assign]
        try:
            # get_profile seeds and commits a default profile when none exists; refuse that instead of writing.
            if session.exec(select(AgentConfig).where(AgentConfig.agent_key == AGENT_KEY)).first() is None:
                return {}, {pid: "the database has no company profile row (rendering would create one)" for pid in ids}
            for proposal_id in ids:
                try:
                    rendered[proposal_id] = render(session, proposal_id)
                except NotRenderable as exc:
                    failures[proposal_id] = str(exc)
                except Exception as exc:  # a render failure names its proposal and fails the run
                    failures[proposal_id] = f"render failed: {type(exc).__name__}: {exc}"
        finally:
            session.rollback()
    return rendered, failures


def normalised(markdown: str) -> list[str]:
    return ["Prepared <date>" if PREPARED.match(line) else line for line in markdown.splitlines()]


def snapshot(directory: Path, ids: list[str]) -> int:
    rendered, failures = render_all(ids)
    for proposal_id in ids:
        if proposal_id in failures:
            print(f"MISSING {proposal_id}: {failures[proposal_id]}")
    if failures:
        print(f"snapshot not written: {len(failures)} of {len(ids)} ids cannot be rendered")
        return 2
    directory.mkdir(parents=True, exist_ok=True)
    for proposal_id, (markdown, _totals) in rendered.items():
        (directory / f"{proposal_id}.md").write_text(markdown, encoding="utf-8")
        print(f"ok {proposal_id}")
    (directory / "totals.json").write_text(
        json.dumps({pid: totals for pid, (_md, totals) in rendered.items()}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"snapshot: {len(ids)} proposals written to {directory}")
    return 0


def compare(directory: Path) -> int:
    try:
        stored_totals = json.loads((directory / "totals.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"cannot read {directory / 'totals.json'}: {exc}")
        return 2
    ids = list(stored_totals)
    rendered, failures = render_all(ids)
    diffs: list[str] = []
    for proposal_id in ids:
        if proposal_id in failures:
            print(f"DIFF {proposal_id}")
            diffs.append(f"{proposal_id}: cannot be rendered now: {failures[proposal_id]}\n")
            continue
        markdown, totals = rendered[proposal_id]
        try:
            before = (directory / f"{proposal_id}.md").read_text(encoding="utf-8")
        except OSError as exc:
            print(f"DIFF {proposal_id}")
            diffs.append(f"{proposal_id}: snapshot file unreadable: {exc}\n")
            continue
        parts = list(difflib.unified_diff(normalised(before), normalised(markdown), f"{proposal_id}.md (snapshot)",
                                          f"{proposal_id}.md (now)", lineterm=""))
        if totals != stored_totals[proposal_id]:
            parts += list(difflib.unified_diff(json.dumps(stored_totals[proposal_id], indent=2, sort_keys=True).splitlines(),
                                               json.dumps(totals, indent=2, sort_keys=True).splitlines(),
                                               f"{proposal_id} totals (snapshot)", f"{proposal_id} totals (now)", lineterm=""))
        print(f"DIFF {proposal_id}" if parts else f"ok {proposal_id}")
        if parts:
            diffs.append("\n".join(parts) + "\n")
    print(f"compare: {len(ids)} proposals, {len(diffs)} differ")
    for text in diffs:
        print()
        print(text, end="")
    return 1 if diffs else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="golden_regression", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    snap = sub.add_parser("snapshot", help="render the proposals and write the golden files")
    snap.add_argument("directory", type=Path)
    snap.add_argument("--ids", help="comma-separated proposal ids")
    snap.add_argument("--ids-file", help="file with one proposal id per line; # starts a comment")
    comp = sub.add_parser("compare", help="render again and diff against a snapshot")
    comp.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    if args.command == "compare":
        return compare(args.directory)
    ids = read_ids(args.ids, args.ids_file)
    if not ids:
        print("no ids: pass --ids or --ids-file")
        return 2
    return snapshot(args.directory, ids)


if __name__ == "__main__":
    sys.exit(main())
