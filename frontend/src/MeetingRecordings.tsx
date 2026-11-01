import { useEffect, useRef, useState } from "react";
import {
  Alert,
  AlertDialog,
  AlertDialogBody,
  AlertDialogContent,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogOverlay,
  AlertIcon,
  Badge,
  Box,
  Button,
  FormControl,
  FormLabel,
  Grid,
  Heading,
  HStack,
  Input,
  Stack,
  Text,
  useToast,
} from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail, Recording } from "./api/client";
import { invalidateSourceQueries } from "./ProposalSources";

const POLL_MS = 5_000;
const ACTIVE_EXECUTION = new Set(["queued", "running", "cancel_requested"]);

/** Whether a recording can still change without user action (so the list keeps polling). Rejected, lost and
 * settled jobs (terminal, interrupted) are not polled. */
export function recordingIsActive(recording: Recording): boolean {
  return (
    recording.outcome === "uploading" ||
    recording.outcome === "unknown" ||
    ACTIVE_EXECUTION.has(recording.execution_state ?? "") ||
    recording.import_state === "pending"
  );
}

type Label = { text: string; color: string };

/** The job state label (guide section 8). Transcript availability is reported separately by transcriptLabel. */
export function recordingStateLabel(recording: Recording): Label {
  if (recording.outcome === "uploading") return { text: "Uploading", color: "blue" };
  if (recording.outcome === "unknown") return { text: "Outcome unknown — reconciling", color: "orange" };
  if (recording.outcome === "rejected") return { text: `Rejected: ${recording.error ?? "Conch refused the upload"}`, color: "red" };
  if (recording.outcome === "lost") return { text: `Lost: ${recording.error ?? "the upload could not be confirmed"}`, color: "red" };
  switch (recording.execution_state) {
    case "held":
      return { text: "Awaiting approval", color: "purple" };
    case "queued":
      return { text: "Queued", color: "blue" };
    case "running":
      return { text: "Processing", color: "blue" };
    case "cancel_requested":
      return { text: "Cancellation requested", color: "orange" };
    case "interrupted":
      return { text: "Interrupted", color: "red" };
  }
  switch (recording.remote_status) {
    case "cancelled":
      return { text: "Cancelled", color: "gray" };
    case "failed":
      return { text: "Failed", color: "red" };
    case "interrupted":
      return { text: "Interrupted", color: "red" };
    case "complete":
    case "completed":
      return { text: "Completed", color: "green" };
  }
  return { text: recording.remote_status || recording.execution_state || "Status unknown", color: "gray" };
}

export function transcriptLabel(recording: Recording): Label | null {
  if (recording.import_state === "imported") return { text: "Transcript available", color: "green" };
  if (recording.import_state === "pending" && recording.import_error)
    return { text: `Import retrying: ${recording.import_error}`, color: "orange" };
  if (recording.import_state === "pending") return { text: "Transcript importing", color: "blue" };
  if (recording.import_state === "failed") return { text: `Import failed: ${recording.import_error ?? "unknown error"}`, color: "red" };
  return null;
}

