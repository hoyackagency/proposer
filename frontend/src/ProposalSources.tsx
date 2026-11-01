import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  AlertIcon,
  Badge,
  Box,
  Button,
  Checkbox,
  FormControl,
  FormLabel,
  Heading,
  HStack,
  Input,
  Stack,
  Tag,
  Text,
  Textarea,
  useToast,
} from "@chakra-ui/react";
import { QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AgentRun, api, DefinitionPreview, errorDetail, HttpError, ProposalSource, SourceUpdate, WriterSettings } from "./api/client";

export const STALE_PREVIEW_MESSAGE = "Sources changed since the preview — review the updated preview";
const DOCUMENT_ACCEPT = ".txt,.md,.csv,.json,.log,.docx";

/** Every recording or source change can change the others and the composed definition; refresh all of them. */
export function invalidateSourceQueries(queryClient: QueryClient, proposalId: string) {
  queryClient.invalidateQueries({ queryKey: ["recordings", proposalId] });
  queryClient.invalidateQueries({ queryKey: ["sources", proposalId] });
  queryClient.invalidateQueries({ queryKey: ["definition", proposalId] });
  // Adding the first source makes the proposal source-backed, which switches the workspace's Generate path.
  queryClient.invalidateQueries({ queryKey: ["proposal", proposalId] });
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return "duration unknown";
  const whole = Math.round(seconds);
  return `${Math.floor(whole / 3600)}:${String(Math.floor((whole % 3600) / 60)).padStart(2, "0")}:${String(whole % 60).padStart(2, "0")}`;
}

/** Speaker labels as the backend renders transcript lines: "[hh:mm:ss] Label: text". */
export function speakerLabels(text: string): string[] {
  const labels = new Set<string>();
  for (const match of text.matchAll(/^\[[^\]\n]+\] ([^:\n]+):/gm)) labels.add(match[1].trim());
  return Array.from(labels);
}

const KIND_LABEL: Record<string, string> = { document: "Document", notes: "Note", conch_transcript: "Meeting transcript" };

type Props = {
  proposalId: string;
  /** The writer settings Generate sends next to the snapshot id (never input_text). */
  writerSettings: () => WriterSettings;
  /** Persist workspace settings before the run (the legacy Generate does the same). */
  beforeGenerate?: () => Promise<unknown>;
  onGenerated?: (run: AgentRun) => void;
  onGenerateError?: (error: unknown) => void;
  /** The legacy meeting_notes input, offered once as a note for review. */
  previousInput?: string;
  /** False on a legacy proposal: no preview or Generate here (the workspace's legacy Generate writes from its own input). */
  sourceBacked?: boolean;
  /** Told when a source-backed generation starts and ends, for the workspace's progress banner. */
  onPendingChange?: (pending: boolean) => void;
};

