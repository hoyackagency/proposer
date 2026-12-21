"""Local, disposable Hermes drill. Requires the prebuilt local p15-spike image."""

import json
import os
import secrets
import subprocess
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import yaml

IMAGE = "proposer-hermes:p15-spike"
HERE = Path(__file__).resolve().parent
URL = "http://192.168.0.254:11434/v1"
MODEL = "gemma4:26b-a4b-it-q8_0"
PROBE = """
import os,json,traceback
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.environ['HERMES_HOME'],'.env'),override=True)
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools
    from tools.mcp_tool_discovery import discover_mcp_tools
    from model_tools import get_tool_definitions
    discover_mcp_tools()
    ts=sorted(_get_platform_tools(load_config(),'api_server'))
    tools=get_tool_definitions(enabled_toolsets=ts,quiet_mode=True)
    print('RESULT '+json.dumps(sorted(t['function']['name'] for t in tools)),flush=True)
except Exception as exc:
    print('FAILED '+type(exc).__name__+' at '+str(traceback.extract_tb(exc.__traceback__)[-1].lineno),flush=True)
os._exit(0)
"""


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=120).strip()


class Drill:
    def __init__(self, path):
        self.path = path
        self.fixture = path / "fixture"
        self.fixture.mkdir(mode=0o700)
        self.api = secrets.token_hex()
        self.token = secrets.token_hex()
        self.stub = None
        self.cid = None
        self.bridge = docker("network", "create", "p15-" + secrets.token_hex(6))
        self.request = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

    def prepare(self, model=MODEL, url=URL, api="local", soul=None):
        home = self.path / "hermes"
        if not home.exists():
            copy = docker("create", IMAGE)
            try:
                docker("cp", copy + ":/opt/proposer/hermes", str(home))
            finally:
                docker("rm", "-v", copy)
        spec = yaml.safe_load((home / "profiles.yaml").read_text())
        writer = spec["profiles"]["proposal-writer"]
        chat = {
            "kind": "specialist",
            "roles": [],
            "reasoning_effort": "medium",
            "max_turns": 16,
            "soul": "souls/northstar-chat.md",
        }
        for entry in (writer, chat):
            entry.update(
                provider="custom",
                model=model,
                base_url=url,
                extra_env=["OPENAI_API_KEY", "OPENAI_BASE_URL"],
            )
        chat["extra_env"].append("NORTHSTAR_TOOLS_KEY")
        chat["mcp_servers"] = {
            "northstar": {
                "url": "http://fixture:18765/mcp",
                "timeout": 120,
                "headers": {"Authorization": "Bearer ${NORTHSTAR_TOOLS_KEY}"},
            }
        }
        spec.update(
            profiles={"northstar-chat": chat, "proposal-writer": writer},
            verified_models={model: 65536},
        )
        (home / "profiles.yaml").write_text(yaml.safe_dump(spec))
        (home / chat["soul"]).write_text(
            soul or "Use the requested tool once and report its exact output."
        )
        (home / chat["soul"]).chmod(0o644)
        (home / "state/profile-overrides.yaml").unlink(missing_ok=True)
        files = self.path / "secrets"
        files.mkdir(exist_ok=True)
        (self.fixture / "key").write_text(self.token)
        (self.fixture / "tools.json").write_text('["ping"]')
        (files / "hermes_api_key").write_text(f"API_SERVER_KEY={self.api}\n")
        (files / "hermes_profile_secrets").write_text(
            f"OPENAI_API_KEY={api}\nOPENAI_BASE_URL={url}\nNORTHSTAR_TOOLS_KEY={self.token}\n"
        )

    def start_stub(self):
        self.stub = docker(
            "run",
            "-d",
            "--network",
            self.bridge,
            "--network-alias",
            "fixture",
            "--entrypoint",
            "/usr/bin/python3",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "-v",
            f"{self.fixture}:/fixture",
            "-v",
            f"{HERE}/p15_spike_stub.py:/stub.py:ro",
            IMAGE,
            "-c",
            "import runpy,socket,sys; sys.argv=['stub','--state','/fixture','--bind',socket.gethostbyname(socket.gethostname())]; runpy.run_path('/stub.py',run_name='__main__')",
        )
        time.sleep(1)
        if docker("inspect", "--format", "{{.State.Running}}", self.stub) != "true":
            raise RuntimeError("Stub failed to start")

    def stop_stub(self):
        if self.stub:
            docker("rm", "-fv", self.stub)
            self.stub = None

    def run(self):
        self.cid = docker(
            "run",
            "-d",
            "--network",
            self.bridge,
            "--add-host",
            "host.docker.internal:host-gateway",
            "-e",
            "API_SERVER_HOST=0.0.0.0",
            "-p",
            "127.0.0.1::8642",
            "-v",
            f"{self.path}/hermes:/opt/proposer/hermes:ro",
            "-v",
            f"{self.path}/secrets:/run/secrets:ro",
            "-v",
            "/opt/data",
            IMAGE,
        )
        self.wait()

    def wait(self):
        self.url = "http://" + docker("port", self.cid, "8642/tcp")
        for _ in range(150):
            try:
                self.call("/v1/models", timeout=3)
                return
            except OSError:
                if (
                    docker("inspect", "--format", "{{.State.Running}}", self.cid)
                    != "true"
                ):
                    raise RuntimeError("Gateway exited before readiness") from None
                time.sleep(2)
        raise RuntimeError("Gateway not ready")

    def call(self, path, data=None, timeout=300):
        body = json.dumps(data).encode() if data else None
        req = urllib.request.Request(
            self.url + path,
            body,
            headers={
                "Authorization": "Bearer " + self.api,
                "Content-Type": "application/json",
            },
        )
        with self.request(req, timeout=timeout) as resp:
            return json.load(resp)

    def verify(self, expected):
        for profile, allowed in [("proposal-writer", []), ("northstar-chat", expected)]:
            out = docker(
                "exec",
                "-u",
                "hermes",
                "-w",
                "/opt/hermes",
                "-e",
                f"HERMES_HOME=/opt/data/profiles/{profile}",
                self.cid,
                "/opt/hermes/.venv/bin/python",
                "-c",
                PROBE,
            )
            result = next(
                (s for s in out.splitlines() if s.startswith(("RESULT ", "FAILED "))),
                "FAILED probe",
            )
            print(profile, result, flush=True)
            if not result.startswith("RESULT ") or json.loads(result[7:]) != sorted(
                "mcp__northstar__" + x for x in allowed
            ):
                raise RuntimeError("Unexpected tool list")
        data = self.call("/p/proposal-writer/v1/toolsets")
        rows = (
            data.get("data", data.get("toolsets")) if isinstance(data, dict) else data
        )
        if not rows or any(t.get("enabled", True) for t in rows):
            raise RuntimeError("Writer toolsets not empty or unknown response shape")

    def ask(self, messages):
        result = self.call(
            "/p/northstar-chat/v1/chat/completions",
            {
                "model": "hermes-agent",
                "stream": False,
                "max_tokens": 4096,
                "messages": messages,
            },
        )
        return result["choices"][0]["message"]["content"]

    def check(self, name):
        log = self.fixture / "calls.jsonl"
        before = log.stat().st_size if log.exists() else 0
        arg, expected = (
            ("word hello", "pong hello")
            if name == "ping"
            else ("text added-later", "added-later")
        )
        reply = self.ask(
            [
                {
                    "role": "user",
                    "content": f"Call the {name} tool with the {arg} and tell me what it answered",
                }
            ]
        )
        lines = log.read_bytes()[before:].splitlines()
        called = any(
            json.loads(line)["tool"] == name and json.loads(line)["arguments"]
            for line in lines
        )
        print(
            name,
            "called",
            called,
            "reply matched",
            expected in (reply or "").lower(),
            flush=True,
        )
        return called and expected in (reply or "").lower()


@contextmanager
def drill():
    old = os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(prefix=".phase15-", dir=HERE.parent) as root:
            d = Drill(Path(root))
            try:
                yield d
            finally:
                d.stop_stub()
                if d.cid:
                    docker("rm", "-fv", d.cid)
                docker("network", "rm", d.bridge)
    finally:
        os.umask(old)


def main():
    with drill() as d:
        d.prepare()
        d.start_stub()
        d.run()
        d.verify(["ping"])
        if not d.check("ping"):
            raise RuntimeError("Attachment not established")
        d.stop_stub()
        docker("restart", d.cid)
        d.wait()
        d.start_stub()
        recovered = [d.check("ping") for _ in range(2)]
        print("late availability", any(recovered), flush=True)
        if not any(recovered):
            docker("restart", d.cid)
            d.wait()
            if not d.check("ping"):
                raise RuntimeError("Cannot establish baseline after restart")
        (d.fixture / "tools.json").write_text('["ping","echo"]')
        time.sleep(60)
        added = [d.check("echo") for _ in range(2)]
        print("new tool refresh", any(added), flush=True)


if __name__ == "__main__":
    main()
