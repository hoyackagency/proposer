// frontend/src/EngineCoverage.tsx
import { Badge, Box, Button, HStack, Stack, Table, Tbody, Td, Text, Th, Thead, Tr } from "@chakra-ui/react";
import { useState } from "react";
import type { CoverageIssue, EngineRun } from "./api/client";
import { valueLabel } from "./labels";

const EVIDENCE_COLOR: Record<string, string> = { measured: "green", published: "blue", inferred: "orange", judgment: "purple" };
const OVERLAP_CODES = new Set(["duplicate_owner", "benchmark_overlap", "excluded_and_owned", "requirement_double_owned"]);
const SEVERITY_COLOR: Record<string, string> = { block: "red", warn: "orange", info: "gray" };

type KeyBadge = { label: string; color: string; note?: string };

function badgesFor(issues: CoverageIssue[]): KeyBadge[] {
  const out: KeyBadge[] = [];
  for (const issue of issues) {
    if (issue.code === "gap") out.push({ label: "gap", color: "orange", note: issue.scope && issue.scope !== "*" ? issue.scope : undefined });
    else if (OVERLAP_CODES.has(issue.code)) out.push({ label: "overlap", color: "red", note: issue.package_ids.join(", ") || undefined });
    else if (issue.code === "incremental_overlap") out.push({ label: "incremental", color: "yellow", note: issue.package_ids.join(", ") || undefined });
    else if (issue.code === "excluded") out.push({ label: "excluded", color: "gray", note: issue.message });
  }
  return out;
}