function formatBytes(bytes: number | null | undefined): string {
  if (!bytes) return "";
  if (bytes >= 1_073_741_824) return `${(bytes / 1_073_741_824).toFixed(1)} GB`;
  if (bytes >= 1_048_576) return `${(bytes / 1_048_576).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function MeetingRecordings({ proposalId }: { proposalId: string }) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const capabilities = useQuery({ queryKey: ["conch-capabilities"], queryFn: api.conchCapabilities, staleTime: 60_000, retry: false });
  const usable = Boolean(capabilities.data?.enabled && capabilities.data?.ok);
  const recordings = useQuery({
    queryKey: ["recordings", proposalId],
    queryFn: () => api.listRecordings(proposalId),
    enabled: usable,
    refetchInterval: (query) => ((query.state.data ?? []).some(recordingIsActive) ? POLL_MS : false),
  });
  const [file, setFile] = useState<File | null>(null);
  const [title, setTitle] = useState("");
  const [language, setLanguage] = useState("");
  const [speakers, setSpeakers] = useState("");
  const [jobId, setJobId] = useState("");
  const [confirming, setConfirming] = useState<Recording | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);

  const invalidate = () => invalidateSourceQueries(queryClient, proposalId);
  // A transcript imported by the inbox worker shows up through polling; refresh the sources, the preview and the
  // proposal with it (the import makes the proposal source-backed, which switches the workspace's Generate path).
  const importedKey = (recordings.data ?? []).flatMap((recording) => recording.transcript_source_ids).sort().join(",");
  useEffect(() => {
    if (importedKey) invalidateSourceQueries(queryClient, proposalId);
  }, [importedKey, proposalId, queryClient]);
  const onError = (title: string) => (error: unknown) => toast({ status: "error", title, description: errorDetail(error) });

  const upload = useMutation({
    mutationFn: (chosen: File) =>
      api.uploadRecording(proposalId, chosen, {
        title,
        language_hint: language,
        speaker_count_hint: speakers.trim() ? Number(speakers) : null,
      }),
    onSuccess: (recording) => {
      setFile(null);
      setTitle("");
      setLanguage("");
      setSpeakers("");
      if (fileInput.current) fileInput.current.value = "";
      toast({
        status: recording.outcome === "unknown" ? "warning" : "success",
        title: recording.outcome === "unknown" ? "Upload outcome unknown — reconciling" : "Recording uploaded; awaiting approval",
      });
    },
    onSettled: invalidate,
    onError: onError("Recording not uploaded"),
  });
  const start = useMutation({
    mutationFn: (recording: Recording) => api.startRecording(proposalId, recording.id, recording.attempt),
    onSettled: invalidate,
    onError: onError("Transcription not started"),
  });
  const cancel = useMutation({
    mutationFn: (recording: Recording) => api.cancelRecording(proposalId, recording.id),
    onSettled: invalidate,
    onError: onError("Cancel not sent"),
  });
  const retry = useMutation({
    mutationFn: (recording: Recording) => api.retryRecording(proposalId, recording.id),
    onSettled: invalidate,
    onError: onError("Retry not created"),
  });
  const reconcile = useMutation({
    mutationFn: (recording: Recording) => api.reconcileRecording(proposalId, recording.id),
    onSettled: invalidate,
    onError: onError("Reconcile failed"),
  });
  const importJob = useMutation({
    mutationFn: (id: string) => api.importRecordingSource(proposalId, id),
    onSuccess: () => {
      setJobId("");
      toast({ status: "success", title: "Transcript imported; review it before including it" });
    },
    onSettled: invalidate,
    onError: onError("Recording not imported"),
  });

  if (!capabilities.data?.enabled) return null;
  if (!capabilities.data.ok) {
    return (
      <Alert status="warning" borderRadius="md">
        <AlertIcon />
        Meeting recordings are unavailable: {capabilities.data.error ?? "Conch is not reachable"}
      </Alert>
    );
  }

  const confirmStart = () => {
    if (confirming) start.mutate(confirming);
    setConfirming(null);
  };

  return (
    <Box className="meeting-recordings" borderWidth="1px" borderRadius="md" p={4}>
      <Stack spacing={4}>
        <HStack justify="space-between">
          <Heading size="sm">Meeting Recordings</Heading>
          <Button size="xs" variant="outline" onClick={invalidate} isLoading={recordings.isFetching}>
            Refresh
          </Button>
        </HStack>
        <Text color="gray.600" fontSize="sm">
          Uploads are held on the Conch server until you start transcription. Transcripts arrive as sources to review below.
        </Text>
        <Grid templateColumns={{ base: "1fr", md: "1fr 1fr" }} gap={3}>
          <FormControl>
            <FormLabel>Recording file</FormLabel>
            <Input ref={fileInput} type="file" accept="audio/*,video/*" onChange={(event) => setFile(event.currentTarget.files?.[0] ?? null)} />
            {capabilities.data.max_upload_bytes ? (
              <Text fontSize="xs" color="gray.500" mt={1}>Up to {formatBytes(capabilities.data.max_upload_bytes)}.</Text>
            ) : null}
          </FormControl>
          <FormControl>
            <FormLabel>Title</FormLabel>
            <Input value={title} onChange={(event) => setTitle(event.target.value)} />
          </FormControl>
          <FormControl>
            <FormLabel>Language hint</FormLabel>
            <Input value={language} onChange={(event) => setLanguage(event.target.value)} placeholder="en" />
          </FormControl>
          <FormControl>
            <FormLabel>Speaker count hint</FormLabel>
            <Input type="number" min={1} value={speakers} onChange={(event) => setSpeakers(event.target.value)} />
          </FormControl>
        </Grid>
        <Button alignSelf="flex-start" size="sm" onClick={() => file && upload.mutate(file)} isDisabled={!file} isLoading={upload.isPending}>
          Upload recording
        </Button>

        {recordings.isError && <Text color="red.600">Recordings could not be loaded: {errorDetail(recordings.error)}</Text>}
        {(recordings.data ?? []).map((recording) => {
          const state = recordingStateLabel(recording);
          const transcript = transcriptLabel(recording);
          const held = recording.outcome === "submitted" && recording.execution_state === "held";
          const cancellable = recording.outcome === "submitted" && ["held", "queued", "running"].includes(recording.execution_state ?? "");
          const retryable =
            recording.outcome === "submitted" &&
            (recording.execution_state === "interrupted" ||
              (["failed", "cancelled"].includes(recording.remote_status ?? "") && [null, undefined, "terminal"].includes(recording.execution_state)));
          return (
            <Box key={recording.id} borderWidth="1px" borderRadius="md" p={3}>
              <Stack spacing={2}>
                <HStack justify="space-between" flexWrap="wrap">
                  <Stack spacing={0}>
                    <Text fontWeight="700">{recording.title || recording.filename}</Text>
                    <Text fontSize="xs" color="gray.500">
                      {recording.filename} · {formatBytes(recording.size_bytes)} · attempt {recording.attempt}
                      {recording.job_id ? ` · job ${recording.job_id}` : ""}
                    </Text>
                  </Stack>
                  <HStack flexWrap="wrap">
                    <Badge colorScheme={state.color} whiteSpace="normal">{state.text}</Badge>
                    {transcript && <Badge colorScheme={transcript.color} whiteSpace="normal">{transcript.text}</Badge>}
                    {recording.stale && <Badge colorScheme="yellow">Status may be out of date</Badge>}
                  </HStack>
                </HStack>
                {recording.error && !["rejected", "lost"].includes(recording.outcome) && <Text fontSize="sm" color="red.600">{recording.error}</Text>}
                <HStack flexWrap="wrap">
                  {held && (
                    <Button size="sm" colorScheme="blue" onClick={() => setConfirming(recording)} isLoading={start.isPending && start.variables?.id === recording.id}>
                      Start transcription
                    </Button>
                  )}
                  {cancellable && (
                    <Button size="sm" variant="outline" onClick={() => cancel.mutate(recording)} isLoading={cancel.isPending && cancel.variables?.id === recording.id}>
                      Cancel job
                    </Button>
                  )}
                  {retryable && (
                    <Button size="sm" variant="outline" onClick={() => retry.mutate(recording)} isLoading={retry.isPending && retry.variables?.id === recording.id}>
                      Retry (held)
                    </Button>
                  )}
                  {recording.outcome === "unknown" && (
                    <Button size="sm" variant="outline" onClick={() => reconcile.mutate(recording)} isLoading={reconcile.isPending && reconcile.variables?.id === recording.id}>
                      Reconcile now
                    </Button>
                  )}
                </HStack>
              </Stack>
            </Box>
          );
        })}

        <HStack align="end">
          <FormControl>
            <FormLabel>Import an existing Conch job</FormLabel>
            <Input value={jobId} onChange={(event) => setJobId(event.target.value)} placeholder="Conch job id" />
          </FormControl>
          <Button size="sm" onClick={() => importJob.mutate(jobId.trim())} isDisabled={!jobId.trim()} isLoading={importJob.isPending}>
            Import transcript
          </Button>
        </HStack>
      </Stack>

      <AlertDialog isOpen={confirming !== null} leastDestructiveRef={cancelRef} onClose={() => setConfirming(null)}>
        <AlertDialogOverlay>
          <AlertDialogContent>
            <AlertDialogHeader>Start transcription</AlertDialogHeader>
            <AlertDialogBody>
              {confirming
                ? `Start transcription of ${confirming.filename} (attempt ${confirming.attempt})? This runs GPU processing on the Conch server.`
                : ""}
            </AlertDialogBody>
            <AlertDialogFooter>
              <Button ref={cancelRef} onClick={() => setConfirming(null)}>
                Cancel
              </Button>
              <Button colorScheme="blue" ml={3} onClick={confirmStart}>
                Start transcription
              </Button>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialogOverlay>
      </AlertDialog>
    </Box>
  );
}
