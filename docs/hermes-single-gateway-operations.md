# Single local Hermes gateway

Consolidated on 2026-10-12. Proposer is the priority application; Updraft is the next priority. Phone integrations use the same gateway. Last updated 2026-11-11.

The harness (26 Proposer profiles, the bootstrap, systemd units and the container path) is declared in the repo; install, update, model rotation and troubleshooting steps are in the runbook, `hermes/README.md`. Proposer's adversarial review uses this gateway for its 16 reviewer profiles. Since the owner decision of 2026-10-12, every fresh draft gets one review followed by one writer master revision, and that revision is the finalized draft ([spec](hermes-adversarial-review-swarm-spec.md), [implementation](hermes-adversarial-review-implementation.md)). Deployment steps are [below](#deploying-the-review-feature).

## Runtime topology

One WSL user service, `hermes-gateway.service`, owns `127.0.0.1:8642`. The default profile and every named profile (Proposer's 26 plus the phone and Atlas profiles) are served by that process. Its `gateway.api_server.max_concurrent_runs` is 32 (declared in `hermes/profiles.yaml`, raised on 2026-11-08 so three Proposer bids can run at once). Docker Desktop clients reach it through `http://host.docker.internal:8642`.

| Consumer/profile | Base URL |
|---|---|
| Proposer writer | `http://host.docker.internal:8642/p/proposal-writer/v1` |
| Proposer specialists | `http://host.docker.internal:8642/p/{proposal-estimator,proposal-pricing,planning-sizer,gov-writer,revision-editor,commitment-auditor,layout-editor,art-director,cover-judge}/v1` |
| Proposer reviewers | `http://host.docker.internal:8642/p/adversary-{role}-{family}/v1` |
| Phonebot | `http://127.0.0.1:8642/p/phonebot` |
| John Yoder | `http://127.0.0.1:8642/p/jyoder` |
| Atlas | `http://127.0.0.1:8642/p/atlas` |
| Atlas background worker | `http://127.0.0.1:8642/p/atlas-work` |
| Default API | `http://127.0.0.1:8642/v1` |

Perseus is served by the same process through its messaging integration; it has no separate API credential. Interactive `hermes`, `ceo`, and `phonebot` commands still launch the existing WSL installation with the appropriate profile.

The old `hermes-phonebot`, `hermes-jyoder`, `hermes-atlas`, and `hermes-atlas-work` services are stopped, disabled, archived, and masked. Ports 8643–8645 are no longer Hermes listeners. The phone bridge's `Requires`/`Wants` dependencies now reference the shared service; disabling the old units alone was insufficient because those dependencies restarted them.

The two historical Docker Hermes containers remain stopped. Proposer and Updraft containers were not rebuilt or restarted for this migration.

## Configuration changes

- Removed named profiles' standalone gateway flags. Preserved every configured model, provider, persona, tool policy, and memory setting.
- Enabled the root HTTP listener with a distinct local API credential. Named-profile authentication remains profile-scoped.
- Configured the reviewer API credentials to match Proposer's existing mounted credential, also used for CEO. At consolidation there were nine reviewer profiles; the seven CTO/Grok profiles added later use the same credential. No provider OAuth credentials were copied into Proposer.
- Removed obsolete per-profile listener ports. Updated only the phone bridge's gateway URLs and service dependencies.
- Preserved the Firecrawl credential that the old John Yoder service injected at launch by placing it in that profile's private environment file.
- Atlas worker retains its eight-turn ceiling and `web`/`no_mcp` policy. Its old process-wide safe-mode launcher is retired; live policy verification confirmed only read-only web tools. Its local hooks and plugins directories were empty at migration.
- Updraft's database, token mounts, cron definitions, skills, and Proposer connection were not changed.
- After editing a profile's soul in `hermes/souls/` (the writer's is `hermes/souls/proposal-writer.md`), run `python hermes/bootstrap.py --check`, then `--apply`: it updates the profile's SOUL.md, restarts the gateway and refreshes the manifest so it attests the new persona.

## Verification at consolidation (history, before the CTO/Grok expansion)

These checks describe the gateway on the morning of 2026-10-12, when nine reviewer profiles existed. The expansion checks below supersede the reviewer counts.

- Exactly one Hermes HTTP listener and one active gateway service.
- Shared gateway status reported all 16 profiles then installed (nine reviewers among them).
- CEO and all nine reviewer `/v1/models` and `/v1/toolsets` routes returned HTTP 200. All reviewer toolsets remained disabled.
- The deployed Proposer container reached the shared gateway and completed a real CEO inference using its existing `hermes-agent` alias.
- Nine synthetic reviewer inference calls completed successfully. Authenticated session records reported the expected models: `gpt-5.6-sol`, `gpt-6-astra`, and `deepseek-v4.1-flash`, each across CEO/CFO/COO.
- Updraft `/healthz` and `/readyz` passed, with current schema and token file present. Updraft's container reached Proposer's `/health` successfully.
- All four configured phone extensions reached their routed APIs. Atlas's native worker policy verification passed. No test phone call or real bid submission was made.

