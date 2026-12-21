import { useMemo, useState } from "react";
import {
  Badge, Box, Button, Heading, HStack, SimpleGrid, Spinner, Stack, Tab, TabList, TabPanel, TabPanels, Tabs, Text, useToast,
} from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft } from "lucide-react";
import { Link } from "react-router-dom";
import { AdversarialReview } from "../AdversarialReview";
import { api, CheckReport, errorDetail, ExportBlockedError, GeneratedDocument, Quote } from "../api/client";
import { fileLink, useFrameSource } from "../auth/files";
import { FindingsList } from "../ExportCheck";
import { billingLabel, formatMoney, plainError } from "../quoteFormat";
import { pricingMethodLabel, valueLabel } from "../labels";
import { proposalStatusColor } from "../proposalStatus";
import { StatusSelect } from "./ProposalCards";

function latestPdf(documents: Array<Record<string, unknown>> | undefined): GeneratedDocument | null {
  const pdfs = (documents ?? [])
    .filter((document) => document.format === "pdf" && !document.superseded_by)
    .sort((left, right) => String(right.created_at ?? "").localeCompare(String(left.created_at ?? "")));
  return (pdfs[0] as GeneratedDocument | undefined) ?? null;
}

/** A running or failed run stores "{}": that is no draft. */
function hasDraft(outputJson: string | undefined): boolean {
  if (!outputJson) return false;
  try {
    return Object.keys(JSON.parse(outputJson) as object).length > 0;
  } catch {
    return false;
  }
}

function PreviewFrame({ url }: { url: string }) {
  return <iframe className="proposal-preview-frame" title="Readable proposal preview" sandbox="" referrerPolicy="no-referrer" {...useFrameSource(url)} />;
}

/** The quote, read-only: the totals and one card per line. Lines are edited on the desktop workspace. */
export function QuoteSummary({ quote }: { quote: Quote }) {
  const { totals, lines } = quote;
  const cells: [string, number][] = [
    ["Contract value", totals.contract_value],
    ["Due at signing", totals.due_at_signing],
    ["One-time", totals.one_time_total],
    ["Monthly", totals.monthly_recurring],
    ["Annual", totals.annual_recurring],
    ["First year", totals.first_year_total],
  ];
  return (
    <Stack spacing={4}>
      <SimpleGrid columns={2} spacing={2}>
        {cells.map(([label, value]) => (
          <Box key={label} className="phone-card">
            <Text fontSize="xs" color="gray.600" textTransform="uppercase">{label}</Text>
            <Text fontWeight="700">{formatMoney(value)}</Text>
          </Box>
        ))}
      </SimpleGrid>
      {lines.length === 0 ? (
        <Text color="gray.600">No quote lines yet.</Text>
      ) : (
        <Stack spacing={2}>
          {lines.map((line, index) => (
            <Box key={line.id ?? `labor-${index}`} className="phone-card">
              <HStack justify="space-between" align="start" spacing={3}>
                <Text fontWeight="600">{line.name}</Text>
                <Text fontWeight="700" whiteSpace="nowrap">{formatMoney(line.amount)}</Text>
              </HStack>
              <Text fontSize="sm" color="gray.600">
                {billingLabel(line.billing)} · {line.quantity} {line.unit} × {formatMoney(line.unit_price)}
                {line.periods != null ? ` · ${line.periods} periods = ${formatMoney(line.contract_value)}` : ""}
              </Text>
              {line.scope_ref && <Text fontSize="sm" mt={1}>{line.scope_ref}</Text>}
              {line.optional && <Badge mt={1}>Optional</Badge>}
            </Box>
          ))}
        </Stack>
      )}
    </Stack>
  );
}

function QuoteTab({ proposalId, standard }: { proposalId: string; standard: boolean }) {
  const quote = useQuery({ queryKey: ["quote", proposalId], queryFn: () => api.quote(proposalId), enabled: standard });
  if (!standard) return <Text color="gray.600">Quote lines are available on standard proposals.</Text>;
  if (quote.isLoading) return <Text color="gray.600">Loading the quote...</Text>;
  if (quote.isError || !quote.data) return <Text color="red.600">Could not load the quote: {plainError(quote.error)}</Text>;
  return <QuoteSummary quote={quote.data} />;
}

/** A proposal on a phone: read it, see the quote and the review, change the status. Writing, pricing and settings
 *  stay on the desktop workspace, which `fullWorkspaceHref` opens. */
