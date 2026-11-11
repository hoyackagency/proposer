# Hermes deployment runbook

Proposer's Hermes harness is declared in this repo and built by one script. This is the committed runbook;
`docs/hermes-deployment.md` points here. Never put a secret value in any file you commit or paste into a ticket:
the formats below use placeholders only.

## 1. What the harness is

| File | Holds |
|---|---|
| `hermes/profiles.yaml` | the pinned `hermes_version`, the root gateway settings, and 26 profiles (model, provider, base URL, reasoning effort, soul, extra key names) |
| `hermes/souls/` | each profile's persona (`SOUL.md` source) |
| `hermes/bootstrap.py` | builds or checks a Hermes root from the declaration: profiles, root config, the gateway message-cap patch, systemd units, the review manifest; then checks the gateway |
| `hermes/harness.py` | the declaration loader and the hardened config renderer (memory off, no tools, no MCP servers, no fallbacks) |
| `hermes/presets.yaml`, `hermes/presets.py` | the named model presets and their resolver (section 6) |
| `hermes/rotation.py`, `hermes/rotate_request.py` | the override file and the host watcher that applies a queued model rotation (section 6) |
| `hermes/codex_failover.py` | the Codex outage watcher (section 8) |
| `hermes/systemd/` | the gateway unit, the 6-hourly manifest refresh service and timer, the model-rotation path and service, and the Codex failover service and timer |
| `hermes/docker/` and `docker-compose.hermes.yml` | the container path |

Proposer sends each step to its role's profile and, when `HERMES_REQUIRE_ATTESTATION=true`, refuses a step whose
profile the fresh manifest does not attest.

| Role | Profile | Model | Provider |
|---|---|---|---|
| estimator | `proposal-estimator` | gpt-6-astra | openai-codex |
| pricing | `proposal-pricing` | gpt-6-astra | openai-codex |
| writer | `proposal-writer` | gpt-6-astra | openai-codex |
| sizer | `planning-sizer` | gpt-6-astra | openai-codex |
| gov | `gov-writer` | gpt-6-astra | openai-codex |
| revision | `revision-editor` | gpt-6-astra | openai-codex |
| auditor | `commitment-auditor` | gpt-6-astra | openai-codex |
| layout | `layout-editor` | gpt-6-astra | openai-codex |
| art | `art-director` | gpt-5.6-sol | openai-codex |
| judge | `cover-judge` | gpt-5.6-sol | openai-codex |
| review panel | 16 `adversary-{ceo,cfo,coo,cto}-{sol,astra,deepseek,grok}` | per profile | openai-codex (sol, astra), ollama-cloud (deepseek), xai-oauth (grok) |

The reviewers are the CEO, CFO, COO and CTO lenses, each across four models. `profiles.yaml` is the source of
truth; the table is a copy and a test keeps every profile name here.

`layout-editor` prepares the layout kit (chart candidates, tightened sections, held-back fillers, pull lines) that the PDF export's spill repair places; it declares effort `max` and a 1500 s budget like the other specialists, and Proposer calls it at effort `high` (caller `layout.kit`, one structured call, no retries).

## 2. Prerequisites

- Linux or WSL with systemd user services (`systemctl --user` works), or Docker with Compose 2.24.4 or later for
  the container path.
- Python 3 with PyYAML (`pip install PyYAML`) to run the bootstrap on a host.
- Access to GitHub (the Hermes install) and accounts for the three providers: ChatGPT (openai-codex), xAI
  (xai-oauth) and Ollama Cloud (an API key).
- A browser on a machine you can reach for the two OAuth sign-ins.

## 3. Host install (Linux or WSL, systemd user units)

1. **Install Hermes at the pinned version.** Read `hermes_version` in `hermes/profiles.yaml` (0.21.6 when this
   was written). Install the NousResearch `hermes-agent` release for that version (git tag `v<hermes_version>`)
   so the checkout lives at `~/.hermes/hermes-agent` and `~/.hermes/hermes-agent/.hermes/bin/hermes` runs. The
   bootstrap prints the installed and declared versions on its first line.

2. **Sign in to the providers.** Use the Hermes CLI from the install above. `hermes auth --help` lists the
   commands; credentials land in the Hermes root (`auth.json`), never in this repo.

   ```bash
   hermes auth add openai-codex --type oauth    # opens a browser (add --no-browser to print the link)
   hermes auth add xai-oauth --type oauth
   hermes auth list                              # confirm both
   ```

   ollama-cloud is not an OAuth sign-in: its key goes in the secrets file below as `OLLAMA_API_KEY`.

