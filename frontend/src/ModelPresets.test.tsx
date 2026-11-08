// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ModelPresets } from "./ModelPresets";
import { GIVE_UP_MS, POLL_MS } from "./ModelsReview";
import { api, HttpError, ModelBindings, ModelPresets as Presets, ModelRotationStatus } from "./api/client";

const ASTRA = { model: "gpt-6-astra", provider: "openai-codex", base_url: "u", reasoning_effort: "max" };
const LOW = { model: "gpt-5.6-sol", provider: "openai-codex", base_url: "u", reasoning_effort: "medium" };
const BINDINGS: ModelBindings = {
  profiles: [
    { name: "layout-editor", section: "writing", job: "Layout", role: "layout", lens: null, family: null, declared: ASTRA, override: null, effective: ASTRA, manifest_model: null, manifest_reasoning_effort: null },
  ],
  override_names: [],
  apply_command: "",
};
const PRESETS = (active: string | null, closest = "standard"): Presets => ({
  presets: [
    { name: "standard", label: "Standard", description: "Best models.", changes: [] },
    { name: "low-cost", label: "Low-cost bidding", description: "Cheaper.", changes: [{ profile: "layout-editor", from: ASTRA, to: LOW }] },
  ],
  active,
  closest,
});

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.spyOn(api, "modelBindings").mockResolvedValue(BINDINGS);
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

function mount() {
  render(<ChakraProvider><QueryClientProvider client={new QueryClient()}><ModelPresets /></QueryClientProvider></ChakraProvider>);
  return userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
}
const tick = () => act(() => vi.advanceTimersByTimeAsync(POLL_MS));

it("shows active preset badge", async () => {
  vi.spyOn(api, "modelPresets").mockResolvedValue(PRESETS("standard"));
  mount();
  expect(await screen.findByText("Standard", { selector: "[data-testid=active-preset]" })).toBeTruthy();
});

it("shows custom with closest", async () => {
  vi.spyOn(api, "modelPresets").mockResolvedValue(PRESETS(null, "low-cost"));
  mount();
  expect(await screen.findByText("Custom (closest: Low-cost bidding)")).toBeTruthy();
});

it("lists changes for the selected preset", async () => {
  vi.spyOn(api, "modelPresets").mockResolvedValue(PRESETS("standard"));
  const user = mount();
  await screen.findByLabelText("Preset");
  expect(screen.getByText("No changes")).toBeTruthy();
  await user.selectOptions(screen.getByLabelText("Preset"), "low-cost");
  expect(await screen.findByText("Layout")).toBeTruthy();
  expect(screen.getByText("gpt-6-astra · max")).toBeTruthy();
  expect(screen.getByText("gpt-5.6-sol · medium")).toBeTruthy();
});

it("apply polls until done and shows message", async () => {
  vi.spyOn(api, "modelPresets").mockResolvedValue(PRESETS("standard"));
  const apply = vi.spyOn(api, "applyPreset").mockResolvedValue({ id: "req-9" });
  const answers: ModelRotationStatus[] = [
    { state: "queued" },
    { state: "running" },
    { state: "done", ok: true, status: 200, message: "Applied low-cost." },
  ];
  vi.spyOn(api, "modelRotationStatus").mockImplementation(async () => answers.shift() ?? { state: "running" });
  const user = mount();
  await user.selectOptions(await screen.findByLabelText("Preset"), "low-cost");
  await user.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(apply).toHaveBeenCalledWith("low-cost"));
  expect(await screen.findByText(/Preset queued/)).toBeTruthy();
  await tick();
  expect(await screen.findByText(/Preset running/)).toBeTruthy();
  await tick();
  expect(await screen.findByText(/Preset done/)).toBeTruthy();
  expect(screen.getByText("Applied low-cost.")).toBeTruthy();
});

it("apply shows 409 job names", async () => {
  vi.spyOn(api, "modelPresets").mockResolvedValue(PRESETS("standard"));
  vi.spyOn(api, "applyPreset").mockRejectedValue(new HttpError(409, JSON.stringify({ detail: "Jobs running: write-proposal-7" })));
  const user = mount();
  await user.selectOptions(await screen.findByLabelText("Preset"), "low-cost");
  await user.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText("Jobs running: write-proposal-7")).toBeTruthy();
});

it("apply disabled when already active", async () => {
  vi.spyOn(api, "modelPresets").mockResolvedValue(PRESETS("standard"));
  mount();
  await screen.findByLabelText("Preset");
  expect(screen.getByRole("button", { name: "Apply" }).hasAttribute("disabled")).toBe(true);
});

it("apply shows failure message when rotation fails", async () => {
  vi.spyOn(api, "modelPresets").mockResolvedValue(PRESETS("standard"));
  vi.spyOn(api, "applyPreset").mockResolvedValue({ id: "req-10" });
  vi.spyOn(api, "modelRotationStatus").mockResolvedValue({
    state: "done", ok: false, status: 502, message: "Rotation failed and was rolled back: The gateway was not updated.",
  });
  const user = mount();
  await user.selectOptions(await screen.findByLabelText("Preset"), "low-cost");
  await user.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText(/Preset failed/)).toBeTruthy();
  expect(screen.getByText("Rotation failed and was rolled back: The gateway was not updated.")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Apply" }).hasAttribute("disabled")).toBe(false);
});

it("apply shows host-silent message after give-up", async () => {
  vi.spyOn(api, "modelPresets").mockResolvedValue(PRESETS("standard"));
  vi.spyOn(api, "applyPreset").mockResolvedValue({ id: "req-11" });
  const poll = vi.spyOn(api, "modelRotationStatus").mockResolvedValue({ state: "queued" });
  const user = mount();
  await user.selectOptions(await screen.findByLabelText("Preset"), "low-cost");
  await user.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText(/Preset queued/)).toBeTruthy();

  await act(() => vi.advanceTimersByTimeAsync(GIVE_UP_MS + POLL_MS));

  expect(await screen.findByText("The Hermes host has not answered. Check the model rotation watcher.")).toBeTruthy();
  const calls = poll.mock.calls.length;
  await tick();
  expect(poll.mock.calls.length).toBe(calls);
});
