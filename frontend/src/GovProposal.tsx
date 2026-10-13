import { useEffect, useState } from "react";
import { Box, Button, Checkbox, FormControl, FormLabel, Heading, Input, Stack, Text, Textarea, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AgentRun, api, Proposal } from "./api/client";
import { ENGINE_PRICING_NOTE, useEnginePriced } from "./EngineRuns";

export type GovSection = { id: string; title: string; content: string; applicable: boolean; omission_reason: string; sources: string[]; table: { columns: string[]; rows: Record<string, string>[] } | null };
export type GovReview = { id: string; kind: string; severity: string; section_id: string; requirement_id: string; explanation: string; resolved: boolean; resolution: string };
export type GovDraft = { template_key: "gov"; template_version: number; sections: GovSection[]; review_items: GovReview[] };
export type GovUpdate = { template_key: "gov"; sections: GovSection[]; review_items: GovReview[] };
export type BidContext = {
  buyer_type?: "unspecified" | "private" | "public" | "prime_contractor";
  requirements?: Record<string, string>[];
  past_performance?: Record<string, string>[];
  price_items?: Record<string, string>[];
  [key: string]: string | Record<string, string>[] | undefined;
};

function Rows({ columns, rows, onChange, readOnly = false }: { columns: string[]; rows: Record<string, string>[]; onChange: (rows: Record<string, string>[]) => void; readOnly?: boolean }) {
  return <Stack spacing={3}>
    {rows.map((row, index) => <Box key={index} borderWidth="1px" borderRadius="md" p={3}>
      <Stack spacing={2}>{columns.map(column => <FormControl key={column}><FormLabel fontSize="sm">{column}</FormLabel>
        <Textarea rows={2} value={row[column] ?? ""} isReadOnly={readOnly} onChange={e => onChange(rows.map((r, i) => i === index ? { ...r, [column]: e.target.value } : r))} />
      </FormControl>)}
      {!readOnly && <Button size="sm" alignSelf="start" onClick={() => onChange(rows.filter((_, i) => i !== index))}>Remove row</Button>}</Stack>
    </Box>)}
    {!readOnly && <Button size="sm" alignSelf="start" onClick={() => onChange([...rows, Object.fromEntries(columns.map(c => [c, c === "Coverage" ? "missing" : ""]))])}>Add row</Button>}
  </Stack>;
}

const BID_FIELDS: [string, string][] = [
  ["buyer_name", "Buyer name"], ["reference", "Bid / solicitation reference"], ["due_date", "Due date and timezone"],
  ["period_of_performance", "Period of performance"], ["place_of_performance", "Place of performance"], ["validity_period", "Offer validity"],
  ["instructions", "Buyer instructions or RFP text"], ["evaluation_factors", "Evaluation factors and priorities"],
  ["required_volumes", "Required volumes"], ["formatting", "Formatting and page limits"], ["required_forms", "Required forms"],
  ["amendments", "Amendments and actual acknowledgment status"], ["offeror", "Offeror details and supplied identifiers"],
  ["capabilities", "Verified capabilities"], ["staffing", "Available people and proposed roles"], ["payment_terms", "Proposed payment terms"],
  ["price_schedule", "Requested price schedule / options"], ["assumptions", "Assumptions and exceptions"],
  ["attachments", "Available supporting materials"], ["authorized_legend", "Authorized document legend"],
];

