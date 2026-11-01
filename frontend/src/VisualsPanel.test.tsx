// @vitest-environment jsdom
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { VisualsPanel } from "./VisualsPanel";
import { api, type CoverJudgement, type VisualCandidate, type VisualSlot, type VisualState } from "./api/client";

const candidate = (id: string, batch: string, over: Partial<VisualCandidate> = {}): VisualCandidate => ({
  id, status: "ready", approved: false, preview_url: `/v/${id}.png`, print_url: null, batch_id: batch, ...over,
});

const judgement = (over: Partial<CoverJudgement> = {}): CoverJudgement => ({
  status: "picked", decision: "picked", index: 1, candidate_id: "c1", reason: "Clean skyline", revised_scene: null,
  retry_number: 0, error: null, batch_id: "b1", kept_earlier_pick: false, ...over,
});

const slot = (over: Partial<VisualSlot> = {}): VisualSlot => ({
  slot: "cover", label: "Cover", kind: "wide", status: "approved", scene: "A skyline", caption: null,
  approved_candidate_id: "c1", skipped: false, picked_by: "judge", judgement: judgement(), budget: { used: 1, max: 3, left: 2 },
  candidates: [candidate("c1", "b1", { approved: true }), candidate("c2", "b1")], ...over,
});

const stateOf = (s: VisualSlot): VisualState => ({
  proposal_id: "p", include_visuals: true, standard: true, applies: true, review_in_progress: false, request: null,
  slots: [s], counts: { choose: 0, generating: 0, failed: 0 },
});

const view = (s: VisualSlot, review = false) => {
  vi.spyOn(api, "visuals").mockResolvedValue({ ...stateOf(s), review_in_progress: review });
  return render(
    <ChakraProvider>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <VisualsPanel proposalId="p" />
      </QueryClientProvider>
    </ChakraProvider>,
  );
};
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("shows the judge's pick and reason", async () => {
  view(slot());
  expect(await screen.findByText("Picked by the cover judge: Clean skyline")).toBeTruthy();
});

it("shows an owner pick", async () => {
  view(slot({ picked_by: "owner", judgement: null, budget: null }));
  expect(await screen.findByText("Picked by you")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Retry with revised scene" })).toBeNull();
});

it("shows a rejection with a retry button that confirms the image count", async () => {
  const retry = vi.spyOn(api, "retryCover").mockResolvedValue(stateOf(slot()));
  view(slot({
    status: "choose", approved_candidate_id: null, picked_by: null,
    judgement: judgement({ status: "rejected", decision: "rejected", reason: "Text in image", revised_scene: "A cleaner skyline", batch_id: "b2" }),
    candidates: [candidate("c1", "b2"), candidate("c2", "b2"), candidate("c3", "b1")],
  }));
  expect(await screen.findByText("Judge rejected all candidates: Text in image")).toBeTruthy();
  expect(screen.getByText("Revised scene: A cleaner skyline")).toBeTruthy();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Retry with revised scene" }));
  const dialog = await screen.findByRole("alertdialog");
  expect(within(dialog).getByText(/This generates 2 new images on Comfy/)).toBeTruthy();
  await user.click(within(dialog).getByRole("button", { name: "Retry with revised scene" }));
  expect(retry).toHaveBeenCalledWith("p", undefined);
});

it("disables retry when the budget is used", async () => {
  view(slot({
    status: "choose", approved_candidate_id: null, picked_by: null, budget: { used: 3, max: 3, left: 0 },
    judgement: judgement({ status: "rejected", decision: "rejected", reason: "Bad" }),
  }));
  expect(await screen.findByText("Retry budget used — no artwork")).toBeTruthy();
  expect((screen.getByRole("button", { name: "Retry with revised scene" }) as HTMLButtonElement).disabled).toBe(true);
});

it("says the earlier cover was kept", async () => {
  view(slot({ judgement: judgement({ status: "rejected", decision: "rejected", reason: "Too busy", kept_earlier_pick: true }) }));
  expect(await screen.findByText("Kept the earlier cover; the newer batch was rejected: Too busy")).toBeTruthy();
});

it("says the cover judge is deciding while a judgement is open", async () => {
  for (const status of ["pending", "running"] as const) {
    view(slot({ status: "choose", approved_candidate_id: null, picked_by: null, judgement: judgement({ status, decision: status, reason: null }) }));
    expect(await screen.findByText("The cover judge is deciding…")).toBeTruthy();
    cleanup();
  }
});

it("shows an agent pick", async () => {
  view(slot({ picked_by: "agent", judgement: null }));
  expect(await screen.findByText("Picked by the agent")).toBeTruthy();
  expect(screen.queryByText(/Picked by the cover judge/)).toBeNull();
});

it("says the earlier cover was kept when judging the newer batch failed", async () => {
  view(slot({ judgement: judgement({ status: "failed", decision: "failed", error: "gateway down", kept_earlier_pick: true }) }));
  expect(await screen.findByText("Kept the earlier cover; judging the newer batch failed: gateway down")).toBeTruthy();
  expect(screen.queryByText("Judge failed: gateway down")).toBeNull();
});

it("shows a judge failure", async () => {
  view(slot({ status: "choose", approved_candidate_id: null, picked_by: null, judgement: judgement({ status: "failed", decision: "failed", error: "gateway down" }) }));
  expect(await screen.findByText("Judge failed: gateway down")).toBeTruthy();
});

it("manual pick still works and sends the owner", async () => {
  const pick = vi.spyOn(api, "pickVisual").mockResolvedValue(stateOf(slot()));
  view(slot());
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Use this" }));
  expect(pick).toHaveBeenCalledWith("p", "cover", "c2");
});

it("every owner action from the client sends actor owner", async () => {
  const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
  vi.stubGlobal("fetch", fetchMock);
  await api.generateVisuals("p");
  await api.regenerateVisual("p", "cover", "scene");
  await api.updateVisualSlot("p", "cover", { skipped: true });
  await api.pickVisual("p", "cover", "c2");
  await api.pickVisual("p", "cover", null);
  const bodies = fetchMock.mock.calls.map((call) => String(call[1].body));
  expect(bodies).toHaveLength(5);
  for (const body of bodies) expect(body).toContain('"actor":"owner"');
  vi.unstubAllGlobals();
});

const rejectedSlot = (over: Partial<VisualSlot> = {}) => slot({
  status: "choose", approved_candidate_id: null, picked_by: null,
  judgement: judgement({ status: "rejected", decision: "rejected", reason: "Bad" }), ...over,
});
const retryButton = () => screen.getByRole("button", { name: "Retry with revised scene" }) as HTMLButtonElement;

it("disables retry while a batch is in flight", async () => {
  view(rejectedSlot({ candidates: [candidate("c1", "b1", { status: "submitted" })] }));
  await screen.findByText("Judge rejected all candidates: Bad");
  expect(retryButton().disabled).toBe(true);
});

it("disables retry while the review runs", async () => {
  view(rejectedSlot(), true);
  await screen.findByText("Judge rejected all candidates: Bad");
  expect(retryButton().disabled).toBe(true);
  expect(retryButton().title).toBe("Wait for the automatic review to finish");
});

it("hides retry after an owner pick", async () => {
  view(rejectedSlot({ picked_by: "owner", approved_candidate_id: "c1" }));
  await screen.findByText("Picked by you");
  expect(screen.queryByRole("button", { name: "Retry with revised scene" })).toBeNull();
});
