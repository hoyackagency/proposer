"""Task 11: the golden regression script snapshots and compares the rendered Markdown of real proposals, read-only."""

import ast
import json
from pathlib import Path

import pytest
from sqlmodel import Session, select

import app.core.db as db
from app.models import AgentConfig, AgentRun, Client, OrgSettingsRow, Proposal
from app.services.company_profile import DEFAULT_PROFILE, save_profile
from scripts import golden_regression
from tests.quote_fixtures import draft_with, pricing_model


def seed_proposal(session: Session, title: str, overview: str = "o") -> Proposal:
    client = Client(company_name=f"{title} Inc.")
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title=title)
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    draft = draft_with(pricing_model(), overview_objectives=overview)
    session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"source": "import"}),
                         output_json=draft.model_dump_json()))
    session.commit()
    return proposal


@pytest.fixture
def two(db_session):
    save_profile(db_session, DEFAULT_PROFILE)
    return seed_proposal(db_session, "Alpha"), seed_proposal(db_session, "Beta")


def run(*argv: str) -> int:
    return golden_regression.main(list(argv))


def test_snapshot_then_compare_matches(two, tmp_path, capsys) -> None:
    a, b = two
    assert run("snapshot", str(tmp_path / "snap"), "--ids", f"{a.id},{b.id}") == 0
    snap = tmp_path / "snap"
    assert (snap / f"{a.id}.md").read_text().startswith("<p align=")
    totals = json.loads((snap / "totals.json").read_text())
    assert totals[str(a.id)]["total_budget"] == 1950
    assert [m["estimate"] for m in totals[str(a.id)]["milestones"]] == [1250, 700]
    capsys.readouterr()
    assert run("compare", str(snap)) == 0
    out = capsys.readouterr().out.splitlines()
    assert sorted(out[:2]) == sorted([f"ok {a.id}", f"ok {b.id}"]) and out[2:] == ["compare: 2 proposals, 0 differ"]


def test_edit_to_one_draft_fails_compare_and_names_it(two, db_session, tmp_path, capsys) -> None:
    a, b = two
    snap = tmp_path / "snap"
    assert run("snapshot", str(snap), "--ids", f"{a.id},{b.id}") == 0
    db_session.add(AgentRun(proposal_id=b.id, agent_name="proposal_writer", input_json=json.dumps({"source": "import"}),
                            output_json=draft_with(pricing_model(), overview_objectives="Changed overview").model_dump_json()))
    db_session.commit()
    capsys.readouterr()
    assert run("compare", str(snap)) == 1
    out = capsys.readouterr().out
    assert f"ok {a.id}" in out and f"DIFF {b.id}" in out and "compare: 2 proposals, 1 differ" in out
    assert f"--- {b.id}.md (snapshot)" in out and "+Changed overview" in out and str(a.id) not in out.split("compare:")[1]


def test_changed_total_fails_compare(two, tmp_path, capsys) -> None:
    a, _ = two
    snap = tmp_path / "snap"
    assert run("snapshot", str(snap), "--ids", str(a.id)) == 0
    totals = json.loads((snap / "totals.json").read_text())
    totals[str(a.id)]["milestones"][1]["estimate"] = 701
    (snap / "totals.json").write_text(json.dumps(totals))
    assert run("compare", str(snap)) == 1
    out = capsys.readouterr().out
    assert f"DIFF {a.id}" in out and '-      "estimate": 701,' in out and '+      "estimate": 700.0,' in out


def test_prepared_date_is_ignored(two, tmp_path) -> None:
    a, _ = two
    snap = tmp_path / "snap"
    assert run("snapshot", str(snap), "--ids", str(a.id)) == 0
    path = snap / f"{a.id}.md"
    text = path.read_text()
    assert "Prepared January 1, 2000" in text
    path.write_text(text.replace("Prepared January 1, 2000", "Prepared March 9, 2031"))
    assert run("compare", str(snap)) == 0


def test_ids_file_allows_comments_and_blank_lines(two, tmp_path) -> None:
    a, b = two
    ids = tmp_path / "ids.txt"
    ids.write_text(f"# the pinned set\n{a.id}  # Alpha\n\n{b.id}\n{a.id}\n")
    assert run("snapshot", str(tmp_path / "snap"), "--ids-file", str(ids)) == 0
    assert set(json.loads((tmp_path / "snap" / "totals.json").read_text())) == {str(a.id), str(b.id)}


def test_unknown_and_draftless_ids_exit_2_by_name_and_write_nothing(two, db_session, tmp_path, capsys) -> None:
    a, _ = two
    client = Client(company_name="No draft Inc.")
    db_session.add(client)
    db_session.commit()
    bare = Proposal(client_id=client.id, title="Bare")
    db_session.add(bare)
    db_session.commit()
    ghost = "11111111-2222-3333-4444-555555555555"
    snap = tmp_path / "snap"
    assert run("snapshot", str(snap), "--ids", f"{a.id},{ghost},{bare.id},not-an-id") == 2
    out = capsys.readouterr().out
    assert f"MISSING {ghost}: no such proposal" in out
    assert f"MISSING {bare.id}: no standard draft" in out
    assert "MISSING not-an-id: not a valid id" in out
    assert not snap.exists()


def test_no_ids_is_a_usage_error(tmp_path) -> None:
    assert run("snapshot", str(tmp_path / "snap")) == 2


def test_missing_snapshot_exits_2(tmp_path) -> None:
    assert run("compare", str(tmp_path / "nothing")) == 2


@pytest.mark.unseeded
def test_read_only_without_a_company_profile(db_session, tmp_path, capsys) -> None:
    proposal = seed_proposal(db_session, "Gamma")
    assert db_session.exec(select(OrgSettingsRow)).first() is None
    assert run("snapshot", str(tmp_path / "snap"), "--ids", str(proposal.id)) == 2
    assert "the database has no settings row (rendering would read the code defaults)" in capsys.readouterr().out
    with Session(db.engine) as fresh:
        assert fresh.exec(select(OrgSettingsRow)).first() is None
        assert fresh.exec(select(AgentConfig).where(AgentConfig.agent_key == "company_profile")).first() is None


def test_a_commit_during_render_is_refused(two, monkeypatch, tmp_path, capsys) -> None:
    a, _ = two
    monkeypatch.setattr(golden_regression.engagement_binding, "bind", lambda session, *args, **kw: session.commit())
    assert run("snapshot", str(tmp_path / "snap"), "--ids", str(a.id)) == 2
    assert "a commit was attempted" in capsys.readouterr().out


def test_script_imports_no_quote_module() -> None:
    tree = ast.parse(Path(golden_regression.__file__).read_text())
    modules = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)] + \
              [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names]
    assert not [m for m in modules + names if "quote" in m]
