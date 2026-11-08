// frontend/src/EngineChecks.tsx
import { Badge, Box, Button, FormControl, HStack, Select, Stack, Text, Textarea } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, errorDetail, type EngineCheck, type EngineFinding, type EngineRun, type ReconcileAction } from "./api/client";

const FINDING_COLOR: Record<EngineFinding["severity"], string> = { block: "red", warn: "orange", info: "gray" };
const STATE_COLOR: Record<EngineCheck["state"], string> = { within_threshold: "green", reconciled: "blue", divergent_unreconciled: "orange" };
const ACTIONS: Array<{ value: ReconcileAction; label: string }> = [
  { value: "accept_primary", label: "Keep the primary estimate" },
  { value: "revise_primary", label: "Revise the primary estimate" },
  { value: "accept_check_conditional", label: "Accept the check, conditionally" },
];
const STATE_LABEL: Record<EngineCheck["state"], string> = {
  within_threshold: "Within threshold", divergent_unreconciled: "Divergence not reconciled", reconciled: "Reconciled",
};
const INDEPENDENCE_LABEL: Record<EngineCheck["independence"], string> = {
  independent: "Independent", dependent: "Shares inputs with the estimate",
};
const actionLabel = (a: string) => ACTIONS.find((x) => x.value === a)?.label ?? a;

function ReconcileForm({ proposalId, runId, check }: { proposalId: string; runId: string; check: EngineCheck }) {
  const queryClient = useQueryClient();
  const [explanation, setExplanation] = useState("");
  const [action, setAction] = useState<ReconcileAction>("accept_primary");
  const reconcile = useMutation({
    mutationFn: () => api.reconcileEngineCheck(proposalId, check.id, { explanation: explanation.trim(), action }),
    onSuccess: () => {
      setExplanation("");
      queryClient.invalidateQueries({ queryKey: ["engine-checks", proposalId, runId] });
      queryClient.invalidateQueries({ queryKey: ["engine-findings", proposalId, runId] });
    },
  });
  return (
    <FormControl mt={2}>
      <Stack spacing={2}>
        <Textarea size="sm" rows={2} aria-label="Reconciliation explanation" value={explanation} onChange={(e) => setExplanation(e.target.value)} />
        <Select size="sm" aria-label="Reconciliation action" value={action} onChange={(e) => setAction(e.target.value as ReconcileAction)}>
          {ACTIONS.map((a) => <option key={a.value} value={a.value}>{a.label}</option>)}
        </Select>
        <HStack>
          <Button size="sm" onClick={() => reconcile.mutate()} isLoading={reconcile.isPending} isDisabled={!explanation.trim()}>Reconcile</Button>
          {reconcile.error && <Text fontSize="sm" color="red.600">{errorDetail(reconcile.error)}</Text>}
        </HStack>
      </Stack>
    </FormControl>
  );
}

export function EngineChecks({ proposalId, run }: { proposalId: string; run: EngineRun }) {
  const runId = run.id;
  const checks = useQuery({ queryKey: ["engine-checks", proposalId, runId], queryFn: () => api.listEngineChecks(proposalId, runId) });
  const findings = useQuery({ queryKey: ["engine-findings", proposalId, runId], queryFn: () => api.getEngineRunFindings(proposalId, runId) });
  const diagnostic = run.outputs.internal?.correlated_diagnostic;
  return (
    <Stack spacing={3} mt={3} data-testid="engine-checks">
      {diagnostic && (
        <Box borderWidth="1px" borderRadius="md" p={2}>
          <Text fontWeight="600" fontSize="sm">Correlated diagnostic: not independent</Text>
          <Text fontSize="xs" color="gray.600">{diagnostic.note}</Text>
          <Text fontSize="sm">
            Mean {diagnostic.mean} h, sigma {diagnostic.sigma} h
            {Object.entries(diagnostic.percentiles).map(([p, h]) => `, ${p} ${h} h`).join("")}
          </Text>
        </Box>
      )}
      <Box>
        <Text fontWeight="600" fontSize="sm" mb={1}>Independent checks</Text>
        {checks.error && <Text fontSize="sm" color="red.600">{errorDetail(checks.error)}</Text>}
        {checks.data?.length === 0 && <Text fontSize="sm">No independent checks recorded.</Text>}
        <Stack spacing={2}>
          {checks.data?.map((check) => (
            <Box key={check.id} borderWidth="1px" borderRadius="md" p={2} data-testid="engine-check">
              <HStack spacing={2} wrap="wrap">
                <Text fontSize="sm"><b>{check.method}</b> by {check.author}</Text>
                <Badge colorScheme={check.independence === "independent" ? "green" : "orange"}>{INDEPENDENCE_LABEL[check.independence] ?? check.independence}</Badge>
                <Badge colorScheme={STATE_COLOR[check.state] ?? "gray"}>{STATE_LABEL[check.state] ?? check.state}</Badge>
                <Text fontSize="sm">divergence {check.divergence} (threshold {check.threshold})</Text>
              </HStack>
              <Text fontSize="xs" color="gray.600">Check {check.total_hours} h against primary P50 {check.primary_p50_hours} h</Text>
              {check.latest_reconciliation && (
                <Text fontSize="xs" color="gray.600">Reconciled ({actionLabel(check.latest_reconciliation.action)}): {check.latest_reconciliation.explanation}</Text>
              )}
              {check.state === "divergent_unreconciled" && <ReconcileForm proposalId={proposalId} runId={runId} check={check} />}
            </Box>
          ))}
        </Stack>
      </Box>
      <Box>
        <Text fontWeight="600" fontSize="sm" mb={1}>Findings</Text>
        {findings.error && <Text fontSize="sm" color="red.600">{errorDetail(findings.error)}</Text>}
        {findings.data?.findings.length === 0 && <Text fontSize="sm">No findings.</Text>}
        {findings.data?.findings.map((f, i) => (
          <Box key={`${f.code}-${i}`} data-testid={`finding-${f.severity}`} borderLeftWidth="3px" borderColor={`${FINDING_COLOR[f.severity]}.400`} pl={2} mb={1}>
            <Text fontSize="sm" color={`${FINDING_COLOR[f.severity]}.700`}><b>{f.code}</b> {f.message}</Text>
          </Box>
        ))}
      </Box>
    </Stack>
  );
}