export function ProposalSources({
  proposalId,
  writerSettings,
  beforeGenerate,
  onGenerated,
  onGenerateError,
  previousInput,
  sourceBacked = true,
  onPendingChange,
}: Props) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const sources = useQuery({ queryKey: ["sources", proposalId], queryFn: () => api.listSources(proposalId) });
  const definition = useQuery({ queryKey: ["definition", proposalId], queryFn: () => api.previewDefinition(proposalId), enabled: sourceBacked });
  const [noteTitle, setNoteTitle] = useState("");
  const [noteText, setNoteText] = useState("");
  const [staleMessage, setStaleMessage] = useState<string | null>(null);
  // The preview fetch that answered the stale 409; the message stays with that preview and clears on the next fetch.
  const [staleShownAt, setStaleShownAt] = useState<number | null>(null);
  const [staleSince, setStaleSince] = useState(0);

  const invalidate = () => invalidateSourceQueries(queryClient, proposalId);
  const onError = (title: string) => (error: unknown) => toast({ status: "error", title, description: errorDetail(error) });

  const update = useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: SourceUpdate }) => api.updateSource(proposalId, id, patch),
    onSettled: invalidate,
    onError: onError("Source not updated"),
  });
  const addDocument = useMutation({
    mutationFn: (file: File) => api.addDocumentSource(proposalId, file),
    onSettled: invalidate,
    onError: onError("Document not added"),
  });
  const addNote = useMutation({
    mutationFn: (note: { title: string; text: string; supersedes_id?: string | null; selected?: boolean }) =>
      api.addNoteSource(proposalId, note),
    onSuccess: () => {
      setNoteTitle("");
      setNoteText("");
    },
    onSettled: invalidate,
    onError: onError("Note not saved"),
  });

  const rows = sources.data ?? [];
  // A revised note keeps its earlier versions for provenance; only the latest version is shown and editable.
  const superseded = new Set(rows.map((row) => row.supersedes_id).filter(Boolean) as string[]);
  const visible = rows.filter((row) => !superseded.has(row.id));
  const active = visible.filter((row) => !row.archived);
  const archived = visible.filter((row) => row.archived);
  const hasNotes = rows.some((row) => row.kind === "notes");

  const move = (index: number, delta: -1 | 1) => {
    const row = active[index];
    const other = active[index + delta];
    if (!row || !other) return;
    // Swap positions; equal positions (legacy rows) are separated so the order actually changes.
    const target = other.position === row.position ? row.position + delta : other.position;
    update.mutate({ id: row.id, patch: { position: Math.max(0, target) } });
    if (other.position !== row.position) update.mutate({ id: other.id, patch: { position: row.position } });
  };

  const generate = useMutation({
    mutationFn: async (preview: DefinitionPreview) => {
      setStaleMessage(null);
      await beforeGenerate?.();
      let snapshotId: string;
      try {
        snapshotId = (await api.createDefinitionSnapshot(proposalId, preview.definition_hash)).id;
      } catch (error) {
        if (error instanceof HttpError && error.status === 409) {
          setStaleMessage(STALE_PREVIEW_MESSAGE);
          setStaleSince(Date.now());
          setStaleShownAt(null);
          invalidate();
          return null;
        }
        throw error;
      }
      return api.writeFromInput(proposalId, { ...writerSettings(), definition_snapshot_id: snapshotId });
    },
    onSuccess: (run) => {
      if (run) onGenerated?.(run);
    },
    onError: (error) => (onGenerateError ? onGenerateError(error) : onError("Proposal generation failed")(error)),
  });

  useEffect(() => {
    onPendingChange?.(generate.isPending);
  }, [generate.isPending, onPendingChange]);

  const previewUpdatedAt = definition.dataUpdatedAt;
  useEffect(() => {
    if (!staleMessage || definition.isFetching) return;
    if (staleShownAt === null) {
      if (previewUpdatedAt >= staleSince) setStaleShownAt(previewUpdatedAt);
    } else if (previewUpdatedAt > staleShownAt) {
      setStaleMessage(null);
      setStaleShownAt(null);
    }
  }, [previewUpdatedAt, definition.isFetching, staleMessage, staleShownAt, staleSince]);

  const previewText = definition.data?.text ?? "";
  const previewLoading = definition.isFetching || !definition.data;
  const listed = useMemo(
    () => (definition.data?.manifest ?? []).filter((entry) => typeof entry.source_id === "string"),
    [definition.data?.manifest],
  );

  return (
    <Box className="proposal-sources" borderWidth="1px" borderRadius="md" p={4}>
      <Stack spacing={4}>
        <Heading size="sm">Proposal Sources</Heading>
        <Text color="gray.600" fontSize="sm">
          Saved documents, notes and reviewed meeting transcripts. Included sources compose the definition the writer receives.
        </Text>

        {previousInput?.trim() && !hasNotes && (
          <Alert status="info" borderRadius="md">
            <AlertIcon />
            <HStack justify="space-between" width="100%" flexWrap="wrap">
              <Text fontSize="sm">
                This proposal has earlier General Input ({previousInput.trim().length.toLocaleString()} chars). It is imported
                as an excluded note: review it before including it, since it may repeat the smartform answers.
              </Text>
              <Button
                size="sm"
                onClick={() => addNote.mutate({ title: "Previous input", text: previousInput.trim(), selected: false })}
                isLoading={addNote.isPending}
              >
                Import previous input as a note for review
              </Button>
            </HStack>
          </Alert>
        )}

        {sources.isError && <Text color="red.600">Sources could not be loaded: {errorDetail(sources.error)}</Text>}
        {active.length === 0 && !sources.isLoading && <Text color="gray.500">No sources yet.</Text>}
        {active.map((source, index) => (
          <SourceCard
            key={source.id}
            source={source}
            isFirst={index === 0}
            isLast={index === active.length - 1}
            busy={update.isPending}
            onUpdate={(patch) => update.mutate({ id: source.id, patch })}
            onMove={(delta) => move(index, delta)}
            onSaveNoteVersion={(text) => addNote.mutate({ title: source.title, text, supersedes_id: source.id })}
          />
        ))}
        {archived.length > 0 && (
          <Stack spacing={1}>
            <Text fontWeight="600" fontSize="sm">Archived</Text>
            {archived.map((source) => (
              <HStack key={source.id} justify="space-between">
                <Text fontSize="sm">{KIND_LABEL[source.kind] ?? source.kind}: {source.title}</Text>
                <Button size="xs" variant="outline" onClick={() => update.mutate({ id: source.id, patch: { archived: false } })}>
                  Restore
                </Button>
              </HStack>
            ))}
          </Stack>
        )}

        <FormControl>
          <FormLabel>Add a document</FormLabel>
          <Input
            type="file"
            accept={DOCUMENT_ACCEPT}
            onChange={(event) => {
              const file = event.currentTarget.files?.[0];
              if (file) addDocument.mutate(file);
              event.currentTarget.value = "";
            }}
          />
          <Text fontSize="xs" color="gray.500" mt={1}>.txt, .md, .csv, .json, .log or .docx. PDF is not supported; paste its text as a note.</Text>
        </FormControl>

        <Stack spacing={2}>
          <FormControl>
            <FormLabel>Note title</FormLabel>
            <Input value={noteTitle} onChange={(event) => setNoteTitle(event.target.value)} placeholder="Call notes, requirements…" />
          </FormControl>
          <FormControl>
            <FormLabel>Note text</FormLabel>
            <Textarea value={noteText} onChange={(event) => setNoteText(event.target.value)} />
          </FormControl>
          <Button
            alignSelf="flex-start"
            size="sm"
            onClick={() => addNote.mutate({ title: noteTitle.trim(), text: noteText })}
            isDisabled={!noteTitle.trim() || !noteText.trim()}
            isLoading={addNote.isPending}
          >
            Add note
          </Button>
        </Stack>

        {!sourceBacked && (
          <Text fontSize="sm" color="gray.500">
            Adding a source switches this proposal to source-backed generation: Generate then writes from the definition preview shown here.
          </Text>
        )}
        {sourceBacked && (
          <>
            <Box>
              <Heading size="xs" mb={2}>Definition preview</Heading>
              {definition.isError ? (
                <Text color="red.600">Preview unavailable: {errorDetail(definition.error)}</Text>
              ) : (
                <Stack spacing={2}>
                  <Text fontSize="sm" color="gray.600">
                    {(definition.data?.chars ?? 0).toLocaleString()} characters · {listed.length} included source{listed.length === 1 ? "" : "s"}
                  </Text>
                  {listed.length > 0 && (
                    <Stack spacing={0}>
                      {listed.map((entry) => (
                        <Text key={String(entry.source_id)} fontSize="sm">
                          {KIND_LABEL[String(entry.kind)] ?? String(entry.kind)}: {String(entry.title)} (revision {String(entry.revision ?? "").slice(0, 12)})
                        </Text>
                      ))}
                    </Stack>
                  )}
                  <Box as="pre" whiteSpace="pre-wrap" maxH="360px" overflowY="auto" borderWidth="1px" borderRadius="md" p={3} fontSize="sm" bg="gray.50">
                    {previewText || "The definition is empty: answer the smartform or include a source."}
                  </Box>
                </Stack>
              )}
            </Box>
            {staleMessage && (
              <Alert status="warning" borderRadius="md">
                <AlertIcon />
                {staleMessage}
              </Alert>
            )}
            <HStack>
              <Button
                colorScheme="blue"
                alignSelf="flex-start"
                onClick={() => definition.data && generate.mutate(definition.data)}
                isDisabled={previewLoading || !previewText.trim() || generate.isPending}
                isLoading={generate.isPending}
              >
                Generate Proposal
              </Button>
              <Text fontSize="sm" color="gray.500">Writes from exactly the preview above.</Text>
            </HStack>
          </>
        )}
      </Stack>
    </Box>
  );
}

