// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ProposalSources } from "./ProposalSources";
import { AgentRun, api, HttpError, ProposalSource } from "./api/client";

const STALE = "Sources changed since the preview — review the updated preview";
const REVISION = "abcdef0123456789".padEnd(64, "0");
const JOB = "3f2a9c1e-0000-4000-8000-000000000001";

const transcript = (over: Partial<ProposalSource> = {}): ProposalSource => ({
  id: "s1", proposal_id: "p", kind: "conch_transcript", title: "Kickoff call",
  text: "[00:00:01] Alice: We need SSO.\n[00:00:09] Bob: And an audit log by March.", chars: 70, revision: REVISION,
  service_id: "conch", job_id: JOB, attempt: 2, duration_seconds: 3725, warnings: [], selected: false, position: 1,
  reviewed: false, reviewed_at: null, archived: false, supersedes_id: null, created_at: "2026-10-31T00:00:00Z", ...over,
});

const preview = { text: "## Smartform Interrogation\n\nQ: Goal?\nA: SSO", manifest: [{ smartform_sha256: "x" }], definition_hash: "h1", chars: 42 };

const view = (
  settings = () => ({ force_llm: true, research_mode: "plan" }),
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) => (
  <ChakraProvider>
    <QueryClientProvider client={client}>
      <ProposalSources proposalId="p" writerSettings={settings} />
    </QueryClientProvider>
  </ChakraProvider>
);

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("unreviewed transcript cannot be included until reviewed", async () => {
  const list = vi.spyOn(api, "listSources").mockResolvedValue([transcript()]);
  vi.spyOn(api, "previewDefinition").mockResolvedValue(preview);
  const update = vi.spyOn(api, "updateSource").mockResolvedValue(transcript({ reviewed: true }));
  render(view());
  const user = userEvent.setup();
  const include = (await screen.findByRole("checkbox", { name: "Include" })) as HTMLInputElement;
  expect(include.disabled).toBe(true);
  list.mockResolvedValue([transcript({ reviewed: true, reviewed_at: "2026-10-31T00:01:00Z" })]);
  await user.click(screen.getByRole("button", { name: "Mark reviewed" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("p", "s1", { reviewed: true }));
  await waitFor(() => expect((screen.getByRole("checkbox", { name: "Include" }) as HTMLInputElement).disabled).toBe(false));
  await user.click(screen.getByRole("checkbox", { name: "Include" }));
  await waitFor(() => expect(update).toHaveBeenCalledWith("p", "s1", { selected: true }));
});

it("warnings and provenance are visible", async () => {
  vi.spyOn(api, "listSources").mockResolvedValue([transcript({ warnings: ["low_confidence", "overlapping_speech"] })]);
  vi.spyOn(api, "previewDefinition").mockResolvedValue(preview);
  render(view());
  expect(await screen.findByText("low_confidence")).toBeTruthy();
  expect(screen.getByText("overlapping_speech")).toBeTruthy();
  expect(screen.getByText(new RegExp(`job ${JOB}`))).toBeTruthy();
  expect(screen.getByText(/attempt 2/)).toBeTruthy();
  expect(screen.getByText(/revision abcdef012345/)).toBeTruthy();
  expect(screen.getByText(/1:02:05/)).toBeTruthy();
  expect(screen.getByText(/Speakers: Alice, Bob/)).toBeTruthy();
  // The full transcript, not an excerpt.
  expect(screen.getByText(/And an audit log by March\./)).toBeTruthy();
});

it("stale preview 409 shows the message and refetches", async () => {
  vi.spyOn(api, "listSources").mockResolvedValue([]);
  const previewCall = vi.spyOn(api, "previewDefinition").mockResolvedValue(preview);
  vi.spyOn(api, "createDefinitionSnapshot").mockRejectedValue(new HttpError(409, JSON.stringify({ detail: "The sources changed since the preview" })));
  const write = vi.spyOn(api, "writeFromInput");
  render(view());
  const user = userEvent.setup();
  const generate = await screen.findByRole("button", { name: "Generate Proposal" });
  await waitFor(() => expect((generate as HTMLButtonElement).disabled).toBe(false));
  const before = previewCall.mock.calls.length;
  await user.click(generate);
  expect(await screen.findByText("Sources changed since the preview — review the updated preview")).toBeTruthy();
  await waitFor(() => expect(previewCall.mock.calls.length).toBeGreaterThan(before));
  expect(write).not.toHaveBeenCalled();
});

it("source-backed generate sends definition_snapshot_id and no input_text", async () => {
  vi.spyOn(api, "listSources").mockResolvedValue([]);
  vi.spyOn(api, "previewDefinition").mockResolvedValue(preview);
  const snapshot = vi.spyOn(api, "createDefinitionSnapshot").mockResolvedValue({ id: "snap-1", definition_hash: "h1", chars: 42 });
  const write = vi.spyOn(api, "writeFromInput").mockResolvedValue({ id: "run", status: "completed" } as AgentRun);
  render(view());
  const user = userEvent.setup();
  expect(await screen.findByText(/Q: Goal\?/)).toBeTruthy();
  const generate = screen.getByRole("button", { name: "Generate Proposal" });
  await waitFor(() => expect((generate as HTMLButtonElement).disabled).toBe(false));
  await user.click(generate);
  await waitFor(() => expect(write).toHaveBeenCalledTimes(1));
  expect(snapshot).toHaveBeenCalledWith("p", "h1");
  const [id, body] = write.mock.calls[0];
  expect(id).toBe("p");
  expect(body).toMatchObject({ definition_snapshot_id: "snap-1", force_llm: true, research_mode: "plan" });
  expect("input_text" in body).toBe(false);
});

it("generate is disabled while the preview is empty", async () => {
  vi.spyOn(api, "listSources").mockResolvedValue([]);
  vi.spyOn(api, "previewDefinition").mockResolvedValue({ text: "", manifest: [], definition_hash: "h0", chars: 0 });
  render(view());
  await screen.findByText(/0 characters/);
  expect((screen.getByRole("button", { name: "Generate Proposal" }) as HTMLButtonElement).disabled).toBe(true);
});

it("the stale-preview message clears on the next preview fetch", async () => {
  vi.spyOn(api, "listSources").mockResolvedValue([]);
  const previewCall = vi.spyOn(api, "previewDefinition").mockResolvedValue(preview);
  vi.spyOn(api, "createDefinitionSnapshot").mockRejectedValue(new HttpError(409, JSON.stringify({ detail: "stale" })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(view(undefined, client));
  const user = userEvent.setup();
  const generate = await screen.findByRole("button", { name: "Generate Proposal" });
  await waitFor(() => expect((generate as HTMLButtonElement).disabled).toBe(false));
  const before = previewCall.mock.calls.length;
  await user.click(generate);
  expect(await screen.findByText(STALE)).toBeTruthy();
  await waitFor(() => expect(previewCall.mock.calls.length).toBeGreaterThan(before));
  // The refetched preview is the one the message asks the user to review: it stays visible with it.
  await waitFor(() => expect((screen.getByRole("button", { name: "Generate Proposal" }) as HTMLButtonElement).disabled).toBe(false));
  expect(screen.getByText(STALE)).toBeTruthy();
  previewCall.mockResolvedValue({ ...preview, definition_hash: "h2" });
  await client.refetchQueries({ queryKey: ["definition", "p"] });
  await waitFor(() => expect(screen.queryByText(STALE)).toBeNull());
});

it("previous input imports as an excluded note to review first", async () => {
  vi.spyOn(api, "listSources").mockResolvedValue([]);
  vi.spyOn(api, "previewDefinition").mockResolvedValue(preview);
  const add = vi.spyOn(api, "addNoteSource").mockResolvedValue(transcript({ kind: "notes", title: "Previous input", selected: false }));
  render(
    <ChakraProvider>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <ProposalSources proposalId="p" writerSettings={() => ({})} previousInput={"## Smartform Interrogation\n\nQ: Goal?"} />
      </QueryClientProvider>
    </ChakraProvider>,
  );
  const user = userEvent.setup();
  expect(await screen.findByText(/review it before including it/)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Import previous input as a note for review" }));
  await waitFor(() => expect(add).toHaveBeenCalledWith("p", { title: "Previous input", text: "## Smartform Interrogation\n\nQ: Goal?", selected: false }));
});
