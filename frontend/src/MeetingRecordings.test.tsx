// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MeetingRecordings, recordingIsActive } from "./MeetingRecordings";
import { api, Recording } from "./api/client";

const recording = (over: Partial<Recording> = {}): Recording => ({
  id: "r", filename: "kickoff-call.m4a", title: null, size_bytes: 1024, outcome: "submitted", job_id: "job-1", attempt: 1,
  remote_status: "held", execution_state: "held", approved_attempt: null, approved_at: null, cancel_requested_at: null,
  error: null, stale: false, transcript_source_ids: [], import_state: "none", import_error: null, ...over,
});

const LOST = "The upload could not be confirmed and its file is gone; upload the recording again";

const view = () => (
  <ChakraProvider>
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MeetingRecordings proposalId="p" />
    </QueryClientProvider>
  </ChakraProvider>
);

beforeEach(() => {
  vi.spyOn(api, "conchCapabilities").mockResolvedValue({ enabled: true, ok: true, error: null, max_upload_bytes: 1_000_000, approval_required: true });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const states: Array<[string, Partial<Recording>, string]> = [
  ["uploading", { outcome: "uploading", job_id: null, execution_state: null, remote_status: null }, "Uploading"],
  ["unknown", { outcome: "unknown", job_id: null, execution_state: null, remote_status: null }, "Outcome unknown — reconciling"],
  ["held", { execution_state: "held" }, "Awaiting approval"],
  ["queued", { execution_state: "queued", remote_status: "queued" }, "Queued"],
  ["running", { execution_state: "running", remote_status: "running" }, "Processing"],
  ["cancel_requested", { execution_state: "cancel_requested", remote_status: "running" }, "Cancellation requested"],
  ["cancelled", { execution_state: "terminal", remote_status: "cancelled" }, "Cancelled"],
  ["failed", { execution_state: "terminal", remote_status: "failed" }, "Failed"],
  ["interrupted", { execution_state: "interrupted", remote_status: "failed" }, "Interrupted"],
  ["transcript imported", { execution_state: "running", remote_status: "running", import_state: "imported", transcript_source_ids: ["s1"] }, "Transcript available"],
  ["import failed", { execution_state: "terminal", remote_status: "complete", import_state: "failed", import_error: "Transcript bundle unavailable" }, "Import failed: Transcript bundle unavailable"],
  ["rejected", { outcome: "rejected", job_id: null, execution_state: null, remote_status: null, error: "file too large" }, "Rejected: file too large"],
  ["lost", { outcome: "lost", job_id: null, execution_state: null, remote_status: null, error: LOST }, `Lost: ${LOST}`],
  ["import retrying", { execution_state: "terminal", remote_status: "complete", import_state: "pending", import_error: "Conch could not be reached" }, "Import retrying: Conch could not be reached"],
];

it("lost and interrupted recordings are settled: no polling", () => {
  expect(recordingIsActive(recording({ outcome: "lost", job_id: null, execution_state: null, remote_status: null, error: LOST }))).toBe(false);
  expect(recordingIsActive(recording({ execution_state: "interrupted", remote_status: "failed" }))).toBe(false);
  expect(recordingIsActive(recording({ outcome: "unknown", job_id: null, execution_state: null }))).toBe(true);
});

for (const [name, over, label] of states) {
  it(`renders each state label: ${name}`, async () => {
    vi.spyOn(api, "listRecordings").mockResolvedValue([recording(over)]);
    render(view());
    expect(await screen.findByText(label)).toBeTruthy();
  });
}

it("start asks for confirmation and sends the observed attempt", async () => {
  vi.spyOn(api, "listRecordings").mockResolvedValue([recording({ attempt: 2 })]);
  const start = vi.spyOn(api, "startRecording").mockResolvedValue(recording({ attempt: 2, execution_state: "queued" }));
  render(view());
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Start transcription" }));
  let dialog = await screen.findByRole("alertdialog");
  expect(within(dialog).getByText("Start transcription of kickoff-call.m4a (attempt 2)? This runs GPU processing on the Conch server.")).toBeTruthy();
  await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(start).not.toHaveBeenCalled();

  await user.click(screen.getByRole("button", { name: "Start transcription" }));
  dialog = await screen.findByRole("alertdialog");
  await user.click(within(dialog).getByRole("button", { name: "Start transcription" }));
  await waitFor(() => expect(start).toHaveBeenCalledTimes(1));
  expect(start).toHaveBeenCalledWith("p", "r", 2);
});

it("upload never starts", async () => {
  const list = vi.spyOn(api, "listRecordings").mockResolvedValue([]);
  const upload = vi.spyOn(api, "uploadRecording").mockResolvedValue(recording());
  const start = vi.spyOn(api, "startRecording");
  render(view());
  const user = userEvent.setup();
  const file = new File(["audio"], "kickoff-call.m4a", { type: "audio/mp4" });
  await user.upload(await screen.findByLabelText("Recording file"), file);
  await user.type(screen.getByLabelText("Title"), "Kickoff");
  list.mockResolvedValue([recording()]);
  await user.click(screen.getByRole("button", { name: "Upload recording" }));
  await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
  expect(upload.mock.calls[0][0]).toBe("p");
  expect(upload.mock.calls[0][1]).toBe(file);
  expect(upload.mock.calls[0][2]).toMatchObject({ title: "Kickoff" });
  expect(await screen.findByText("Awaiting approval")).toBeTruthy();
  expect(start).not.toHaveBeenCalled();
  expect(screen.queryByRole("alertdialog")).toBeNull();
});

it("import failure shows refresh, not rerun", async () => {
  const list = vi.spyOn(api, "listRecordings").mockResolvedValue([
    recording({ execution_state: "terminal", remote_status: "complete", import_state: "failed", import_error: "Transcript bundle unavailable" }),
  ]);
  const start = vi.spyOn(api, "startRecording");
  const retry = vi.spyOn(api, "retryRecording");
  render(view());
  const user = userEvent.setup();
  expect(await screen.findByText("Import failed: Transcript bundle unavailable")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /start transcription|retry|re-?run/i })).toBeNull();
  expect(document.body.textContent ?? "").not.toMatch(/re-?run|transcribe again|retry transcription/i);
  const calls = list.mock.calls.length;
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(list.mock.calls.length).toBeGreaterThan(calls));
  expect(start).not.toHaveBeenCalled();
  expect(retry).not.toHaveBeenCalled();
});

