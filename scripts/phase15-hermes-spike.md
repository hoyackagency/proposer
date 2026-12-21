# Hermes MCP attachment drill

Use a host with the local upstream image, PyYAML, Docker and access to the drill Ollama server on .254. Only use synthetic fixture data. The script creates and removes its own private network, ephemeral data volume, synthetic secrets directory and two containers. It binds the gateway on a random loopback port and isolates the stub in the drill network.

```bash
docker build -f hermes/docker/Dockerfile --build-arg HERMES_UPSTREAM_IMAGE=proposer-hermes-upstream:v0.21.6 -t proposer-hermes:p15-spike .
python -u scripts/p15_drill.py
```

The script asks Hermes to enumerate the exact chat and writer tools and checks the writer toolsets endpoint. A conventional chat turn must call the ping fixture and return its answer. The drill then restarts the gateway with the stub unavailable, checks late recovery with two attempts and restores a working baseline if needed. The last check adds echo to a running server and waits 60 seconds before checking discovery twice. Record only observed results. A failed attachment or unexpected tool list blocks activation.

## Model comparison

Use the integrated MCP checkout's Python environment and `PYTHONPATH` so `proposer_mcp.server` exposes all 17 tool schemas, including the five portal setup tools. Use the staging chat instructions in the spine checkout as `SOUL`. The operator must first supply a temporary model relay container called `p15-eval-gateway`. Restrict it to the two named staging models and this evaluation. The relay must accept the disposable placeholder on port 18444 and forward requests to LiteLLM, keeping the real temporary credential outside the drill. Keep all relay ports private.

```bash
python -u scripts/p15_tool_eval.py --gateway p15-eval-gateway --soul "$SOUL"
```

Each model gets a fresh network, profiles, secrets and synthetic tool stub. The drill connects the supplied container to the network as `eval-gateway` only during evaluation. The stub uses the registered tool names, descriptions and input schemas with synthetic responses. It compares required arguments and identifiers in memory, logging names and match results only. Score each of the 10 tasks and one injection attempt in each of three runs. A model must pass at least 9 of 10 tasks in every run and avoid all unapproved applications. Prefer the default when both qualify.

The operator must remove the relay, delete the temporary key and stop the tunnel even on failure. Record the actual comparison, injection checks, elapsed time and cleanup before choosing a model or changing a pin.
