import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  AlertIcon,
  Badge,
  Box,
  Button,
  Checkbox,
  Divider,
  FormControl,
  FormLabel,
  Grid,
  Heading,
  HStack,
  Input,
  Stack,
  Tab,
  TabList,
  TabPanel,
  TabPanels,
  Table,
  Tabs,
  Tbody,
  Td,
  Text,
  Textarea,
  Th,
  Thead,
  Tr,
  useToast,
} from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api,
  errorDetail,
  type BiddingMethodology,
  type ComplexityAnalysis,
  type ComplexityFactor,
  type DeliveryBlock,
  type DocumentProfile,
  type JiraPlan,
  type JiraTask,
  type PlanningDocument,
  type PlanningDocumentKind,
  type PlanningDownloadFormat,
  type PlanningSettings,
  type PlanningSourceRef,
} from "./api/client";
import { exactDecimalProduct, exactDecimalSum, exceedsBlockCap } from "./StoryPointPricing";
import { valueLabel } from "./labels";

const PROFILES: Array<{ value: DocumentProfile; label: string }> = [
  { value: "general", label: "General" },
  { value: "software_development", label: "Software Development" },
  { value: "planning", label: "Planning" },
  { value: "gov", label: "Government" },
];
const METHODOLOGIES: Array<{ value: BiddingMethodology; label: string }> = [
  { value: "sfp", label: "Simple Function Points (SFP)" },
  { value: "story_points", label: "Story points" },
  { value: "bottom_up", label: "Bottom-up" },
  { value: "mixed", label: "Mixed" },
];
const FORMAT_LABELS: Record<PlanningDownloadFormat, string> = {
  markdown: "Markdown",
  json: "JSON",
  yaml: "YAML",
  svg: "ERD SVG",
  csv: "CSV",
};
const EMPTY_SETTINGS: PlanningSettings = { profile: "general", kinds: [], methodology: "sfp", max_block_hours: null };

type Props = { proposalId: string; onChanged?: () => void };

function currentVersion(document: PlanningDocument | undefined) {
  return document?.versions.find((version) => version.version === document.current_version) ?? null;
}

function sameSettings(left: PlanningSettings, right: PlanningSettings) {
  return left.profile === right.profile
    && left.methodology === right.methodology
    && left.max_block_hours === right.max_block_hours
    && left.kinds.length === right.kinds.length
    && left.kinds.every((kind, index) => kind === right.kinds[index]);
}

type StructuralContent = {
  requirements?: Array<{ business_rules?: string[]; severity?: string }>;
  views?: Array<{ states?: unknown[] }>;
  integrations?: unknown[];
  paths?: Record<string, Record<string, unknown>>;
  entities?: unknown[];
  relationships?: unknown[];
  tasks?: JiraTask[];
  sources?: PlanningSourceRef[];
};

const COMPLEXITY_WEIGHTS = {
  "FRD requirements and rules": "0.20",
  "NFR count and severity": "0.15",
  "UX views and states": "0.10",
  "Backend integrations": "0.15",
  "OpenAPI operations": "0.10",
  "Database entities and relations": "0.15",
  "Jira tasks and dependencies": "0.15",
} as const;
const COMPLEXITY_KINDS: Array<[keyof typeof COMPLEXITY_WEIGHTS, PlanningDocumentKind]> = [
  ["FRD requirements and rules", "frd"],
  ["NFR count and severity", "nfr"],
  ["UX views and states", "ux"],
  ["Backend integrations", "backend"],
  ["OpenAPI operations", "openapi"],
  ["Database entities and relations", "database"],
  ["Jira tasks and dependencies", "jira_plan"],
];
const OPENAPI_METHODS = ["get", "put", "post", "delete", "options", "head", "patch", "trace"];