These were gateway/inference checks, not acceptance of a live adversarial panel. At the time, the installed Hermes OpenAI-compatible response omitted `runtime`, its session endpoint exposed the recorded model as `session.model`, and the review transport expected `runtime.model`. That incompatibility has since been resolved on the feature branch (see the expansion section). The response's gateway alias is never treated as model identity.

Pre-existing Slack `invalid_auth` errors were observed before consolidation. Healthy Updraft HTTP/database checks do not establish Slack delivery or a successful bidding cycle; those credentials need separate attention.

## Recovery records

Private configuration backups and archived standalone units are in:

`/home/hoyack/.local/state/hermes-consolidation/20261012T113126Z`

`files.json` maps original files to their backups and records permissions. `units-before.txt` records previous service states; `reviewer-live-checks.json` records the nine nonsecret inference results. The directory contains secret-bearing backups and must stay private.

For ordinary operation use `systemctl --user restart hermes-gateway.service`. Do not restart the archived standalone services or use their old `--force` commands. Any recovery that restores those services must first stop the shared listener to prevent port and profile ownership conflicts.

## CTO/Grok expansion — 2026-10-12

Added CTO across Sol/Astra/DeepSeek and Grok across CEO/CFO/COO/CTO, for 16 reviewer profiles on the same gateway. The owner completed Hermes xAI OAuth; no separate gateway or API port was added. All 16 profile routes and inference checks matched their fixed model IDs.

The shared OAuth grant makes Hermes auto-enable X Search, including profiles with empty tool lists. Explicit `agent.disabled_toolsets: [x_search]` now preserves isolation on all 16 reviewers, CEO and Atlas worker. Pre-change configs are backed up privately under `~/.local/state/hermes-cto/20261012T115122Z`. The verifier also requires suppression on every reviewer. No OAuth values belong in Proposer or committed artifacts.

The application adapter supports the authenticated server session identity described in the implementation document, which resolves the earlier runtime-metadata incompatibility. Nonsecret manifest: `~/.hermes/proposer-manifest/review-profiles.json`; regenerate it within 24 hours of every review. Existing production app containers were not rebuilt by this expansion.

The expanded live Acme worker check completed 16/16 reviewers (17 attempts) with eight overlapping calls. It ran one review round without correction, before the one-pass change: the intentionally weak proposal scored 35/100 and, under the code of that time, was saved as needing review. Under the one-pass flow those findings go to the writer for one master revision and the result is finalized; a live master revision has not yet run. See the implementation document.

## Deploying the review feature

**Status, 2026-11-11.** The review has been deployed and enabled since 2026-10-12, so this section is the record of that first deployment and a guide for a fresh install. The routine deploy steps are in `README.md` ("Running and deploying"). Read the steps below with these later changes in mind:

- Step 2: `python hermes/bootstrap.py --apply` now writes the manifest and installs the refresh timer. The verify script takes `--hermes-root` and `--output`; `--context-tokens` is accepted and ignored, because each model's window comes from `verified_models` in `hermes/profiles.yaml`.
- Step 3: Alembic upgrades the schema at startup (WS15); the review tables are part of the migrations. Also check `GET /api/v1/llm/in-flight` before a rebuild: background writes and owner-answer passes are cut by a restart too.
- Step 5: the defaults are now `revision_timeout_seconds: 1800` and `max_duration_seconds: 5400`. The deployed row uses `context_window_tokens: 262144`, `max_packet_bytes: 300000`, `token_budget: 3000000` and `concurrency: 8`.
- Step 8: with that configuration a review plus master revision usually takes 15–30 minutes, not 5–10.

The original text, as written on 2026-10-12: the running Proposer image (built 2026-10-11 from `3737bdb`, the Gov feature) has no review code. These steps deploy the one-pass review. They change the running application and write to production Postgres, so run them only when the owner has approved the deployment.

1. **Use the main checkout.** Deploy from `/home/hoyack/work/proposer` (compose project `proposer`, which holds `.env`, `assets/` and the Postgres volume), with the branch that carries Gov, the adversarial review and the one-pass change checked out. Never run `docker compose` from the review worktree: it would create a separate project with an empty database and turn the missing `./.env` into a directory. Tag the current images for rollback first.

