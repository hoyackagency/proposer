"""Served docs: /docs, /docs/skill, /docs/library (+ .md and .json variants) and the proposer://docs/* resources."""

import asyncio
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from proposer_mcp import docs_routes
from proposer_mcp.http_app import create_app
from proposer_mcp.server import build_server
from tests.test_http_app import MCP_HEADERS, TOKEN, auth, rpc
from tests.test_library import LibraryClient, tool_names

ROUTES = ["/docs", "/docs.md", "/docs/skill", "/docs/skill.md", "/docs/library", "/docs/library.md",
          "/docs/library.json"]
SKILL_PATH = Path(__file__).parent.parent / "proposer_mcp" / "docs" / "SKILL.md"


def make_client() -> TestClient:
    return TestClient(create_app(LibraryClient(), TOKEN), base_url="http://localhost")


def bearer() -> dict:
    return {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize("path", ROUTES)
def test_docs_routes_need_token(path) -> None:
    with make_client() as c:
        r = c.get(path)
    assert r.status_code == 401 and TOKEN not in r.text


def test_docs_markdown_has_usage_and_every_tool() -> None:
    with make_client() as c:
        r = c.get("/docs.md", headers=bearer())
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    assert "Authorization: Bearer" in r.text and "get_proposal_library" in r.text
    for name in tool_names(build_server(LibraryClient())):
        assert f"`{name}`" in r.text, name


def test_tool_index_is_generated_from_registered_tools() -> None:
    server = build_server(LibraryClient())
    text = docs_routes.tool_index(server)
    assert "| tool | what it does |" in text
    assert text.count("\n| `") == len(tool_names(server))


def test_html_variants_are_html() -> None:
    with make_client() as c:
        for path in ("/docs", "/docs/skill", "/docs/library"):
            r = c.get(path, headers=bearer())
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), path
            assert "<pre" in r.text


def test_skill_route_is_the_skill_file_bytes() -> None:
    with make_client() as c:
        r = c.get("/docs/skill.md", headers=bearer())
    assert r.content == SKILL_PATH.read_bytes()
    assert r.headers["content-type"].startswith("text/markdown")


def test_skill_file_shape() -> None:
    text = SKILL_PATH.read_text()
    assert text.startswith("---\nname: proposer-generate-proposal\ndescription: ")
    assert len(text.splitlines()) <= 150 and "get_proposal_library" in text


def test_library_routes() -> None:
    with make_client() as c:
        data = c.get("/docs/library.json", headers=bearer())
        md = c.get("/docs/library.md", headers=bearer())
    assert data.status_code == 200 and "recipes" in data.json()
    assert md.status_code == 200 and "upwork_bid" in md.text


def test_library_route_reports_backend_down() -> None:
    with TestClient(create_app(LibraryClient(down=True), TOKEN), base_url="http://localhost") as c:
        r = c.get("/docs/library.json", headers=bearer())
        usage = c.get("/docs.md", headers=bearer())
    assert r.status_code == 502 and TOKEN not in r.text
    assert usage.status_code == 200  # the usage guide does not need the backend


def test_no_route_output_contains_the_token() -> None:
    with make_client() as c:
        for path in ROUTES:
            assert TOKEN not in c.get(path, headers=bearer()).text, path


def test_docs_resources_registered_and_readable_over_http() -> None:
    mcp = build_server(LibraryClient())
    uris = {str(r.uri) for r in asyncio.run(mcp.list_resources())}
    assert {"proposer://docs/usage", "proposer://docs/skill"} <= uris
    with make_client() as c:
        r = c.post("/mcp", json=rpc("resources/read", {"uri": "proposer://docs/skill"}), headers=auth())
    assert r.status_code == 200, r.text
    text = r.json()["result"]["contents"][0]["text"]
    assert text == SKILL_PATH.read_text()
    with make_client() as c:
        r = c.post("/mcp", json=rpc("resources/read", {"uri": "proposer://docs/usage"}), headers=auth())
    body = r.json()["result"]["contents"][0]["text"]
    assert "Authorization: Bearer" in body and "get_proposal_library" in body
    assert TOKEN not in body


def test_docs_files_are_tracked_by_git() -> None:
    import shutil
    import subprocess
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    inside = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=SKILL_PATH.parent, capture_output=True)
    if inside.returncode != 0:
        pytest.skip("not inside a git work tree (the gate image has no .git)")
    for name in ("USAGE.md", "SKILL.md"):
        path = SKILL_PATH.parent / name
        subprocess.run(["git", "ls-files", "--error-unmatch", str(path)], cwd=path.parent, check=True,
                       capture_output=True)


def test_docs_files_are_declared_package_data() -> None:
    import tomllib
    cfg = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    patterns = cfg["tool"]["setuptools"]["package-data"]["proposer_mcp"]
    assert "docs/*.md" in patterns
    assert (docs_routes.DOCS_DIR / "USAGE.md").is_file() and (docs_routes.DOCS_DIR / "SKILL.md").is_file()


# get_company_profile / update_company_profile (tools/reference.py) are reworded by plan 11-02, not here.
REWORDED_ELSEWHERE = {"get_company_profile", "update_company_profile"}


def test_instructions_and_served_docs_name_no_vendor_and_mark_meetings_internal() -> None:
    """OD-2 / criterion 8: what an outside agent reads names no vendor, does not call MCP a Founder Edition feature,
    says meeting tools are for internal workspaces, and leaves campaign and offering setup to the owner in the app."""
    from proposer_mcp.server import INSTRUCTIONS

    with make_client() as c:
        served = {path: c.get(path, headers=bearer()).text for path in ("/docs.md", "/docs/skill.md")}
    for name, text in {"INSTRUCTIONS": INSTRUCTIONS, **served}.items():
        body = text.split("## Tool index")[0]  # the tool index is checked tool by tool below
        assert "Hoyack" not in body, name
        assert "Founder Edition" not in body, name
    assert "NorthStar proposal-writing app for your workspace" in INSTRUCTIONS
    assert "within what your workspace offers (its offerings, catalog and terms)" in INSTRUCTIONS
    assert "internal workspaces only" in INSTRUCTIONS and "Fireflies" not in INSTRUCTIONS
    assert "owner creates campaigns and offerings in the app" in INSTRUCTIONS
    assert "internal workspace" in served["/docs.md"] and "internal workspace" in served["/docs/skill.md"]

    tools = {info.name: info.description or "" for info in build_server(LibraryClient())._tool_manager.list_tools()}
    assert not [name for name, text in tools.items() if "Hoyack" in text and name not in REWORDED_ELSEWHERE]
    for name in ("list_recordings", "list_meetings", "get_meeting", "import_meeting_to_proposal"):
        assert "nternal workspaces only" in tools[name], name
    assert "masks your contact details" in tools["create_proposal"]
