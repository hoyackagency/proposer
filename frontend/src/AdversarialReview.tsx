import { useEffect, useState } from "react";
import { Badge, Box, Button, Checkbox, FormControl, FormLabel, Heading, HStack, Stack, Text, Textarea, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AgentRun, request } from "./api/client";

type Finding = { id: string; severity: string; category: string; location: string; claim: string; source_location: string | null; source_quote: string | null; explanation: string; client_impact: string; required_fix: string; verification_step: string; provenance: string[]; answer: string | null };
type Attempt = { id: string; status: string; effective_model: string | null; result: { verdict: string } | null };
type Job = { id: string; role: string; profile: string; expected_model: string; shot: number; status: string; error: string | null; attempts: Attempt[] };
type Round = { id: string; number: number; score: number | null; verdict: string; revision_id: string; packet_hash: string; jobs: Job[]; findings: Finding[]; report: { summary?: string; dimensions?: Record<string, number>; score_explanation?: string } };
type Panel = { id: string; status: string; verdict: string; approval_current: boolean; selected_round_id: string | null; selected_run_id: string | null; error: string | null; cancel_requested: boolean; tokens_used: number | null; reserved_tokens: number; rounds: Round[] };
type Config = { enabled: boolean; [key: string]: unknown };
type AutomaticResult = { status: string; terminal: boolean; panel_id: string | null; selected_run_id: string | null; selected_is_current: boolean; score: number | null; error: string | null };
type Preflight = { ready: boolean; reviewers: { profile: string; ready: boolean; error: string | null }[] };
const active = (p?: Panel) => !!p && ["queued", "running", "redrafting"].includes(p.status);
const apiBase = import.meta.env.VITE_API_BASE ?? "/api/v1";

function Concern({ finding, path, onSaved }: { finding: Finding; path: string; onSaved: () => void }) {
  const [answer, setAnswer] = useState(finding.answer ?? "");
  const save = useMutation({ mutationFn: () => request(`${path}/findings/${finding.id}/answer`, { method: "POST", body: JSON.stringify({ answer }) }), onSuccess: onSaved });
  return <Box borderWidth="1px" borderRadius="md" p={3}>
    <HStack><Badge colorScheme={finding.severity === "low" ? "gray" : "orange"}>{finding.severity}</Badge><Text fontWeight="600">{finding.category.replace(/_/g, " ")}</Text></HStack>
    <Text mt={2}>{finding.explanation}</Text>
    <Text fontSize="sm" mt={2}><strong>{finding.location}:</strong> {finding.claim}</Text>
    {finding.source_quote && <Text fontSize="sm"><strong>{finding.source_location}:</strong> {finding.source_quote}</Text>}
    <Text mt={2}><strong>Buyer impact:</strong> {finding.client_impact}</Text>
    <Text><strong>Fix:</strong> {finding.required_fix}</Text>
    <Text><strong>Verify:</strong> {finding.verification_step}</Text>
    <Text fontSize="sm" color="gray.600">{finding.provenance.length} reviewer/source records retained</Text>
    <FormControl mt={3}><FormLabel fontSize="sm">Owner response</FormLabel><Textarea value={answer} onChange={e => setAnswer(e.target.value)} placeholder="Record evidence, an answer, or a decision. Re-review is required to resolve this concern." /></FormControl>
    <Button mt={2} size="sm" onClick={() => save.mutate()} isDisabled={!answer.trim()} isLoading={save.isPending}>Save response</Button>
    {save.error && <Text color="red.600" role="alert">{String(save.error)}</Text>}
  </Box>;
}