3. **Create the two secret files** under `~/.hermes/secrets/`, mode 0600 (`chmod 600`; they hold keys. The bootstrap writes each
   profile's own `.env` at 0600):

   - API key file, default `~/.hermes/secrets/proposer-ceo-api.env`. One line, the key Proposer sends to the
     gateway:

     ```
     API_SERVER_KEY=<a long random string you generate>
     ```

   - Secrets file, default `~/.hermes/secrets/hermes-profiles.env`. One `NAME=value` line per extra key a profile
     declares in `extra_env` (today only the ollama-cloud reviewers):

     ```
     OLLAMA_API_KEY=<your Ollama Cloud key>
     ```

   Point the bootstrap at other paths with `--api-key-file` and `--secrets-file`. Docker Compose mounts the API
   key file into the backend; keep the same key in both places.

4. **Check, then apply.**

   ```bash
   python hermes/bootstrap.py --check      # the default: prints create / update / ok per item, with diffs
   python hermes/bootstrap.py --apply
   ```

   `--apply` creates the profiles, writes the root config and the message-cap patch, installs the systemd units,
   restarts `hermes-gateway.service` if anything changed, writes the review manifest, starts the manifest timer,
   checks `GET /p/<profile>/v1/models` for every profile and checks that the running gateway resolves each declared
   stale budget (section 6). Run it when no review panel or pass is running,
   because the gateway restarts. The restart also interrupts every other profile the same gateway serves
   (phonebot, jyoder, atlas and the rest in `docs/hermes-single-gateway-operations.md`), not only Proposer's:
   pick a quiet moment for them too. Flags:

   | Flag | Meaning |
   |---|---|
   | `--check` / `--apply` | report only (default) / make the changes |
   | `--hermes-root PATH` | the Hermes home (default `~/.hermes`) |
   | `--api-key-file PATH` | gateway key file (default `<hermes-root>/secrets/proposer-ceo-api.env`) |
   | `--secrets-file PATH` | profile extra keys (default `<hermes-root>/secrets/hermes-profiles.env`) |
   | `--only NAME...` | limit the run to these profiles |
   | `--no-systemd` | no units and no gateway restart (containers); also skips the stale-budget check, which needs the systemd gateway's process |
   | `--no-gateway-check` | skip the `/p/<profile>/v1/models` check and the stale-budget check |
   | `--gateway-url URL` | gateway to check (default `http://127.0.0.1:8642`) |
   | `--unit-dir PATH` | where units go (default `~/.config/systemd/user`) |
   | `--python PATH` | the Python with PyYAML that the manifest unit runs (default the current one) |
   | `--repo PATH` | the checkout the manifest unit runs the verify script from (default: the checkout this bootstrap is in). Use the main checkout, never a worktree that will be deleted |
   | `--manifest PATH` | manifest path (default `<hermes-root>/proposer-manifest/review-profiles.json`, non-secret, in its own directory that the backend mounts) |
   | `--gateway-source PATH` | the `api_server.py` the gateway imports (default found automatically) |

   Exit codes: 0 nothing to do or applied and healthy; 1 `--check` found changes pending; 2 blocked (an unreadable
   secret file, a profile's declared key missing from the secrets file, an undeclared `--only` name, no gateway source, a cap line that changed
   upstream, a systemctl failure, a manifest failure, an unreachable or unhealthy gateway, or a declared stale budget
   the gateway does not resolve). A run blocked
   while planning applies nothing. The manifest and the gateway check run after the apply, so a failure there
   exits 2 and keeps what was applied. With `--only`, the manifest still attests every declared profile, so a
   profile outside `--only` that cannot be attested fails it: fix that profile and re-run.

5. **Verify.**
   - The manifest `~/.hermes/proposer-manifest/review-profiles.json` (non-secret) lists all 26 profiles with a
     fresh timestamp; `--check` reports `ok` for the manifest line. `docker-compose.yml` mounts the directory
     read-only at `/run/hermes-manifest` (never the file: each refresh replaces it atomically, and a file bind
     mount would keep the old copy until it expires).
   - Attestation is required by default: `docker-compose.yml` sets
     `HERMES_REQUIRE_ATTESTATION=${HERMES_REQUIRE_ATTESTATION:-true}` for the backend. To turn it off, set
     `HERMES_REQUIRE_ATTESTATION=false` in the repo-root `.env` (Compose reads it for interpolation) or the shell
     running `docker compose`, then recreate the backend; `backend/.env` does not reach this setting. Then
     `curl -s http://localhost:8000/api/v1/llm/status` shows each role with its profile and whether it is
     attested (10 of 10 roles attested).
   - `POST http://localhost:8000/api/v1/adversarial/preflight` returns `"ready": true`: all 16 reviewers, plus
     `roles`, the attestation of the revision and auditor profiles the master revision runs on.
   - `python backend/scripts/live_smoke.py` runs one real write, one review and one export (about 10 minutes).
     It prints each ledger caller's profiles against its role profiles (callers from
     `app.services.llm_roles.CALLER_ROLES`, profiles from `/llm/status`) and exits 7 when a row ran on another
     profile. Exit codes are in its docstring and `docs/hermes-single-gateway-operations.md`.

