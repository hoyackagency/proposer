import { useEffect, useState } from "react";
import { Badge, Box, Button, Checkbox, FormControl, FormLabel, Heading, HStack, Stack, Text, Textarea, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { fileLink } from "./auth/files";
import {
  AgentRun,
  api,
  AutomaticReview,
  AnswerStatus,
  errorDetail,
  FindingDecision,
  FindingDecisionKind,
  OwnerNeededClaim,
  request,
  ReviewCluster,
  ReviewDecisionCounts,
  ReviewFinding,
  ReviewPanel,
  reviewInProgress,
  RevisionEditRecord,
} from "./api/client";
import { valueLabel } from "./labels";

// One-pass review: one round of 16 reviewers, then one master revision by the writer. "revising" is
// the master revision; "redrafting" is a legacy state that stays readable.
const ACTIVE = ["queued", "running", "revising", "redrafting"];
const active = (p?: ReviewPanel) => !!p && ACTIVE.includes(p.status);
// A settled panel in which no reviewer completed a valid review: the draft was never reviewed, so
// its one-time review may be started again manually (the backend allows it).
const unreviewed = (p?: ReviewPanel) => !!p && !active(p) && !p.rounds.some(r => r.jobs.some(j => j.status === "completed"));
/** Backend timestamps are UTC, sometimes without a zone suffix. */
const localTime = (value: string) => {
  const date = new Date(/(?:[zZ]|[+-]\d\d:?\d\d)$/.test(value) ? value : `${value}Z`);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
};
const label = (value: string) => value.replace(/_/g, " ");

// Browser validation scripts assert these titles. Each one is rendered once on the page, in its own
// element, and no other copy here repeats them.
const OUTCOME: Record<string, { title: string; detail: string; color: string }> = {
  applied: { title: "Master revision applied", detail: "The writer's revision is saved as the finalized draft.", color: "green.700" },
  not_needed: { title: "No changes needed", detail: "The review raised no findings to act on. The reviewed draft is the finalized draft.", color: "green.700" },
  no_applicable_changes: {
    title: "No changes needed",
    detail: "The writer found no edit to make within what Hoyack offers. The reviewed draft is the finalized draft.",
    color: "green.700",
  },
  failed: { title: "Revision failed", detail: "The reviewed draft stays the finalized draft.", color: "orange.700" },
  skipped: { title: "Master revision skipped", detail: "Review only: the master revision is switched off. The reviewed draft stays the finalized draft.", color: "gray.700" },
};

const DECISION: Record<FindingDecisionKind, { text: string; color: string }> = {
  apply: { text: "Applied in revision", color: "green" },
  decline_outside_offer: { text: "Declined: outside what Hoyack offers", color: "purple" },
  owner_needed: { text: "Owner decision", color: "orange" },
  not_sent: { text: "Not sent to the writer", color: "gray" },
};

// The verdict is informational; the colour shows how the panel read the draft.
const VERDICT_COLOR: Record<string, string> = { PASS: "green", CONCERNS: "yellow", BLOCKED: "red" };
const verdictColor = (verdict?: string | null) => VERDICT_COLOR[(verdict ?? "").toUpperCase()] ?? "gray";

const ANSWER_STATUS: Record<AnswerStatus, { text: string; color: string }> = {
  unanswered: { text: "Not answered", color: "gray" },
  pending: { text: "Answer saved, not applied yet", color: "blue" },
  applied: { text: "Answer applied", color: "green" },
  still_needed: { text: "Still needed after the last pass", color: "orange" },
};

const PASS_TEXT: Record<string, string> = {
  queued: "Answer pass queued: waiting for the writer to start.",
  running: "Answer pass running: the writer is revising the draft with your answers.",
  completed: "Answer pass completed: the revised draft is the finalized draft.",
  no_changes: "Answer pass finished with no changes to the draft.",
  failed: "Answer pass failed. The draft stays as it was.",
};

const PROGRESS: Record<string, string> = {
  queued: "Waiting for the reviewer panel to start; it may be queued behind other reviews.",
  running: "The reviewer panel is reviewing this draft.",
  revising: "The writer is making its one master revision.",
  redrafting: "The writer is making its one master revision.",
  draft_running: "The draft is still being written.",
};

function countDecisions(decisions: FindingDecision[]): ReviewDecisionCounts {
  const counts: ReviewDecisionCounts = { applied: 0, declined_outside_offer: 0, owner_needed: 0, not_sent: 0 };
  for (const d of decisions) {
    if (d.decision === "apply") counts.applied += 1;
    else if (d.decision === "decline_outside_offer") counts.declined_outside_offer += 1;
    else if (d.decision === "owner_needed") counts.owner_needed += 1;
    else if (d.decision === "not_sent") counts.not_sent += 1;
  }
  return counts;
}

/** Accepts the R10 count names (applied, declined_outside_offer) and the decision-kind names (apply, decline_outside_offer). */
function normaliseCounts(raw: Partial<Record<string, number>> | null | undefined): ReviewDecisionCounts | null {
  if (!raw) return null;
  return {
    applied: raw.applied ?? raw.apply ?? 0,
    declined_outside_offer: raw.declined_outside_offer ?? raw.decline_outside_offer ?? 0,
    owner_needed: raw.owner_needed ?? 0,
    not_sent: raw.not_sent ?? 0,
  };
}

/** Owner-needed claims for a panel that is not the current draft's automatic review (read only, no answers). */
function ownerNeededFrom(panel: ReviewPanel): OwnerNeededClaim[] {
  const findings = new Map(panel.rounds.flatMap(r => r.findings).map(f => [f.stable_key, f] as const));
  return (panel.revision?.decisions ?? [])
    .filter(d => d.decision === "owner_needed")
    .map(d => {
      const key = d.cluster_key ?? d.stable_key ?? null;
      const finding = d.stable_key ? findings.get(d.stable_key) : undefined;
      return {
        cluster_key: key,
        severity: d.severity ?? finding?.severity ?? "",
        section: d.section ?? "",
        summary: d.summary ?? finding?.claim ?? finding?.explanation ?? key ?? "",
        rationale: d.rationale ?? "",
        reviewers: null,
        members: d.members ?? (d.stable_key ? [d.stable_key] : []),
        answer: null,
        answer_status: "unanswered" as AnswerStatus,
      };
    });
}

function Concern({ finding, decision, onAnswer, onSaved }: { finding: ReviewFinding; decision?: FindingDecision; onAnswer?: (answer: string) => Promise<unknown>; onSaved?: () => void }) {
  const [answer, setAnswer] = useState(finding.answer ?? "");
  const save = useMutation({ mutationFn: async () => { await onAnswer?.(answer); }, onSuccess: () => onSaved?.() });
  const tag = decision ? DECISION[decision.decision] : undefined;
  return <Box borderWidth="1px" borderRadius="md" p={3}>
    <HStack flexWrap="wrap"><Badge colorScheme={finding.severity === "low" ? "gray" : "orange"}>{valueLabel(finding.severity)}</Badge><Text fontWeight="600">{label(finding.category)}</Text>{tag && <Badge colorScheme={tag.color}>{tag.text}</Badge>}{finding.source_unverified && <Badge colorScheme="yellow" data-testid="source-not-verified">Source not verified</Badge>}</HStack>
    <Text mt={2}>{finding.explanation}</Text>
    <Text fontSize="sm" mt={2}><strong>{finding.location}:</strong> {finding.claim}</Text>
    {finding.source_quote && <Text fontSize="sm"><strong>{finding.source_location}:</strong> {finding.source_quote}</Text>}
    {finding.source_unverified && <Text fontSize="sm" color="orange.800">Source not verified: the reviewer's evidence citation did not resolve in the evidence packet, so it was cleared. Check this concern against the evidence before acting on it.</Text>}
    <Text mt={2}><strong>Buyer impact:</strong> {finding.client_impact}</Text>
    <Text><strong>Fix:</strong> {finding.required_fix}</Text>
    <Text><strong>Verify:</strong> {finding.verification_step}</Text>
    {decision?.rationale && <Text mt={2} fontSize="sm"><strong>Writer:</strong> {decision.rationale}</Text>}
    {decision?.offer_basis && <Text fontSize="sm"><strong>Offer basis:</strong> {decision.offer_basis}</Text>}
    <Text fontSize="sm" color="gray.600">{finding.provenance.length} reviewer/source records retained</Text>
    {onAnswer && <>
    <FormControl mt={3}><FormLabel fontSize="sm">Owner response</FormLabel><Textarea value={answer} onChange={e => setAnswer(e.target.value)} placeholder="Record evidence, an answer, or a decision. It is saved as an owner note and does not start another review." /></FormControl>
    <Button mt={2} size="sm" onClick={() => save.mutate()} isDisabled={!answer.trim()} isLoading={save.isPending}>Save response</Button>
    {save.error && <Text color="red.600" role="alert">{errorDetail(save.error)}</Text>}
    </>}
  </Box>;
}

const SEVERITY_RANK: Record<string, number> = { critical: 0, high: 1, medium: 2, low: 3 };

/** The round's claims. Rounds without clusters (a guard: the API derives them) show one claim per finding. */
function clustersOf(round: ReviewPanel["rounds"][number]): ReviewCluster[] {
  if (round.report.clusters) return round.report.clusters;
  return round.findings.map(f => ({
    cluster_key: f.cluster_key ?? f.stable_key,
    section: f.location,
    editable: true,
    field: null,
    severity: f.severity,
    dimension: null,
    reviewers: f.provenance.length,
    members: [f.stable_key],
    representative: f.stable_key,
    quote: null,
    explanation: f.explanation,
    fixes: f.required_fix ? [f.required_fix] : [],
    owner_evidence_required: false,
    material: f.severity === "critical" || f.severity === "high",
    categories: [f.category],
    quoted_in: [],
  }));
}

/** Claims grouped by section, sections with a material claim first, claims by severity within a section. */
function bySection(clusters: ReviewCluster[]) {
  const groups = new Map<string, ReviewCluster[]>();
  for (const c of clusters) groups.set(c.section, [...(groups.get(c.section) ?? []), c]);
  const rank = (c: ReviewCluster) => SEVERITY_RANK[c.severity] ?? 4;
  return [...groups.entries()]
    .map(([section, items]) => ({ section, items: [...items].sort((a, b) => rank(a) - rank(b)), material: items.some(c => c.material) }))
    .sort((a, b) => Number(b.material) - Number(a.material));
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;
/** What an edit addresses: claims (master_revision/2) or, on older records, findings. */
const editTargets = (e: RevisionEditRecord) =>
  e.cluster_keys ? plural(e.cluster_keys.length, "claim") : plural((e.finding_keys ?? []).length, "finding");

function Claim({ cluster, decision, members, decisions, onAnswer }: {
  cluster: ReviewCluster;
  decision?: FindingDecision;
  members: ReviewFinding[];
  decisions: Map<string, FindingDecision>;
  onAnswer?: (finding: ReviewFinding) => (answer: string) => Promise<unknown>;
}) {
  const tag = decision ? DECISION[decision.decision] : undefined;
  // The claim's quote is its headline; it is shown once.
  const headline = cluster.quote ?? (cluster.explanation || members.find(f => f.stable_key === cluster.representative)?.claim) ?? cluster.explanation;
  return <Box borderWidth="1px" borderRadius="md" p={3} data-testid="review-claim">
    <HStack flexWrap="wrap">
      <Badge colorScheme={cluster.severity === "low" ? "gray" : "orange"}>{valueLabel(cluster.severity)}</Badge>
      {cluster.material && <Badge colorScheme="red">Material</Badge>}
      {tag && <Badge colorScheme={tag.color}>{tag.text}</Badge>}
      <Text fontSize="sm" color="gray.600">{plural(cluster.reviewers, "reviewer")} · {plural(cluster.members.length, "finding")}</Text>
    </HStack>
    <Text mt={2} fontWeight="600">{headline}</Text>
    <Text mt={1}>{cluster.explanation}</Text>
    {cluster.quote && cluster.quote !== headline && <Text fontSize="sm" mt={1}><strong>Draft says:</strong> {cluster.quote}</Text>}
    {cluster.fixes.length > 0 && <Stack as="ul" pl={5} spacing={0} mt={1}>{cluster.fixes.map((f, i) => <Text as="li" key={i} fontSize="sm"><strong>Fix:</strong> {f}</Text>)}</Stack>}
    {decision?.rationale && <Text mt={2} fontSize="sm"><strong>Writer:</strong> {decision.rationale}</Text>}
    {decision?.offer_basis && <Text fontSize="sm"><strong>Offer basis:</strong> {decision.offer_basis}</Text>}
    {members.length > 0 && <details style={{ marginTop: 8 }}><summary>{members.length} finding{members.length === 1 ? "" : "s"} in this claim</summary>
      <Stack mt={2} spacing={2}>{members.map(f => <Concern key={f.id} finding={f} decision={decisions.get(f.stable_key)} onAnswer={onAnswer?.(f)} />)}</Stack>
    </details>}
  </Box>;
}

/** One owner-needed claim with its answer box. An empty answer clears the stored one. */
function OwnerClaim({ claim, onSave, readOnly }: { claim: OwnerNeededClaim; onSave: (answer: string) => Promise<unknown>; readOnly: boolean }) {
  const legacy = claim.cluster_key == null;
  const [answer, setAnswer] = useState(claim.answer ?? "");
  // A refetch that changes the stored answer (another tab, a cleared answer) replaces the draft text.
  useEffect(() => setAnswer(claim.answer ?? ""), [claim.answer]);
  const save = useMutation({ mutationFn: () => onSave(answer) });
  const status = ANSWER_STATUS[claim.answer_status];
  const dirty = answer.trim() !== (claim.answer ?? "").trim();
  return <Box borderLeftWidth="3px" borderColor="orange.300" pl={3} data-testid="owner-claim">
    <HStack flexWrap="wrap">
      {claim.severity && <Badge colorScheme="orange">{valueLabel(claim.severity)}</Badge>}
      {claim.section && <Badge>{valueLabel(claim.section)}</Badge>}
      {!readOnly && !legacy && <Badge colorScheme={status.color} data-testid="answer-status">{status.text}</Badge>}
      <Text fontWeight="600">{claim.summary}</Text>
    </HStack>
    {claim.rationale && <Text fontSize="sm">{claim.rationale}</Text>}
    {!readOnly && legacy && <Text fontSize="sm" color="gray.600">This item is from an older review and cannot be answered here.</Text>}
    {!readOnly && !legacy && <>
      <FormControl mt={2}><FormLabel fontSize="sm">Your answer</FormLabel><Textarea size="sm" value={answer} onChange={e => setAnswer(e.target.value)} placeholder="Record the evidence or decision. Clear the box and save to remove an answer." /></FormControl>
      <Button mt={2} size="sm" onClick={() => save.mutate()} isDisabled={!dirty} isLoading={save.isPending}>Save answer</Button>
      {save.error && <Text color="red.600" role="alert">{errorDetail(save.error)}</Text>}
    </>}
  </Box>;
}

// The writer was called (or may have been) only for these outcomes; not_needed and skipped never call it.
const WRITER_CALLED = ["applied", "no_applicable_changes", "failed"];

/** True when the correction error repeats the panel error (worker.py records the same failure on
 * both: "Master revision failed: X." on the correction, "Master revision failed: X; ..." on the panel). */
function sameFailure(revisionError: string, panelError: string | null | undefined) {
  if (!panelError) return false;
  const core = revisionError.trim().replace(/\.+$/, "").toLowerCase();
  return !!core && panelError.toLowerCase().includes(core);
}

function RevisionSummary({ proposalId, panel, automatic, onChanged }: { proposalId: string; panel: ReviewPanel; automatic?: AutomaticReview; onChanged: () => unknown }) {
  // Hooks stay above the early returns: the same instance moves from "revising" to a result.
  const toast = useToast();
  const apply = useMutation({
    mutationFn: () => api.applyReviewAnswers(proposalId, panel.id),
    onSuccess: () => onChanged(),
    onError: (e: Error) => toast({ status: "error", title: "Could not apply answers", description: errorDetail(e) }),
  });
  const block = panel.revision ?? null;
  const status = automatic?.revision_status ?? panel.revision_status ?? block?.status ?? null;
  // The backend always sends a revision block; its status is null when no master revision was
  // attempted (no valid reviews, cancelled, time limit, draft changed during review).
  const revision = block && (block.status != null || block.decisions?.length || block.tokens_used != null) ? block : null;
  if (panel.status === "revising" || panel.status === "redrafting") {
    return <Box borderWidth="1px" borderRadius="md" p={3}><Heading as="h3" size="sm">Master revision</Heading><Text mt={2}>In progress.</Text></Box>;
  }
  if (!status && !revision) {
    if (panel.status === "failed") return <Text>No master revision: the review returned no valid reviews. The draft stays as written.</Text>;
    if (panel.status === "cancelled") return <Text>Review cancelled before the master revision. The draft stays as written.</Text>;
    return null;
  }
  const outcome = status ? OUTCOME[status] : undefined;
  const counts = normaliseCounts(automatic?.decisions) ?? normaliseCounts(revision?.counts) ?? (revision?.decisions?.length ? countDecisions(revision.decisions) : null);
  const decided = counts ? counts.applied + counts.declined_outside_offer + counts.owner_needed + counts.not_sent : 0;
  const ownerNeeded = automatic ? automatic.owner_needed ?? [] : ownerNeededFrom(panel);
  const answers = automatic?.answers ?? null;
  const pass = answers?.last_pass ?? null;
  const passRunning = pass?.status === "queued" || pass?.status === "running";
  const passCounts = normaliseCounts(pass?.counts);
  // The last pass's new wording (completed passes only; the API sends none otherwise).
  const passAuthored = pass?.status === "completed" ? pass.authored_sentences ?? [] : [];
  // Owner-needed claims that carry an answer, not every answered claim of the round.
  const ownerAnswered = answers?.owner_needed_answered ?? ownerNeeded.filter(o => o.answer != null).length;
  const editsApplied = revision?.edits_applied ?? [];
  const editsDropped = revision?.edits_dropped ?? [];
  // Sentences the writer wrote itself (applied revisions only). The edit guard is a backstop, not a
  // proof, so the owner reads this wording before the proposal is sent.
  const authored = revision?.authored_sentences ?? [];
  // The commitment auditor read every new sentence that passed the edit guard; what it flagged was
  // removed before saving (the reasons are under "Edits not applied").
  const audit = revision?.commitment_audit ?? null;
  const auditFlags = audit?.flag_count ?? automatic?.commitment_flags ?? null;
  return <Box borderWidth="1px" borderRadius="md" p={3}>
    <Stack spacing={2}>
      <Heading as="h3" size="sm">Master revision</Heading>
      {outcome ? <>
        <Text data-testid="revision-outcome" fontWeight="700" color={outcome.color}>{outcome.title}</Text>
        <Text fontSize="sm">{outcome.detail}</Text>
      </> : status && <Text>Revision status: {label(status)}</Text>}
      {revision?.summary && <Text><strong>Writer's summary:</strong> {revision.summary}</Text>}
      {counts && decided > 0 && <Text fontSize="sm">Decisions: {counts.applied} applied · {counts.declined_outside_offer} declined as outside what Hoyack offers · {counts.owner_needed} left to the owner · {counts.not_sent} not sent (prompt limit)</Text>}
      {editsApplied.length > 0 && <Box>
        <Text fontWeight="600">Edited sections</Text>
        <Stack as="ul" pl={5} spacing={0}>{editsApplied.map(e => <Text as="li" key={e.section} fontSize="sm">{label(e.section)} · {editTargets(e)}</Text>)}</Stack>
      </Box>}
      {authored.length > 0 && <Box borderLeftWidth="3px" borderColor="purple.300" pl={3}>
        <Heading as="h4" size="xs" mb={1} data-testid="new-wording">New wording to check before sending</Heading>
        <Text fontSize="sm" mb={1}>The writer wrote these sentences; they are not word for word from the reviewed draft. Read them before the proposal goes out.</Text>
        <Stack as="ul" pl={5} spacing={1}>{authored.map((a, i) => <Text as="li" key={`${a.section}-${i}`} fontSize="sm"><strong>{label(a.section)}:</strong> {a.sentence}</Text>)}</Stack>
      </Box>}
      {audit?.status === "completed" && auditFlags != null && <Text fontSize="sm" data-testid="commitment-audit">Commitment auditor: {auditFlags} of {audit.sentences} new sentence{audit.sentences === 1 ? "" : "s"} flagged as a commitment and removed before saving.</Text>}
      {audit?.status === "completed" && (audit.removed_sentences ?? 0) > 0 && <Text fontSize="sm" data-testid="commitment-audit-removals">Commitment auditor: {audit.removal_flag_count ?? 0} of {audit.removed_sentences} removed sentence{audit.removed_sentences === 1 ? "" : "s"} carried a protective qualifier; those sections were left as reviewed.</Text>}
      {editsDropped.length > 0 && <Box>
        <Text fontWeight="600">Edits not applied</Text>
        <Stack as="ul" pl={5} spacing={0}>{editsDropped.map((e, i) => <Text as="li" key={`${e.section}-${i}`} fontSize="sm">{label(e.section)}: {e.reason}</Text>)}</Stack>
      </Box>}
      {ownerNeeded.length > 0 && <Box>
        <Heading as="h4" size="xs" mb={2} data-testid="owner-decisions-needed">Owner decisions needed</Heading>
        <Stack spacing={3}>{ownerNeeded.map((o, i) => <OwnerClaim key={o.cluster_key ?? `${o.summary}-${i}`} claim={o} readOnly={!automatic}
          onSave={answer => o.cluster_key == null ? Promise.resolve() : api.answerReviewCluster(proposalId, panel.id, o.cluster_key, answer).then(() => onChanged())} />)}</Stack>
        {automatic && answers && <Stack mt={3} spacing={1}>
          <HStack flexWrap="wrap">
            <Button data-testid="apply-answers" size="sm" colorScheme="purple" onClick={() => apply.mutate()} isLoading={apply.isPending} isDisabled={!answers.can_apply || passRunning}>Apply answers ({answers.pending})</Button>
            <Text fontSize="sm" color="gray.600">{ownerAnswered} of {ownerNeeded.length} answered</Text>
          </HStack>
          {pass && <Text fontSize="sm" role="status" data-testid="answer-pass-status" color={pass.status === "failed" ? "orange.800" : undefined}>{PASS_TEXT[pass.status] ?? `Answer pass: ${label(pass.status)}`}</Text>}
          {passCounts && (pass?.status === "completed" || pass?.status === "no_changes") && <Text fontSize="sm" data-testid="answer-pass-decisions">Answer pass decisions: {passCounts.applied} applied · {passCounts.declined_outside_offer} declined as outside what Hoyack offers · {passCounts.owner_needed} still left to the owner</Text>}
          {pass?.status === "failed" && pass.error && <Text fontSize="sm" color="orange.800" data-testid="answer-pass-error">{pass.error}</Text>}
          {passAuthored.length > 0 && <Box borderLeftWidth="3px" borderColor="purple.300" pl={3} data-testid="answer-pass-new-wording">
            <Text fontWeight="600" fontSize="sm" mb={1}>New wording from the answer pass: check before sending</Text>
            <Text fontSize="sm" mb={1}>The writer wrote these sentences from your answers; they are not word for word from the reviewed draft. Read them before the proposal goes out.</Text>
            <Stack as="ul" pl={5} spacing={1}>{passAuthored.map((a, i) => <Text as="li" key={`${a.section}-${i}`} fontSize="sm"><strong>{label(a.section)}:</strong> {a.sentence}</Text>)}</Stack>
          </Box>}
        </Stack>}
      </Box>}
      {revision && (revision.tokens_used != null || WRITER_CALLED.includes(status ?? "")) && <Text fontSize="sm" color="gray.600">Revision tokens: {revision.tokens_used ?? "unknown"}{revision.tokens_used != null && revision.tokens_estimated ? " (estimated)" : ""}{revision.model_used ? ` · writer model ${revision.model_used}` : ""}</Text>}
      {revision?.context_truncated && <Text fontSize="sm" color="gray.600">Long notes, answers or attachments were shortened to fit the writer's revision prompt; the offer boundaries were sent in full.</Text>}
      {revision?.prompt_over_cap && <Text fontSize="sm" color="orange.800">The revision prompt was still over its size limit after shortening.</Text>}
      {revision?.error && !sameFailure(revision.error, panel.error) && <Text color="orange.800">{revision.error}</Text>}
    </Stack>
  </Box>;
}

/** The shown panel's error, the earlier-draft note and the master-revision summary. */
export function ReviewOutcome({ proposalId, panel, automatic, coversEarlierDraft, onChanged }: { proposalId: string; panel: ReviewPanel; automatic?: AutomaticReview; coversEarlierDraft: boolean; onChanged: () => unknown }) {
  return <>
    {panel.error && <Text color="orange.800">{panel.error}</Text>}
    {coversEarlierDraft && <Text fontSize="sm">This review covers an earlier draft. Edits after finalization do not start another review.</Text>}
    <RevisionSummary proposalId={proposalId} panel={panel} automatic={automatic} onChanged={onChanged} />
  </>;
}

export function AdversarialReview({ proposalId, currentRunId, onSelected }: { proposalId: string; currentRunId?: string; onSelected: (run: AgentRun) => void }) {
  const query = useQueryClient(), toast = useToast();
  const [shots, setShots] = useState<1 | 3>(1), [revise, setRevise] = useState(true);
  const [shownId, setShownId] = useState<string | null>(null);
  const [applied, setApplied] = useState<string | null>(null);
  const config = useQuery({ queryKey: ["adversarial-config"], queryFn: api.reviewConfig });
  const automatic = useQuery({
    queryKey: ["automatic-review", proposalId, currentRunId, config.data?.enabled],
    queryFn: () => api.automaticReview(proposalId, currentRunId),
    // Polls through the review and through any owner-answer pass.
    refetchInterval: q => config.data?.enabled && (!q.state.data || reviewInProgress(q.state.data)) ? 2000 : false,
  });
  const auto = automatic.data;
  const panels = useQuery({
    queryKey: ["adversarial", proposalId, currentRunId],
    queryFn: () => api.reviewPanels(proposalId),
    refetchInterval: q => q.state.data?.some(active) || reviewInProgress(auto) || (auto?.panel_id && !q.state.data?.some(p => p.id === auto.panel_id)) ? 2000 : false,
  });
  const panelList = panels.data ?? [];
  const latest = panelList[0];
  const shown = panelList.find(p => p.id === shownId) ?? panelList.find(p => p.id === auto?.panel_id) ?? latest;
  const autoForShown = auto && shown && auto.panel_id === shown.id ? auto : undefined;

  // When the one master revision is saved, show it. Fetch the latest writer run rather than the
  // revision id: the server never replaces a concurrent edit, and the UI keeps that guarantee.
  // An answer pass's run (answers.last_pass.run_id) is the newest draft once it completes.
  const passRunId = auto?.answers?.last_pass && ["completed", "no_changes"].includes(auto.answers.last_pass.status) ? auto.answers.last_pass.run_id : null;
  const finishedRunId = passRunId ?? (auto?.terminal ? auto.revision_run_id ?? auto.selected_run_id : null) ?? (latest && !active(latest) ? latest.selected_run_id : null);
  useEffect(() => {
    if (finishedRunId && finishedRunId !== currentRunId && finishedRunId !== applied) {
      setApplied(finishedRunId);
      request<AgentRun>(`/proposals/${proposalId}/agents/runs/latest/proposal-writer`).then(onSelected).catch(() => undefined);
    }
  }, [finishedRunId, currentRunId, applied, proposalId, onSelected]);
  // A panel status change (a manual review included) can change the current draft's review result.
  const latestStatus = latest ? `${latest.id}:${latest.status}` : "";
  useEffect(() => {
    if (latestStatus) {
      void query.invalidateQueries({ queryKey: ["automatic-review", proposalId] });
      void query.invalidateQueries({ queryKey: ["llm-calls", proposalId] });
    }
  }, [latestStatus, proposalId, query]);

  const refresh = () => Promise.all([query.invalidateQueries({ queryKey: ["adversarial", proposalId] }), query.invalidateQueries({ queryKey: ["automatic-review", proposalId] }), query.invalidateQueries({ queryKey: ["llm-calls", proposalId] })]);
  const failure = (e: Error) => toast({ status: "error", title: "Review action failed", description: errorDetail(e) });
  const start = useMutation({ mutationFn: () => api.startReview(proposalId, { shots_per_role_model: shots, master_revision: revise }), onSuccess: p => { setShownId(p.id); refresh(); }, onError: failure });
  const cancel = useMutation({ mutationFn: (panelId: string) => api.cancelReview(proposalId, panelId), onSuccess: refresh, onError: failure });
  const check = useMutation({ mutationFn: api.reviewPreflight, onError: failure });
  const enable = useMutation({ mutationFn: () => api.updateReviewConfig({ ...config.data, enabled: true }), onSuccess: () => query.invalidateQueries({ queryKey: ["adversarial-config"] }), onError: failure });

  const inProgress = active(latest) || reviewInProgress(auto);
  // One-time review: a draft (or its master revision) already linked to a panel is not reviewed again.
  const autoPanel = auto?.panel_id ? panelList.find(p => p.id === auto.panel_id) : undefined;
  // A panel with zero valid reviews did not review the draft, so the owner may start it again.
  const restartable = !!auto?.terminal && !!autoPanel && unreviewed(autoPanel);
  const alreadyReviewed = !!auto?.terminal && !!auto.panel_id && !restartable;
  const canStart = !!config.data?.enabled && !!currentRunId && !inProgress && !alreadyReviewed && auto?.status !== "draft_failed";
  const editedAfterFinal = !!auto?.terminal && !!auto.finalized_run_id && auto.finalized_is_current === false;
  // The shown panel reviewed a different draft than the one on screen (for example an owner edit after finalization).
  const coversEarlierDraft = !!shown && !active(shown) && !!currentRunId && shown.id !== auto?.panel_id && currentRunId !== shown.base_run_id && currentRunId !== shown.selected_run_id;

  return <Box borderWidth="1px" borderRadius="lg" p={{ base: 3, md: 5 }}>
    <Stack spacing={4}>
      <Heading size="md">Adversarial review</Heading>
      <Text>Every new draft gets one adversarial review (16 reviewers: CEO, CFO, COO and CTO lenses across four models). The writer then makes one master revision within what Hoyack offers, and that revision becomes the final draft.</Text>
      {config.data?.enabled && config.data.auto_review_on_draft !== false && <Text fontSize="sm">Reviews start automatically for new drafts. Exports wait only while a review is in progress; edits made after finalization do not start another review.</Text>}
      {config.data?.enabled && config.data.master_revision === false && <Text fontSize="sm" color="orange.800">The master revision is switched off: reviews are informational only.</Text>}

      {auto && auto.status !== "not_requested" && <Stack spacing={1}>
        <Text role="status" data-testid="automatic-review-status" fontWeight="600">Automatic review: {label(auto.status)}</Text>
        {!auto.terminal && PROGRESS[auto.status] && <Text fontSize="sm">{PROGRESS[auto.status]} Exports wait until it finishes (usually 5-10 minutes once the panel starts, plus any time queued behind other reviews).</Text>}
        {auto.status === "disabled" && <Text fontSize="sm">Automatic review was off when this draft was written, so it is final and is not reviewed later, even after automatic review is switched on. You can start a review manually.</Text>}
        {auto.terminal && auto.panel_id && auto.verdict && <Text fontSize="sm">
          Round 1 (informational): <Badge colorScheme={verdictColor(auto.verdict)} data-testid="verdict-badge">{valueLabel(auto.verdict)}</Badge>{auto.score !== null ? ` · ${auto.score}/100` : ""}
          {auto.valid_reviews != null && auto.expected_reviews != null ? ` · ${auto.valid_reviews}/${auto.expected_reviews} valid reviews` : ""}
          {auto.coverage_complete === false ? " · coverage incomplete" : ""}
        </Text>}
        {editedAfterFinal && <Text fontSize="sm">This draft was edited after it was finalized. Edits do not start another review.</Text>}
        {auto.error && auto.error !== shown?.error && <Text color="orange.800">{auto.error}</Text>}
      </Stack>}

      {!config.data?.enabled && <Box bg="orange.50" borderRadius="md" p={3}><Text>The reviewer panel is not enabled. All sixteen Hermes reviewer routes, model identities, and isolated settings must be verified first.</Text><HStack mt={2} flexWrap="wrap"><Button size="sm" onClick={() => check.mutate()} isLoading={check.isPending}>Check reviewer connections</Button>{check.data?.ready && <Button size="sm" onClick={() => enable.mutate()} isLoading={enable.isPending}>Enable reviewer panel</Button>}</HStack></Box>}
      {check.data && !check.data.ready && <Stack spacing={1}>{check.data.reviewers.filter(r => !r.ready).map(r => <Text key={r.profile} fontSize="sm" color="orange.800">{r.profile}: {r.error}</Text>)}</Stack>}

      <FormControl><FormLabel>Review depth</FormLabel><select className="select" value={shots} onChange={e => setShots(Number(e.target.value) === 3 ? 3 : 1)}><option value={1}>Standard: 16 reviews</option><option value={3}>Three shots: 48 reviews</option></select></FormControl>
      <Text fontSize="sm">{shots * 16} reviewer calls in one round, plus bounded retries and one master revision by the writer. Each shot is a fresh review of the same draft.</Text>
      <Checkbox isChecked={revise} onChange={e => setRevise(e.target.checked)}>Writer makes one master revision after the review</Checkbox>
      <Button alignSelf="start" colorScheme="purple" onClick={() => start.mutate()} isLoading={start.isPending} isDisabled={!canStart}>Start adversarial review</Button>
      {alreadyReviewed && <Text fontSize="sm" color="gray.600">This draft already had its one-time review.</Text>}
      {restartable && <Text fontSize="sm" color="gray.600">No reviewer completed a valid review of this draft, so its one-time review can be started again.</Text>}
      {(config.error || panels.error || automatic.error) && <Text color="red.600" role="alert">{errorDetail(config.error ?? panels.error ?? automatic.error)}</Text>}

      {panelList.length > 1 && <FormControl><FormLabel>Review history</FormLabel><select className="select" value={shown?.id ?? ""} onChange={e => setShownId(e.target.value)}>{panelList.map((p, i) => <option key={p.id} value={p.id}>Review {panelList.length - i} · {p.status}</option>)}</select></FormControl>}
      {shown && <>
        <HStack flexWrap="wrap">
          <Badge>{valueLabel(shown.status)}</Badge>
          {active(shown) && <Button size="sm" onClick={() => cancel.mutate(shown.id)} isLoading={cancel.isPending} isDisabled={shown.cancel_requested}>{shown.cancel_requested ? "Cancellation requested" : "Cancel review"}</Button>}
          <Button as="a" size="sm" {...fileLink(api.reviewReportUrl(proposalId, shown.id))}>Download full report</Button>
        </HStack>
        <Text fontSize="sm" color="gray.600">The verdict and score are informational. They never hold the draft or block export.</Text>
        {shown.started_at && <Text fontSize="sm" color="gray.600">Panel started {localTime(shown.started_at)}. Its time budget counts from then, not from when the draft was queued.</Text>}
        <ReviewOutcome proposalId={proposalId} panel={shown} automatic={autoForShown} coversEarlierDraft={coversEarlierDraft} onChanged={refresh} />
        <Text fontSize="sm">Measured tokens: {shown.tokens_used ?? "unknown / incomplete"}. Cost: unknown. Budget accounting includes conservative reservations for unmeasured calls.</Text>
        {shown.rounds.map(r => {
          // Member findings are tagged from decisions_by_finding; claims from the per-claim decisions.
          const byFinding = new Map(Object.entries(shown.revision?.decisions_by_finding ?? {}));
          for (const d of shown.revision?.decisions ?? []) if (d.stable_key && !byFinding.has(d.stable_key)) byFinding.set(d.stable_key, d);
          const byCluster = new Map((shown.revision?.decisions ?? []).filter(d => d.cluster_key).map(d => [d.cluster_key as string, d] as const));
          const groups = bySection(clustersOf(r));
          // A claim's members by stable key: a claim derived for an older round has no cluster_key on its findings.
          const membersOf = (c: ReviewCluster) => r.findings.filter(f => c.members.includes(f.stable_key));
          const models = [...new Set(r.jobs.map(j => j.expected_model))];
          return <Box key={r.id} borderWidth="1px" borderRadius="md" p={3}>
            <HStack flexWrap="wrap"><Heading as="h3" size="sm">Round {r.number}</Heading><Badge colorScheme={verdictColor(r.verdict)}>{valueLabel(r.verdict)}</Badge><Badge>{r.score === null ? "Scoring pending" : `${r.score}/100`}</Badge></HStack>
            <Text mt={2}>{r.jobs.filter(j => j.status === "completed").length}/{r.jobs.length} reviews complete · {r.jobs.filter(j => j.status === "failed").length} failed</Text>
            {r.report.dropped_findings !== undefined && <Text data-testid="citation-checks" fontSize="sm" mt={1}>Findings dropped as unverified: {r.report.dropped_findings} · Citation locations corrected: {r.report.corrected_locations ?? 0} · Sources not verified: {r.report.source_unverified ?? 0}</Text>}
            <Box overflowX="auto" mt={3}><table style={{ width: "100%", borderCollapse: "collapse", minWidth: 500 }}><caption style={{ textAlign: "left" }}>Reviewer coverage · each cell lists its shots</caption><thead><tr><th scope="col" style={{ textAlign: "left" }}>Perspective</th>{models.map(m => <th scope="col" key={m} style={{ textAlign: "left", padding: 8 }}>{m}</th>)}</tr></thead><tbody>{[...new Set(r.jobs.map(j => j.role))].map(role => <tr key={role}><th scope="row" style={{ textAlign: "left" }}>{role.toUpperCase()}</th>{models.map(m => <td key={m} style={{ padding: 8, verticalAlign: "top" }}>{r.jobs.filter(j => j.role === role && j.expected_model === m).map(j => <Text key={j.id} fontSize="sm">{j.shot}: {j.status === "completed" ? [...j.attempts].reverse().find(a => a.status === "completed")?.result?.verdict ?? j.status : j.status}</Text>)}</td>)}</tr>)}</tbody></table></Box>
            {r.jobs.filter(j => j.error).map(j => <Text key={j.id} fontSize="sm" color="orange.800">{j.role.toUpperCase()} / {j.expected_model}, shot {j.shot}: {j.error}</Text>)}
            {r.report.dimensions && <Text fontSize="sm" mt={2}>{Object.entries(r.report.dimensions).map(([k, v]) => `${k}: ${v}`).join(" · ")}</Text>}
            <details style={{ marginTop: 12 }}><summary>Score explanation and evidence packet</summary><Text fontSize="sm">{r.report.score_explanation}</Text><Text fontSize="sm" overflowWrap="anywhere">Revision {r.revision_id} · SHA-256 {r.packet_hash}</Text><Button as="a" {...fileLink(api.reviewPacketUrl(proposalId, shown.id, r.id))} target="_blank" size="sm" mt={2}>Inspect frozen evidence and draft</Button></details>
            <Text mt={3} fontSize="sm" data-testid="claim-count">{r.report.cluster_count ?? groups.reduce((n, g) => n + g.items.length, 0)} claim{(r.report.cluster_count ?? groups.reduce((n, g) => n + g.items.length, 0)) === 1 ? "" : "s"}{r.report.material_clusters != null ? ` · ${r.report.material_clusters} material` : ""} from {r.findings.length} finding{r.findings.length === 1 ? "" : "s"}</Text>
            <Stack mt={2} spacing={4}>{groups.map(g => <Box key={g.section} data-testid="review-section">
              <Heading as="h4" size="xs" mb={2}>{label(g.section)}</Heading>
              <Stack spacing={3}>{g.items.map(c => <Claim key={c.cluster_key} cluster={c} decision={byCluster.get(c.cluster_key) ?? byFinding.get(c.cluster_key)} members={membersOf(c)} decisions={byFinding} />)}</Stack>
            </Box>)}</Stack>
          </Box>;
        })}
      </>}
    </Stack>
  </Box>;
}
