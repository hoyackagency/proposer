// frontend/src/EngineScenarios.tsx
import {
  Badge, Box, Button, FormControl, FormLabel, HStack, Input, Select, Stack, Table, Tbody, Td, Text, Th, Thead, Tr,
} from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import {
  api, errorDetail, type ComparisonDriver, type ComparisonDriverKind, type ComparisonMetric, type EngineApplicability,
  type EngineComputeBudget, type EngineRiskOutput, type EngineRole, type EngineRun, type EstimateComparison,
} from "./api/client";
import { valueLabel } from "./labels";

const DRIVERS: Array<{ value: ComparisonDriverKind; label: string }> = [
  { value: "no_ai", label: "No AI uplift" },
  { value: "ai_effect", label: "AI effect override" },
  { value: "sfp_size_multiplier", label: "SFP scope multiplier" },
  { value: "pdr_multiplier", label: "Selected PDR multiplier" },
  { value: "package_hours_multiplier", label: "Package hours multiplier" },
  { value: "risk_probability", label: "Risk probability" },
  { value: "risk_impact_multiplier", label: "Risk impact multiplier" },
  { value: "role_availability", label: "Role availability" },
  { value: "package_wait_weeks", label: "Package external wait" },
];
const ROLES: EngineRole[] = ["project_management", "senior", "engineer_qa", "devops"];
const APPLICABILITY_COLOR: Record<EngineApplicability, string> = {
  unreviewed: "gray", reviewed_scenario: "orange", approved_for_offer: "green",
};
const label = (value: string) => value.replace(/_/g, " ");
const allocations = (items: Array<{ package_id: string; share: string }>) => items.map((a) => `${a.package_id} ${a.share}`).join(", ");

function targetOptions(kind: ComparisonDriverKind, run: EngineRun): Array<{ value: string; label: string }> {
  if (kind === "ai_effect") {
    const ids = Array.from(new Set((run.outputs.ai?.adjustments ?? []).map((a) => a.assumption_id)));
    return ids.map((id) => ({ value: id, label: id }));
  }
  if (kind === "package_hours_multiplier" || kind === "package_wait_weeks") {
    return (run.outputs.packages ?? [])
      .filter((p) => p.method !== "sfp_parametric")
      .map((p) => ({ value: p.package_id, label: `${p.package_id} — ${p.title}` }));
  }
  if (kind === "risk_probability" || kind === "risk_impact_multiplier") {
    return (run.outputs.risk?.model.events ?? []).map((r) => ({ value: r.risk_id, label: `${r.risk_id} — ${r.title}` }));
  }
  if (kind === "role_availability") return ROLES.map((role) => ({ value: role, label: label(role) }));
  return [];
}

function defaultValue(kind: ComparisonDriverKind): string {
  if (kind === "risk_probability") return "0.5";
  if (kind === "package_wait_weeks") return "0";
  if (kind === "no_ai") return "";
  return "1";
}

function decimal(value: string, name: string, minimum: number, inclusive = false): string {
  const parsed = Number(value);
  if (!value.trim() || !Number.isFinite(parsed) || (inclusive ? parsed < minimum : parsed <= minimum)) {
    throw new Error(`${name} must be ${inclusive ? "at least" : "greater than"} ${minimum}`);
  }
  return value.trim();
}