export function GovSettings({ proposal, savedTemplate }: { proposal: Proposal; savedTemplate?: string }) {
  const [template, setTemplate] = useState(proposal.proposal_template ?? "default");
  const [context, setContext] = useState<BidContext>(proposal.bid_context ?? {});
  const [attach, setAttach] = useState(proposal.gov_attach_msa ?? false);
  const query = useQueryClient();
  const toast = useToast();
  useEffect(() => { setTemplate(proposal.proposal_template); setContext(proposal.bid_context ?? {}); setAttach(proposal.gov_attach_msa); }, [proposal]);
  const save = useMutation({ mutationFn: () => api.updateProposal(proposal.id, { proposal_template: template, bid_context: context, gov_attach_msa: attach }),
    onSuccess: () => { query.invalidateQueries({ queryKey: ["proposal", proposal.id] }); query.invalidateQueries({ queryKey: ["engine-offer", proposal.id] }); toast({ status: "success", title: "Proposal template saved" }); },
    onError: e => toast({ status: "error", title: "Could not save template", description: String(e) }) });
  return <Stack spacing={3} borderWidth="1px" borderRadius="md" p={4}>
    <FormControl id="proposal-template"><FormLabel>Proposal template</FormLabel><select id="proposal-template" className="select" value={template} onChange={e => setTemplate(e.target.value as "default" | "gov")}><option value="default">Default</option><option value="gov">Gov</option></select></FormControl>
    {template === "gov" && <>
      <Text fontSize="sm">Government-style structure with requirements mapping, technical approach, delivery plans, qualifications, and pricing. Use for public or private bids; tailor to any buyer instructions.</Text>
      <details><summary>Bid details (optional)</summary><Stack spacing={3} mt={3}>
        <FormControl id="gov-buyer-type"><FormLabel>Buyer type</FormLabel><select id="gov-buyer-type" className="select" value={context.buyer_type ?? "unspecified"} onChange={e => setContext({ ...context, buyer_type: e.target.value as BidContext["buyer_type"] })}>{["unspecified", "private", "public", "prime_contractor"].map(v => <option key={v} value={v}>{v.replace(/_/g, " ")}</option>)}</select></FormControl>
        {BID_FIELDS.map(([key, label]) => <FormControl key={key}><FormLabel>{label}</FormLabel><Textarea rows={key === "instructions" ? 6 : 2} value={String(context[key] ?? "")} onChange={e => setContext({ ...context, [key]: e.target.value })} /></FormControl>)}
        <Heading size="sm">Requirements</Heading>
        <Rows columns={["id", "text", "source", "evaluation_factor", "evidence"]} rows={context.requirements ?? []} onChange={rows => setContext({ ...context, requirements: rows })} />
        <Heading size="sm">Verified past performance</Heading>
        <Text fontSize="sm">Attribute experience to the company, person, or partner that performed it. Include reference contacts only when authorized.</Text>
        <Rows columns={["project", "performer_role", "dates", "scope", "result", "relevance", "reference"]} rows={context.past_performance ?? []} onChange={rows => setContext({ ...context, past_performance: rows })} />
        <Heading size="sm">Buyer price item labels (optional)</Heading>
        <Text fontSize="sm">One label per calculated price row, in order. Use the buyer's item or CLIN identifiers and base/option periods. Amounts remain calculated.</Text>
        <Rows columns={["item_id", "description", "period", "assumptions"]} rows={context.price_items ?? []} onChange={rows => setContext({ ...context, price_items: rows })} />
      </Stack></details>
      <Checkbox isChecked={attach} onChange={e => setAttach(e.target.checked)}>Attach the selected MSA to new Gov drafts</Checkbox>
    </>}
    {savedTemplate && savedTemplate !== template && <Text color="orange.700">The saved draft uses {savedTemplate === "gov" ? "Gov" : "Default"}. Save settings and generate a new draft to apply this selection. Existing exports keep the saved draft's format.</Text>}
    {proposal.upwork_safe && savedTemplate === "gov" && <Text color="orange.700">Contact masking is enabled. Check that buyer-required offeror and contact details are available before submitting.</Text>}
    <Button alignSelf="start" onClick={() => save.mutate()} isLoading={save.isPending}>Save Template &amp; Bid Details</Button>
  </Stack>;
}

export function DraftHistory({ proposalId, currentRunId }: { proposalId: string; currentRunId?: string }) {
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState("");
  const history = useQuery({ queryKey: ["proposal-draft-history", proposalId, currentRunId], queryFn: () => api.proposalRuns(proposalId), enabled: open });
  const entries = (history.data ?? []).filter(r => r.agent_name === "proposal_writer" && !["running", "failed"].includes(r.status)).sort((a, b) => b.created_at.localeCompare(a.created_at));
  const run = entries.find(r => r.id === selected);
  let saved: Record<string, unknown> | null = null;
  try { saved = run ? JSON.parse(run.output_json) : null; } catch { /* Display a readable error below. */ }
  const sections: GovSection[] = saved?.template_key === "gov" ? (saved as unknown as GovDraft).sections : [];
  // The writer's one master revision after the adversarial review carries master_revision_of.
  const isMasterRevision = (inputJson: string) => { try { return !!(JSON.parse(inputJson) as { master_revision_of?: unknown } | null)?.master_revision_of; } catch { return false; } };
  return <Box borderWidth="1px" borderRadius="md" p={4}><details onToggle={e => setOpen(e.currentTarget.open)}><summary>Draft history</summary><Stack mt={3} spacing={3}>
    <Text fontSize="sm">Previous versions are read-only. Your current draft remains unchanged.</Text>
    <select aria-label="Previous draft" className="select" value={selected} onChange={e => setSelected(e.target.value)}><option value="">Choose a saved version</option>{entries.map(r => <option key={r.id} value={r.id}>{new Date(r.created_at).toLocaleString()} · {r.status}{isMasterRevision(r.input_json) ? " · after adversarial review" : ""}{r.id === currentRunId ? " · current" : ""}</option>)}</select>
    {history.isError && <Text color="red.600">Could not load previous drafts.</Text>}
    {saved && sections.map(s => <details key={s.id}><summary>{s.title}{!s.applicable && " (omitted)"}</summary><Text whiteSpace="pre-wrap" my={3}>{s.content}</Text>{s.table && <Rows columns={s.table.columns} rows={s.table.rows} readOnly onChange={() => {}} />}</details>)}
    {saved && !sections.length && ["overview_objectives", "issues_you_face", "solutions_that_define_success", "scope_limitations", "pricing", "executive_summary"].map(key => <Box key={key}><Heading size="xs">{key.replace(/_/g, " ")}</Heading><Text whiteSpace="pre-wrap">{Array.isArray(saved![key]) ? (saved![key] as string[]).join("\n") : String(saved![key] ?? "")}</Text></Box>)}
    {run && !saved && <Text color="red.600">This saved version could not be read.</Text>}
  </Stack></details></Box>;
}

export function GovEditor({ draft, proposalId, onSaved }: { draft: GovDraft; proposalId: string; onSaved: (run: AgentRun) => void }) {
  const [sections, setSections] = useState(draft.sections);
  const [reviews, setReviews] = useState(draft.review_items);
  const [instructions, setInstructions] = useState<Record<string, string>>({});
  const toast = useToast();
  const enginePriced = useEnginePriced(proposalId);
  useEffect(() => { setSections(draft.sections); setReviews(draft.review_items); }, [draft]);
  const save = useMutation({ mutationFn: () => api.updateProposalDraft(proposalId, { template_key: "gov", sections, review_items: reviews }), onSuccess: onSaved, onError: e => toast({ status: "error", title: "Could not save draft", description: String(e) }) });
  const regen = useMutation({ mutationFn: async (key: string) => {
    // Save local edits first so regeneration cannot discard them.
    await api.updateProposalDraft(proposalId, { template_key: "gov", sections, review_items: reviews });
    return api.regenerateProposalSection(proposalId, { section_key: key, instruction: instructions[key] });
  }, onSuccess: onSaved, onError: e => toast({ status: "error", title: "Could not regenerate section", description: String(e) }) });
  const patch = (id: string, value: Partial<GovSection>) => setSections(sections.map(s => s.id === id ? { ...s, ...value } : s));
  return <Stack spacing={4}>
    <Heading size="md">Gov draft · version {draft.template_version}</Heading>
    <Text fontSize="sm">Combined proposal draft. Review evidence and buyer instructions before submission. Pricing is calculated; regenerate its section after changing pricing inputs.</Text>
    <Button alignSelf="start" onClick={() => save.mutate()} isLoading={save.isPending} isDisabled={regen.isPending}>Save Edits</Button>
    <Box borderWidth="1px" borderColor="orange.200" p={4} borderRadius="md"><Heading size="sm" mb={3}>Review items ({reviews.filter(r => !r.resolved).length} open)</Heading>
      <Stack spacing={3}>{reviews.map((r, i) => <Box key={r.id}>
        <a href={`#gov-${r.section_id}`}><Text textDecoration="underline">{r.explanation}</Text></a>
        <Input mt={1} placeholder="Resolution and supporting evidence" value={r.resolution} onChange={e => setReviews(reviews.map((v, n) => n === i ? { ...v, resolution: e.target.value } : v))} />
        <Checkbox isChecked={r.resolved} isDisabled={!r.resolution.trim()} onChange={e => setReviews(reviews.map((v, n) => n === i ? { ...v, resolved: e.target.checked } : v))}>Resolved</Checkbox>
      </Box>)}</Stack><Text fontSize="sm" mt={3}>Missing content and requirement gaps are checked again when you save.</Text>
    </Box>
    {sections.map(s => <Box key={s.id} id={`gov-${s.id}`} borderWidth="1px" borderRadius="md" p={4}>
      <details open={s.id === "executive_summary"}><summary><strong>{s.title}</strong>{!s.applicable && " (omitted)"}</summary><Stack mt={3} spacing={3}>
        {s.id !== "price_cost" && <><Checkbox isChecked={s.applicable} onChange={e => patch(s.id, { applicable: e.target.checked })}>Include in document</Checkbox>
          {!s.applicable && <Input placeholder="Reason this section does not apply" value={s.omission_reason} onChange={e => patch(s.id, { omission_reason: e.target.value })} />}</>}
        <Textarea rows={8} isReadOnly={s.id === "price_cost"} value={s.content} onChange={e => patch(s.id, { content: e.target.value })} />
        {s.table && <Rows columns={s.table.columns} rows={s.table.rows} readOnly={s.id === "price_cost"} onChange={rows => patch(s.id, { table: { ...s.table!, rows } })} />}
        {s.id === "price_cost" && enginePriced && <Text fontSize="sm" color="gray.600">{ENGINE_PRICING_NOTE}</Text>}
        {!['administrative', 'appendices', 'qualifications_past_performance'].includes(s.id) && !(s.id === "price_cost" && enginePriced) && <><Input placeholder="Section regeneration instructions" value={instructions[s.id] ?? ""} onChange={e => setInstructions({ ...instructions, [s.id]: e.target.value })} /><Button alignSelf="start" onClick={() => regen.mutate(s.id)} isLoading={regen.isPending} isDisabled={save.isPending}>Regenerate Section</Button></>}
      </Stack></details>
    </Box>)}
  </Stack>;
}
