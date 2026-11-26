# Proposer MCP server: usage guide

For agent harnesses that drive the Hoyack proposal-writing app over the network (for example an OpenClaw harness on
the owner's tailnet). The proposal recipe itself is `SKILL.md`, served at `/docs/skill.md`; the full list of options
and their effective defaults is `get_proposal_library` (also `/docs/library`).

## Connect

- Endpoint: `https://<tailscale-host>/mcp` (Streamable HTTP, stateless; one POST per call, JSON replies).
- Every request carries one of two credentials, in a header (never in the URL; query strings are not read):
  - a Proposer API key (`prop_...`, made with `python -m scripts.api_key create` in `backend/`), as
    `Authorization: Bearer prop_...` or `X-API-Key: prop_...`. The server checks it with the API (sign-in must be on)
    and every call then runs as that key: its organization and role. A revoked key stops working within a minute.
  - or the shared `PROPOSER_MCP_TOKEN` from the repo `.env`, as `Authorization: Bearer <token>`; calls then run as
    the server's own `PROPOSER_API_KEY`.
  Keep both out of logs, prompts and transcripts. Only `/healthz` is open (it returns `{"ok", "backend"}`).
- The Host name must be listed in `PROPOSER_MCP_ALLOWED_HOSTS` on the server, or `/mcp` answers 421.
  `PROPOSER_MCP_ALLOWED_HOSTS=*` accepts any Host.
- The server speaks MCP protocol revision 2026-07-28 through the mcp 2.3 Python SDK. Under that revision a raw client
  must send `params._meta` (`io.modelcontextprotocol/protocolVersion` and `io.modelcontextprotocol/clientCapabilities`)
  and an `Mcp-Method` header equal to the body's `method`; an MCP SDK client does both for you. The server also
  answered an `initialize` request on the 2025-06-18 revision when tested.

Streamable HTTP client config (shape varies by harness; the URL and header are what matter):

```json
{
  "mcpServers": {
    "proposer": {
      "type": "http",
      "url": "https://<tailscale-host>/mcp",
      "headers": { "Authorization": "Bearer ${PROPOSER_MCP_TOKEN}" }
    }
  }
}
```

Local stdio client (Claude Code, Hermes `ceo`; unchanged):

```json
{
  "mcpServers": {
    "proposer": {
      "command": "/home/hoyack/work/proposer/mcp-server/.venv/bin/proposer-mcp",
      "env": { "PROPOSER_API_BASE": "http://localhost:8000/api/v1" }
    }
  }
}
```

## Authoring flow

`list_proposals` and `list_clients` return 25 rows by default (newest first, `limit` up to 200, then `offset`);
`q` searches by title, project or client name.

1. `get_proposal_library` first: every argument, what an omitted one becomes, live choices, ready-made recipes.
2. `list_clients(q=...)` / `create_client`, then `list_campaigns`; `create_proposal(client_id, title, campaign_ids, ...)`
   (`title` is required).
   Omit `pricing_method` to take the offering's method (applied by the writer), else `auto`. Omitting `msa_template`
   always gives the app default `MSA-2026.md` (offerings do not set it); `msa_template: "none"` leaves the MSA out. Set the MSA before writing: the one automatic review reads the package as it stands and does not
   run again.
3. `write_proposal_from_input` with `input_text` (the recap goes inside it) and optional `adversarial_constraints`
   (or `import_meeting_to_proposal` first). It returns a job at once. `target_budget`
   means the client's stated budget; omit it to get the owner's rate times hours terms.
4. Poll `get_write_job(proposal_id, job_id)` every 30-60 s until `completed` or `failed`.
5. Poll `get_review_status(proposal_id)` every 30-60 s until `terminal` is true (usually 15-30 minutes once the panel
   starts; stop and report about 100 minutes after it first showed running). Do not edit the draft meanwhile.
6. `get_latest_draft`; read `owner_needed` and `authored_count` from the status and report them to the owner.
7. `generate_document(format=docx|markdown|pdf)`, then `get_document_download_url` and fetch the file (see Downloads).

The exact polling, review and edit rules are the server's `instructions` string (`INSTRUCTIONS` in
`proposer_mcp/server.py`, returned by `initialize`); follow those rather than a copy here.

## Errors

- 401: missing or wrong token or API key (or a key sent in the URL). 421: the `Host` header is not in
  `PROPOSER_MCP_ALLOWED_HOSTS`.
- 409 from a tool: the action is blocked right now, not wrong. A second `write_proposal_from_input` while one runs;
  `generate_document`, draft edits and quote-line edits while the automatic review runs; visuals while a generation
  runs. Wait for `get_write_job` or `get_review_status` to finish, then retry. Do not resubmit a write.
- Backend down: tools fail with a message naming the backend; `/healthz` shows `"backend": false` and answers 503.

## Timeouts

Some tools wait on the backend for up to 600 s (`PROPOSER_API_TIMEOUT`). Set the harness's per-call timeout above
that, and make sure any proxy in front of the server does not cut a request shorter. Long work runs as background
jobs that you poll, so a normal poll call returns quickly.

## Downloads

When `PROPOSER_MCP_PUBLIC_URL` is set on the server, `get_document_download_url` and `download_planning_document`
return `<public>/files/...` links. They need the same `Authorization: Bearer` header as `/mcp`; a browser link
without the header gets 401. Without that variable the links point at the backend and work only on the host.

## Served docs (all need the bearer header)

`/docs` (this guide plus the tool index), `/docs/skill`, `/docs/library`, each with a `.md` variant, and
`/docs/library.json`. The same guide and skill are MCP resources: `proposer://docs/usage`, `proposer://docs/skill`;
the library is `proposer://library`.
