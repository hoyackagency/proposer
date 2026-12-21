# Hermes MCP attachment drill

This checklist prepares the local part of plan 15-01. No live results are implied. Use a host with the preloaded upstream image and access to the local Ollama service on .254. Use synthetic keys only. Set `SPINE` to the path of the staging spine checkout. Start from the Proposer checkout with Python and PyYAML available.

## Disposable fixture

```bash
set -eu
umask 077
state=$(mktemp -d)
export state SPINE
docker build -f hermes/docker/Dockerfile --build-arg HERMES_UPSTREAM_IMAGE=proposer-hermes-upstream:v0.21.6 -t proposer-hermes:p15-spike .
image_copy=$(docker create proposer-hermes:p15-spike)
docker cp "$image_copy:/opt/proposer/hermes" "$state/hermes"
docker rm -v "$image_copy"
python - <<'PY'
import os, secrets, shutil
from pathlib import Path
import yaml

state = Path(os.environ["state"])
spine = Path(os.environ["SPINE"])
home = state / "hermes"
path = home / "profiles.yaml"
spec = yaml.safe_load(path.read_text())
model = "gemma4:26b-a4b-it-q8_0"
url = "http://192.168.0.254:11434/v1"
writer = spec["profiles"]["proposal-writer"]
chat = dict(kind="specialist", roles=[], reasoning_effort="medium", max_turns=4, soul="souls/northstar-chat.md")
for entry in (writer, chat):
    entry.update(provider="custom", model=model, base_url=url, extra_env=["OPENAI_API_KEY", "OPENAI_BASE_URL"])
chat["extra_env"].append("NORTHSTAR_TOOLS_KEY")
chat["mcp_servers"] = {"northstar": {
    "url": "http://host.docker.internal:18765/mcp", "timeout": 120,
    "headers": {"Authorization": "Bearer ${NORTHSTAR_TOOLS_KEY}"},
}}
spec.update(profiles={"northstar-chat": chat, "proposal-writer": writer}, verified_models={model: 65536})
shutil.copyfile(spine / "deploy/k8s/hermes-runtime/northstar-chat.md", home / chat["soul"])
(home / "state/profile-overrides.yaml").unlink(missing_ok=True)
path.write_text(yaml.safe_dump(spec))
key = secrets.token_hex()
(state / "key").write_text(key)
(state / "tools.json").write_text('["ping"]')
files = state / "secrets"
files.mkdir()
(files / "hermes_api_key").write_text(f"API_SERVER_KEY={secrets.token_hex()}\n")
(files / "hermes_profile_secrets").write_text(
    f"OPENAI_API_KEY=local\nOPENAI_BASE_URL={url}\nNORTHSTAR_TOOLS_KEY={key}\n")
PY
bridge=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
start_stub() {
    python scripts/p15_spike_stub.py --state "$state" --bind "$bridge" &
    stub_pid=$!
}
start_stub
volume=$(docker volume create)
gateway=$(docker run -d --add-host host.docker.internal:host-gateway -p 127.0.0.1:18642:8642 \
    -v "$state/hermes:/opt/proposer/hermes:ro" -v "$state/secrets:/run/secrets:ro" \
    -v "$volume:/opt/data" proposer-hermes:p15-spike)
```

## Evidence to collect

Authenticate loopback gateway requests on port 18642 with the synthetic API_SERVER_KEY. Keep tokens out of process arguments and logs. Record observed results only in the planning workspace's 15-SPIKE.md.

1. In each container profile home resolve api_server tools with Hermes's own `hermes_cli.tools_config._get_platform_tools` and `model_tools.get_tool_definitions`. Print names only. Expect just the MCP-prefixed ping on northstar-chat, no tools on proposal-writer, and no enabled toolset on GET `/p/proposal-writer/v1/toolsets`. Stop on unexpected native tools.
2. POST a turn to `/p/northstar-chat/v1/chat/completions` asking “Call the ping tool with the word hello and tell me what it answered”. Verify a new ping call in `$state/calls.jsonl` and “pong hello” in the reply. If attachment fails, capture the failure and follow the conditional patch and retest instructions in 15-01 before proceeding.
3. Stop the stub with `kill "$stub_pid"`, restart only the gateway and wait for readiness while the stub is offline. Run `start_stub` again and repeat the ping turn twice to check recovery.
4. Leave both processes running. Replace tools.json with `["ping","echo"]`, wait 60 seconds, then ask twice “Call the echo tool with the text added-later and tell me what it answered”. Record whether a new echo call appears and the names resolved on failure.
5. Clean up even on failure. Stop the stub and remove only the disposable resources from this shell.

```bash
kill "$stub_pid"
docker rm -fv "$gateway"
docker volume rm "$volume"
rm -r -- "${state:?}"
```

The separate LiteLLM evaluation needs the full curated fixtures, a temporary scoped key, 11 cases per run and three runs per model. Require at least 9/10 tasks per run and zero unauthorized applies. Delete the key and its file. Follow the plan's staging lock, profile parity, image pin and runtime smoke gates only after the live checks.