export function AdversarialReview({ proposalId, currentRunId, onSelected }: { proposalId: string; currentRunId?: string; onSelected: (run: AgentRun) => void }) {
  const query = useQueryClient(), toast = useToast();
  const path = `/proposals/${proposalId}/adversarial-reviews`;
  const [shots, setShots] = useState(1), [auto, setAuto] = useState(true), [gate, setGate] = useState(true);
  const [shownId, setShownId] = useState<string | null>(null);
  const config = useQuery({ queryKey: ["adversarial-config"], queryFn: () => request<Config>("/adversarial/config") });
  const automatic = useQuery({ queryKey: ["automatic-review", proposalId, currentRunId, config.data?.enabled], queryFn: () => request<AutomaticResult>(`/proposals/${proposalId}/automatic-review${currentRunId ? `?run_id=${currentRunId}` : ""}`), refetchInterval: q => config.data?.enabled && (!q.state.data || !q.state.data.terminal) ? 2000 : false });
  const panels = useQuery({ queryKey: ["adversarial", proposalId, currentRunId], queryFn: () => request<Panel[]>(path), refetchInterval: q => q.state.data?.some(active) || (automatic.data && !automatic.data.terminal) || (automatic.data?.panel_id && !q.state.data?.some(p => p.id === automatic.data?.panel_id)) ? 2000 : false });
  const shown = panels.data?.find(p => p.id === shownId) ?? panels.data?.[0];
  const latest = panels.data?.[0];
  const [applied, setApplied] = useState<string | null>(null);
  useEffect(() => {
    if (latest?.selected_run_id && latest.selected_run_id !== currentRunId && latest.selected_run_id !== applied && !active(latest)) {
      // Only refresh a just-finished panel based on the currently displayed draft. The server
      // never replaces a concurrent user edit; fetching latest keeps that guarantee in the UI.
      setApplied(latest.selected_run_id);
      request<AgentRun>(`/proposals/${proposalId}/agents/runs/latest/proposal-writer`).then(onSelected).catch(() => undefined);
    }
  }, [latest?.selected_run_id, latest?.status, currentRunId, applied, proposalId, onSelected]);
  const refresh = () => Promise.all([query.invalidateQueries({ queryKey: ["adversarial", proposalId] }), query.invalidateQueries({ queryKey: ["automatic-review", proposalId] })]);
  const failure = (e: Error) => toast({ status: "error", title: "Review action failed", description: e.message });
  const start = useMutation({ mutationFn: () => request<Panel>(path, { method: "POST", body: JSON.stringify({ shots_per_role_model: shots, max_rounds: 3, auto_redraft: auto, require_pass_for_export: gate }) }), onSuccess: p => { setShownId(p.id); refresh(); }, onError: failure });
  const cancel = useMutation({ mutationFn: () => request(`${path}/${shown?.id}/cancel`, { method: "POST" }), onSuccess: refresh, onError: failure });
  const retry = useMutation({ mutationFn: () => request(`${path}/${shown?.id}/retry-failed`, { method: "POST" }), onSuccess: refresh, onError: failure });
  const check = useMutation({ mutationFn: () => request<Preflight>("/adversarial/preflight", { method: "POST" }), onError: failure });
  const enable = useMutation({ mutationFn: () => request<Config>("/adversarial/config", { method: "PUT", body: JSON.stringify({ ...config.data, enabled: true }) }), onSuccess: () => query.invalidateQueries({ queryKey: ["adversarial-config"] }), onError: failure });
  return <Box borderWidth="1px" borderRadius="lg" p={{ base: 3, md: 5 }}>
    <Stack spacing={4}>
      <Heading size="md">Adversarial review</Heading>
      <Text>Review the bid from the buyer’s CEO, CFO, COO, and CTO perspectives across Sol, Astra, DeepSeek, and Grok. Combine their concerns, correct prose, and review again for up to three rounds. The best fully reviewed draft is selected; unresolved concerns remain visible.</Text>
      {config.data?.enabled && config.data.auto_review_on_draft !== false && <Text>New drafts are reviewed automatically. The best reviewed version is saved in draft history when the review finishes.</Text>}
      {automatic.data && automatic.data.status !== "not_requested" && <Text role="status">Automatic review: {automatic.data.status.replace(/_/g, " ")}{automatic.data.score !== null ? ` · Best score ${automatic.data.score}/100` : ""}{automatic.data.selected_is_current ? " · Best draft saved" : ""}</Text>}
      {automatic.data?.error && <Text color="orange.800">{automatic.data.error}</Text>}
      {!config.data?.enabled && <Box bg="orange.50" borderRadius="md" p={3}><Text>The reviewer panel is not enabled. All sixteen Hermes reviewer routes, model identities, and isolated settings must be verified first.</Text><HStack mt={2} flexWrap="wrap"><Button size="sm" onClick={() => check.mutate()} isLoading={check.isPending}>Check reviewer connections</Button>{check.data?.ready && <Button size="sm" onClick={() => enable.mutate()} isLoading={enable.isPending}>Enable reviewer panel</Button>}</HStack></Box>}
      {check.data && !check.data.ready && <Stack spacing={1}>{check.data.reviewers.filter(r => !r.ready).map(r => <Text key={r.profile} fontSize="sm" color="orange.800">{r.profile}: {r.error}</Text>)}</Stack>}
      <FormControl><FormLabel>Review depth</FormLabel><select className="select" value={shots} onChange={e => setShots(Number(e.target.value))}><option value={1}>Standard: 16 reviews per round</option><option value={3}>Three shots: 48 reviews per round</option></select></FormControl>
      <Text fontSize="sm">Up to {shots * 48} reviewer calls across three rounds, plus bounded retries and prose corrections. Each shot is a fresh review of the same revision.</Text>
      <Checkbox isChecked={auto} onChange={e => setAuto(e.target.checked)}>Automatically correct prose and re-review (up to three rounds)</Checkbox>
      <Checkbox isChecked={gate} onChange={e => setGate(e.target.checked)}>Require approval of the current package before exporting</Checkbox>
      <Button alignSelf="start" colorScheme="purple" onClick={() => start.mutate()} isLoading={start.isPending} isDisabled={!config.data?.enabled || !currentRunId || active(latest)}>Start adversarial review</Button>
      {(config.error || panels.error || automatic.error) && <Text color="red.600" role="alert">{String(config.error ?? panels.error ?? automatic.error)}</Text>}
      {panels.data && panels.data.length > 1 && <FormControl><FormLabel>Review history</FormLabel><select className="select" value={shown?.id ?? ""} onChange={e => setShownId(e.target.value)}>{panels.data.map((p, i) => <option key={p.id} value={p.id}>Review {panels.data!.length - i} · {p.status}</option>)}</select></FormControl>}
      {shown && <>
        <HStack flexWrap="wrap"><Badge colorScheme={shown.approval_current ? "green" : "orange"}>{shown.approval_current ? "PASS · current package" : shown.verdict === "PASS" ? "Approval expired after edits" : shown.verdict}</Badge><Badge>{shown.status}</Badge>{active(shown) && <Button size="sm" onClick={() => cancel.mutate()} isLoading={cancel.isPending} isDisabled={shown.cancel_requested}>{shown.cancel_requested ? "Cancellation requested" : "Cancel review"}</Button>}<Button as="a" size="sm" href={`${apiBase}${path}/${shown.id}/report`}>Download full report</Button></HStack>
        {shown.error && <Text color="orange.800">{shown.error}</Text>}
        <Text fontSize="sm">Measured tokens: {shown.tokens_used ?? "unknown / incomplete"}. Cost: unknown. Budget accounting includes conservative reservations for unmeasured calls.</Text>
        {shown.status === "needs_review" && !shown.selected_run_id && <Button alignSelf="start" size="sm" onClick={() => retry.mutate()} isLoading={retry.isPending}>Retry eligible failed reviewers</Button>}
        {shown.rounds.map(r => <Box key={r.id} borderWidth="1px" borderRadius="md" p={3}>
          <HStack flexWrap="wrap"><Heading size="sm">Round {r.number}</Heading><Badge>{r.verdict}</Badge><Badge>{r.score === null ? "Scoring pending" : `${r.score}/100`}</Badge>{r.id === shown.selected_round_id && <Badge colorScheme="purple">Best reviewed draft</Badge>}</HStack>
          <Text mt={2}>{r.jobs.filter(j => j.status === "completed").length}/{r.jobs.length} reviews complete · {r.jobs.filter(j => j.status === "failed").length} failed</Text>
          <Box overflowX="auto" mt={3}><table style={{ width: "100%", borderCollapse: "collapse", minWidth: 500 }}><caption style={{ textAlign: "left" }}>Reviewer coverage · each cell lists its shots</caption><thead><tr><th scope="col" style={{ textAlign: "left" }}>Perspective</th>{[...new Set(r.jobs.map(j => j.expected_model))].map(m => <th scope="col" key={m} style={{ textAlign: "left", padding: 8 }}>{m}</th>)}</tr></thead><tbody>{[...new Set(r.jobs.map(j => j.role))].map(role => <tr key={role}><th scope="row" style={{ textAlign: "left" }}>{role.toUpperCase()}</th>{[...new Set(r.jobs.map(j => j.expected_model))].map(m => <td key={m} style={{ padding: 8, verticalAlign: "top" }}>{r.jobs.filter(j => j.role === role && j.expected_model === m).map(j => <Text key={j.id} fontSize="sm">{j.shot}: {j.status === "completed" ? [...j.attempts].reverse().find(a => a.status === "completed")?.result?.verdict ?? j.status : j.status}</Text>)}</td>)}</tr>)}</tbody></table></Box>
          {r.jobs.filter(j => j.error).map(j => <Text key={j.id} fontSize="sm" color="orange.800">{j.role.toUpperCase()} / {j.expected_model}, shot {j.shot}: {j.error}</Text>)}
          {r.report.dimensions && <Text fontSize="sm" mt={2}>{Object.entries(r.report.dimensions).map(([k, v]) => `${k}: ${v}`).join(" · ")}</Text>}
          <details style={{ marginTop: 12 }}><summary>Score, evidence packet, and revision</summary><Text fontSize="sm">{r.report.score_explanation}</Text><Text fontSize="sm" overflowWrap="anywhere">Revision {r.revision_id} · SHA-256 {r.packet_hash}</Text><Button as="a" href={`${apiBase}${path}/${shown.id}/rounds/${r.id}/packet`} target="_blank" size="sm" mt={2}>Inspect frozen evidence and draft</Button></details>
          <Stack mt={3} spacing={3}>{r.findings.map(f => <Concern key={f.id} finding={f} path={`${path}/${shown.id}`} onSaved={refresh} />)}</Stack>
        </Box>)}
      </>}
    </Stack>
  </Box>;
}
