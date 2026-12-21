// frontend/src/VisualsPanel.tsx
import { AlertDialog, AlertDialogBody, AlertDialogContent, AlertDialogFooter, AlertDialogHeader, AlertDialogOverlay, Badge, Box, Button, HStack, Image, Input, Link, SimpleGrid, Spinner, Stack, Switch, Text, Textarea, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { fileLink, useFileUrl } from "./auth/files";
import { api, errorDetail, visualImageUrl, type VisualCandidate, type VisualSlot, type VisualState } from "./api/client";
import { valueLabel } from "./labels";

const STATUS_COLOR: Record<VisualSlot["status"], string> = {
  approved: "green", skipped: "gray", generating: "blue", choose: "orange", failed: "red", empty: "gray",
};
const PLACEMENT: Record<string, string> = {
  cover: "Cover art, between the navy band and the “Prepared for” block (3:1)",
};
// Any retired slot (an older proposal's banner or concept) gets this one line instead of a placement.
const LEGACY_PLACEMENT = "Retired slot: shown for reference, not placed in exports";
// The retired ratios stay so the tiles of a legacy slot keep their shape.
const RATIO: Record<string, number> = { cover: 3, banner_overview: 4, banner_issues: 4, banner_solutions: 4, concept_1: 16 / 9, concept_2: 16 / 9 };

type OnError = (title: string) => (error: unknown) => void;

// Work in flight is read from the candidates themselves: a pick makes the slot status "approved", which hides
// queued or submitted candidates (so counts.generating stays 0 while Regenerate on a picked slot is running).
const candidateInFlight = (candidate: VisualCandidate): boolean => candidate.status === "queued" || candidate.status === "submitted";
const inFlight = (slot: VisualSlot): boolean => slot.candidates.some(candidateInFlight);

// Poll while scenes are being written, images are in flight, or an automatic review holds the Generate/Regenerate lock.
function busy(state?: VisualState): boolean {
  return Boolean(state && (state.request?.active || state.slots.some(inFlight) || state.review_in_progress));
}

export function VisualsPanel({ proposalId, onChanged }: { proposalId: string; onChanged?: () => void }) {
  const toast = useToast();
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: ["visuals", proposalId],
    queryFn: () => api.visuals(proposalId),
    refetchInterval: (q) => (busy(q.state.data) ? 5000 : false),
  });
  const state = query.data;
  const apply = (next: VisualState) => {
    queryClient.setQueryData(["visuals", proposalId], next);
    queryClient.invalidateQueries({ queryKey: ["llm-calls", proposalId] });
    onChanged?.();
  };
  const onError: OnError = (title) => (error) => toast({ status: "error", title, description: errorDetail(error) });
  const generate = useMutation({ mutationFn: () => api.generateVisuals(proposalId), onSuccess: apply, onError: onError("Could not start visuals") });
  const toggle = useMutation({
    mutationFn: (value: boolean) => api.updateProposal(proposalId, { include_visuals: value }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["visuals", proposalId] });
      queryClient.invalidateQueries({ queryKey: ["llm-calls", proposalId] });
      onChanged?.();
    },
    onError: onError("Could not save the visuals setting"),
  });
  if (!state) {
    return query.isError ? <Text color="red.600">Visuals could not be loaded: {errorDetail(query.error)}</Text> : null;
  }
  const reason = !state.standard ? "Visuals need a standard proposal with a draft"
    : state.review_in_progress ? "Wait for the automatic review to finish"
    : state.request?.active ? "Visuals are already being generated" : undefined;
  return (
    <Box borderWidth="1px" borderRadius="md" p={4}>
      <HStack justify="space-between" mb={2}>
        <Text fontWeight="700">Visuals</Text>
        <HStack>
          <Text fontSize="sm">Include in documents</Text>
          <Switch isChecked={state.include_visuals} onChange={(event) => toggle.mutate(event.target.checked)} isDisabled={toggle.isPending} />
        </HStack>
      </HStack>
      <HStack mb={3} spacing={3} flexWrap="wrap">
        <Button size="sm" colorScheme="blue" onClick={() => generate.mutate()} isLoading={generate.isPending} isDisabled={Boolean(reason)} title={reason}>
          Generate visuals
        </Button>
        <StatusLine state={state} />
      </HStack>
      <Stack spacing={4}>
        {state.slots.map((slot) => (
          <SlotCard key={slot.slot} proposalId={proposalId} slot={slot} locked={state.review_in_progress} onState={apply} onError={onError} />
        ))}
      </Stack>
    </Box>
  );
}