## 4. Container install

The overlay `docker-compose.hermes.yml` runs Hermes next to Proposer. This machine keeps its systemd gateway; use
the overlay for a host without one.

```bash
docker compose -f docker-compose.yml -f docker-compose.hermes.yml --profile hermes-build build hermes-upstream
docker compose -f docker-compose.yml -f docker-compose.hermes.yml up -d
```

- **Two steps.** The first builds the upstream hermes-agent image from git at `HERMES_REF`. Keep it at `v` plus
  `hermes_version`; repeat it whenever `HERMES_REF` changes. It needs GitHub and takes a while. The second builds
  `hermes/docker/Dockerfile` on top (it applies the message-cap patch at build time and fails if the upstream
  line changed) and starts the stack.
- **Secrets are files.** `HERMES_ENV_FILE` (the one-line `API_SERVER_KEY=` file, shared by the gateway and the
  backend) and `HERMES_PROFILE_SECRETS_FILE` (the `OLLAMA_API_KEY=` file) are read as docker secrets. Defaults are
  the two host files in section 3. Never inline a value in a compose file or `.env`.
- **Boot.** The container runs `bootstrap.py --apply --no-systemd` into the `hermes_home` volume, writes the
  manifest and starts the gateway. The sign-ins are the operator's, once, inside the container:
  `docker compose -f docker-compose.yml -f docker-compose.hermes.yml exec hermes hermes auth add openai-codex --type oauth`
  and the same for `xai-oauth`.
- **Ports.** The gateway publishes on `127.0.0.1:${HERMES_HOST_PORT:-8642}` only; inside the compose network the
  backend reaches `http://hermes:8642`. Set `HERMES_HOST_PORT` (for example 18642) if 8642 is taken by a host
  gateway.
- **Manifest volume.** The `hermes_manifest` volume holds the manifest. The service refreshes it every 6 hours; the
  backend mounts it read-only as a directory at `/run/hermes-manifest` (`HERMES_REVIEW_MANIFEST_FILE` points at the
  file in it) so each atomic refresh is visible. Other settings: `HERMES_UID` and `HERMES_GID` (volume file
  owner, default 10000).
- **Check.** `curl -s -H "Authorization: Bearer <key>" http://127.0.0.1:8642/p/proposal-writer/v1/models` answers
  for every profile. Model calls need the provider sign-ins.

## 5. Migrating an existing install

For a machine whose gateway already serves `proposal-writer`, `art-director` and the 16 reviewers (this one, before
WS18). The writer's soul narrows in WS18 (estimating and pricing move to their own profiles), so the writer is
updated only after the backend that routes those steps elsewhere is running.

1. **Merge to main first**, then run every command below from the main checkout. The manifest unit runs the verify
   script from the checkout the bootstrap ran from (`@REPO@`); a worktree that is later deleted breaks the timer.
   `--repo PATH` names another checkout.
2. **Check:** `python hermes/bootstrap.py --check`. Expect `create` for the six new specialists
   (`proposal-estimator`, `proposal-pricing`, `planning-sizer`, `gov-writer`, `revision-editor`,
   `commitment-auditor`), `update` for `proposal-writer` (its narrowed `SOUL.md`), and `ok` (or reviewed diffs) for
   the other 17.
