// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { GIVE_UP_MS, ModelsReview, POLL_MS } from "./ModelsReview";
import { api, HttpError, ModelBindingRow, ModelBindings, ModelRotationStatus } from "./api/client";

const ASTRA = { model: "gpt-6-astra", provider: "openai-codex", base_url: "https://chatgpt.com/backend-api/codex", reasoning_effort: "max" };
const row: ModelBindingRow = {
  name: "layout-editor", section: "writing", job: "Layout", role: "layout", lens: null, family: null,
  declared: ASTRA, override: null, effective: ASTRA, manifest_model: "gpt-6-astra", manifest_reasoning_effort: "max",
};
const BINDINGS: ModelBindings = { profiles: [row], override_names: [], apply_command: "" };

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.spyOn(api, "modelBindings").mockResolvedValue(BINDINGS);
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

async function rotate() {
  render(<ChakraProvider><QueryClientProvider client={new QueryClient()}><ModelsReview /></QueryClientProvider></ChakraProvider>);
  const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
  await user.click(await screen.findByLabelText("Select Layout"));
  await waitFor(() => expect((screen.getByLabelText("Model") as HTMLInputElement).value).toBe("gpt-6-astra"));
  await user.clear(screen.getByLabelText("Model"));
  await user.type(screen.getByLabelText("Model"), "gpt-5.6-sol");
  await user.click(screen.getByRole("button", { name: "Rotate selected" }));
}

const tick = () => act(() => vi.advanceTimersByTimeAsync(POLL_MS));
const progress = () => within(screen.getByRole("status", { name: "Rotation progress" }));

it("submits, then polls every two seconds through queued and running to done", async () => {
  const submit = vi.spyOn(api, "rotateModels").mockResolvedValue({ id: "req-1", warnings: [] });
  const answers: ModelRotationStatus[] = [
    { state: "queued" },
    { state: "running" },
    { state: "done", ok: true, status: 200, message: "Rotated layout-editor. The gateway restarted." },
  ];
  const poll = vi.spyOn(api, "modelRotationStatus").mockImplementation(async () => answers.shift() ?? { state: "running" });

  await rotate();
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
  expect(submit.mock.calls[0][0]).toMatchObject({ profiles: ["layout-editor"], model: "gpt-5.6-sol", provider: "openai-codex" });
  expect(await screen.findByText(/Rotation queued/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Rotate selected" }).hasAttribute("disabled")).toBe(true);

  await tick();
  expect(await screen.findByText(/Rotation running/)).toBeTruthy();
  await tick();
  expect(await screen.findByText(/Rotation done/)).toBeTruthy();
  expect(progress().getByText("Rotated layout-editor. The gateway restarted.")).toBeTruthy();
  expect(poll).toHaveBeenCalledTimes(3);
  expect(poll).toHaveBeenCalledWith("req-1");

  await tick();
  expect(poll).toHaveBeenCalledTimes(3);
  await waitFor(() => expect(api.modelBindings).toHaveBeenCalledTimes(2));
});

it("shows a refusal from the host as failed with its message", async () => {
  vi.spyOn(api, "rotateModels").mockResolvedValue({ id: "req-2", warnings: [] });
  vi.spyOn(api, "modelRotationStatus").mockResolvedValue({
    state: "done", ok: false, status: 422, message: "Credentials are not saved for openai-codex.",
  });
  await rotate();
  expect(await screen.findByText(/Rotation failed/)).toBeTruthy();
  expect(progress().getByText("Credentials are not saved for openai-codex.")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Rotate selected" }).hasAttribute("disabled")).toBe(false);
});

it("shows the API's refusal when the rotation is not queued", async () => {
  vi.spyOn(api, "rotateModels").mockRejectedValue(new HttpError(409, JSON.stringify({ detail: "a rotation is already pending" })));
  const poll = vi.spyOn(api, "modelRotationStatus");
  await rotate();
  expect(await screen.findByText(/Rotation failed/)).toBeTruthy();
  expect(progress().getByText("a rotation is already pending")).toBeTruthy();
  expect(poll).not.toHaveBeenCalled();
});

it("gives up after thirty minutes and names the watcher to check", async () => {
  vi.spyOn(api, "rotateModels").mockResolvedValue({ id: "req-3", warnings: [] });
  const poll = vi.spyOn(api, "modelRotationStatus").mockResolvedValue({ state: "queued" });
  await rotate();
  expect(await screen.findByText(/Rotation queued/)).toBeTruthy();

  await act(() => vi.advanceTimersByTimeAsync(GIVE_UP_MS + POLL_MS));

  expect(await screen.findByText(/The Hermes host has not answered\. Check/)).toBeTruthy();
  expect(screen.getByText("systemctl --user status proposer-model-rotation.path")).toBeTruthy();
  const calls = poll.mock.calls.length;
  expect(calls).toBeGreaterThan(500);
  await tick();
  expect(poll.mock.calls.length).toBe(calls);
});

it("shows the API's warnings when a rotation is queued", async () => {
  vi.spyOn(api, "rotateModels").mockResolvedValue({
    id: "req-4", warnings: ["the review panel would use fewer than four distinct models"],
  });
  vi.spyOn(api, "modelRotationStatus").mockResolvedValue({ state: "queued" });
  await rotate();
  expect(await screen.findByText("the review panel would use fewer than four distinct models")).toBeTruthy();
});

it("refreshes the preset badge and changes after a successful rotation", async () => {
  const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
  vi.spyOn(api, "rotateModels").mockResolvedValue({ id: "req-7", warnings: [] });
  vi.spyOn(api, "modelRotationStatus").mockResolvedValue({ state: "done", ok: true, status: 200, message: "Rotated." });
  await rotate();
  expect(await screen.findByText(/Rotation done/)).toBeTruthy();
  const keys = invalidate.mock.calls.map(([filters]) => JSON.stringify(filters?.queryKey));
  expect(keys).toContain(JSON.stringify(["model-bindings"]));
  expect(keys).toContain(JSON.stringify(["model-presets"]));
});