2. **Refresh the manifest.** Run the verifier with Hermes' Python, using the smallest context window independently verified for all four reviewer models:

   ```bash
   ~/.hermes/hermes-agent/venv/bin/python backend/scripts/verify_adversarial_profiles.py \
     --context-tokens "$VERIFIED_SMALLEST_REVIEWER_CONTEXT" \
     --output ~/.hermes/proposer-manifest/review-profiles.json
   ```

   The file must exist before the containers start. Compose bind-mounts its directory, `~/.hermes/proposer-manifest` (or `HERMES_REVIEW_MANIFEST_DIR`), read-only at `/run/hermes-manifest`; never the file itself, because the verifier replaces the file atomically and a file bind mount keeps showing the old inode until it expires. If the directory is missing `docker compose up` does not fail: Docker creates it root-owned and empty, and preflight fails because the manifest is absent. Confirm it first with `test -f ~/.hermes/proposer-manifest/review-profiles.json`; if Docker created the directory, remove it (it is root-owned) and rerun the verifier (or `bootstrap.py --apply`) before restarting the backend. Preflight and every reviewer call reject a manifest more than 24 hours old, so refresh it at least daily and after any reviewer profile change. Through the directory mount the running container sees each refresh without a restart. The 6-hourly `proposer-review-manifest.timer` (systemd user timer) refreshes it automatically; run `systemctl --user start proposer-review-manifest.service` by hand after a reviewer profile change.

3. **Rebuild with no review in flight.** Do not continue unless `test -f ~/.hermes/proposer-manifest/review-profiles.json` succeeds (step 2). On the first deployment there are no review tables, so nothing is in flight. Later, confirm that no panel is `queued`, `running` or `revising`: restarting the backend mid-panel quarantines the profiles in use (recovery: `scripts/recover_adversarial_profile.py`). Then run `docker compose up -d --build backend frontend` in the main checkout. Startup creates the review tables.

4. **Check the mount and the API.** `docker compose exec backend ls -l /run/hermes-manifest/review-profiles.json` must show a regular file. `GET http://localhost:8000/api/v1/adversarial/config` must return 200 with `enabled: false`.

5. **Store the configuration, still disabled.** Set `context_window_tokens` to the manifest's `--context-tokens` value (replace `32768` below if the manifest was generated with another value; preflight requires the manifest value to be at least the configured one). Omitted fields keep their defaults, including the 16 reviewers, `master_revision: true` and `revision_timeout_seconds: 900`.

   ```bash
   API=http://localhost:8000/api/v1
   curl -s -X PUT "$API/adversarial/config" -H 'Content-Type: application/json' \
     -d '{"schema_version": "2.0", "enabled": false, "auto_review_on_draft": true,
          "shots_per_role_model": 1, "master_revision": true, "concurrency": 8,
          "context_window_tokens": 32768}'
   ```

   Concurrency 8 is what the live acceptance used on this shared gateway (default 3; the limit is per panel, not host-wide). The default 32,768 tokens leaves roughly 26 KB of packet. Packets with transcripts or an attached MSA exceed that, and their reviews end `blocked` (capacity). A larger value is only safe after it has been verified for all four models and written into the manifest (step 2).

6. **Preflight.** `curl -s -X POST "$API/adversarial/preflight"` must return `"ready": true` for all 16 reviewers. Preflight checks the stored configuration, which is why step 5 comes first. "Attestation is absent, expired or mismatched" means the manifest is missing, older than 24 hours, or below the configured context window.

7. **Enable.** Repeat the step 5 request with `"enabled": true`. `PUT` does not run preflight itself, so never enable without step 6. Drafts written while the panel or automatic review is off are settled as `disabled` and are never reviewed later, so enabling causes no burst of panels; the owner can still start a review for such a draft manually.

8. **Smoke test.** Write one synthetic Acme proposal (write-from-input) and poll `GET $API/proposals/{id}/automatic-review` until `terminal` is true (usually 5–10 minutes once the worker starts the panel, not counting time queued behind other panels; the `max_duration_seconds` budget also counts from that start). Then confirm: exactly one panel and one dispatch for the proposal; `revision_status` and `finalized_run_id` are set; the finalized draft's pricing matches the original; DOCX/PDF/Markdown export returns 200; and an edit to the finalized draft starts no new review.

Failure behavior to expect in operation: an expired manifest or an unavailable gateway makes preflight fail, so the panel ends `failed`, the base draft stays final and export is not blocked. A draft whose panel ended with zero valid reviews was never reviewed, so its review can be started again manually once the cause is fixed. Export is blocked only while a review is queued, running or revising.

