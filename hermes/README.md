# Hermes deployment runbook

Proposer's Hermes harness is declared in this repo and built by one script. This is the committed runbook;
`docs/hermes-deployment.md` points here. Never put a secret value in any file you commit or paste into a ticket:
the formats below use placeholders only.

## 1. What the harness is

| File | Holds |
|---|---|
| `hermes/profiles.yaml` | the pinned `hermes_version`, the root gateway settings, and 24 profiles (model, provider, base URL, reasoning effort, soul, extra key names) |
| `hermes/souls/` | each profile's persona (`SOUL.md` source) |
| `hermes/bootstrap.py` | builds or checks a Hermes root from the declaration: profiles, root config, the gateway message-cap patch, systemd units, the review manifest; then checks the gateway |
| `hermes/harness.py` | the declaration loader and the hardened config renderer (memory off, no tools, no MCP servers, no fallbacks) |
| `hermes/systemd/` | the gateway unit and the 6-hourly manifest refresh service and timer |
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
| art | `art-director` | gpt-5.6-sol | openai-codex |
| review panel | 16 `adversary-{ceo,cfo,coo,cto}-{sol,astra,deepseek,grok}` | per profile | openai-codex (sol, astra), ollama-cloud (deepseek), xai-oauth (grok) |

The reviewers are the CEO, CFO, COO and CTO lenses, each across four models. `profiles.yaml` is the source of
truth; the table is a copy and a test keeps every profile name here.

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
   restarts `hermes-gateway.service` if anything changed, writes the review manifest, starts the manifest timer
   and checks `GET /p/<profile>/v1/models` for every profile. Run it when no review panel or pass is running,
   because the gateway restarts. Flags:

   | Flag | Meaning |
   |---|---|
   | `--check` / `--apply` | report only (default) / make the changes |
   | `--hermes-root PATH` | the Hermes home (default `~/.hermes`) |
   | `--api-key-file PATH` | gateway key file (default `<hermes-root>/secrets/proposer-ceo-api.env`) |
   | `--secrets-file PATH` | profile extra keys (default `<hermes-root>/secrets/hermes-profiles.env`) |
   | `--only NAME...` | limit the run to these profiles |
   | `--no-systemd` | no units and no gateway restart (containers) |
   | `--no-gateway-check` | skip the `/p/<profile>/v1/models` check |
   | `--gateway-url URL` | gateway to check (default `http://127.0.0.1:8642`) |
   | `--unit-dir PATH` | where units go (default `~/.config/systemd/user`) |
   | `--python PATH` | the Python with PyYAML that the manifest unit runs (default the current one) |
   | `--manifest PATH` | manifest path (default `<hermes-root>/secrets/proposer-review-profiles.json`) |
   | `--gateway-source PATH` | the `api_server.py` the gateway imports (default found automatically) |

   Exit codes: 0 nothing to do or applied and healthy; 1 `--check` found changes pending; 2 blocked (an unreadable
   secret file, a profile's declared key missing from the secrets file, an undeclared `--only` name, no gateway source, a cap line that changed
   upstream, a systemctl failure, a manifest failure, or an unreachable or unhealthy gateway). A blocked run
   applies nothing.

5. **Verify.**
   - The manifest `~/.hermes/secrets/proposer-review-profiles.json` (non-secret) lists all 24 profiles with a
     fresh timestamp; `--check` reports `ok` for the manifest line.
   - Set `HERMES_REQUIRE_ATTESTATION=true` in `backend/.env` and rebuild the backend. Then
     `curl -s http://localhost:8000/api/v1/llm/status` shows each role with its profile and whether it is
     attested.
   - `POST http://localhost:8000/api/v1/adversarial/preflight` returns `"ready": true` for all 16 reviewers.
   - `python backend/scripts/live_smoke.py` runs one real write, one review and one export (about 10 minutes);
     its ledger line shows each caller on its role's profile. Exit codes are in
     `docs/hermes-single-gateway-operations.md`.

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

## 5. Change a profile's model

Edit the profile's `model`, `provider`, `base_url` or `reasoning_effort` in `hermes/profiles.yaml`, then:

```bash
python hermes/bootstrap.py --check --only <profile>
python hermes/bootstrap.py --apply --only <profile>
```

`--apply` rewrites that profile's `config.yaml`, restarts the gateway and refreshes the manifest, which attests the
new model. A persona edit under `hermes/souls/` works the same way. If the new provider needs a key, add its name to
the profile's `extra_env` and its value to the secrets file. In containers, rebuild the image and `up -d` again.

## 6. Update Hermes

1. Update the Hermes install to the new release.
2. Set `hermes_version` in `hermes/profiles.yaml` (and `HERMES_REF` to `v` plus it for containers).
3. Run `python hermes/bootstrap.py --check`, then `--apply`. The update replaces the gateway source, so the bootstrap
   re-applies the message-cap patch (a backup goes under `<hermes-root>/backups`) and then restarts the gateway
   and refreshes the manifest. If the upstream line changed shape, it reports `blocked` and applies nothing: read
   the new `gateway/platforms/api_server.py`, adjust the patch in `hermes/bootstrap.py` and its test, then re-run.

## 7. Troubleshooting

- **"Hermes profile '<name>' for the <role> step is not attested; run python hermes/bootstrap.py --check on the
  Hermes host."** The fresh manifest does not list that profile. Run `--check`, then `--apply` (or
  `systemctl --user start proposer-review-manifest.service`), and retry. The step fails; nothing falls back to
  another profile.
- **Exit code 2.** Read the `blocked` line above it. Typical causes: `no Hermes root` (wrong `--hermes-root`),
  `--only` names an undeclared profile, a secret file missing or unreadable, or a key a profile declares absent from it, no
  gateway source found (Hermes not installed where expected; pass `--gateway-source`), the cap line changed
  after an update (section 6), or a failed `systemctl`.
- **Gateway not reachable.** `systemctl --user status hermes-gateway.service` and
  `journalctl --user -u hermes-gateway.service -e`. Port 8642 must be free and the API key file must hold a usable
  `API_SERVER_KEY`. Use `--gateway-url` if the gateway listens elsewhere, or `--no-gateway-check` to skip the probe
  while you fix it. In a container: `docker compose ... logs hermes`.
- **Stale manifest (older than 24 hours).** Preflight and every attested step reject it, and the message cap drops
  to 65,536 characters. Check `systemctl --user list-timers proposer-review-manifest.timer`; refresh by hand with
  `systemctl --user start proposer-review-manifest.service`. In a container the manifest service refreshes it
  every 6 hours; `docker compose ... restart hermes` forces a refresh at boot.
- **Provider calls fail after everything attests.** The sign-in expired or is missing: `hermes auth list`, then
  `hermes auth add <provider> --type oauth` again. For ollama-cloud, check `OLLAMA_API_KEY` in the secrets file and
  re-run `--apply`.