function makeDriver(kind: ComparisonDriverKind, target: string, value: string, parameterType: "throughput_multiplier" | "time_ratio"): ComparisonDriver {
  switch (kind) {
    case "no_ai": return { kind };
    case "ai_effect":
      if (!target) throw new Error("Choose an AI assumption");
      return { kind, assumption_id: target, parameter_type: parameterType, effect: decimal(value, "AI effect", 0) };
    case "sfp_size_multiplier": return { kind, multiplier: decimal(value, "SFP scope multiplier", 0) };
    case "pdr_multiplier": return { kind, multiplier: decimal(value, "PDR multiplier", 0) };
    case "package_hours_multiplier":
      if (!target) throw new Error("Choose a package");
      return { kind, package_id: target, multiplier: decimal(value, "Package hours multiplier", 0) };
    case "risk_probability": {
      if (!target) throw new Error("Choose a risk");
      const probability = decimal(value, "Risk probability", 0, true);
      if (Number(probability) > 1) throw new Error("Risk probability must be between 0 and 1");
      return { kind, risk_id: target, probability };
    }
    case "risk_impact_multiplier":
      if (!target) throw new Error("Choose a risk");
      return { kind, risk_id: target, multiplier: decimal(value, "Risk impact multiplier", 0) };
    case "role_availability":
      if (!target) throw new Error("Choose a role");
      return { kind, role: target as EngineRole, hours_per_week: decimal(value, "Role availability", 0) };
    case "package_wait_weeks":
      if (!target) throw new Error("Choose a package");
      return { kind, package_id: target, wait_weeks: decimal(value, "Package wait weeks", 0, true) };
  }
}

function Metric({ title, metric }: { title: string; metric: ComparisonMetric }) {
  const dates = metric.unit === "calendar_days";
  return (
    <Box borderWidth="1px" borderRadius="md" p={2} minW="220px">
      <HStack justify="space-between" align="start">
        <Text fontSize="sm" fontWeight="600">{title}</Text>
        {metric.status === "not_calculated" && <Badge colorScheme="orange">Not calculated</Badge>}
      </HStack>
      <Text fontSize="sm">{metric.before ?? "—"} → {metric.after ?? "—"}{dates ? "" : ` ${metric.unit}`}</Text>
      <Text fontSize="sm">Delta: {metric.delta ?? "—"} {metric.unit}</Text>
      {metric.reason && <Text fontSize="xs" color="gray.600">{metric.reason}</Text>}
    </Box>
  );
}

function driverText(comparison: EstimateComparison): string {
  const name = DRIVERS.find((d) => d.value === comparison.driver.kind)?.label ?? comparison.driver.kind;
  const parameters = Object.entries(comparison.driver).filter(([key]) => key !== "kind").map(([key, value]) => `${label(key)}=${value}`).join(", ");
  return parameters ? `${name}: ${parameters}` : name;
}

