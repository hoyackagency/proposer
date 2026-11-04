// frontend/src/EngineCalculations.tsx
import { Badge, Box, Button, HStack, Stack, Text } from "@chakra-ui/react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api, errorDetail, type CalculationNode, type EngineFinding } from "./api/client";

export const TOTAL_NODE = "effort.total.P70";

const EVIDENCE_COLOR: Record<string, string> = { measured: "green", published: "blue", inferred: "orange", judgment: "purple" };
const FINDING_COLOR: Record<EngineFinding["severity"], string> = { block: "red", warn: "orange", info: "gray" };

const amount = (v: { value: string; unit: string | null }) => `${v.value}${v.unit ? ` ${v.unit}` : ""}`;

function NodeCard({ node, showInputs, onDrill }: { node: CalculationNode; showInputs: boolean; onDrill: (id: string) => void }) {
  return (
    <Stack spacing={2}>
      <HStack spacing={2}>
        <Text fontWeight="600" fontSize="sm">{node.node_id}</Text>
        <Text fontSize="sm">= {amount(node.display ?? node.output)}</Text>
        <Badge colorScheme={EVIDENCE_COLOR[node.evidence_status] ?? "gray"}>{node.evidence_status}</Badge>
        {node.use_status && <Badge variant="outline">{node.use_status}</Badge>}
        {node.calibration_status && <Badge variant="outline">{node.calibration_status}</Badge>}
      </HStack>
      {node.note && <Text fontSize="xs" color="gray.600">{node.note}</Text>}
      {showInputs && node.inputs.length > 0 && (
        <Stack spacing={1} pl={3}>
          {node.inputs.map((input) => (
            <HStack key={input.name} spacing={2}>
              <Text fontSize="sm">{input.name}</Text>
              <Text fontSize="sm">{amount(input)}</Text>
              {input.from_node && (
                <Button size="xs" variant="link" onClick={() => onDrill(input.from_node!)}>{input.from_node}</Button>
              )}
              {input.constant_id && <Text fontSize="xs" color="gray.500">constant {input.constant_id}</Text>}
              {input.assertion_id && <Text fontSize="xs" color="gray.500">assertion {input.assertion_id}</Text>}
            </HStack>
          ))}
        </Stack>
      )}
    </Stack>
  );
}

export function EngineCalculations({ proposalId, runId }: { proposalId: string; runId: string }) {
  const [path, setPath] = useState<string[]>([]); // empty: the summary; otherwise the drilled-into nodes, first is the total
  const run = useQuery({ queryKey: ["engine-run", proposalId, runId], queryFn: () => api.engineRun(proposalId, runId) });
  const baselineId = run.data?.baseline_id ?? null;
  const baseline = useQuery({
    queryKey: ["estimate-baseline", proposalId, baselineId],
    queryFn: () => api.estimateBaseline(proposalId, baselineId!),
    enabled: Boolean(baselineId),
  });
  // Findings exist only for the offered run; there is no findings endpoint for an arbitrary run.
  const offerStatus = useQuery({ queryKey: ["engine-offer", proposalId], queryFn: () => api.engineOfferStatus(proposalId) });
  const offeredHere = offerStatus.data?.offer?.run_id === runId;
  const findings = offeredHere ? offerStatus.data?.findings ?? [] : [];
  const current = path.length ? path[path.length - 1] : TOTAL_NODE;
  const calc = useQuery({
    queryKey: ["engine-calc", proposalId, runId, current],
    queryFn: () => api.engineRunCalculations(proposalId, runId, current),
  });
  const verify = useMutation({ mutationFn: () => api.verifyEngineRun(proposalId, runId) });
  const replay = useMutation({ mutationFn: () => api.replayEngineRun(proposalId, runId) });

  const drill = (id: string) => setPath([...path, id]);
  const node = calc.data?.node ?? calc.data?.nodes.find((n) => n.node_id === current);
  const crumbs = path;

  return (
    <Box borderWidth="1px" borderRadius="md" p={3} mt={3} data-testid="engine-calculations">
      <Stack spacing={2} mb={3}>
        <HStack spacing={3} wrap="wrap">
          <Text fontSize="sm">Baseline:</Text>
          <Text fontSize="sm">
            {baselineId
              ? baseline.data ? `bound: ${baseline.data.purpose}, revision ${baseline.data.revision}, ${baseline.data.status}` : "bound"
              : "not bound"}
          </Text>
          {run.data?.legacy_evidence_status && <Badge>{run.data.legacy_evidence_status}</Badge>}
        </HStack>
        {findings.map((f, i) => (
          <Box key={`${f.code}-${i}`} data-testid={`finding-${f.severity}`} borderLeftWidth="3px" borderColor={`${FINDING_COLOR[f.severity]}.400`} pl={2}>
            <Text fontSize="sm" color={`${FINDING_COLOR[f.severity]}.700`}><b>{f.code}</b> {f.message}</Text>
          </Box>
        ))}
        {!offeredHere && <Text fontSize="xs" color="gray.500">Findings are shown for the offered run only.</Text>}
        <HStack spacing={3}>
          <Button size="xs" onClick={() => verify.mutate()} isLoading={verify.isPending}>Verify</Button>
          {verify.data && <Text fontSize="sm">{verify.data.status}</Text>}
          {verify.error && <Text fontSize="sm" color="red.600">{errorDetail(verify.error)}</Text>}
          <Button size="xs" onClick={() => replay.mutate()} isLoading={replay.isPending}>Replay</Button>
          {replay.data && <Text fontSize="sm">{replay.data.status}</Text>}
          {replay.error && <Text fontSize="sm" color="red.600">{errorDetail(replay.error)}</Text>}
        </HStack>
      </Stack>
      {calc.isLoading && <Text fontSize="sm">Loading calculations…</Text>}
      {calc.error && <Text fontSize="sm" color="red.600">{errorDetail(calc.error)}</Text>}
      {calc.data?.trace_status === "not_recorded" && <Text fontSize="sm">This run predates calculation traces.</Text>}
      {calc.data?.trace_status === "altered" && (
        <Text fontSize="sm" color="red.600">The calculation trace cannot be trusted: {calc.data.reason}.</Text>
      )}
      {calc.data?.trace_status === "recorded" && (
        <Stack spacing={2}>
          {crumbs.length > 0 && (
            <HStack spacing={1} wrap="wrap">
              {crumbs.map((id, i) => (
                <HStack key={`${id}-${i}`} spacing={1}>
                  {i > 0 && <Text fontSize="xs">/</Text>}
                  {i === crumbs.length - 1
                    ? <Text fontSize="xs" fontWeight="600">{id}</Text>
                    : <Button size="xs" variant="link" onClick={() => setPath(crumbs.slice(0, i + 1))}>{id}</Button>}
                </HStack>
              ))}
            </HStack>
          )}
          {node && <NodeCard node={node} showInputs={path.length > 0} onDrill={drill} />}
          {!node && !calc.isLoading && <Text fontSize="sm">No calculation recorded for {current}.</Text>}
          {path.length === 0 && node && (
            <Box><Button size="xs" variant="link" colorScheme="blue" onClick={() => setPath([TOTAL_NODE])}>Why this number?</Button></Box>
          )}
          {calc.data.reconciliation.map((line, i) => <Text key={i} fontSize="xs" color="gray.600">{line}</Text>)}
        </Stack>
      )}
    </Box>
  );
}