function StatusLine({ state }: { state: VisualState }) {
  const generating = state.slots.reduce((total, slot) => total + slot.candidates.filter(candidateInFlight).length, 0);
  if (state.request?.active) {
    return <HStack><Spinner size="sm" /><Text fontSize="sm">Writing scenes…</Text></HStack>;
  }
  if (generating > 0) {
    return <HStack><Spinner size="sm" /><Text fontSize="sm">{generating} generating</Text></HStack>;
  }
  if (state.request?.status === "failed") {
    return <Text fontSize="sm" color="red.600">Last generation failed: {state.request.error}</Text>;
  }
  if (state.counts.choose > 0) {
    return <Text fontSize="sm" color="orange.600">{state.counts.choose} waiting for your pick</Text>;
  }
  return null;
}

function SlotCard({ proposalId, slot, locked, onState, onError }: {
  proposalId: string;
  slot: VisualSlot;
  locked: boolean;
  onState: (next: VisualState) => void;
  onError: OnError;
}) {
  const [scene, setScene] = useState(slot.scene ?? "");
  const [caption, setCaption] = useState(slot.caption ?? "");
  useEffect(() => setScene(slot.scene ?? ""), [slot.scene]);
  useEffect(() => setCaption(slot.caption ?? ""), [slot.caption]);
  const sceneChanged = scene !== (slot.scene ?? "");
  const captionChanged = slot.kind === "concept" && caption !== (slot.caption ?? "");
  const save = useMutation({
    mutationFn: () => api.updateVisualSlot(proposalId, slot.slot, {
      ...(sceneChanged ? { scene } : {}),
      ...(captionChanged ? { caption } : {}),
    }),
    onSuccess: onState,
    onError: onError("Could not save the slot"),
  });
  const regenerate = useMutation({
    mutationFn: () => api.regenerateVisual(proposalId, slot.slot, sceneChanged ? scene : undefined),
    onSuccess: onState,
    onError: onError("Could not regenerate"),
  });
  const pick = useMutation({
    mutationFn: (candidateId: string | null) => api.pickVisual(proposalId, slot.slot, candidateId),
    onSuccess: onState,
    onError: onError("Could not save the pick"),
  });
  const skip = useMutation({
    mutationFn: (value: boolean) => api.updateVisualSlot(proposalId, slot.slot, { skipped: value }),
    onSuccess: onState,
    onError: onError("Could not update the slot"),
  });
  const retry = useMutation({
    mutationFn: () => api.retryCover(proposalId, undefined),
    onSuccess: onState,
    onError: onError("Could not retry the cover"),
  });
  const generating = slot.status === "generating";
  // A retired slot is read-only: no scene, no Save, no Regenerate, no Skip, no "Use this". Its pick can still be cleared.
  const legacy = Boolean(slot.legacy);
  const newest = slot.candidates.slice(0, 2);
  const older = slot.candidates.slice(2);
  return (
    <Box borderWidth="1px" borderRadius="md" p={3}>
      <HStack justify="space-between" mb={1}>
        <HStack>
          <Text fontWeight="600">{slot.label}</Text>
          <Badge colorScheme={STATUS_COLOR[slot.status]}>{slot.status === "choose" ? "Pick one" : valueLabel(slot.status)}</Badge>
          {legacy && <Badge colorScheme="gray" variant="outline">Legacy</Badge>}
        </HStack>
        <HStack>
          {slot.approved_candidate_id && (
            <Button size="xs" variant="ghost" onClick={() => pick.mutate(null)} isLoading={pick.isPending}>Clear pick</Button>
          )}
          {/* A pick outranks a skip: the image stays in the document. So Skip is offered only while the slot has no pick
              (clear the pick first), and Unskip always shows so a skipped flag can still be cleared. */}
          {legacy ? null : slot.skipped ? (
            <Button size="xs" variant="ghost" onClick={() => skip.mutate(false)} isLoading={skip.isPending}>Unskip</Button>
          ) : !slot.approved_candidate_id ? (
            <Button size="xs" variant="ghost" onClick={() => skip.mutate(true)} isLoading={skip.isPending}>Skip slot</Button>
          ) : null}
        </HStack>
      </HStack>
      {!legacy && <JudgeNote slot={slot} onRetry={() => retry.mutate()} retrying={retry.isPending}
        disabled={generating || inFlight(slot) || locked} title={locked ? "Wait for the automatic review to finish" : undefined} />}
      <Text fontSize="xs" color="gray.600" mb={2}>{legacy ? LEGACY_PLACEMENT : PLACEMENT[slot.slot]}</Text>
      {!legacy && (
        <>
          <Textarea size="sm" rows={3} value={scene} onChange={(event) => setScene(event.target.value)}
            placeholder="Scene (the art director writes it when you generate)" isDisabled={generating} />
          {slot.kind === "concept" && (
            <Input size="sm" mt={2} value={caption} maxLength={100} onChange={(event) => setCaption(event.target.value)}
              placeholder="Caption (shown as “Concept: …”)" isDisabled={generating} />
          )}
          <HStack mt={2}>
            <Button size="xs" onClick={() => save.mutate()} isLoading={save.isPending} isDisabled={generating || !(sceneChanged || captionChanged)}>Save</Button>
            <Button size="xs" colorScheme="blue" variant="outline" onClick={() => regenerate.mutate()} isLoading={regenerate.isPending}
              isDisabled={generating || inFlight(slot) || locked || !scene.trim()} title={locked ? "Wait for the automatic review to finish" : undefined}>
              Regenerate with this scene
            </Button>
          </HStack>
        </>
      )}
      {newest.length > 0 && (
        <SimpleGrid columns={2} spacing={3} mt={3}>
          {newest.map((candidate) => (
            <CandidateTile key={candidate.id} candidate={candidate} ratio={RATIO[slot.slot] ?? 2} onPick={() => pick.mutate(candidate.id)} picking={pick.isPending} readOnly={legacy} />
          ))}
        </SimpleGrid>
      )}
      {older.length > 0 && (
        <HStack mt={3} spacing={2} overflowX="auto" align="start">
          {older.map((candidate) => (
            <CandidateTile key={candidate.id} candidate={candidate} ratio={RATIO[slot.slot] ?? 2} onPick={() => pick.mutate(candidate.id)} picking={pick.isPending} small readOnly={legacy} />
          ))}
        </HStack>
      )}
    </Box>
  );
}

