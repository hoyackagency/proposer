// frontend/src/VisualsPanel.tsx
import { Badge, Box, Button, HStack, Image, Input, Link, SimpleGrid, Spinner, Stack, Switch, Text, Textarea, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api, errorDetail, visualImageUrl, type VisualCandidate, type VisualSlot, type VisualState } from "./api/client";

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
          <Badge colorScheme={STATUS_COLOR[slot.status]}>{slot.status === "choose" ? "pick one" : slot.status}</Badge>
          {legacy && <Badge colorScheme="gray" variant="outline">legacy</Badge>}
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

function CandidateTile({ candidate, ratio, onPick, picking, small = false, readOnly = false }: {
  candidate: VisualCandidate;
  ratio: number;
  onPick: () => void;
  picking: boolean;
  small?: boolean;
  readOnly?: boolean; // a retired slot's tiles: the pick can be seen but not changed ("Use this" is hidden)
}) {
  return (
    <Stack spacing={1} width={small ? "160px" : "100%"} flexShrink={0}>
      <Box width="100%" style={{ aspectRatio: String(ratio) }} borderWidth={candidate.approved ? "3px" : "1px"}
        borderColor={candidate.approved ? "green.400" : "gray.200"} borderRadius="md" overflow="hidden"
        display="flex" alignItems="center" justifyContent="center" bg="gray.50">
        {candidate.status === "ready" && candidate.preview_url ? (
          <Link href={visualImageUrl(candidate.print_url ?? candidate.preview_url)} isExternal width="100%" height="100%">
            <Image src={visualImageUrl(candidate.preview_url)} alt="" width="100%" height="100%" objectFit="cover" />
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
