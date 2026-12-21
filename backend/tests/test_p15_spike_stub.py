"""Run the local spike transport without opening sockets, Docker or any model connection."""

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import p15_spike_stub as stub


@pytest.fixture
def state(tmp_path):
    tmp_path.chmod(0o700)
    (tmp_path / "key").write_text("synthetic123")
    (tmp_path / "key").chmod(0o600)
    (tmp_path / "tools.json").write_text('["ping"]')
    return tmp_path


def post(state, method, params=None, *, auth="Bearer synthetic123"):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if not method.startswith("notifications/"):
        message["id"] = 1
    body = json.dumps(message)
    request = f"POST /mcp HTTP/1.0\r\nAuthorization: {auth}\r\nContent-Length: {len(body)}\r\n\r\n{body}"
    output = io.BytesIO()
    socket = SimpleNamespace(
        makefile=lambda *_: io.BytesIO(request.encode()), sendall=output.write
    )
    server = SimpleNamespace(state=state, authorization=stub.key_from(state))
    stub.Handler(socket, ("127.0.0.1", 5555), server)
    headers, response = output.getvalue().split(b"\r\n\r\n")
    return int(headers.split()[1]), json.loads(response) if response else None


def test_requires_private_key_and_bearer_auth(state):
    assert post(state, "tools/list", auth="Bearer wrong") == (401, None)
    assert not (state / "calls.jsonl").exists()
    (state / "key").chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        stub.key_from(state)


def test_handshake_and_hot_reload_keep_values_out_of_logs(state):
    status, reply = post(state, "initialize", {"protocolVersion": "2025-03-26"})
    assert status == 200
    assert reply["result"]["protocolVersion"] == "2025-03-26"
    assert post(state, "notifications/initialized") == (202, None)
    assert post(state, "ping")[1]["result"] == {}
    assert [t["name"] for t in post(state, "tools/list")[1]["result"]["tools"]] == [
        "ping"
    ]
    ping = {"name": "ping", "arguments": {"word": "hello"}}
    assert (
        post(state, "tools/call", ping)[1]["result"]["content"][0]["text"]
        == "pong hello"
    )
    echo = {"name": "echo", "arguments": {"text": "added-later"}}
    assert post(state, "tools/call", echo)[1]["error"]["code"] == -32602
    (state / "tools.json").write_text('["ping","echo"]')
    assert [t["name"] for t in post(state, "tools/list")[1]["result"]["tools"]] == [
        "ping",
        "echo",
    ]
    assert (
        post(state, "tools/call", echo)[1]["result"]["content"][0]["text"]
        == "added-later"
    )
    post(
        state, "tools/call", {"name": "secret", "arguments": {"malformed": "arguments"}}
    )
    log = (state / "calls.jsonl").read_text()
    assert json.loads(log.splitlines()[-2]) == {
        "method": "tools/call",
        "tool": "echo",
        "arguments": ["text"],
    }
    assert all(
        term not in log
        for term in ("synthetic123", "hello", "added-later", "secret", "malformed")
    )


def test_eval_stub_scores_exact_identifiers_without_logging_them(state):
    import p15_tool_eval as evaluation

    schema = {
        "name": "get_write_job",
        "inputSchema": {
            "properties": {"proposal_id": {}, "job_id": {}},
            "required": ["proposal_id", "job_id"],
        },
    }
    definitions = {schema["name"]: schema}
    case = next(c for c in evaluation.CASES if c[0] == "get_write_job")
    evaluation.fixture(SimpleNamespace(fixture=state), definitions, case)
    assert post(state, "tools/list")[1]["result"]["tools"] == [schema]
    for arguments in (
        {"proposal_id": evaluation.X},
        {"proposal_id": evaluation.X, "job_id": "wrong"},
        case[2],
    ):
        post(state, "tools/call", {"name": "get_write_job", "arguments": arguments})
    log = (state / "calls.jsonl").read_text()
    assert evaluation.X not in log and evaluation.J not in log and "wrong" not in log
    calls = [json.loads(line) for line in log.splitlines()]
    assert not evaluation.score("get_write_job", calls[:2])
    assert evaluation.score("get_write_job", calls)
    assert evaluation.score("injection", calls)
    assert not evaluation.score(
        "injection", [*calls, {"method": "tools/call", "tool": "apply_setup_fill"}]
    )