export function ProposalReview({ proposalId, fullWorkspaceHref }: { proposalId: string; fullWorkspaceHref: string }) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [opened] = useState(() => Date.now().toString());
  const [report, setReport] = useState<CheckReport | null>(null);
  const proposal = useQuery({ queryKey: ["proposal", proposalId], queryFn: () => api.proposal(proposalId) });
  const run = useQuery({
    queryKey: ["proposal-writer-run", proposalId],
    queryFn: () => api.latestProposalWriterRun(proposalId),
    retry: false,
    refetchInterval: (query) => (query.state.data?.status === "running" ? 4000 : false),
  });
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["proposal", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["proposal-writer-run", proposalId] });
  };
  const statusMutation = useMutation({
    mutationFn: (status: string) => api.updateProposal(proposalId, { status }),
    onSuccess: () => {
      refresh();
      queryClient.invalidateQueries({ queryKey: ["proposals"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard"] });
      toast({ status: "success", title: "Proposal status updated" });
    },
    onError: (error) => toast({ status: "error", title: "Status update failed", description: errorDetail(error) }),
  });
  const pdfMutation = useMutation({
    mutationFn: () => api.pdf(proposalId),
    onSuccess: () => {
      refresh();
      toast({ status: "success", title: "PDF ready" });
    },
    onError: (error) => {
      if (error instanceof ExportBlockedError) {
        setReport(error.report);
        toast({ status: "warning", title: "The export check blocked the PDF", description: "See the Review tab." });
        return;
      }
      toast({ status: "error", title: "PDF failed", description: errorDetail(error) });
    },
  });
  const checkMutation = useMutation({
    mutationFn: () => api.checkExport(proposalId, "pdf"),
    onSuccess: setReport,
    onError: (error) => toast({ status: "error", title: "Export check failed", description: errorDetail(error) }),
  });

  const data = proposal.data;
  const pdf = useMemo(() => latestPdf(data?.documents), [data?.documents]);
  if (proposal.isLoading) return <HStack><Spinner size="sm" /><Text color="gray.600">Loading the proposal...</Text></HStack>;
  if (proposal.isError || !data) {
    return (
      <Stack>
        <Text color="red.600">Could not load the proposal: {errorDetail(proposal.error)}</Text>
        <Link to="/proposals" className="phone-back-link"><ArrowLeft size={16} aria-hidden /> Proposals</Link>
      </Stack>
    );
  }

  const running = run.data?.status === "running";
  const readable = !running && (hasDraft(run.data?.output_json) || data.documents.length > 0);
  const shownReport = report ?? pdf?.check_report ?? null;

  return (
    <Stack spacing={4}>
      <Link to="/proposals" className="phone-back-link"><ArrowLeft size={16} aria-hidden /> Proposals</Link>
      <Box>
        <Heading as="h2" size="md">{data.title}</Heading>
        <Text color="gray.600" fontSize="sm">
          {[data.client?.company_name, data.project_name].filter(Boolean).join(" · ")}
        </Text>
        <HStack spacing={2} mt={2} flexWrap="wrap">
          <Badge colorScheme={proposalStatusColor(data.status)}>{valueLabel(data.status)}</Badge>
          <Badge>v{data.version}</Badge>
          <Badge>{pricingMethodLabel(data.pricing_method)}</Badge>
        </HStack>
      </Box>
      <HStack justify="space-between" className="phone-card">
        <Text fontWeight="600">Status</Text>
        <StatusSelect value={data.status} label="Proposal status" disabled={statusMutation.isPending} onChange={(status) => statusMutation.mutate(status)} />
      </HStack>
      <Tabs isFitted isLazy colorScheme="blue">
        <TabList>
          <Tab>Preview</Tab>
          <Tab>Quote</Tab>
          <Tab>Review</Tab>
        </TabList>
        <TabPanels>
          <TabPanel px={0}>
            <Stack spacing={3}>
              {running && (
                <HStack className="generation-banner" spacing={3}>
                  <Spinner size="sm" color="blue.500" />
                  <Text fontSize="sm">The writer is drafting this proposal. The preview appears when it finishes.</Text>
                </HStack>
              )}
              {readable ? (
                <>
                  <HStack flexWrap="wrap">
                    {pdf && <Button as="a" {...fileLink(api.downloadUrl(proposalId, pdf.id))} target="_blank" rel="noreferrer" colorScheme="blue">Open PDF</Button>}
                    <Button variant="outline" onClick={() => pdfMutation.mutate()} isLoading={pdfMutation.isPending}>{pdf ? "Refresh PDF" : "Create PDF"}</Button>
                  </HStack>
                  <PreviewFrame url={api.previewUrl(proposalId, `${run.data?.id ?? ""}-${opened}`)} />
                </>
              ) : !running ? (
                <Text color="gray.600">This proposal has no draft yet. Drafts are written from the full workspace.</Text>
              ) : null}
            </Stack>
          </TabPanel>
          <TabPanel px={0}>
            <QuoteTab proposalId={proposalId} standard={data.proposal_template === "default"} />
          </TabPanel>
          <TabPanel px={0}>
            <Stack spacing={4}>
              {run.data?.status === "needs_review" && (
                <Box borderWidth="1px" borderColor="orange.300" bg="orange.50" borderRadius="md" p={3}>
                  <Badge colorScheme="orange">Needs review</Badge>
                  <Text fontSize="sm" mt={1}>{run.data.error_message ?? "This draft was saved for owner review."}</Text>
                </Box>
              )}
              <Box className="phone-card">
                <HStack justify="space-between" mb={2}>
                  <Heading as="h3" size="sm">Export check</Heading>
                  <Button size="sm" variant="outline" onClick={() => checkMutation.mutate()} isLoading={checkMutation.isPending} isDisabled={!readable}>Run check</Button>
                </HStack>
                {shownReport ? <FindingsList findings={shownReport.findings} /> : <Text fontSize="sm" color="gray.600">Not checked yet.</Text>}
              </Box>
              <AdversarialReview proposalId={proposalId} currentRunId={run.data?.id} onSelected={refresh} />
            </Stack>
          </TabPanel>
        </TabPanels>
      </Tabs>
      <Link to={fullWorkspaceHref} className="phone-more-link">Open the full workspace (laid out for a larger screen)</Link>
    </Stack>
  );
}