function SourceCard({
  source,
  isFirst,
  isLast,
  busy,
  onUpdate,
  onMove,
  onSaveNoteVersion,
}: {
  source: ProposalSource;
  isFirst: boolean;
  isLast: boolean;
  busy: boolean;
  onUpdate: (patch: SourceUpdate) => void;
  onMove: (delta: -1 | 1) => void;
  onSaveNoteVersion: (text: string) => void;
}) {
  const isTranscript = source.kind === "conch_transcript";
  const [draft, setDraft] = useState(source.text);
  const speakers = useMemo(() => (isTranscript ? speakerLabels(source.text) : []), [isTranscript, source.text]);
  const canInclude = !isTranscript || source.reviewed;
  return (
    <Box borderWidth="1px" borderRadius="md" p={3}>
      <Stack spacing={2}>
        <HStack justify="space-between" flexWrap="wrap">
          <HStack>
            <Badge>{KIND_LABEL[source.kind] ?? source.kind}</Badge>
            <Text fontWeight="700">{source.title}</Text>
            {isTranscript && <Badge colorScheme={source.reviewed ? "green" : "orange"}>{source.reviewed ? "Reviewed" : "Not reviewed"}</Badge>}
          </HStack>
          <HStack>
            <Button size="xs" variant="outline" aria-label={`Move ${source.title} up`} onClick={() => onMove(-1)} isDisabled={isFirst || busy}>
              Up
            </Button>
            <Button size="xs" variant="outline" aria-label={`Move ${source.title} down`} onClick={() => onMove(1)} isDisabled={isLast || busy}>
              Down
            </Button>
            <Button size="xs" variant="outline" onClick={() => onUpdate({ archived: true })} isDisabled={busy}>
              Archive
            </Button>
          </HStack>
        </HStack>
        {isTranscript && (
          <>
            <Text fontSize="sm" color="gray.600">
              {formatDuration(source.duration_seconds)} · job {source.job_id ?? "unknown"} · attempt {source.attempt ?? "?"} · revision {source.revision.slice(0, 12)}
            </Text>
            {speakers.length > 0 && <Text fontSize="sm">Speakers: {speakers.join(", ")}</Text>}
            {source.warnings.length > 0 && (
              <HStack flexWrap="wrap">
                {source.warnings.map((warning) => (
                  <Tag key={warning} colorScheme="orange" size="sm">{warning}</Tag>
                ))}
              </HStack>
            )}
          </>
        )}
        {!isTranscript && (
          <Text fontSize="sm" color="gray.600">{source.chars.toLocaleString()} chars · revision {source.revision.slice(0, 12)}</Text>
        )}
        {source.kind === "notes" ? (
          <Stack spacing={2}>
            <Textarea aria-label={`${source.title} text`} value={draft} onChange={(event) => setDraft(event.target.value)} minH="160px" />
            <Button
              size="sm"
              alignSelf="flex-start"
              onClick={() => onSaveNoteVersion(draft)}
              isDisabled={busy || !draft.trim() || draft.trim() === source.text.trim()}
            >
              Save as new version
            </Button>
          </Stack>
        ) : (
          <Box as="pre" whiteSpace="pre-wrap" maxH="320px" overflowY="auto" borderWidth="1px" borderRadius="md" p={2} fontSize="sm">
            {source.text}
          </Box>
        )}
        <HStack spacing={4}>
          {isTranscript && !source.reviewed && (
            <Button size="sm" onClick={() => onUpdate({ reviewed: true })} isDisabled={busy}>
              Mark reviewed
            </Button>
          )}
          <Checkbox
            isChecked={source.selected}
            isDisabled={!canInclude || busy}
            onChange={(event) => onUpdate({ selected: event.target.checked })}
          >
            Include
          </Checkbox>
          {!canInclude && <Text fontSize="xs" color="gray.500">Review the transcript before including it.</Text>}
        </HStack>
      </Stack>
    </Box>
  );
}