function analyzeComplexity(documents: PlanningDocument[]): ComplexityAnalysis {
  const byKind = new Map(documents.map((document) => [document.kind, document.content as StructuralContent | null]));
  const factors: ComplexityFactor[] = [];
  const missingDocuments: PlanningDocumentKind[] = [];
  for (const [name, kind] of COMPLEXITY_KINDS) {
    const content = byKind.get(kind);
    if (!content) {
      missingDocuments.push(kind);
      factors.push({
        name, document_kind: kind, weight: COMPLEXITY_WEIGHTS[name], score: null, status: "not_provided",
        calibration_status: "not_calibrated",
        evidence: {
          status: "not_provided",
          note: `${kind} was not provided; no complexity score was inferred.`,
          sources: [],
        },
      });
      continue;
    }
    let score = 0;
    let calculation = "";
    if (kind === "frd") {
      const requirements = content.requirements?.length ?? 0;
      const rules = content.requirements?.reduce((total, requirement) => total + (requirement.business_rules?.length ?? 0), 0) ?? 0;
      score = requirements + rules;
      calculation = `${requirements} requirements + ${rules} business rules = ${score}`;
    } else if (kind === "nfr") {
      const count = content.requirements?.length ?? 0;
      const high = content.requirements?.filter((requirement) => requirement.severity?.toLowerCase() === "high").length ?? 0;
      const critical = content.requirements?.filter((requirement) => requirement.severity?.toLowerCase() === "critical").length ?? 0;
      score = count + high + 2 * critical;
      calculation = `${count} NFRs + ${high} high-severity increments + 2 × ${critical} critical-severity increments = ${score}`;
    } else if (kind === "ux") {
      const views = content.views?.length ?? 0;
      const states = content.views?.reduce((total, view) => total + (view.states?.length ?? 0), 0) ?? 0;
      score = views + states;
      calculation = `${views} views + ${states} view states = ${score}`;
    } else if (kind === "backend") {
      score = content.integrations?.length ?? 0;
      calculation = `${score} backend integrations = ${score}`;
    } else if (kind === "openapi") {
      score = Object.values(content.paths ?? {}).reduce((total, path) => (
        total + OPENAPI_METHODS.filter((method) => path[method] != null).length
      ), 0);
      calculation = `${score} OpenAPI operations = ${score}`;
    } else if (kind === "database") {
      const entities = content.entities?.length ?? 0;
      const relationships = content.relationships?.length ?? 0;
      score = entities + relationships;
      calculation = `${entities} database entities + ${relationships} relationships = ${score}`;
    } else {
      const tasks = content.tasks?.length ?? 0;
      const dependencies = content.tasks?.reduce((total, task) => total + task.dependencies.length, 0) ?? 0;
      score = tasks + dependencies;
      calculation = `${tasks} Jira tasks + ${dependencies} task dependencies = ${score}`;
    }
    factors.push({
      name, document_kind: kind, weight: COMPLEXITY_WEIGHTS[name], score: String(score), status: "provided",
      calibration_status: "not_calibrated",
      evidence: {
        status: "inferred",
        note: `planning-complexity-v1: ${calculation}`,
        sources: content.sources ?? [],
      },
    });
  }
  return {
    factors,
    missing_documents: missingDocuments,
    calibration_status: "not_calibrated",
    notes: [
      "Rubric planning-complexity-v1 uses structural counts only; scores are not calibrated effort, cost, or elapsed-time estimates.",
      "A missing document has status not_provided and no score; a supplied structure can have a legitimate zero count.",
    ],
  };
}

function taskHours(task: JiraTask) {
  return exactDecimalProduct(task.story_points, task.hours_per_story_point);
}

function topologicalTasks(tasks: JiraTask[]) {
  const taskMap = new Map(tasks.map((task) => [task.id, task]));
  const remaining = tasks.map((task) => task.id);
  const completed = new Set<string>();
  const ordered: JiraTask[] = [];
  while (remaining.length) {
    const index = remaining.findIndex((id) => taskMap.get(id)!.dependencies.every((dependency) => completed.has(dependency)));
    if (index < 0) throw new Error("Jira task dependency cycle prevents delivery-block ordering");
    const [id] = remaining.splice(index, 1);
    completed.add(id);
    ordered.push(taskMap.get(id)!);
  }
  return ordered;
}

function buildJiraBlocks(plan: JiraPlan): DeliveryBlock[] {
  if (plan.delivery_blocks.length) return plan.delivery_blocks;
  const ordered = topologicalTasks(plan.tasks);
  const nextAcceptanceId = Math.max(0, ...plan.tasks.flatMap((task) => task.acceptance_criteria.map((criterion) => {
    const match = /^AC-(\d+)$/.exec(criterion.id);
    return match ? Number(match[1]) : 0;
  }))) + 1;
  const blocks: DeliveryBlock[] = [];
  for (const epic of plan.epics) {
    const tasks = ordered.filter((task) => task.epic_id === epic.id);
    if (!tasks.length) continue;
    const blockNumber = blocks.length + 1;
    const id = `BLOCK-${String(blockNumber).padStart(3, "0")}`;
    const roleHours = new Map<string, string>();
    for (const role of new Set(tasks.map((task) => task.primary_role))) {
      roleHours.set(role, exactDecimalSum(tasks.filter((task) => task.primary_role === role).map(taskHours)));
    }
    let maximum = "0";
    for (const hours of roleHours.values()) if (exceedsBlockCap(hours, maximum)) maximum = hours;
    const leaders = [...roleHours.entries()].filter(([, hours]) => !exceedsBlockCap(hours, maximum) && !exceedsBlockCap(maximum, hours));
    if (leaders.length !== 1) {
      throw new Error(`${id} primary-role hours are tied at ${maximum} across ${leaders.map(([role]) => role).sort().join(", ")}; an explicitly authored block primary_role is required`);
    }
    blocks.push({
      id,
      title: epic.title,
      epic_id: epic.id,
      primary_role: leaders[0][0],
      task_ids: tasks.map((task) => task.id),
      acceptance_criteria: [{
        id: `AC-${String(nextAcceptanceId + blockNumber - 1).padStart(3, "0")}`,
        statement: epic.outcome,
        verification: `Demonstrate the accepted outcome for tasks: ${tasks.map((task) => task.id).join(", ")}`,
      }],
      dependencies: [],
      story_points: exactDecimalSum(tasks.map((task) => task.story_points)),
      hours: exactDecimalSum(tasks.map(taskHours)),
    });
  }
  const assignment = new Map(blocks.flatMap((block) => block.task_ids.map((taskId) => [taskId, block.id])));
  const taskMap = new Map(plan.tasks.map((task) => [task.id, task]));
  for (const block of blocks) {
    for (const taskId of block.task_ids) {
      for (const dependency of taskMap.get(taskId)!.dependencies) {
        const source = assignment.get(dependency)!;
        if (source !== block.id && !block.dependencies.includes(source)) block.dependencies.push(source);
      }
    }
  }
  return blocks;
}

