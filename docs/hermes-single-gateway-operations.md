# Single local Hermes gateway

Consolidated on 2026-10-12. Proposer is the priority application; Updraft is the next priority. Phone integrations use the same gateway.

## Runtime topology

One WSL user service, `hermes-gateway.service`, owns `127.0.0.1:8642`. The default profile and all 22 named profiles (23 total after the CTO/Grok expansion) are served by that process. Docker Desktop clients reach it through `http://host.docker.internal:8642`.

| Consumer/profile | Base URL |
|---|---|
| Proposer writer | `http://host.docker.internal:8642/p/ceo/v1` |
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
- Configured the nine reviewer API credentials to match Proposer's existing mounted credential, also used for CEO. No provider OAuth credentials were copied into Proposer.
- Removed obsolete per-profile listener ports. Updated only the phone bridge's gateway URLs and service dependencies.
- Preserved the Firecrawl credential that the old John Yoder service injected at launch by placing it in that profile's private environment file.
- Atlas worker retains its eight-turn ceiling and `web`/`no_mcp` policy. Its old process-wide safe-mode launcher is retired; live policy verification confirmed only read-only web tools. Its local hooks and plugins directories were empty at migration.
- Updraft's database, token mounts, cron definitions, skills, and Proposer connection were not changed.

## Verification

- Exactly one Hermes HTTP listener and one active gateway service.
- Shared gateway status reports all 16 profiles.
- CEO and all nine reviewer `/v1/models` and `/v1/toolsets` routes return HTTP 200. All reviewer toolsets remain disabled.
- The deployed Proposer container reached the shared gateway and completed a real CEO inference using its existing `hermes-agent` alias.
- Nine synthetic reviewer inference calls completed successfully. Authenticated session records reported the expected models: `gpt-5.6-sol`, `gpt-6-astra`, and `deepseek-v4.1-flash`, each across CEO/CFO/COO.
- Updraft `/healthz` and `/readyz` passed, with current schema and token file present. Updraft's container reached Proposer's `/health` successfully.
- All four configured phone extensions reached their routed APIs. Atlas's native worker policy verification passed. No test phone call or real bid submission was made.

These are gateway/inference checks, not acceptance of a full live adversarial proposal panel. The review feature remains on its separate feature branch. The installed Hermes OpenAI-compatible response omits `runtime`, and its session endpoint exposes the recorded model as `session.model`; the current review transport expects `runtime.model`. Adapt and test that identity contract (or use the native turn API's runtime metadata) before enabling the full live review workflow. Do not treat the response's gateway alias as model identity.

Pre-existing Slack `invalid_auth` errors were observed before consolidation. Healthy Updraft HTTP/database checks do not establish Slack delivery or a successful bidding cycle; those credentials need separate attention.

## Recovery records

Private configuration backups and archived standalone units are in:

`/home/hoyack/.local/state/hermes-consolidation/20261012T113126Z`

`files.json` maps original files to their backups and records permissions. `units-before.txt` records previous service states; `reviewer-live-checks.json` records the nine nonsecret inference results. The directory contains secret-bearing backups and must stay private.

For ordinary operation use `systemctl --user restart hermes-gateway.service`. Do not restart the archived standalone services or use their old `--force` commands. Any recovery that restores those services must first stop the shared listener to prevent port and profile ownership conflicts.


## CTO/Grok expansion — 2026-10-12

Added CTO across Sol/Astra/DeepSeek and Grok across CEO/CFO/COO/CTO, for 16 reviewer profiles on the same gateway. The owner completed Hermes xAI OAuth; no separate gateway or API port was added. All 16 profile routes and inference checks matched their fixed model IDs.

The shared OAuth grant makes Hermes auto-enable X Search, including profiles with empty tool lists. Explicit `agent.disabled_toolsets: [x_search]` now preserves isolation on all 16 reviewers, CEO and Atlas worker. Pre-change configs are backed up privately under `~/.local/state/hermes-cto/20261012T115122Z`. The verifier also requires suppression on every reviewer. No OAuth values belong in Proposer or committed artifacts.

The application adapter now supports the authenticated server session identity described in the updated implementation document; the earlier runtime metadata incompatibility is addressed on the feature branch. Nonsecret manifest: `~/.hermes/secrets/proposer-review-profiles.json`; regenerate within 24 hours of preflight. Existing production app containers were not rebuilt by this expansion.

The expanded live Acme worker acceptance completed 16/16 reviewers (17 attempts) with eight overlapping calls. The intentionally weak proposal remained BLOCKED and its selected draft was saved as needing review. See the implementation document for the distinction between this live one-round check and controlled multi-round/browser acceptance.