3. **Apply everything but the writer**, with no review panel running (the gateway restarts):

   ```bash
   python hermes/bootstrap.py --apply --only proposal-estimator proposal-pricing planning-sizer gov-writer \
     revision-editor commitment-auditor art-director \
     adversary-{ceo,cfo,coo,cto}-{sol,astra,deepseek,grok}
   ```

   The manifest step still attests all 24 (the writer as it is today; at the time there were 24 profiles, now 26).
4. **Rebuild the backend** (`docker compose up -d --build backend frontend`). It routes each step to its
   specialist and requires attestation by default.
5. **Apply the writer:** `python hermes/bootstrap.py --apply --only proposal-writer`.
6. **Confirm** `curl -s http://localhost:8000/api/v1/llm/status` shows 8 of 8 roles attested (at the time; now 10 of 10) before any write,
   then run `python backend/scripts/live_smoke.py` (exit 0).
7. The old manifest `~/.hermes/secrets/proposer-review-profiles.json` is no longer written or mounted; delete it
   once the rollout is confirmed.

## 6. Change a profile's model

To change some profiles and leave the rest, rotate them. The Models & review screen on Settings does this for the
writing jobs and the 16 adversarial review seats; the shipped defaults stay in `profiles.yaml`. A rotation writes only
the named profiles into `hermes/state/profile-overrides.yaml` (`model`, `provider`, `base_url`, `reasoning_effort`).
A missing override file means the declaration. A `hermes/profile-overrides.yaml` left beside `profiles.yaml` (the old
place) is refused by the harness and the bootstrap with `move hermes/profile-overrides.yaml to hermes/state/`.

The backend container mounts `./hermes/state` read-only and only `./hermes/state/requests` writable. The code, the
declaration, the SOULs and the unit templates are the image's baked copy, and the container can write neither the
results nor the override file. The flow:

1. `POST /api/v1/llm/model-rotation` checks the profile names, the endpoint and the reviewers' model, and answers
   `202 {"id": ..., "warnings": [...]}`. The `(provider, base_url)` pair must be one a profile in `profiles.yaml`
   declares, or one listed under its top-level `rotation_endpoints:`; anything else is refused with "provider <p> at
   <url> is not an endpoint declared in profiles.yaml". `base_url` must be `https://`, or `http://localhost` /
   `http://127.0.0.1`. A reviewer seat can only move to a model listed under `verified_models:` (its verified context
   window, which the manifest records as `context_tokens`); otherwise "add it to verified_models in profiles.yaml
   first". `warnings` includes "the review panel would use fewer than four distinct models" when that is true. A
   profile rotated onto a provider that signs in with a key (`ollama-cloud`: `OLLAMA_API_KEY`) gets that key name in
   its `.env`, even when its declaration lists no `extra_env`. It writes
   `hermes/state/requests/<id>.json` atomically (a temporary file renamed into place). While a request is queued or
   running, a second POST answers `409 a rotation is already pending`. LLM work in flight is refused with 409 too
   (see "Operating rotation" below).
