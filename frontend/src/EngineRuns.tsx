// frontend/src/EngineRuns.tsx
import { Badge, Box, Button, HStack, Stack, Switch, Table, Tbody, Td, Text, Th, Thead, Tr, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, errorDetail } from "./api/client";

const STATUS_COLOR: Record<string, string> = { complete: "green", gate_failed: "red", needs_review: "orange" };

export function EngineRuns({ proposalId, offer }: { proposalId: string; offer?: { run_id: string; row_id: string } | null }) {
  const toast = useToast();
  const queryClient = useQueryClient();
  const [showInternal, setShowInternal] = useState(false);
  const runs = useQuery({ queryKey: ["engine-runs", proposalId], queryFn: () => api.engineRuns(proposalId) });
  const adopted = runs.data?.find((run) => run.adopted);
  const detail = useQuery({
    queryKey: ["engine-run", proposalId, adopted?.id],
    queryFn: () => api.engineRun(proposalId, adopted!.id),
    enabled: Boolean(adopted),
  });
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["engine-runs", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["engine-run", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["proposal", proposalId] });
  };
  const adopt = useMutation({
    mutationFn: (runId: string) => api.adoptEngineRun(proposalId, runId),
    onSuccess: refresh,
    onError: (error) => toast({ status: "error", title: "Adopt failed", description: errorDetail(error) }),
  });
  const choose = useMutation({
    mutationFn: (rowId: string) => api.setEngineOffer(proposalId, adopted!.id, rowId),
    onSuccess: refresh,
    onError: (error) => toast({ status: "error", title: "Offer failed", description: errorDetail(error) }),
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
            <Badge colorScheme={STATUS_COLOR[run.status] ?? "gray"}>{run.status}</Badge>
            <Text fontSize="sm">{new Date(run.created_at).toLocaleString()}</Text>
            <Text fontSize="sm">P70 {run.p70_hours ?? "—"} h</Text>
            {run.adopted ? <Badge colorScheme="blue">adopted</Badge> : run.status === "complete" && (
              <Button size="xs" onClick={() => adopt.mutate(run.id)} isLoading={adopt.isPending}>Adopt</Button>
            )}
            {run.reason && <Text fontSize="sm" color="gray.600">{run.reason}</Text>}
          </HStack>
        ))}
      </Stack>
      {client && (
        <Stack spacing={3}>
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
                        onChange={() => choose.mutate(row.row_id)} />
                    )}
                  </Td>
                  <Td>{row.row_id}</Td>
                  <Td isNumeric>{row.unit ? `$${row.unit}` : "—"}</Td>
                  <Td isNumeric>{row.fee ? `$${Number(row.fee).toLocaleString(undefined, { minimumFractionDigits: 2 })}` : "—"}</Td>
                  <Td isNumeric>{row.weeks ?? "—"}</Td>
                  <Td>{row.end_date ?? "—"}</Td>
                  <Td>
                    <HStack spacing={1}>
                      {row.recommended && <Badge colorScheme="green">recommended</Badge>}
                      {row.meets_target && <Badge>meets target</Badge>}
                      {!row.selectable && <Badge colorScheme="orange">{row.priced ? "owner review" : "not available"}</Badge>}
                    </HStack>
                  </Td>
                  {showInternal && <Td><Text fontSize="xs" fontFamily="mono">{JSON.stringify(internalRows.get(row.row_id) ?? {})}</Text></Td>}
                </Tr>
              ))}
            </Tbody>
          </Table>
        </Stack>
      )}
    </Box>
  );
}
