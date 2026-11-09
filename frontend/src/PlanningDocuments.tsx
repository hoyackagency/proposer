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
  Text,
  Textarea,
  useToast,
} from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api,
  errorDetail,
  type BiddingMethodology,
  type DocumentProfile,
  type PlanningDocument,
  type PlanningDocumentKind,
  type PlanningDownloadFormat,
  type PlanningSettings,
} from "./api/client";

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

  useEffect(() => {
    if (rows.length && !rows.some((document) => document.id === selectedId)) setSelectedId(rows[0].id);
    if (!rows.length) setSelectedId(null);
  }, [rows, selectedId]);
  useEffect(() => {
    setJsonText(JSON.stringify(selectedDocument?.content ?? {}, null, 2));
    setJsonError(null);
    setActionError(null);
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
                            <Badge colorScheme={version?.status === "reviewed" ? "green" : "orange"}>{version?.status ?? "draft"}</Badge>
                          </HStack>
                        </Button>
                      );
                    })}
                  </Stack>
                  {selectedDocument && (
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
                    </Stack>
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