2. On the host, `proposer-model-rotation.path` (`DirectoryNotEmpty=` on `hermes/state/requests`) starts
   `hermes/rotate_request.py`. It needs only the standard library and yaml (no backend packages). It writes
   `hermes/state/results/<id>.json` as `{"state": "running"}`, checks the request again (its fields, the profile
   names, the endpoint and the reviewers' model as above, the saved credentials: an OAuth token in `auth.json`, or `OLLAMA_API_KEY` in the secrets file or that
   profile's `.env`), writes the override file, and runs `bootstrap.py --apply --only <profiles>`, which restarts the
   gateway. A rotation is all or nothing: if that apply fails (a non-zero exit, a timeout), the override file is put
   back byte for byte and the same `--apply --only` runs again to restore the previous models; the result says
   "Rotation failed and was rolled back: ...", or, if the second apply fails too, "... the rollback also failed: ...;
   run hermes/bootstrap.py --apply from the main checkout". An override that is written but not applied makes the
   manifest name it: "profile <name> has a pending override in hermes/state/profile-overrides.yaml that is not
   applied; apply it or remove the entry". The watcher first checks that `state/`,
   `requests/` and `results/` are real directories owned by you (not symlinks); if not, it logs to the journal,
   writes nothing and exits non-zero. It reads only regular `<uuid>.json` files, opened without following links,
   removes any other file or link entry it finds in `requests/` (never following it), refuses an override file
   that is a link, and prunes final results after 7 days. The final result is
   `{"state": "done", "ok", "status", "message"}`, and the request file is deleted whatever the outcome. A malformed
   or half-written request gets `ok: false`, status 400. The unit allows 1500 s; each apply (the apply and its
   rollback) is capped at 600 s, so a result is always written. A `running` result older than 30 minutes with its
   request still queued is finalised as interrupted.
3. `GET /api/v1/llm/model-rotation/<id>` answers `queued`, `running` or the final result (404 for an unknown id). The
   screen polls it every 2 s. After 30 minutes without an answer it says to check
   `systemctl --user status proposer-model-rotation.path`.

There is no way to save an override without applying it. `python hermes/bootstrap.py --apply` creates
`hermes/state`, `hermes/state/requests` and `hermes/state/results`, owned by you with mode 0700 (root in the
container ignores the mode). Run it before `docker compose up`: a missing bind-mount source is created by Docker as
root, and the watcher refuses it. The backend never creates them; with `requests/` missing, the POST answers
`503 The Hermes state folder is missing; run python hermes/bootstrap.py --apply on the host`. `requests/` has no
`.gitkeep`: the watcher's trigger needs it empty when idle.

```bash
curl -sS -X POST http://127.0.0.1:8000/api/v1/llm/model-rotation \
  -H 'Content-Type: application/json' \
  -d '{"profiles":["proposal-writer"],"model":"grok-4.6","provider":"xai-oauth","base_url":"https://api.x.ai/v1","reasoning_effort":"high"}'
curl -sS http://127.0.0.1:8000/api/v1/llm/model-rotation/<id>
systemctl --user status proposer-model-rotation.path proposer-model-rotation.service
```

### Operating rotation

**How it works.** The API only queues: it checks the request, writes `hermes/state/requests/<id>.json` and answers
`202`. The host watcher (`proposer-model-rotation.path` -> `hermes/rotate_request.py`) checks the same request again,
because the container can write that folder, asks `GET /api/v1/llm/in-flight` on the live API (`--api-base`, default
`http://127.0.0.1:8000`) just before it restarts anything, then writes the override file and runs
`bootstrap.py --apply --only <profiles>`. Only the host writes `state/profile-overrides.yaml` and `state/results/`.

**What is refused, and why.** A refusal leaves the override file, every `config.yaml` and the gateway as they were.
Messages carry key names, profile names and job descriptions only; a refused URL is echoed without user info, query or
fragment, marked `(query removed)` when any was stripped.

| Status | Message (start) | Why |
|---|---|---|
| 400 | `The rotation request could not be read ...`, or a field error | Malformed or half-written request. |
| 409 | `a rotation is already pending` | One rotation at a time. |
| 409 | `Rotate the model after this finishes: <jobs>` | A restart would cut that work: review panels (also one whose cancel is still stopping), answer passes, layout-editor jobs, art direction, cover judges, running writer / gov / planning drafts, and `N model call(s) in progress in the API` (in-request calls with no job row: section and gov section regeneration, cross-examination, pain chain). The API refuses at submit; the host asks again before the restart. |
| 409 | `Rotate the model after this finishes: could not confirm nothing is running (...)` | The host could not get a clean answer from the API (down, non-200, bad JSON). It fails closed. |
| 422 | `Unknown profile: ...` | Not declared in `profiles.yaml`. |
| 422 | `provider <p> at <url> is not an endpoint declared in profiles.yaml` | Only declared `(provider, base_url)` pairs, or `rotation_endpoints:` entries, compared exactly: another host case, a trailing slash, another port or a `..` path is a different endpoint. |
| 422 | `base_url <url> must be https://, or http://localhost or http://127.0.0.1` | No plain HTTP off this host, no user info in the URL. |
| 422 | `model <m> has no verified context window for the reviewers; ...` | A reviewer seat needs its model's window in `verified_models:`. |
| 422 | the missing key or token names | The provider's credentials are not saved (`auth.json`, the secrets file or the profile's `.env`). |
| 500 | `state/profile-overrides.yaml is not a regular file ...`, or the declaration error | Suspect or unreadable state; fix by hand. |
| 502 | `Rotation failed and was rolled back: ...` | The apply failed; the previous override file and models are back. |