// How many images one batch makes: the candidates sharing the newest batch id (the judgement's, else the first
// candidate's); 2 when no batch ids are known.
function batchSize(slot: VisualSlot): number {
  const newest = slot.judgement?.batch_id ?? slot.candidates.find((c) => c.batch_id)?.batch_id;
  const size = newest ? slot.candidates.filter((c) => c.batch_id === newest).length : 0;
  return size > 0 ? size : 2;
}

// The automatic cover judge's decision for a slot, and the confirmed retry it offers when it turned a batch down.
function JudgeNote({ slot, onRetry, retrying, disabled, title }: { slot: VisualSlot; onRetry: () => void; retrying: boolean; disabled: boolean; title?: string }) {
  const [confirming, setConfirming] = useState(false);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const judgement = slot.judgement;
  const lines: Array<{ text: string; color: string }> = [];
  if (judgement?.status === "picked" && slot.picked_by === "judge") {
    lines.push({ text: `Picked by the cover judge: ${judgement.reason ?? ""}`, color: "green.700" });
  } else if (slot.picked_by === "owner" && slot.approved_candidate_id) {
    lines.push({ text: "Picked by you", color: "gray.700" });
  } else if (slot.picked_by === "agent" && slot.approved_candidate_id) {
    lines.push({ text: "Picked by the agent", color: "gray.700" });
  }
  if (judgement?.status === "pending" || judgement?.status === "running") {
    lines.push({ text: "The cover judge is deciding…", color: "gray.600" });
  }
  const rejected = judgement?.status === "rejected";
  if (rejected) {
    lines.push({
      text: judgement.kept_earlier_pick
        ? `Kept the earlier cover; the newer batch was rejected: ${judgement.reason ?? ""}`
        : `Judge rejected all candidates: ${judgement.reason ?? ""}`,
      color: "orange.700",
    });
    if (judgement.revised_scene) lines.push({ text: `Revised scene: ${judgement.revised_scene}`, color: "gray.700" });
  }
  if (judgement?.status === "failed") {
    lines.push(judgement.kept_earlier_pick
      ? { text: `Kept the earlier cover; judging the newer batch failed: ${judgement.error ?? "unknown error"}`, color: "orange.700" }
      : { text: `Judge failed: ${judgement.error ?? "unknown error"}`, color: "red.600" });
  }
  const exhausted = slot.budget != null && slot.budget.left <= 0;
  const ownerOrAgent = slot.picked_by === "owner" || slot.picked_by === "agent";
  const canRetry = rejected && slot.budget != null && !ownerOrAgent;
  if (lines.length === 0 && !canRetry) return null;
  const count = batchSize(slot);
  return (
    <Stack spacing={1} mb={2}>
      {lines.map((line) => <Text key={line.text} fontSize="sm" color={line.color}>{line.text}</Text>)}
      {canRetry && (
        <HStack>
          <Button size="xs" colorScheme="blue" variant="outline" onClick={() => setConfirming(true)} isLoading={retrying} isDisabled={exhausted || disabled} title={title}>
            Retry with revised scene
          </Button>
          {exhausted && <Text fontSize="xs" color="red.600">Retry budget used — no artwork</Text>}
        </HStack>
      )}
      <AlertDialog isOpen={confirming} leastDestructiveRef={cancelRef} onClose={() => setConfirming(false)}>
        <AlertDialogOverlay>
          <AlertDialogContent>
            <AlertDialogHeader>Retry with revised scene</AlertDialogHeader>
            <AlertDialogBody>
              {`This generates ${count} new images on Comfy and uses one of your retries (${slot.budget?.left ?? 0} left). Continue?`}
            </AlertDialogBody>
            <AlertDialogFooter>
              <Button ref={cancelRef} onClick={() => setConfirming(false)}>Cancel</Button>
              <Button colorScheme="blue" ml={3} onClick={() => { setConfirming(false); onRetry(); }}>Retry with revised scene</Button>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialogOverlay>
      </AlertDialog>
    </Stack>
  );
}

