# ollama-mq

The model-aware request queue in front of the local Ollama. The design, decisions and status are in
`docs/mq-plan.md`.

- Callers set their base URL to `http://host.docker.internal:11435/p/<profile>/v1`.
- The Ollama upstream comes from the first of: the nonempty file named by `OLLAMA_MQ_UPSTREAM_FILE` (delivered from
  the local Infisical), `OLLAMA_MQ_UPSTREAM`, then `upstream:` in `classes.yaml`. It is read once at startup.
- The profile-to-class map, the wait bounds and the scheduler knobs are in `classes.yaml`.
- `GET /mq/status` reports what is running, queued and loaded. `GET /mq/health` reports the proxy's health.
- There is one JSONL line per queued request in `logs/requests.jsonl`.
- Run it with `docker compose up -d --build` from this folder.
- Test it with `uv venv -p 3.12 .venv && uv pip install -p .venv/bin/python -r requirements.txt pytest`, then
  `.venv/bin/python -m pytest -q`.