**Live smoke before LLM-path deploys (WS10, 2026-10-19).** Before a deploy that changes the writer, the review, the Hermes client, prompts or profiles, run `python backend/scripts/live_smoke.py` against the running stack (one real write, one review panel, one PDF export; about 10 minutes) and keep its line in `docs/ops/live-smoke-log.md`. Exit codes: 0 ok, 1 refused/failed call or write, 2 stack unhealthy, 3 review timeout, 4 export error, 5 panel did not complete, 6 no writer.draft gateway ledger row, 7 a ledger row ran on a profile other than its caller's role profile (it prints each caller's profiles against the expected ones). Deploys that do not touch the LLM path rely on the fake-gateway pipeline test in `scripts/check.sh`.

## Gateway message cap — 2026-10-18

The gateway's OpenAI-compatible API server flattens every inbound chat message and slices its text to
`MAX_NORMALIZED_TEXT_LENGTH` (`gateway/platforms/api_server.py`, `_cap_text` in `_normalize_chat_content`).
Upstream Hermes sets it to `65_536` and offers no configuration key. Anything longer reaches the model cut off
mid-sentence with no error: on 2026-10-18 every reviewer and the master revision of the WS8 smoke received exactly
65,536 characters of an 87,005-character packet, and the revision writer never saw its output schema (appended at
the end of the prompt). Details: `docs/superpowers/specs/2026-10-18-ws9-gateway-message-cap-design.md`.

**Local patch (this host).** The constant is raised to `1_048_576` (1 MiB; about the 262,144-token reviewer
context at four characters per token; the server's request-body limit `MAX_REQUEST_BYTES` is 10 MB) in the
source tree the running gateway imports. That tree is the git checkout the launcher puts first on `sys.path`
(`~/.hermes/hermes-agent`, seen in the gateway process's command line as `sys.path.insert(0, '…/hermes-agent')`).
The copies under `~/.hermes/installs/<hash>/environments/<env>/workspace/` are **not** imported — the process maps
name one of those environments only because its `venv` supplies the site-packages — and patching one of them
changes nothing (verified 2026-10-18: a probe still came back cut at 65,536 characters).

```bash
PID=$(systemctl --user show hermes-gateway.service -p MainPID --value)
ROOT=$(tr '\0' ' ' < /proc/$PID/cmdline | grep -o "sys.path.insert(0, '[^']*')" | head -1 | sed "s/.*'\(.*\)'.*/\1/")
F=$ROOT/gateway/platforms/api_server.py          # 2026-10-18: /home/hoyack/.hermes/hermes-agent/gateway/platforms/api_server.py
cp -n "$F" "$F.pre-cap-$(date +%Y%m%d).bak"
sed -i 's/^MAX_NORMALIZED_TEXT_LENGTH = 65_536 .*/MAX_NORMALIZED_TEXT_LENGTH = 1_048_576  # Proposer local patch: was 65_536/' "$F"
~/.hermes/tools/python-3.14.*/bin/python3 -m py_compile "$F" && systemctl --user restart hermes-gateway.service
```

The backup is `api_server.py.pre-cap-20261018.bak` beside the file; the checkout was clean at upstream commit
`899f93b9b8` when patched. `hermes update` pulls that checkout and reverts the patch silently. Since WS18 (2026-10-20)
`python hermes/bootstrap.py --apply` re-applies the patch, restarts the gateway and refreshes the manifest, so run it
after every update (`hermes/README.md`, section 7); the manual steps above are the fallback.

**Attestation.** `backend/scripts/verify_adversarial_profiles.py` (the 6-hourly `proposer-review-manifest.timer`,
also run by hand with `systemctl --user start proposer-review-manifest.service`) records the value written in the
file the gateway process imports as `gateway.api_server_max_normalized_text_length` (with
`gateway.api_server_source`) in the nonsecret manifest mounted into the backend. It records `null` instead when it
cannot be sure the process runs that value: no readable constant, a file newer than the process (patched but not
yet restarted), a running process whose launcher names no usable root, or any error (the manifest is still written
for the reviewer profiles). Proposer's effective cap (`hermes_client.message_cap()`) is the attested value when the
manifest is younger than 24 hours, else 65,536; `HERMES_MAX_MESSAGE_CHARS` can only lower it. The writer health
route reports `message_cap_chars`, `message_cap_source` and `message_cap_manifest` (fresh, stale, absent,
unreadable or missing). Order after a patch: restart the gateway first, then refresh the manifest.

**Loud failure.** Every send path checks each message against the cap before sending: `hermes_client`, which every
writer, specialist and master-revision call goes through (CrewAI was removed on 2026-10-19), and the adversarial
service (an oversized packet fails
the panel at start with a plain `error`; the draft keeps its one-time review for a manual start once the cap is
raised). After a reverted patch, the next manifest refresh (at most 6 hours) drops the cap back to 65,536 and
large reviews fail loudly instead of being truncated.