function RiskModel({ risk }: { risk: EngineRiskOutput }) {
  return (
    <Stack spacing={3}>
      <HStack spacing={3} wrap="wrap">
        <Badge colorScheme={risk.converged ? "green" : "orange"}>{risk.converged ? "Converged" : "Not converged"}</Badge>
        {risk.use_status === "scenario_only" && <Badge colorScheme="orange">Scenario only</Badge>}
        <Text fontSize="sm">Algorithm {risk.algorithm}; seed {risk.seed}; {risk.trials.toLocaleString()} trials</Text>
      </HStack>
      <Text fontSize="xs" color="gray.600">Quantiles {risk.quantile_rule}; allocation {risk.allocation_rule}. Package P80s are not summed.</Text>
      <Text fontSize="sm">Modeled totals: {Object.entries(risk.totals).map(([p, hours]) => `${p} ${hours} h`).join("; ")}</Text>
      <Box>
        <Text fontSize="sm" fontWeight="600">Convergence</Text>
        <Text fontSize="xs" color="gray.600">{risk.convergence.rule}; relative spread threshold {risk.convergence.threshold}</Text>
        {Object.entries(risk.convergence.batches).map(([p, batch]) => (
          <details key={p}>
            <summary><Text as="span" fontSize="sm">{p} relative spread {batch.relative_spread}</Text></summary>
            <Text fontSize="xs" color="gray.600">Ten batch quantiles: {batch.batch_quantiles.join(", ")}</Text>
          </details>
        ))}
      </Box>
      {risk.warnings.length > 0 && <Text fontSize="sm" color="orange.700">{risk.warnings.join("; ")}</Text>}

      <Box>
        <Text fontSize="sm" fontWeight="600" mb={1}>Package distributions</Text>
        <Table size="sm">
          <Thead><Tr><Th>Package</Th><Th>Distribution</Th><Th>P10 / P50 / P90</Th><Th>Shared driver</Th><Th>Basis</Th></Tr></Thead>
          <Tbody>{risk.model.packages.map((p) => (
            <Tr key={p.package_id}>
              <Td>{p.package_id}</Td>
              <Td>{label(p.distribution)}{p.rationale ? `: ${p.rationale}` : ""}</Td>
              <Td>{p.p10 ?? "—"} / {p.p50} / {p.p90 ?? "—"}</Td>
              <Td>{p.driver_id ? `${p.driver_id}; loading ${p.loading}` : "independent"}</Td>
              <Td><Badge>{valueLabel(p.basis.status)}</Badge> {p.basis.note}</Td>
            </Tr>
          ))}</Tbody>
        </Table>
      </Box>
      <Box>
        <Text fontSize="sm" fontWeight="600">Shared drivers</Text>
        {risk.model.drivers.length === 0
          ? <Text fontSize="sm">No shared drivers.</Text>
          : risk.model.drivers.map((d) => <Text key={d.driver_id} fontSize="sm"><b>{d.driver_id}</b> {d.title}</Text>)}
      </Box>
      <Box>
        <Text fontSize="sm" fontWeight="600" mb={1}>Risks</Text>
        {risk.model.events.length === 0 && <Text fontSize="sm">No shared risk events.</Text>}
        <Stack spacing={2}>{risk.model.events.map((r) => (
          <Box key={r.risk_id} borderWidth="1px" borderRadius="md" p={2}>
            <HStack wrap="wrap"><Text fontSize="sm"><b>{r.risk_id}</b> {r.title}</Text><Badge>{valueLabel(r.overlap)}</Badge></HStack>
            <Text fontSize="sm">Probability {r.probability}; triangular impact {r.low_hours} / {r.mode_hours} / {r.high_hours} h</Text>
            <Text fontSize="xs" color="gray.600">Driver {r.driver}; owner {r.owner}; treatment {r.treatment}</Text>
            <Text fontSize="xs" color="gray.600">Allocated once across {allocations(r.allocations)}; basis {r.impact_basis.status}: {r.impact_basis.note}</Text>
          </Box>
        ))}</Stack>
      </Box>
      <Box>
        <Text fontSize="sm" fontWeight="600">Allowances</Text>
        {risk.model.allowances.length === 0 && <Text fontSize="sm">No scenario allowances.</Text>}
        {risk.model.allowances.map((a, index) => (
          <Text key={index} fontSize="sm">{a.hours} h across {allocations(a.allocations)}; risks {a.risk_ids.join(", ") || "none"}; basis {a.basis.status}: {a.basis.note}</Text>
        ))}
      </Box>
    </Stack>
  );
}

function ComputeBudgets({ budgets }: { budgets: EngineComputeBudget[] }) {
  if (!budgets.length) return <Text fontSize="sm">No compute budgets recorded.</Text>;
  return (
    <Stack spacing={3}>{budgets.map((budget) => (
      <Box key={budget.purpose} borderWidth="1px" borderRadius="md" p={2} data-testid={`compute-${budget.purpose}`}>
        <HStack wrap="wrap">
          <Text fontSize="sm" fontWeight="600">{label(budget.purpose)}</Text>
          <Badge colorScheme={budget.status === "calculated" ? "green" : "orange"}>{valueLabel(budget.status)}</Badge>
          <Text fontSize="sm">Known subtotal {budget.display_known_subtotal} {budget.currency ?? ""}; allowance {budget.display_allowance} {budget.currency ?? ""}; total {budget.display_total ?? "not calculated"} {budget.currency ?? ""}</Text>
        </HStack>
        <Text fontSize="xs" color="gray.600">Price catalog {budget.catalog_version}. Only implementation compute enters delivery cost.</Text>
        {budget.reasons.map((reason) => <Text key={reason} fontSize="xs" color="orange.700">{reason}</Text>)}
        {budget.lines.length > 0 && (
          <Table size="sm" mt={2}>
            <Thead><Tr><Th>Usage</Th><Th>Kind</Th><Th>Quantity</Th><Th>Amount</Th><Th>Price version / basis</Th></Tr></Thead>
            <Tbody>{budget.lines.map((line) => (
              <Tr key={line.usage_id}>
                <Td>{line.usage_id}</Td><Td>{line.kind}</Td><Td>{line.quantity ?? "unknown"} {line.unit}</Td>
                <Td>{line.display_amount ?? "not calculated"} {line.currency ?? ""}{line.reason ? `: ${line.reason}` : ""}</Td>
                <Td>{line.price_version ?? line.price_id ?? "no price"}; {line.price_basis ?? line.basis ?? "—"}</Td>
              </Tr>
            ))}</Tbody>
          </Table>
        )}
      </Box>
    ))}</Stack>
  );
}