**The 30-minute behaviour.** Each apply (and its rollback) is capped at 600 s and the unit allows 1500 s, so a result
is normally written well inside 30 minutes. A `running` result older than 30 minutes whose request is still queued is
finalised as interrupted (500) on the next watcher run, so the queue drains. The screen polls every 2 s and gives up
after 30 minutes with "The Hermes host has not answered".

**Recovery.**

```bash
systemctl --user status proposer-model-rotation.path proposer-model-rotation.service
journalctl --user -u proposer-model-rotation.service -n 50      # the watcher's refusals and tracebacks
ls -l hermes/state/requests hermes/state/results                # queued requests and results (0700, yours)
curl -sS http://127.0.0.1:8000/api/v1/llm/in-flight             # what blocks a rotation right now
systemctl --user start proposer-model-rotation.service          # process the oldest request now
python hermes/bootstrap.py --check                              # what is pending against the declaration
python hermes/bootstrap.py --apply                              # re-apply the declaration plus the override file
```

If the result says "the rollback also failed" or "the override file could not be restored", remove the named entries
from `hermes/state/profile-overrides.yaml` (or the file, to return to the declaration), then run
`python hermes/bootstrap.py --apply` from the main checkout. If the manifest names a pending override, apply it or
remove the entry the same way. A request stuck in `requests/` with the watcher refusing the folder (`rotation refused:`
in the journal) means a state folder is a link or owned by someone else: remove it and run `bootstrap.py --apply`,
which recreates the folders 0700.

Also know these limits:

- A request the host can never process leaves submit answering 409 and the watcher retriggering. On the host,
  `rm hermes/state/requests/*.json`, then check `journalctl --user -u proposer-model-rotation.service` for why.
- The Hermes-in-Docker compose variant has no host watcher, so rotation needs the host watcher; without it requests
  only queue.
- A watcher killed mid-apply is not rolled back. Attestation names the pending override. Remove the entry from
  `hermes/state/profile-overrides.yaml` and run `python hermes/bootstrap.py --apply` from the main checkout.
- The rollback restart is not preceded by a new in-flight check.
- Hermes sessions that bypass Proposer, such as a ceo chat on the gateway, are invisible to the in-flight check; a
  restart cuts them.
- A crashed job row left `running` blocks rotation. Find it in the tables `reviewpanel`, `reviewanswerpass`,
  `agentrun`, `proposal_visual_request` and `proposal_visual_judgement` (rows still `running` or queued long after
  the API restarted). The owner settles it (finish or fail the row); the in-flight endpoint names what blocks.
- The image must be rebuilt when `profiles.yaml` changes (the backend container carries a copy of the declaration).

Or edit the profile's `model`, `provider`, `base_url` or `reasoning_effort` in `hermes/profiles.yaml`, then:

```bash
python hermes/bootstrap.py --check --only <profile>
python hermes/bootstrap.py --apply --only <profile>
```

`--apply` rewrites that profile's `config.yaml`, restarts the gateway and refreshes the manifest, which attests the
new model. A persona edit under `hermes/souls/` works the same way. If the new provider needs a key, add its name to
the profile's `extra_env` and its value to the secrets file. In containers, rebuild the image and `up -d` again.

`stale_timeout_seconds` is a declared field too: optional, a positive integer, the gateway's per-attempt budget in
seconds for one model call under that profile. The harness renders it as
`providers.<provider>.models.<model>.stale_timeout_seconds` in the profile's `config.yaml` (other keys under
`providers` are kept; a profile that declares none leaves the block alone). The eight specialists declare 1500, the
gateway's hard ceiling for a Codex call: for an `openai-codex` profile the gateway clamps the budget at
`HERMES_CODEX_HARD_TIMEOUT_SECONDS` (1500 s by default in the pinned 0.21.6), so declare at most 1500 unless that
gateway environment variable is raised; a larger declaration still checks `ok` (the check compares the configured
value) but runs at 1500. Without it the gateway kills a gpt-6 call that has not finished in 600 s and
starts it again from the beginning. Once the gateway answers, the bootstrap checks the budget the way the gateway
resolves it: it runs Hermes's own resolver with the gateway process's Python and virtualenv and `HERMES_HOME` at the
profile, and compares the answer with the declaration. The line is `ok       stale budget <profile>`, or
`blocked` with what was resolved. It runs only when nothing is pending, so after `--apply` and on a clean `--check`.

### Model presets