it("hides the panel when Conch is disabled and shows the error when unreachable", async () => {
  vi.spyOn(api, "listRecordings").mockResolvedValue([]);
  const caps = vi.spyOn(api, "conchCapabilities").mockResolvedValue({ enabled: false, ok: false, error: null });
  const first = render(view());
  await waitFor(() => expect(caps).toHaveBeenCalled());
  expect(screen.queryByText("Meeting Recordings")).toBeNull();
  first.unmount();
  caps.mockResolvedValue({ enabled: true, ok: false, error: "Conch is unreachable" });
  render(view());
  expect(await screen.findByText(/Conch is unreachable/)).toBeTruthy();
  expect(screen.queryByLabelText("Recording file")).toBeNull();
});

it("a transcript imported while polling refreshes sources, the preview and the proposal", async () => {
  const list = vi.spyOn(api, "listRecordings").mockResolvedValue([recording({ execution_state: "running", remote_status: "running" })]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <ChakraProvider>
      <QueryClientProvider client={client}>
        <MeetingRecordings proposalId="p" />
      </QueryClientProvider>
    </ChakraProvider>,
  );
  expect(await screen.findByText("Processing")).toBeTruthy();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  list.mockResolvedValue([recording({ execution_state: "terminal", remote_status: "complete", import_state: "imported", transcript_source_ids: ["s1"] })]);
  await client.refetchQueries({ queryKey: ["recordings", "p"] });
  expect(await screen.findByText("Transcript available")).toBeTruthy();
  await waitFor(() => {
    const keys = invalidate.mock.calls.map(([filters]) => JSON.stringify(filters?.queryKey));
    for (const key of [["sources", "p"], ["definition", "p"], ["proposal", "p"]]) expect(keys).toContain(JSON.stringify(key));
  });
});