function CandidateTile({ candidate, ratio, onPick, picking, small = false, readOnly = false }: {
  candidate: VisualCandidate;
  ratio: number;
  onPick: () => void;
  picking: boolean;
  small?: boolean;
  readOnly?: boolean; // a retired slot's tiles: the pick can be seen but not changed ("Use this" is hidden)
}) {
  const previewSrc = useFileUrl(candidate.preview_url ? visualImageUrl(candidate.preview_url) : null);
  return (
    <Stack spacing={1} width={small ? "160px" : "100%"} flexShrink={0}>
      <Box width="100%" style={{ aspectRatio: String(ratio) }} borderWidth={candidate.approved ? "3px" : "1px"}
        borderColor={candidate.approved ? "green.400" : "gray.200"} borderRadius="md" overflow="hidden"
        display="flex" alignItems="center" justifyContent="center" bg="gray.50">
        {candidate.status === "ready" && candidate.preview_url ? (
          <Link {...fileLink(visualImageUrl(candidate.print_url ?? candidate.preview_url))} isExternal width="100%" height="100%">
            <Image src={previewSrc} alt="" width="100%" height="100%" objectFit="cover" />
          </Link>
        ) : candidate.status === "failed" ? (
          <Text fontSize="xs" color="red.600" p={2}>{candidate.error ?? "Failed"}</Text>
        ) : (
          <Spinner size="sm" />
        )}
      </Box>
      {candidate.status === "ready" && (candidate.approved
        ? <Badge colorScheme="green" alignSelf="flex-start">In use</Badge>
        : readOnly ? null : <Button size="xs" onClick={onPick} isLoading={picking}>Use this</Button>)}
    </Stack>
  );
}