A preset is a named model mapping declared in `hermes/presets.yaml`: Standard (the declaration), Low-cost bidding
(every `gpt-6-astra` slot runs `gpt-6-luna` at high effort) and Codex outage (every `openai-codex` slot runs
`grok-4.7` on xAI; see "Codex outage failover" in section 8). The Model presets panel on Settings applies one, as
does `POST /api/v1/llm/model-presets/apply`; it is queued and applied on the host like a rotation. It holds no
profile names, only rules: each rule's `match` (any of `model`, `provider`, `base_url`, `reasoning_effort`) must equal
a profile's declared fields, and then its `set` fields replace them. `hermes/presets.py` resolves a preset over
`profiles.yaml` into one binding per profile; Standard has no rules and so is the declaration itself.

To add Balanced, append an entry under `presets:` with a `label`, a `description` and its `rules`, for example
`- match: {model: gpt-6-astra}` / `set: {reasoning_effort: high}`. Every `set` model must be listed in
`verified_models`, for every profile it can reach, not only reviewers: applying a preset checks each profile it moves off
its declaration against that model's verified window.

**The window check.** The host reads `hermes/state/role-prompt-sizes.json` (`{profile: largest prompt tokens}`). A
profile with a figure there needs a window of at least that figure plus 25%; a profile without one needs a window at
least as large as its declared model's. Only the profiles the preset changes are checked, and a profile returning to
its declaration is never refused, so Standard always applies. The file is absent until you write it, and then the
second rule applies to every profile. To refresh it from the `llm_call` ledger, run the read-only script in the
backend container and save its output on the host (the container cannot write `hermes/state`):

```bash
cd /home/hoyack/work/proposer
docker compose exec -T backend python scripts/role_prompt_sizes.py > hermes/state/role-prompt-sizes.json
```

A file that is not a JSON mapping of profile to a non-negative integer (or is a symlink) refuses the preset with 500
until you fix or remove it.

## 7. Update Hermes

1. Update the Hermes install to the new release.
2. Set `hermes_version` in `hermes/profiles.yaml` (and `HERMES_REF` to `v` plus it for containers).
3. Run `python hermes/bootstrap.py --check`, then `--apply`. The update replaces the gateway source, so the bootstrap
   re-applies the message-cap patch (a backup goes under `<hermes-root>/backups`) and then restarts the gateway
   and refreshes the manifest. If the upstream line changed shape, it reports `blocked` and applies nothing: read
   the new `gateway/platforms/api_server.py`, adjust the patch in `hermes/bootstrap.py` and its test, then re-run.

## 8. Troubleshooting

- **"Hermes profile '<name>' for the <role> step is not attested; run python hermes/bootstrap.py --check on the
  Hermes host."** The fresh manifest does not list that profile. Run `--check`, then `--apply` (or
  `systemctl --user start proposer-review-manifest.service`), and retry. The step fails; nothing falls back to
  another profile.
- **Exit code 2.** Read the `blocked` line above it. Typical causes: `no Hermes root` (wrong `--hermes-root`),
  `--only` names an undeclared profile, a secret file missing or unreadable, or a key a profile declares absent from it, no
  gateway source found (Hermes not installed where expected; pass `--gateway-source`), the cap line changed
  after an update (section 7), or a failed `systemctl`.
- **Gateway not reachable.** `systemctl --user status hermes-gateway.service` and
  `journalctl --user -u hermes-gateway.service -e`. Port 8642 must be free and the API key file must hold a usable
  `API_SERVER_KEY`. Use `--gateway-url` if the gateway listens elsewhere, or `--no-gateway-check` to skip the probe
  while you fix it. In a container: `docker compose ... logs hermes`.
