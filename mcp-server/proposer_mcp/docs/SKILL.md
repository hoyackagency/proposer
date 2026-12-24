---
name: proposer-generate-proposal
description: Generate a proposal for your workspace end to end through the Proposer MCP server, from client (and a campaign or offering, if the workspace has one) to a downloaded DOCX or PDF.
---

# Generate a proposal with the Proposer MCP server

Use this when asked to write, price and export a proposal for a client. It works for any harness that can call MCP
tools over Streamable HTTP. Full connection and error notes: `/docs` (also resource `proposer://docs/usage`).

## Prerequisites

- The server is connected at `https://<tailscale-host>/mcp` with header `Authorization: Bearer <token>`.
- You have the client name or id and the discovery material (call notes, a transcript, an RFP, or in an internal workspace a recorded meeting).
- You do not have, and must not invent, the owner's rates, margins or legal details.

## Steps

1. Call `get_proposal_library` first. It lists every argument, what an omitted argument becomes, live offerings,
   campaigns, MSA templates and ready-made recipes (for example an Upwork bid). Pick a recipe or an offering key
   that matches the job; pass `offering_key` to see what an offering changes.
2. Find or create the client: `list_clients(q=<company name>)` (lists return 25 rows by default, so search by
   name rather than scanning), else `create_client` with the contact's name (the recipient; the
   greeting and cover use it). If the workspace has a campaign, pick one with `list_campaigns`; the workspace owner
   creates campaigns and offerings in the app, so write without one when there are none.
3. `create_proposal` with `client_id`, `title` (required) and any `campaign_ids`. Omit `pricing_method` to get the
   offering's method (applied by the writer), else `auto`; an omitted `msa_template` is always the app default
   `MSA-2026.md` (offerings do not set it). Set `msa_template` now (`"none"` leaves the MSA out); the automatic review reads the
   package as it stands and never runs again.
4. Supply discovery with one call: `write_proposal_from_input` with `input_text` (put the recap inside it) and,
   when needed, `adversarial_constraints`, or, in an internal workspace only, `import_meeting_to_proposal` then write (the meeting
   tools answer 403 to a client or partner workspace). It starts a background job
   and returns at once.
5. Poll `get_write_job(proposal_id, job_id)` every 30 to 60 seconds until `completed` or `failed`. On `failed`,
   report the error to the owner and stop; do not poll the review and do not resubmit until the cause is fixed. If
   `held` is set a model switch is pending: tell the owner and do not resubmit.
6. Poll `get_review_status(proposal_id)` every 30 to 60 seconds until `terminal` is true (usually 15 to 30 minutes
   after the panel starts). If it is still running about 100 minutes after it first showed running, stop and report.
7. `get_latest_draft` returns the finalized draft. Read `owner_needed` (findings that need a human decision or
   evidence) and `authored_count` from the status. If `authored_count` is above 0, the writer added new sentences:
   have the owner read them before sending (`get_review_report` lists them under "New wording to check before
   sending"). The verdict and score are informational and never block anything.
8. Cover art is not started by the write or the review. When the proposal should carry it (`include_visuals` is on
   for new proposals), call `generate_visuals` once the review is terminal, then poll `get_visuals` every 30 to 60
   seconds until the cover slot's `status` is `approved` (the vision judge picks a candidate, usually within a few
   minutes) or it reports an error. Export only after that, or the document goes out without art. A 409 that
   says "We can't make pictures right now" means wait about ten minutes; do not retry in a loop.
9. `generate_document` with `format` docx, pdf or markdown. A 409 usually means the review is still running: wait and
   retry. Its text says so when the cover picture is not ready instead: wait, or pass `without_cover`.
   A blocked export lists its findings: fix the draft and retry (`check_document` dry-runs the check).
10. `get_document_download_url`, then fetch the file with the same bearer header. Hand the file and the open
   `owner_needed` items to the owner.

## Production rules

- `target_budget` means the client's stated budget and makes the writer say "your stated budget". Pass it only when
  the client really gave one; otherwise omit it and the price comes from the owner's rate times hours.
- Choose `msa_template` before step 4, not after.
- One write per proposal. A second write while one runs returns 409; wait instead of retrying.
- Do not call `update_draft`, `update_gov_draft` or `regenerate_section` while the review is running: the edit
  becomes the latest draft and the review stops without its master revision. After it is terminal, edits are fine and
  start no new review.
- Name the roles correctly: the recipient is the client (the person or company being proposed to); the vendor is
  your workspace's company (its name in the company profile). Do not swap them in the input text or the constraints.
- A quarantined reviewer seat lowers `valid_reviews`. If `valid_reviews` is 0 the draft stays final and unrevised;
  tell the owner, who can start the review again in the Proposer UI.
- Never state, estimate or promise internal numbers (cost, margin, markup, unit cost). Quote only figures the
  tools return as client figures.
- Do not approve AI applicability, create owner exceptions or record owner rationale yourself; only on the owner's
  explicit instruction.
- Keep the bearer token out of prompts, logs and anything you send to the client.

## More

- Polling, review and edit rules in full: the server's `instructions` string, returned by `initialize`.
- `/docs` usage guide and tool index, `/docs/library` options library, `/docs/skill` this file (bearer header needed).
- MCP resources: `proposer://docs/usage`, `proposer://docs/skill`, `proposer://library`.