export function EngineScenarios({ proposalId, run, onViewRun }: {
  proposalId: string;
  run: EngineRun;
  onViewRun?: (runId: string) => void;
}) {
  const phase3 = Boolean(run.versions?.scenario_engine);
  const queryClient = useQueryClient();
  const rows = run.outputs.client?.menu ?? [];
  const [rowId, setRowId] = useState(rows[0]?.row_id ?? "");
  const [kind, setKind] = useState<ComparisonDriverKind>("sfp_size_multiplier");
  const [target, setTarget] = useState("");
  const [value, setValue] = useState("1");
  const [parameterType, setParameterType] = useState<"throughput_multiplier" | "time_ratio">("throughput_multiplier");
  const [showInternal, setShowInternal] = useState(false);
  const [validation, setValidation] = useState<string | null>(null);
  const comparisons = useQuery({
    queryKey: ["estimate-comparisons", proposalId],
    queryFn: () => api.listEstimateComparisons(proposalId),
    enabled: phase3,
  });
  const aiCatalog = useQuery({
    queryKey: ["ai-assumptions"],
    queryFn: () => api.listAiAssumptions(),
    enabled: phase3 && Boolean(run.outputs.ai?.adjustments.length),
  });
  const priceCatalog = useQuery({
    queryKey: ["compute-prices"],
    queryFn: () => api.listComputePrices(),
    enabled: phase3 && showInternal,
  });
  const create = useMutation({
    mutationFn: (driver: ComparisonDriver) => api.createEstimateComparison(proposalId, { base_run_id: run.id, row_id: rowId, driver }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["estimate-comparisons", proposalId] });
      queryClient.invalidateQueries({ queryKey: ["engine-runs", proposalId] });
      queryClient.invalidateQueries({ queryKey: ["engine-run", proposalId] });
    },
  });
  useEffect(() => {
    setRowId(run.outputs.client?.menu[0]?.row_id ?? "");
    setKind("sfp_size_multiplier");
    setTarget("");
    setValue("1");
    setParameterType("throughput_multiplier");
    setShowInternal(false);
    setValidation(null);
    create.reset();
  }, [proposalId, run.id]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!phase3) return null;
  const ai = run.outputs.ai;
  const risk = run.outputs.risk;
  const uncertainty = run.outputs.uncertainty;
  const scenario = run.outputs.scenario;
  const related = (comparisons.data ?? []).filter((c) => c.base_run_id === run.id || c.scenario_run_id === run.id);
  const options = targetOptions(kind, run);
  const needsValue = kind !== "no_ai";
  const canCompare = run.status === "complete" && !scenario && Boolean(rowId);
  const assumptions = new Map((aiCatalog.data?.assumptions ?? []).map((a) => [`${a.assumption_id}@${a.version}`, a]));

  const submit = (driver: ComparisonDriver) => {
    if (!canCompare) return;
    setValidation(null);
    create.mutate(driver);
  };
  const submitForm = () => {
    try {
      submit(makeDriver(kind, target, value, parameterType));
    } catch (error) {
      setValidation(error instanceof Error ? error.message : String(error));
    }
  };
  const selectTarget = (nextTarget: string, driverKind = kind) => {
    setTarget(nextTarget);
    if (driverKind === "ai_effect") {
      const adjustment = ai?.adjustments.find((a) => a.assumption_id === nextTarget);
      setParameterType(adjustment?.parameter_type ?? "throughput_multiplier");
    }
  };
  const changeKind = (next: ComparisonDriverKind) => {
    setKind(next);
    selectTarget(targetOptions(next, run)[0]?.value ?? "", next);
    setValue(defaultValue(next));
    setValidation(null);
    create.reset();
  };

  return (
    <Stack spacing={4} mt={4} data-testid="engine-scenarios">
      <HStack wrap="wrap">
        <Text fontWeight="700">Risk &amp; Scenarios</Text>
        {uncertainty?.use_status === "scenario_only" && <Badge colorScheme="orange">Scenario only</Badge>}
        {scenario && <Badge colorScheme="purple">Sensitivity comparison</Badge>}
      </HStack>
      {scenario && (
        <Box borderWidth="1px" borderColor="orange.300" bg="orange.50" borderRadius="md" p={3}>
          <Text fontSize="sm" color="orange.800">Sensitivity scenario only: this run cannot be adopted or offered.</Text>
          <Text fontSize="xs" color="gray.600">Comparison {scenario.comparison_id}; base run {scenario.base_run_id}; driver {label(scenario.driver)}.</Text>
        </Box>
      )}

      {ai && (
        <Box>
          <HStack mb={1}><Text fontWeight="600" fontSize="sm">AI adjustments</Text>{ai.use_status === "scenario_only" && <Badge colorScheme="orange">Scenario only</Badge>}</HStack>
          {ai.adjustments.length === 0 && <Text fontSize="sm">No AI uplift is applied.</Text>}
          {ai.adjustments.length > 0 && (
            <Table size="sm">
              <Thead><Tr><Th>Target / assumption</Th><Th>Applicability</Th><Th isNumeric>Baseline h</Th><Th isNumeric>Eligible h</Th><Th isNumeric>Adjustment h</Th><Th isNumeric>Resultant h</Th></Tr></Thead>
              <Tbody>{ai.adjustments.map((a, index) => {
                const application = run.inputs?.ai?.applications[a.application_index];
                const applicability = application?.applicability;
                const assumption = assumptions.get(`${a.assumption_id}@${a.assumption_version}`);
                return (
                  <Tr key={`${a.application_index}-${a.target.package_id}-${a.target.coverage_key}-${a.target.r_id ?? a.line_index ?? a.item_id ?? index}`}>
                    <Td>
                      <Text fontSize="sm">{a.target.package_id} / {a.target.coverage_key}{a.target.r_id ? ` / ${a.target.r_id}` : ""}</Text>
                      <Text fontSize="xs" color="gray.600">{a.assumption_id} ({a.assumption_version}); {label(a.parameter_type)} {a.effect}; {a.original_metric}</Text>
                      <Text fontSize="xs" color="gray.600">Adjusted eligible {a.adjusted_eligible} h; unaffected {a.unaffected} h; savings {a.savings} h; added {a.added} h</Text>
                      {a.warnings.map((warning) => <Text key={warning} fontSize="xs" color="orange.700">{warning}</Text>)}
                      {assumption ? (
                        <details><summary><Text as="span" fontSize="xs">Assumption evidence</Text></summary>
                          <Text fontSize="xs" color="gray.600">{assumption.source}; {assumption.study_dates}; {assumption.evidence_status}; {assumption.evidence_strength}</Text>
                          <Text fontSize="xs" color="gray.600">{assumption.uncertainty}</Text>
                          <Text fontSize="xs" color="gray.600">Measurement boundary: {assumption.measurement_boundary.join(", ")}</Text>
                        </details>
                      ) : aiCatalog.data && (
                        <Text fontSize="xs" color="orange.700">Evidence unavailable for archived version {a.assumption_version}; the live catalog was not substituted.</Text>
                      )}
                    </Td>
                    <Td>
                      {applicability
                        ? <Badge colorScheme={APPLICABILITY_COLOR[applicability.status]} title={applicability.rationale}>{valueLabel(applicability.status)}</Badge>
                        : <Badge colorScheme={a.use_status === "scenario_only" ? "orange" : "green"}>{valueLabel(a.use_status)}</Badge>}
                      {a.use_status === "scenario_only" && <Badge ml={1} colorScheme="orange">Scenario only</Badge>}
                    </Td>
                    <Td isNumeric>{a.baseline}</Td><Td isNumeric>{a.baseline_eligible}</Td><Td isNumeric>{a.adjustment}</Td><Td isNumeric>{a.resultant}</Td>
                  </Tr>
                );
              })}</Tbody>
            </Table>
          )}
          {ai.warnings.length > 0 && <Text mt={1} fontSize="sm" color="orange.700">{ai.warnings.join("; ")}</Text>}
          {aiCatalog.error && <Text fontSize="sm" color="red.600">{errorDetail(aiCatalog.error)}</Text>}
        </Box>
      )}

      {uncertainty && (
        <Box>
          <Text fontWeight="600" fontSize="sm" mb={1}>Model &amp; uncertainty</Text>
          <Text fontSize="sm">{uncertainty.label}</Text>
          <Text fontSize="sm">Quote {uncertainty.quote_policy.version}, modeled P{uncertainty.modeled_percentile}; calibration {label(uncertainty.calibration)}; measured coverage {label(uncertainty.measured_coverage)}.</Text>
          <Text fontSize="sm">Scenario range: {Object.entries(uncertainty.scenario_range).map(([p, hours]) => `${p} ${hours} h`).join("; ")}</Text>
          {risk ? <Box mt={3}><RiskModel risk={risk} /></Box> : <Text mt={2} fontSize="sm">No Monte Carlo risk model; this run uses the existing uncertainty cone.</Text>}
        </Box>
      )}

      <Box>
        <Text fontWeight="600" fontSize="sm" mb={2}>Sensitivity comparison</Text>
        {scenario
          ? <Text fontSize="sm">Create another comparison from the base run; scenario runs cannot be chained.</Text>
          : (
            <Stack as="form" spacing={2} onSubmit={(event) => { event.preventDefault(); submitForm(); }}>
              <HStack wrap="wrap" align="end">
                <FormControl maxW="240px"><FormLabel fontSize="xs">Capacity row</FormLabel>
                  <Select size="sm" aria-label="Capacity row" value={rowId} onChange={(e) => setRowId(e.target.value)}>
                    {rows.map((row) => <option key={row.row_id} value={row.row_id}>{row.row_id}</option>)}
                  </Select>
                </FormControl>
                <FormControl maxW="260px"><FormLabel fontSize="xs">Driver</FormLabel>
                  <Select size="sm" aria-label="Comparison driver" value={kind} onChange={(e) => changeKind(e.target.value as ComparisonDriverKind)}>
                    {DRIVERS.map((driver) => <option key={driver.value} value={driver.value}>{driver.label}</option>)}
                  </Select>
                </FormControl>
                {options.length > 0 && <FormControl maxW="280px"><FormLabel fontSize="xs">Target</FormLabel>
                  <Select size="sm" aria-label="Comparison target" value={target} onChange={(e) => selectTarget(e.target.value)}>
                    {options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                  </Select>
                </FormControl>}
                {kind === "ai_effect" && <FormControl maxW="240px"><FormLabel fontSize="xs">Parameter</FormLabel>
                  <Select size="sm" aria-label="AI parameter type" value={parameterType} onChange={(e) => setParameterType(e.target.value as typeof parameterType)}>
                    <option value="throughput_multiplier">throughput multiplier</option><option value="time_ratio">time ratio</option>
                  </Select>
                </FormControl>}
                {needsValue && <FormControl maxW="180px"><FormLabel fontSize="xs">Value</FormLabel>
                  <Input size="sm" aria-label="Comparison value" value={value} onChange={(e) => setValue(e.target.value)} />
                </FormControl>}
              </HStack>
              <HStack wrap="wrap">
                <Button size="sm" type="submit" colorScheme="blue" isLoading={create.isPending} isDisabled={!canCompare}>Run comparison</Button>
                <Button size="sm" variant="outline" isDisabled={!canCompare || create.isPending} onClick={() => submit({ kind: "no_ai" })}>Compare without AI uplift</Button>
                {!rowId && <Text fontSize="sm">No capacity row is available.</Text>}
              </HStack>
            </Stack>
          )}
        {validation && <Text fontSize="sm" color="red.600">{validation}</Text>}
        {create.error && <Text fontSize="sm" color="red.600">{errorDetail(create.error)}</Text>}
        {create.data && (
          <HStack mt={2} wrap="wrap" data-testid="comparison-created">
            <Badge colorScheme="green">Comparison created</Badge><Text fontSize="sm">{create.data.id}; scenario run {create.data.scenario_run_id}</Text>
            {onViewRun && <Button size="xs" variant="outline" onClick={() => onViewRun(create.data.scenario_run_id)}>View scenario run</Button>}
          </HStack>
        )}
      </Box>

      <Box>
        <HStack mb={2}><Text fontWeight="600" fontSize="sm">Comparisons</Text><Badge>{related.length}</Badge></HStack>
        {comparisons.error && <Text fontSize="sm" color="red.600">{errorDetail(comparisons.error)}</Text>}
        {comparisons.data && related.length === 0 && <Text fontSize="sm">No comparisons for this run.</Text>}
        <Stack spacing={3}>{related.map((comparison) => (
          <Box key={comparison.id} borderWidth="1px" borderRadius="md" p={3} data-testid="comparison-card">
            <HStack wrap="wrap" mb={2}>
              <Text fontSize="sm" fontWeight="600">{driverText(comparison)}</Text><Badge colorScheme="orange">Scenario only</Badge>
              {onViewRun && <Button size="xs" variant="outline" onClick={() => onViewRun(comparison.scenario_run_id)}>View scenario run</Button>}
            </HStack>
            <Text fontSize="xs" color="gray.600" mb={2}>Comparison {comparison.id}; row {comparison.row_id}; modeled P{comparison.delta.quote_percentile}; base {comparison.base_run_id}; scenario {comparison.scenario_run_id}</Text>
            <HStack align="stretch" wrap="wrap">
              <Metric title="Effort" metric={comparison.delta.effort} />
              <Metric title="Elapsed schedule" metric={comparison.delta.schedule.elapsed_weeks} />
              <Metric title="End date" metric={comparison.delta.schedule.end_date} />
              <Metric title="Selling price" metric={comparison.delta.selling_price} />
            </HStack>
          </Box>
        ))}</Stack>
      </Box>

      <Box>
        <Button size="xs" variant="outline" onClick={() => setShowInternal(!showInternal)}>{showInternal ? "Hide internal compute & cost deltas" : "Internal compute & cost deltas"}</Button>
        {showInternal && (
          <Stack spacing={4} mt={3} data-testid="scenario-internal">
            <Box><Text fontWeight="600" fontSize="sm" mb={2}>Purpose-separated compute (internal only)</Text><ComputeBudgets budgets={run.outputs.internal?.compute ?? []} /></Box>
            <Box>
              <Text fontWeight="600" fontSize="sm" mb={2}>Internal delivery-cost deltas</Text>
              {related.length === 0 && <Text fontSize="sm">No comparison delivery costs.</Text>}
              {related.map((comparison) => <Box key={comparison.id} mb={2}><Text fontSize="xs" mb={1}>{comparison.id}</Text><Metric title="Internal delivery cost" metric={comparison.delta.internal_delivery_cost} /></Box>)}
            </Box>
            <Box>
              <Text fontWeight="600" fontSize="sm">Internal compute price catalog</Text>
              {priceCatalog.error && <Text fontSize="sm" color="red.600">{errorDetail(priceCatalog.error)}</Text>}
              {priceCatalog.data && <Text fontSize="xs" color="gray.600">Catalog {priceCatalog.data.version}; source limitations and prices are owner-only.</Text>}
              {priceCatalog.data?.prices.length === 0 && <Text fontSize="sm">No reviewed compute prices are published.</Text>}
              {priceCatalog.data?.prices.map((price) => <Text key={price.price_id} fontSize="sm">{price.price_id} ({price.version}): {price.price_per_unit} {price.currency}/{price.unit}; {price.basis}</Text>)}
            </Box>
          </Stack>
        )}
      </Box>
    </Stack>
  );
}