- **`blocked  stale budget <profile>`.** The gateway did not resolve the `stale_timeout_seconds` that profile
  declares, so its long calls would be killed at the gateway's own default (600 s for gpt-6) and retried. The reason
  says why. The check runs only when nothing is pending, so by then the profile's `config.yaml` already holds the
  `providers` block the harness renders and `--apply` would change nothing. `resolved None, declared 1500` therefore
  means Hermes looked up `providers.<provider>.models.<model>.stale_timeout_seconds` for that profile's provider and
  model and found nothing: Hermes does not key the profile's `providers` block by the provider and model that
  `hermes/profiles.yaml` declares (the lookup compares them exactly), or a Hermes update moved the lookup, or Hermes
  could not load the profile's `config.yaml` (the lookup answers None on a load error) or served its last-known-good
  copy (for a `config.yaml` it cannot parse, a fresh Hermes process such as this check reads the newest
  `backups/config/config.yaml.good.*` under the profile and a running gateway keeps the copy it last loaded; Hermes
  saves a `config.yaml.corrupt.*` copy beside the good ones and warns on stderr and in its `errors.log`). Read
  `get_provider_stale_timeout` in `<hermes-root>/hermes-agent/hermes_cli/timeouts.py`, compare it with the profile's
  `providers` block, and correct the declared `provider` and `model` or the harness's rendering; when an update moved
  the lookup, `_RESOLVE_STALE_BUDGET` in `hermes/bootstrap.py` has to follow it; for a load error, read that warning
  and the profile's `backups/config/`, then make its `config.yaml` load again. Another number means something else
  sets that key: read the profile's `providers` block. A reason that is not a pair of numbers
  (`no running gateway to resolve against`, `cannot read the gateway process`, `the gateway's Python exited 1: ...`)
  means the check could not ask Hermes at all. That is never read as "no budget": start the gateway
  (`systemctl --user status hermes-gateway.service`) or restart it after a Hermes update, then re-run `--check`. The
  check is skipped with `--no-systemd` and `--no-gateway-check`, while changes are pending, and when the gateway check
  itself is blocked (one `stale budget  check skipped` note; fix the gateway line first).
- **Stale manifest (older than 24 hours).** Preflight and every attested step reject it, and the message cap drops
  to 65,536 characters. Check `systemctl --user list-timers proposer-review-manifest.timer`; refresh by hand with
  `systemctl --user start proposer-review-manifest.service`. In a container the manifest service refreshes it
  every 6 hours; `docker compose ... restart hermes` forces a refresh at boot.
- **Provider calls fail after everything attests.** The sign-in expired or is missing: `hermes auth list`, then
  `hermes auth add <provider> --type oauth` again. For ollama-cloud, check `OLLAMA_API_KEY` in the secrets file and
  re-run `--apply`.

### Codex outage failover

`proposer-codex-failover.timer` (every 5 minutes, installed and started by `bootstrap.py --apply`) runs
`hermes/codex_failover.py`. It reads the Codex account limits with `hermes usage --provider openai-codex --json` (an
account read, never a model call) and the pool marks with `hermes auth list openai-codex`. Codex counts as spent when a
usage window is at 100% and at most one Codex credential is not marked rate-limited (the usage read covers the
credential Hermes resolves first; the others are known only by their marks).

- Spent, and `codex-outage` is not in place: it applies the `codex-outage` preset (every `openai-codex` slot onto
  `grok-4.7` via `xai-oauth`, effort high) through `POST /api/v1/llm/model-presets/apply`, and remembers the preset in
  place (or the closest one, for custom bindings) in `hermes/state/codex-failover.json`.
- Recovered (every window below 90% used, at least 30 minutes after the switch) and `codex-outage` still in place: it
  applies the remembered preset. A spent banked reset (`/usage reset`) counts as recovery too.
- A preset changed by hand during a failover or a restore is kept: the watcher forgets its failover and changes nothing.
  A `codex-outage` chosen by hand is never undone by the watcher.
- The API's and the host watcher's in-flight checks still apply: a `409` waits for the next run. Anything it cannot
  read (hermes, the API) changes nothing.

Manual control. Switch to Grok at any time: Models & review -> preset "Codex outage (Grok)", or
`curl -X POST http://127.0.0.1:8000/api/v1/llm/model-presets/apply -H 'Content-Type: application/json' -d '{"preset":"codex-outage"}'`;
a hand choice is never undone by the watcher. Switch back the same way with your usual preset (`low-cost`,
`standard`). To stay on Grok after an automatic failover (the watcher would otherwise restore the previous preset after
the reset): `python hermes/codex_failover.py --keep`. `--status` prints the saved failover.

One JSON line per run goes to the journal: `journalctl --user -u proposer-codex-failover.service`. A decision without
side effects: `python hermes/codex_failover.py --dry-run`. Stop it with
`systemctl --user disable --now proposer-codex-failover.timer`.

This is Proposer's only automatic model change, and it is explicit: one recorded rotation each way. The profiles
themselves still carry no `fallback_*` chain (harness.py strips it), so an outage without this watcher still fails
loudly.