export function EngineCoverage({ run }: { run: EngineRun }) {
  const [showEconomics, setShowEconomics] = useState(false);
  const outputs = run.outputs;
  // A run the ledger stopped has its coverage but no packages: show the ledger, not the legacy note.
  if (!outputs.packages && !outputs.coverage) return <Text fontSize="sm" mt={3} data-testid="engine-coverage">No work packages: legacy estimate</Text>;
  const packages = outputs.packages ?? [];
  const cells = outputs.coverage?.cells ?? [];
  const issues = outputs.coverage?.issues ?? [];
  const requirementIssues = issues.filter((i) => !i.coverage_key);
  const keys = Array.from(new Set([...cells.map((c) => c.coverage_key), ...issues.flatMap((i) => (i.coverage_key ? [i.coverage_key] : []))])).sort();
  const decision = outputs.benchmarks?.decision ?? null;
  const norm = decision?.normalization;
  const economics = outputs.internal?.economics;
  return (
    <Stack spacing={4} mt={3} data-testid="engine-coverage">
      <Box>
        <Text fontWeight="600" fontSize="sm" mb={1}>Scope &amp; packages</Text>
        <Table size="sm">
          <Thead><Tr><Th>Id</Th><Th>Title</Th><Th>Class</Th><Th>Method</Th><Th isNumeric>Base hours</Th><Th>Evidence</Th><Th>Rationale</Th></Tr></Thead>
          <Tbody>
            {packages.map((p) => (
              <Tr key={p.package_id}>
                <Td>{p.package_id}</Td>
                <Td>{p.title}</Td>
                <Td>{p.package_class}</Td>
                <Td>{p.method}</Td>
                <Td isNumeric>{p.base_hours}</Td>
                <Td><Badge colorScheme={EVIDENCE_COLOR[p.evidence_status] ?? "gray"}>{valueLabel(p.evidence_status)}</Badge></Td>
                <Td>
                  <Text fontSize="sm">{p.rationale}</Text>
                  {(p.alternatives_rejected?.length ?? 0) > 0 && (
                    <details>
                      <summary>Rejected alternatives</summary>
                      <Stack spacing={1} pl={3}>
                        {p.alternatives_rejected!.map((a, i) => <Text key={`${a.method}-${i}`} fontSize="xs"><b>{a.method}</b>: {a.reason}</Text>)}
                      </Stack>
                    </details>
                  )}
                </Td>
              </Tr>
            ))}
          </Tbody>
        </Table>
      </Box>

      <Box>
        <Text fontWeight="600" fontSize="sm" mb={1}>Coverage</Text>
        <Table size="sm">
          <Thead><Tr><Th>Coverage key</Th><Th>Owner by scope</Th><Th>Flags</Th></Tr></Thead>
          <Tbody>
            {keys.map((key) => {
              const owned = cells.filter((c) => c.coverage_key === key);
              const flags = badgesFor(issues.filter((i) => i.coverage_key === key));
              return (
                <Tr key={key}>
                  <Td>{key}</Td>
                  <Td>
                    {owned.length === 0 ? "—" : owned.map((c, i) => (
                      <Text key={`${c.scope}-${c.owner}-${i}`} fontSize="sm">{c.scope}: {c.source === "benchmark" ? "benchmark" : c.owner}</Text>
                    ))}
                  </Td>
                  <Td>
                    <HStack spacing={1} wrap="wrap">
                      {flags.map((f, i) => (
                        <Badge key={`${f.label}-${i}`} colorScheme={f.color} title={f.note}>{f.label}</Badge>
                      ))}
                    </HStack>
                    {flags.filter((f) => f.label === "excluded").map((f, i) => <Text key={i} fontSize="xs" color="gray.600">{f.note}</Text>)}
                  </Td>
                </Tr>
              );
            })}
          </Tbody>
        </Table>
        {requirementIssues.length > 0 && (
          <Box mt={2} data-testid="coverage-issues">
            <Text fontWeight="600" fontSize="sm" mb={1}>Issues</Text>
            <Stack spacing={1}>
              {requirementIssues.map((issue, i) => (
                <HStack key={`${issue.code}-${issue.scope}-${i}`} spacing={2} align="start">
                  <Badge colorScheme={SEVERITY_COLOR[issue.severity] ?? "gray"}>{valueLabel(issue.severity)}</Badge>
                  <Text fontSize="sm">{issue.message}</Text>
                </HStack>
              ))}
            </Stack>
          </Box>
        )}
      </Box>

      <Box>
        <Text fontWeight="600" fontSize="sm" mb={1}>Methods</Text>
        {decision ? (
          <Stack spacing={1} mb={2}>
            <Text fontSize="sm">Selected cohort: {decision.selected ?? "none"} ({decision.status})</Text>
            <Text fontSize="xs" color="gray.600">{decision.reason}</Text>
            {norm && <Text fontSize="sm">{norm.from_unit}→{norm.to_unit} factor {norm.factor}, {norm.evidence_status}</Text>}
          </Stack>
        ) : <Text fontSize="sm" mb={2}>No benchmark cohort was selected.</Text>}
        {(outputs.benchmarks?.assessments.length ?? 0) > 0 && (
          <Table size="sm">
            <Thead><Tr><Th>Cohort</Th><Th>Eligible</Th><Th>Reasons</Th></Tr></Thead>
            <Tbody>
              {outputs.benchmarks!.assessments.map((a) => (
                <Tr key={a.cohort_id}>
                  <Td>{a.cohort_id}</Td>
                  <Td>{a.eligible ? "yes" : "no"}</Td>
                  <Td>{a.reasons.join("; ") || "—"}</Td>
                </Tr>
              ))}
            </Tbody>
          </Table>
        )}
      </Box>

      {economics && (
        <Box>
          <Button size="xs" variant="outline" onClick={() => setShowEconomics(!showEconomics)}>
            {showEconomics ? "Hide internal economics" : "Internal economics"}
          </Button>
          {showEconomics && (
            <Stack spacing={2} mt={2} data-testid="internal-economics">
              {outputs.internal?.economics_note && <Text fontSize="xs" color="gray.600">{outputs.internal.economics_note}</Text>}
              <Table size="sm">
                <Thead><Tr><Th>Row</Th><Th isNumeric>Sell unit</Th><Th isNumeric>Price</Th><Th isNumeric>Delivery cost</Th><Th isNumeric>Margin</Th><Th isNumeric>Markup</Th><Th>Status</Th></Tr></Thead>
                <Tbody>
                  {economics.map((e) => (
                    <Tr key={e.row_id}>
                      <Td>{e.row_id}</Td>
                      <Td isNumeric>{e.sell_unit}</Td>
                      <Td isNumeric>{e.price}</Td>
                      <Td isNumeric>{e.delivery_cost ?? "—"}</Td>
                      <Td isNumeric>{e.margin ?? "—"}</Td>
                      <Td isNumeric>{e.markup ?? "—"}</Td>
                      <Td>{e.status === "calculated" ? e.status : `${e.status}${e.reason ? `: ${e.reason}` : ""}`}</Td>
                    </Tr>
                  ))}
                </Tbody>
              </Table>
            </Stack>
          )}
        </Box>
      )}
    </Stack>
  );
}