export function PlanningDocuments({ proposalId, onChanged }: Props) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState<PlanningSettings>(EMPTY_SETTINGS);
  const [snapshotId, setSnapshotId] = useState("");
  const [jobId, setJobId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [jsonText, setJsonText] = useState("{}");
  const [jsonError, setJsonError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [engineRunId, setEngineRunId] = useState<string | null>(null);

  const catalog = useQuery({
    queryKey: ["planning-document-catalog", proposalId],
    queryFn: () => api.planningDocumentCatalog(proposalId),
  });
  const saved = catalog.data?.settings;
  const featureEnabled = Boolean(saved && (
    saved.profile !== "general" || saved.kinds.length > 0 || saved.methodology !== "sfp" || saved.max_block_hours !== null
  ));

  useEffect(() => {
    setOpen(false);
    setSnapshotId("");
    setJobId(null);
    setSelectedId(null);
    setEngineRunId(null);
  }, [proposalId]);
  useEffect(() => {
    if (featureEnabled) setOpen(true);
  }, [featureEnabled]);
  useEffect(() => {
    if (saved) setForm({ ...saved, kinds: [...saved.kinds] });
  }, [saved]);

  const documents = useQuery({
    queryKey: ["planning-documents", proposalId],
    queryFn: () => api.planningDocuments(proposalId),
    enabled: open,
  });
  const rows = useMemo(() => documents.data ?? [], [documents.data]);
  const documentByKind = useMemo(() => new Map(rows.map((document) => [document.kind, document])), [rows]);
  const selectedDocument = rows.find((document) => document.id === selectedId) ?? rows[0];
  const selectedVersion = currentVersion(selectedDocument);
  const complexity = useMemo(() => analyzeComplexity(rows), [rows]);
  const selectedContent = selectedDocument?.content as Partial<JiraPlan> | null | undefined;
  const jiraPlan = selectedDocument?.kind === "jira_plan" && selectedContent
    && Array.isArray(selectedContent.epics) && Array.isArray(selectedContent.tasks) && Array.isArray(selectedContent.delivery_blocks)
    ? selectedContent as JiraPlan : null;
  const jiraBlocks = useMemo<{ blocks: DeliveryBlock[]; error: string | null }>(() => {
    if (!jiraPlan) return { blocks: [], error: null };
    try {
      return { blocks: buildJiraBlocks(jiraPlan), error: null };
    } catch (error) {
      return { blocks: [], error: errorDetail(error) };
    }
  }, [jiraPlan]);

  useEffect(() => {
    if (rows.length && !rows.some((document) => document.id === selectedId)) setSelectedId(rows[0].id);
    if (!rows.length) setSelectedId(null);
  }, [rows, selectedId]);
  useEffect(() => {
    setJsonText(JSON.stringify(selectedDocument?.content ?? {}, null, 2));
    setJsonError(null);
    setActionError(null);
    setEngineRunId(null);
  }, [selectedDocument?.id, selectedDocument?.current_version, selectedDocument?.content]);

  const markdown = useQuery({
    queryKey: ["planning-document-markdown", proposalId, selectedDocument?.id, selectedDocument?.current_version],
    queryFn: () => api.planningDocumentDownload(proposalId, selectedDocument!.id, "markdown"),
    enabled: open && Boolean(selectedDocument?.content),
  });

  const settingsDirty = Boolean(saved && !sameSettings(form, saved));
  const invalidateDocuments = () => queryClient.invalidateQueries({ queryKey: ["planning-documents", proposalId] });
  const sourcesChanged = () => {
    invalidateDocuments();
    queryClient.invalidateQueries({ queryKey: ["sources", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["definition", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["proposal", proposalId] });
    onChanged?.();
  };
  const mutationError = (error: unknown) => setActionError(errorDetail(error));

  const settingsMutation = useMutation({
    mutationFn: (applyProfile: boolean) => api.updatePlanningDocumentSettings(
      proposalId,
      applyProfile
        ? { profile: form.profile, apply_profile: true }
        : { ...form, apply_profile: false },
    ),
    onSuccess: (settings) => {
      setForm({ ...settings, kinds: [...settings.kinds] });
      queryClient.setQueryData(["planning-document-catalog", proposalId], (current: unknown) => (
        current && typeof current === "object" ? { ...current, settings } : current
      ));
      queryClient.invalidateQueries({ queryKey: ["proposal", proposalId] });
      setActionError(null);
      toast({ status: "success", title: "Planning settings saved" });
    },
    onError: mutationError,
  });

  const job = useQuery({
    queryKey: ["planning-document-job", proposalId, jobId],
    queryFn: () => api.writeJob(proposalId, jobId!),
    enabled: Boolean(jobId),
    refetchInterval: (query) => ["queued", "running"].includes(query.state.data?.status ?? "") ? 1000 : false,
  });
  const jobData = job.data;
  const jobTerminal = jobData?.status === "completed" || jobData?.status === "failed";
  const generationRun = useQuery({
    queryKey: ["planning-document-generation-run", proposalId, jobData?.agent_run_id],
    queryFn: async () => {
      const runs = await api.proposalRuns(proposalId);
      return runs.find((run) => run.id === jobData?.agent_run_id) ?? null;
    },
    enabled: Boolean(jobTerminal && jobData?.agent_run_id),
  });
  const failures = useMemo(() => {
    try {
      const output = JSON.parse(generationRun.data?.output_json ?? "{}") as { failures?: unknown };
      return output.failures && typeof output.failures === "object" && !Array.isArray(output.failures)
        ? Object.entries(output.failures as Record<string, unknown>).map(([kind, message]) => ({ kind, message: String(message) }))
        : [];
    } catch {
      return [];
    }
  }, [generationRun.data?.output_json]);

  useEffect(() => {
    if (jobTerminal) invalidateDocuments();
  }, [jobTerminal, jobData?.id]);

  const generate = useMutation({
    mutationFn: async () => {
      if (!saved || settingsDirty) throw new Error("Save the planning settings before generating documents.");
      let definitionSnapshotId = snapshotId.trim();
      if (!definitionSnapshotId) {
        const preview = await api.previewDefinition(proposalId);
        const snapshot = await api.createDefinitionSnapshot(proposalId, preview.definition_hash);
        definitionSnapshotId = snapshot.id;
        setSnapshotId(snapshot.id);
      }
      return api.generatePlanningDocuments(proposalId, {
        definition_snapshot_id: definitionSnapshotId,
        kinds: saved.kinds,
      });
    },
    onSuccess: (writeJob) => {
      setJobId(writeJob.id);
      setActionError(null);
    },
    onError: mutationError,
  });

  const edit = useMutation({
    mutationFn: (content: Record<string, unknown>) => api.editPlanningDocument(
      proposalId,
      selectedDocument!.id,
      content,
      selectedDocument!.current_version,
    ),
    onSuccess: () => {
      setActionError(null);
      sourcesChanged();
      toast({ status: "success", title: "New planning document draft saved" });
    },
    onError: mutationError,
  });
  const review = useMutation({
    mutationFn: () => api.reviewPlanningDocument(proposalId, selectedDocument!.id),
    onSuccess: () => {
      setActionError(null);
      sourcesChanged();
      toast({ status: "success", title: "Planning document version reviewed" });
    },
    onError: mutationError,
  });
  const selection = useMutation({
    mutationFn: (selected: boolean) => api.setPlanningDocumentSelection(proposalId, selectedDocument!.id, selected),
    onSuccess: () => {
      setActionError(null);
      sourcesChanged();
    },
    onError: mutationError,
  });
  const jiraRunQuery = useQuery({
    queryKey: ["jira-engine-run", proposalId, engineRunId],
    queryFn: () => api.engineRun(proposalId, engineRunId!),
    enabled: Boolean(engineRunId),
    refetchInterval: (query) => ["queued", "running", "pending", "in_progress"].includes(query.state.data?.status ?? "") ? 1000 : false,
  });
  const createJiraRun = useMutation({
    mutationFn: () => api.createJiraEngineRun(proposalId, selectedDocument!.id, selectedVersion!.id),
    onSuccess: (run) => {
      setEngineRunId(run.id);
      queryClient.setQueryData(["jira-engine-run", proposalId, run.id], run);
      queryClient.invalidateQueries({ queryKey: ["engine-runs", proposalId] });
      queryClient.invalidateQueries({ queryKey: ["engine-run", proposalId] });
      queryClient.invalidateQueries({ queryKey: ["engine-offer", proposalId] });
      setActionError(null);
    },
    onError: mutationError,
  });
  const jiraRun = jiraRunQuery.data ?? createJiraRun.data;
  const jiraRunStatus = jiraRun?.status;
  const jiraRunActive = ["queued", "running", "pending", "in_progress"].includes(jiraRunStatus ?? "");
  useEffect(() => {
    if (!engineRunId || !jiraRunStatus || jiraRunActive) return;
    queryClient.invalidateQueries({ queryKey: ["engine-runs", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["engine-run", proposalId, engineRunId] });
  }, [engineRunId, jiraRunStatus, jiraRunActive, proposalId, queryClient]);

  const saveJson = () => {
    try {
      const content: unknown = JSON.parse(jsonText);
      if (!content || typeof content !== "object" || Array.isArray(content)) {
        setJsonError("Structured content must be one JSON object.");
        return;
      }
      setJsonError(null);
      edit.mutate(content as Record<string, unknown>);
    } catch (error) {
      setJsonError(error instanceof Error ? error.message : "Invalid JSON");
    }
  };

  const documentBusy = edit.isPending || review.isPending || selection.isPending;
  const generateDisabled = !saved || saved.kinds.length === 0 || settingsDirty || generate.isPending
    || job.data?.status === "queued" || job.data?.status === "running";

  return (
    <Box borderWidth="1px" borderRadius="md" p={4} data-testid="planning-documents-panel">
      <Stack spacing={4}>
        <HStack justify="space-between" align="start">
          <Box>
            <Heading size="sm">Planning documents</Heading>
            <Text color="gray.600" fontSize="sm">
              Optional, versioned planning drafts. Reviewed versions can be included as proposal sources.
            </Text>
          </Box>
          <Button
            size="sm"
            variant="outline"
            flexShrink={0}
            aria-expanded={open}
            aria-controls="planning-documents-workspace"
            onClick={() => setOpen((value) => !value)}
          >
            {open ? "Collapse" : "Open planning documents"}
          </Button>
        </HStack>
        {!open && (
          <Text fontSize="sm" color="gray.500">
            Your existing proposal workflow is unchanged until you open this panel and explicitly save planning settings.
          </Text>
        )}
        {catalog.isError && <Text color="red.600">Planning settings could not be loaded: {errorDetail(catalog.error)}</Text>}
        {open && saved && (
          <Stack id="planning-documents-workspace" spacing={5}>
            <Grid templateColumns={{ base: "1fr", md: "2fr 1fr" }} gap={4} alignItems="end">
              <FormControl>
                <FormLabel htmlFor="planning-profile">Document profile</FormLabel>
                <select
                  id="planning-profile"
                  className="select"
                  value={form.profile}
                  onChange={(event) => setForm((current) => ({ ...current, profile: event.target.value as DocumentProfile }))}
                >
                  {PROFILES.map((profile) => <option key={profile.value} value={profile.value}>{profile.label}</option>)}
                </select>
              </FormControl>
              <Button
                colorScheme="blue"
                variant="outline"
                onClick={() => settingsMutation.mutate(true)}
                isLoading={settingsMutation.isPending && settingsMutation.variables === true}
                isDisabled={settingsMutation.isPending}
              >
                Apply profile defaults
              </Button>
            </Grid>
            <Text fontSize="sm" color="gray.500">
              Choosing a profile does not change the proposal. Apply deliberately replaces document selections, methodology and block cap with its defaults.
            </Text>

            <Box>
              <Heading size="xs" mb={3}>Documents to generate</Heading>
              <Grid templateColumns={{ base: "1fr", lg: "1fr 1fr" }} gap={3}>
                {(catalog.data?.items ?? []).map((item) => {
                  const document = documentByKind.get(item.kind);
                  const version = currentVersion(document);
                  const included = Boolean(document?.selected && version?.status === "reviewed");
                  return (
                    <Box key={item.kind} borderWidth="1px" borderRadius="md" p={3}>
                      <Checkbox
                        isChecked={form.kinds.includes(item.kind)}
                        onChange={(event) => setForm((current) => ({
                          ...current,
                          kinds: event.target.checked
                            ? [...current.kinds, item.kind]
                            : current.kinds.filter((kind) => kind !== item.kind),
                        }))}
                      >
                        {item.title}
                      </Checkbox>
                      <Text ml={6} mt={1} fontSize="xs" color="gray.500">
                        {document ? `v${document.current_version} · ${version?.status ?? "draft"} · ${included ? "included" : "not included"}` : "Not generated"}
                      </Text>
                    </Box>
                  );
                })}
              </Grid>
            </Box>

            <Grid templateColumns={{ base: "1fr", md: "1fr 1fr" }} gap={4} alignItems="end">
              <FormControl>
                <FormLabel htmlFor="planning-methodology">Bidding methodology</FormLabel>
                <select
                  id="planning-methodology"
                  className="select"
                  value={form.methodology}
                  onChange={(event) => setForm((current) => ({ ...current, methodology: event.target.value as BiddingMethodology }))}
                >
                  {METHODOLOGIES.map((method) => <option key={method.value} value={method.value}>{method.label}</option>)}
                </select>
              </FormControl>
              <Checkbox
                isChecked={form.max_block_hours === 100}
                onChange={(event) => setForm((current) => ({ ...current, max_block_hours: event.target.checked ? 100 : null }))}
              >
                Cap each coherent delivery block at 100 hours
              </Checkbox>
            </Grid>
            <HStack>
              <Button
                colorScheme="blue"
                onClick={() => settingsMutation.mutate(false)}
                isDisabled={!settingsDirty || settingsMutation.isPending}
                isLoading={settingsMutation.isPending && settingsMutation.variables === false}
              >
                Save planning settings
              </Button>
              {settingsDirty && <Text fontSize="sm" color="orange.600">Unsaved settings are not used for generation.</Text>}
            </HStack>

            <Divider />
            <Stack spacing={3}>
              <Heading size="xs">Generate from a frozen definition</Heading>
              <FormControl>
                <FormLabel htmlFor="planning-snapshot-id">Definition snapshot ID (optional)</FormLabel>
                <Input
                  id="planning-snapshot-id"
                  value={snapshotId}
                  onChange={(event) => setSnapshotId(event.target.value)}
                  placeholder="Create a snapshot from the current reviewed sources"
                />
              </FormControl>
              <HStack align="start" flexWrap="wrap">
                <Button colorScheme="blue" onClick={() => generate.mutate()} isDisabled={generateDisabled} isLoading={generate.isPending}>
                  Generate selected documents
                </Button>
                <Text fontSize="sm" color="gray.500" maxW="620px">
                  Without an ID, Proposer freezes the current definition preview first. Generation creates drafts only; it never reviews them or starts a proposal write.
                </Text>
              </HStack>
              {!saved.kinds.length && <Text fontSize="sm" color="gray.500">Select and save at least one document before generating.</Text>}
              {jobData && (
                <Alert status={jobData.status === "failed" ? "error" : jobData.status === "completed" ? "success" : "info"} borderRadius="md">
                  <AlertIcon />
                  <Box>
                    <Text fontSize="sm" fontWeight="600">Generation job {jobData.status}</Text>
                    <Text fontSize="xs">Job {jobData.id}{jobData.held ? ` · ${jobData.held}` : ""}</Text>
                    {jobData.error && <Text fontSize="sm" mt={1}>{jobData.error}</Text>}
                  </Box>
                </Alert>
              )}
              {job.isError && <Text color="red.600">Job status unavailable: {errorDetail(job.error)}</Text>}
              {failures.map((failure) => (
                <Alert key={failure.kind} status="error" borderRadius="md" data-testid={`planning-error-${failure.kind}`}>
                  <AlertIcon />
                  <Text fontSize="sm"><strong>{documentByKind.get(failure.kind as PlanningDocumentKind)?.title ?? failure.kind}:</strong> {failure.message}</Text>
                </Alert>
              ))}
            </Stack>

            <Divider />
            <Stack spacing={3}>
              <Heading size="xs">Document workspace</Heading>
              {documents.isLoading && <Text color="gray.500">Loading planning documents…</Text>}
              {documents.isError && <Text color="red.600">Documents could not be loaded: {errorDetail(documents.error)}</Text>}
              {!documents.isLoading && !rows.length && <Text color="gray.500">No planning document versions yet.</Text>}
              {rows.length > 0 && (
                <Grid templateColumns={{ base: "1fr", lg: "280px 1fr" }} gap={4} alignItems="start">
                  <Stack spacing={2}>
                    {rows.map((document) => {
                      const version = currentVersion(document);
                      return (
                        <Button
                          key={document.id}
                          variant={document.id === selectedDocument?.id ? "solid" : "outline"}
                          colorScheme={document.id === selectedDocument?.id ? "blue" : "gray"}
                          justifyContent="flex-start"
                          onClick={() => setSelectedId(document.id)}
                          height="auto"
                          py={2}
                          whiteSpace="normal"
                        >
                          <HStack justify="space-between" width="100%" align="start">
                            <Text textAlign="left">{document.title}</Text>
                            <Badge colorScheme={version?.status === "reviewed" ? "green" : "orange"}>{valueLabel(version?.status ?? "draft")}</Badge>
                          </HStack>
                        </Button>
                      );
                    })}
                  </Stack>
                  {selectedDocument && (
                    <Tabs variant="enclosed" isLazy minW={0}>
                      <TabList>
                        <Tab>Document</Tab>
                        {jiraPlan && <Tab>Jira workspace</Tab>}
                      </TabList>
                      <TabPanels>
                        <TabPanel px={0} pt={4}>
                          <Stack spacing={4} minW={0}>
                            <HStack justify="space-between" flexWrap="wrap">
                              <Box>
                                <Heading size="sm">{selectedDocument.title}</Heading>
                                <Text fontSize="sm" color="gray.500">
                                  Version {selectedDocument.current_version} · {selectedVersion?.status ?? "draft"} · {selectedVersion?.channel ?? "owner"} channel
                                </Text>
                              </Box>
                              <Badge colorScheme={selectedDocument.selected && selectedVersion?.status === "reviewed" ? "green" : "gray"}>
                                {selectedDocument.selected && selectedVersion?.status === "reviewed" ? "Included in proposal sources" : "Not included"}
                              </Badge>
                            </HStack>
                            <HStack flexWrap="wrap">
                              <Button
                                size="sm"
                                colorScheme="green"
                                onClick={() => review.mutate()}
                                isDisabled={selectedVersion?.status !== "draft" || documentBusy}
                                isLoading={review.isPending}
                              >
                                Review current version
                              </Button>
                              <Checkbox
                                isChecked={selectedDocument.selected}
                                isDisabled={selectedVersion?.status !== "reviewed" || documentBusy}
                                onChange={(event) => selection.mutate(event.target.checked)}
                              >
                                Include reviewed version in proposal
                              </Checkbox>
                            </HStack>
                            {selectedVersion?.status !== "reviewed" && (
                              <Text fontSize="sm" color="gray.500">Review this exact version before including it. Editing always creates a new draft.</Text>
                            )}
                            <Box>
                              <Heading size="xs" mb={2}>Downloads</Heading>
                              <HStack flexWrap="wrap">
                                {selectedDocument.formats.map((format) => (
                                  <Button
                                    key={format}
                                    as="a"
                                    href={api.planningDocumentDownloadUrl(proposalId, selectedDocument.id, format)}
                                    download
                                    size="sm"
                                    variant="outline"
                                  >
                                    {FORMAT_LABELS[format]}
                                  </Button>
                                ))}
                              </HStack>
                            </Box>
                            <Box>
                              <Heading size="xs" mb={2}>Markdown preview</Heading>
                              {markdown.isLoading && <Text color="gray.500">Loading preview…</Text>}
                              {markdown.isError && <Text color="red.600">Preview unavailable: {errorDetail(markdown.error)}</Text>}
                              {markdown.data !== undefined && (
                                <Box as="pre" whiteSpace="pre-wrap" overflowWrap="anywhere" maxH="420px" overflowY="auto" borderWidth="1px" borderRadius="md" p={3} fontSize="sm" bg="gray.50">
                                  {markdown.data}
                                </Box>
                              )}
                            </Box>
                            {selectedDocument.kind === "jira_register" ? (
                              <Text fontSize="sm" color="gray.600">
                                This register is derived from the current Jira plan. Edit the plan to create a new linked register draft.
                              </Text>
                            ) : (
                              <>
                                <FormControl isInvalid={Boolean(jsonError)}>
                                  <FormLabel htmlFor="planning-json-editor">Structured JSON</FormLabel>
                                  <Textarea
                                    id="planning-json-editor"
                                    aria-label="Structured JSON"
                                    value={jsonText}
                                    onChange={(event) => setJsonText(event.target.value)}
                                    minH="360px"
                                    fontFamily="mono"
                                    fontSize="sm"
                                    isDisabled={documentBusy}
                                  />
                                  {jsonError && <Text color="red.600" fontSize="sm" mt={1}>{jsonError}</Text>}
                                </FormControl>
                                <Button alignSelf="flex-start" colorScheme="blue" onClick={saveJson} isLoading={edit.isPending} isDisabled={documentBusy}>
                                  Save JSON as new draft
                                </Button>
                              </>
                            )}
                          </Stack>
                        </TabPanel>
                        {jiraPlan && (
                          <TabPanel px={0} pt={4}>
                            <Stack spacing={5} data-testid="jira-workspace">
                              <HStack justify="space-between" align="start" flexWrap="wrap">
                                <Box>
                                  <Heading size="sm">Jira and complexity workspace</Heading>
                                  <Text fontSize="sm" color="gray.600">
                                    Current structured Jira version {selectedDocument.current_version}. Story points are not hours and have no universal conversion.
                                  </Text>
                                </Box>
                                <Badge colorScheme={selectedVersion?.status === "reviewed" ? "green" : "orange"}>{valueLabel(selectedVersion?.status ?? "draft")}</Badge>
                              </HStack>
                              <Stack spacing={2} borderWidth="1px" borderRadius="md" p={3}>
                                <HStack flexWrap="wrap">
                                  <Button
                                    colorScheme="blue"
                                    onClick={() => createJiraRun.mutate()}
                                    isLoading={createJiraRun.isPending || jiraRunActive}
                                    isDisabled={selectedVersion?.status !== "reviewed" || saved.methodology !== "story_points" || settingsDirty || createJiraRun.isPending || jiraRunActive}
                                  >
                                    Generate Engine Run
                                  </Button>
                                  <Text fontSize="sm" color="gray.600">Creates a run from reviewed version {selectedVersion?.id}; it does not adopt or offer it automatically.</Text>
                                </HStack>
                                {selectedVersion?.status !== "reviewed" && <Text fontSize="sm" color="orange.700">Review this exact Jira version before generating an engine run.</Text>}
                                {saved.methodology !== "story_points" && <Text fontSize="sm" color="orange.700">Save Story points as the bidding methodology before generating this run.</Text>}
                                {settingsDirty && <Text fontSize="sm" color="orange.700">Save planning settings before generating this run.</Text>}
                                {jiraRun && (
                                  <Alert status={jiraRun.status === "complete" ? "success" : jiraRunActive ? "info" : "warning"} borderRadius="md" data-testid="jira-engine-run-result">
                                    <AlertIcon />
                                    <Box>
                                      <Text fontSize="sm" fontWeight="600">Engine run {jiraRun.status}</Text>
                                      <Text fontSize="xs">Run {jiraRun.id}</Text>
                                      {jiraRun.reason && <Text fontSize="sm">{jiraRun.reason}</Text>}
                                      {Object.entries(jiraRun.outputs.client?.hours ?? {}).map(([percentile, hours]) => (
                                        <Text fontSize="sm" key={percentile}>{percentile}: {hours} hours</Text>
                                      ))}
                                      {jiraRun.status === "complete" && <Text fontSize="sm">Results are available in Engine Runs below for review, adoption and offer selection.</Text>}
                                    </Box>
                                  </Alert>
                                )}
                                {jiraRunQuery.isError && <Text color="red.600" fontSize="sm">Engine run status unavailable: {errorDetail(jiraRunQuery.error)}</Text>}
                              </Stack>

                              <Box>
                                <HStack mb={2}>
                                  <Heading size="xs">Deterministic complexity factors</Heading>
                                  <Badge colorScheme="gray">Not calibrated</Badge>
                                </HStack>
                                <Text fontSize="sm" color="gray.600" mb={2}>{complexity.notes[0]}</Text>
                                <Box overflowX="auto">
                                  <Table size="sm">
                                    <Thead><Tr><Th>Factor</Th><Th>Document</Th><Th isNumeric>Weight</Th><Th isNumeric>Score</Th><Th>State and evidence</Th></Tr></Thead>
                                    <Tbody>
                                      {complexity.factors.map((factor) => (
                                        <Tr key={factor.name} data-testid={`complexity-${factor.document_kind}`}>
                                          <Td>{factor.name}</Td>
                                          <Td>{factor.document_kind}</Td>
                                          <Td isNumeric>{factor.weight}</Td>
                                          <Td isNumeric>{factor.score ?? "—"}</Td>
                                          <Td><Badge colorScheme={factor.status === "provided" ? "blue" : "gray"}>{valueLabel(factor.status)}</Badge><Text fontSize="xs" mt={1}>{factor.evidence.note}</Text></Td>
                                        </Tr>
                                      ))}
                                    </Tbody>
                                  </Table>
                                </Box>
                                <Text fontSize="xs" color="gray.600" mt={2}>{complexity.notes[1]}</Text>
                              </Box>

                              <Box>
                                <Heading size="xs" mb={2}>Epics</Heading>
                                <Stack spacing={2}>
                                  {jiraPlan.epics.map((epic) => (
                                    <Box key={epic.id} borderWidth="1px" borderRadius="md" p={3}>
                                      <Text fontWeight="600">{epic.id} — {epic.title}</Text>
                                      <Text fontSize="sm">{epic.outcome}</Text>
                                      <Text fontSize="xs" color="gray.600">Requirements: {epic.requirement_ids.length ? epic.requirement_ids.join(", ") : "None"}</Text>
                                    </Box>
                                  ))}
                                </Stack>
                              </Box>

                              <Box>
                                <Heading size="xs" mb={2}>Tasks, acceptance and story-point evidence</Heading>
                                <Stack spacing={3}>
                                  {jiraPlan.tasks.map((task) => {
                                    const hours = taskHours(task);
                                    const oversized = saved.max_block_hours !== null && exceedsBlockCap(hours, saved.max_block_hours);
                                    return (
                                      <Box key={task.id} borderWidth="1px" borderRadius="md" p={3} data-testid={`jira-task-${task.id}`}>
                                        <HStack justify="space-between" align="start" flexWrap="wrap">
                                          <Box>
                                            <Text fontWeight="600">{task.id} — {task.title}</Text>
                                            <Text fontSize="xs" color="gray.600">{task.epic_id} · {task.primary_role} · {task.coverage_key}</Text>
                                          </Box>
                                          {saved.max_block_hours !== null && <Badge colorScheme={oversized ? "red" : "green"}>{oversized ? "Over" : "Within"} {saved.max_block_hours}-hour task cap</Badge>}
                                        </HStack>
                                        <Text fontSize="sm" mt={2}>{task.prd_description}</Text>
                                        <Text fontSize="sm" mt={1}>Requirements: {task.requirement_ids.length ? task.requirement_ids.join(", ") : "None"} · Dependencies: {task.dependencies.length ? task.dependencies.join(", ") : "None"}</Text>
                                        <Text fontWeight="600" mt={2}>{task.story_points} story points × {task.hours_per_story_point} hours/point = {hours} hours</Text>
                                        <Text fontSize="sm" mt={1}>{task.evidence_basis.status}: {task.evidence_basis.note}</Text>
                                        {task.evidence_basis.sources.map((source) => (
                                          <Text fontSize="xs" color="gray.600" key={`${source.source_id}-${source.locator}`}>{source.title} · {source.locator} · {source.excerpt}</Text>
                                        ))}
                                        <Text fontSize="sm" fontWeight="600" mt={2}>Acceptance</Text>
                                        <Stack as="ul" pl={5} spacing={1}>
                                          {task.acceptance_criteria.map((criterion) => (
                                            <Text as="li" fontSize="sm" key={criterion.id}>{criterion.id}: {criterion.statement} Verification: {criterion.verification}</Text>
                                          ))}
                                        </Stack>
                                      </Box>
                                    );
                                  })}
                                </Stack>
                              </Box>

                              <Box>
                                <Heading size="xs" mb={2}>Delivery-block totals</Heading>
                                {jiraBlocks.error && <Alert status="error" borderRadius="md"><AlertIcon /><Text fontSize="sm">{jiraBlocks.error}</Text></Alert>}
                                <Stack spacing={3}>
                                  {jiraBlocks.blocks.map((block) => {
                                    const oversized = saved.max_block_hours !== null && exceedsBlockCap(block.hours, saved.max_block_hours);
                                    return (
                                      <Box key={block.id} borderWidth="1px" borderRadius="md" p={3} data-testid={`jira-block-${block.id}`}>
                                        <HStack justify="space-between" align="start" flexWrap="wrap">
                                          <Box><Text fontWeight="600">{block.id} — {block.title}</Text><Text fontSize="xs" color="gray.600">{block.primary_role} · Tasks: {block.task_ids.join(", ")}</Text></Box>
                                          {saved.max_block_hours !== null && <Badge colorScheme={oversized ? "red" : "green"}>{oversized ? "Over" : "Within"} {saved.max_block_hours}-hour cap</Badge>}
                                        </HStack>
                                        <Text fontWeight="600" mt={2}>{block.story_points} story points · {block.hours} hours</Text>
                                        <Text fontSize="sm">Dependencies: {block.dependencies.length ? block.dependencies.join(", ") : "None"}</Text>
                                        <Stack as="ul" pl={5} spacing={1} mt={1}>
                                          {block.acceptance_criteria.map((criterion) => <Text as="li" fontSize="sm" key={criterion.id}>{criterion.id}: {criterion.statement} Verification: {criterion.verification}</Text>)}
                                        </Stack>
                                      </Box>
                                    );
                                  })}
                                </Stack>
                              </Box>
                            </Stack>
                          </TabPanel>
                        )}
                      </TabPanels>
                    </Tabs>
                  )}
                </Grid>
              )}
            </Stack>
            {actionError && (
              <Alert status="error" borderRadius="md">
                <AlertIcon />
                <Text fontSize="sm">{actionError}</Text>
              </Alert>
            )}
          </Stack>
        )}
      </Stack>
    </Box>
  );
}
