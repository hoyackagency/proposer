// frontend/src/EngineRuns.tsx
import { Badge, Box, Button, FormControl, FormHelperText, HStack, Stack, Switch, Table, Tbody, Td, Text, Textarea, Th, Thead, Tr, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api, errorDetail, reviewInProgress, type AgentRun } from "./api/client";
import { valueLabel } from "./labels";
import { EngineCalculations } from "./EngineCalculations";
import { EngineChecks } from "./EngineChecks";
import { EngineCoverage } from "./EngineCoverage";
import { EngineScenarios } from "./EngineScenarios";
import { StoryPointPricing } from "./StoryPointPricing";

// True when an adopted offer prices the draft and is current: the pricing text and its regeneration are then locked.
export function useEnginePriced(proposalId: string): boolean {
  const status = useQuery({ queryKey: ["engine-offer", proposalId], queryFn: () => api.engineOfferStatus(proposalId) });
  return Boolean(status.data?.offer && status.data.applies && !status.data.stale_reason);
}

export const ENGINE_PRICING_NOTE = "Pricing comes from the engine offer";

const STATUS_COLOR: Record<string, string> = { complete: "green", gate_failed: "red", needs_review: "orange" };

export function EngineRuns({ proposalId, offer, template = "default", milestoneScope, onSaved, onOfferChanged }: {
  proposalId: string;
  offer?: { run_id: string; row_id: string } | null;
  template?: "default" | "gov";
  milestoneScope?: Record<string, string>;
  onSaved?: (run: AgentRun) => void;
  // Adopting a run or choosing/clearing an offer changes the rendered pricing: the parent reloads its preview.
  onOfferChanged?: () => void;
}) {
  const toast = useToast();
  const queryClient = useQueryClient();
  const [showInternal, setShowInternal] = useState(false);
  const [showCalc, setShowCalc] = useState(false);
  // An unselectable priced row needs an owner exception: the row waiting for its reason, and the reason typed so far.
  const [exceptionRow, setExceptionRow] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const runs = useQuery({ queryKey: ["engine-runs", proposalId], queryFn: () => api.engineRuns(proposalId) });
  const adopted = runs.data?.find((run) => run.adopted);
  const detail = useQuery({
    queryKey: ["engine-run", proposalId, adopted?.id],
    queryFn: () => api.engineRun(proposalId, adopted!.id),
    enabled: Boolean(adopted),
  });
  // The run whose panels are shown: the one picked with View, else the adopted run, else the newest.
  const [pickedId, setPickedId] = useState<string | null>(null);
  const newest = runs.data?.length ? runs.data.reduce((a, b) => (b.created_at > a.created_at ? b : a)) : undefined;
  const viewed = runs.data?.find((run) => run.id === pickedId) ?? adopted ?? newest;
  const viewedDetail = useQuery({
    queryKey: ["engine-run", proposalId, viewed?.id],
    queryFn: () => api.engineRun(proposalId, viewed!.id),
    enabled: Boolean(viewed),
  });
  const status = useQuery({ queryKey: ["engine-offer", proposalId], queryFn: () => api.engineOfferStatus(proposalId) });
  // An edit or an offer change during the automatic review cancels its master revision (the packet hash
  // includes the bound pricing), so saving, adopting and choosing or clearing the offer wait for it.
  const review = useQuery({
    queryKey: ["engine-review-flag", proposalId],
    queryFn: () => api.automaticReview(proposalId),
    refetchInterval: (q) => (reviewInProgress(q.state.data) ? 3000 : false),
  });
  const reviewRunning = reviewInProgress(review.data);
  const reviewTitle = reviewRunning ? "Wait for the automatic review to finish" : undefined;
  const [scope, setScope] = useState<Record<string, string>>({});
  const scopeKey = JSON.stringify(milestoneScope ?? {});
  useEffect(() => setScope(milestoneScope ?? {}), [scopeKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const saveScope = useMutation({
    mutationFn: () => {
      const milestone_scope = Object.fromEntries(Object.entries(scope).filter(([, text]) => text.trim()));
      return api.updateProposalDraft(proposalId, template === "gov" ? { template_key: "gov", milestone_scope } : { milestone_scope });
    },
    onSuccess: (run) => {
      queryClient.invalidateQueries({ queryKey: ["proposal-writer-run", proposalId] });
      onSaved?.(run);
      toast({ status: "success", title: "Milestone descriptions saved" });
    },
    onError: (error) => toast({ status: "error", title: "Save failed", description: errorDetail(error) }),
  });
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["engine-offer", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["engine-runs", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["engine-run", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["proposal", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["engine-review-flag", proposalId] });
    onOfferChanged?.();
  };
  const adopt = useMutation({
    mutationFn: (runId: string) => api.adoptEngineRun(proposalId, runId),
    onSuccess: refresh,
    onError: (error) => toast({ status: "error", title: "Adopt failed", description: errorDetail(error) }),
  });
  const choose = useMutation({
    mutationFn: ({ rowId, exceptionReason }: { rowId: string; exceptionReason?: string }) =>
      exceptionReason === undefined ? api.setEngineOffer(proposalId, adopted!.id, rowId) : api.setEngineOffer(proposalId, adopted!.id, rowId, exceptionReason),
    onSuccess: () => { setExceptionRow(null); setReason(""); refresh(); },
    onError: (error) => toast({ status: "error", title: "Offer failed", description: errorDetail(error) }),
  });
  const clear = useMutation({
    mutationFn: () => api.clearEngineOffer(proposalId),
    onSuccess: refresh,
    onError: (error) => toast({ status: "error", title: "Clear failed", description: errorDetail(error) }),
  });
  if (!runs.data?.length) return null;
  const client = detail.data?.outputs.client;
  const internalRows = new Map((detail.data?.outputs.internal?.rows ?? []).map((row) => [String(row.row_id), row]));
  return (
    <Box borderWidth="1px" borderRadius="md" p={4}>
      <Text fontWeight="700" mb={2}>Engine runs</Text>
      <Stack spacing={2} mb={4}>
        {runs.data.map((run) => (
          <HStack key={run.id} spacing={3}>
            <Badge colorScheme={STATUS_COLOR[run.status] ?? "gray"}>{valueLabel(run.status)}</Badge>
            <Text fontSize="sm">{new Date(run.created_at).toLocaleString()}</Text>
            <Text fontSize="sm">P70 {run.p70_hours ?? "—"} h</Text>
            {run.adopted ? <Badge colorScheme="blue">Adopted</Badge>
              : run.scenario_only
                ? <Badge colorScheme="orange">Scenario only</Badge>
                : run.status === "complete" && !(viewed?.id === run.id && viewedDetail.data?.id !== run.id) && (
                  <Button size="xs" onClick={() => adopt.mutate(run.id)} isLoading={adopt.isPending} isDisabled={reviewRunning}
                    title={reviewTitle}>Adopt</Button>
                )}
            {viewed?.id === run.id
              ? <Badge variant="outline">Viewing</Badge>
              : <Button size="xs" variant="outline" onClick={() => setPickedId(run.id)}>View</Button>}
            {run.reason && <Text fontSize="sm" color="gray.600">{run.reason}</Text>}
          </HStack>
        ))}
      </Stack>
      {status.data?.stale_reason && (
        <Box borderWidth="1px" borderColor="orange.300" bg="orange.50" borderRadius="md" p={3} mb={4}>
          <Text fontSize="sm" color="orange.800">
            Engine offer is stale: {status.data.stale_reason}. Re-run the engines and choose the offer again before exporting.
          </Text>
        </Box>
      )}
      {status.data?.draft_run_mismatch && !status.data.stale_reason && (
        <Box borderWidth="1px" borderColor="gray.300" bg="gray.50" borderRadius="md" p={3} mb={4}>
          <Text fontSize="sm" color="gray.700">
            The draft narrative was written for an earlier engine run. Regenerate the draft, or check its weeks and dates, before exporting.
          </Text>
        </Box>
      )}
      {status.data?.offer && !status.data.stale_reason && status.data.milestones.length > 0 && (
        <Stack spacing={2} mb={4}>
          <Text fontWeight="600" fontSize="sm">Milestone descriptions</Text>
          {status.data.milestones.map((m) => (
            <Box key={m.id}>
              <Text fontSize="xs" color="gray.600">{m.id}{m.label ? ` — ${m.label}` : ""}: {m.titles.join(", ")}</Text>
              {m.note && <Text fontSize="xs" color="gray.500">{m.note}</Text>}
              <Textarea size="sm" rows={2} value={scope[m.id] ?? ""} placeholder={m.titles.join("; ")}
                onChange={(e) => setScope({ ...scope, [m.id]: e.target.value })} />
            </Box>
          ))}
          <Box><Button size="sm" onClick={() => saveScope.mutate()} isLoading={saveScope.isPending} isDisabled={reviewRunning}
            title={reviewTitle}>Save descriptions</Button></Box>
        </Stack>
      )}
      {viewed && (
        <Box mb={4}>
          <Text fontSize="sm" mb={1}>Viewing the run from {new Date(viewed.created_at).toLocaleString()} ({viewed.status})</Text>
          <Button size="xs" variant="outline" onClick={() => setShowCalc(!showCalc)}>{showCalc ? "Hide calculations" : "Calculations"}</Button>
          {showCalc && <EngineCalculations key={viewed.id} proposalId={proposalId} runId={viewed.id} />}
          {viewedDetail.data && viewedDetail.data.id === viewed.id && (
            <>
              <EngineCoverage key={`coverage-${viewed.id}`} run={viewedDetail.data} />
              <EngineChecks key={`checks-${viewed.id}`} proposalId={proposalId} run={viewedDetail.data} />
              <EngineScenarios key={`scenarios-${viewed.id}`} proposalId={proposalId} run={viewedDetail.data} onViewRun={setPickedId} />
              {viewedDetail.data.outputs.client?.bidding_methodology && (
                <HStack mt={3}>
                  <Text fontSize="sm" fontWeight="600">Methodology</Text>
                  <Badge colorScheme="purple">{viewedDetail.data.outputs.client.bidding_methodology === "story_points" ? "Story points" : viewedDetail.data.outputs.client.bidding_methodology}</Badge>
                </HStack>
              )}
              <Box mt={4}>
                <StoryPointPricing
                  blocks={viewedDetail.data.outputs.client?.delivery_blocks}
                  capHours={viewedDetail.data.inputs?.delivery_block_cap_hours}
                />
              </Box>
            </>
          )}
        </Box>
      )}
      {status.data?.offer && status.data.exception && (
        <Text fontSize="sm" color="orange.800" mb={3}>
          Offered with exception: {typeof status.data.exception === "string" ? status.data.exception : String(status.data.exception.reason ?? "")}
        </Text>
      )}
      {client && (
        <Stack spacing={3}>
          {offer && (
            <Box><Button size="xs" variant="outline" onClick={() => clear.mutate()} isLoading={clear.isPending}
              isDisabled={reviewRunning} title={reviewTitle}>Clear offer</Button></Box>
          )}
          <HStack spacing={4}>
            {Object.entries(client.hours).map(([p, h]) => <Text key={p} fontSize="sm"><b>{p}</b> {h} h</Text>)}
            <HStack><Text fontSize="sm">Internal</Text><Switch size="sm" isChecked={showInternal} onChange={(e) => setShowInternal(e.target.checked)} /></HStack>
          </HStack>
          <Table size="sm">
            <Thead><Tr><Th>Offer</Th><Th>Row</Th><Th isNumeric>Unit</Th><Th isNumeric>Fee</Th><Th isNumeric>Weeks</Th><Th>End</Th><Th>Notes</Th>{showInternal && <Th>Internal</Th>}</Tr></Thead>
            <Tbody>
              {client.menu.map((row) => (
                <Tr key={row.row_id}>
                  <Td>
                    {row.priced && (
                      <input type="radio" name={`offer-${proposalId}`} checked={offer?.run_id === adopted?.id && offer?.row_id === row.row_id}
                        disabled={reviewRunning} title={reviewTitle}
                        onChange={() => {
                          if (row.selectable) { setExceptionRow(null); choose.mutate({ rowId: row.row_id }); }
                          else { setExceptionRow(row.row_id); setReason(""); }
                        }} />
                    )}
                  </Td>
                  <Td>{row.row_id}</Td>
                  <Td isNumeric>{row.unit ? `$${row.unit}` : "—"}</Td>
                  <Td isNumeric>{row.fee ? `$${Number(row.fee).toLocaleString(undefined, { minimumFractionDigits: 2 })}` : "—"}</Td>
                  <Td isNumeric>{row.weeks ?? "—"}</Td>
                  <Td>{row.end_date ?? "—"}</Td>
                  <Td>
                    <HStack spacing={1}>
                      {row.recommended && <Badge colorScheme="green">Recommended</Badge>}
                      {row.meets_target && <Badge>Meets target</Badge>}
                      {!row.selectable && <Badge colorScheme="orange">{row.priced ? "Owner review" : "Not available"}</Badge>}
                    </HStack>
                  </Td>
                  {showInternal && <Td><Text fontSize="xs" fontFamily="mono">{JSON.stringify(internalRows.get(row.row_id) ?? {})}</Text></Td>}
                </Tr>
              ))}
            </Tbody>
          </Table>
          {exceptionRow && (
            <Box borderWidth="1px" borderColor="orange.300" bg="orange.50" borderRadius="md" p={3}>
              <FormControl isRequired>
                <Text fontSize="sm" mb={1}>Row {exceptionRow} needs owner review. Record why it is being offered.</Text>
                <Textarea size="sm" rows={2} maxLength={1000} aria-label="Exception reason" value={reason}
                  onChange={(e) => setReason(e.target.value)} />
                <FormHelperText>Required, up to 1000 characters.</FormHelperText>
              </FormControl>
              <HStack mt={2}>
                <Button size="sm" colorScheme="orange" isDisabled={!reason.trim() || reviewRunning} isLoading={choose.isPending}
                  onClick={() => choose.mutate({ rowId: exceptionRow, exceptionReason: reason.trim() })}>Offer with exception</Button>
                <Button size="sm" variant="ghost" onClick={() => { setExceptionRow(null); setReason(""); }}>Cancel</Button>
              </HStack>
            </Box>
          )}
        </Stack>
      )}
    </Box>
  );
}
