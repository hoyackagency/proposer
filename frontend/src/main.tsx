import { CommercialTerms } from "./CommercialTerms";
import { QuotePanel } from "./QuotePanel";
import { CatalogPage } from "./CatalogPage";
import { OfferingItems } from "./OfferingItems";
import { ModelsReview } from "./ModelsReview";
import { ModelPresets } from "./ModelPresets";
import { llmStatusView } from "./llmStatusChip";
import { AdversarialReview } from "./AdversarialReview";
import { EngineRuns, ENGINE_PRICING_NOTE, useEnginePriced } from "./EngineRuns";
import { VisualsPanel } from "./VisualsPanel";
import { MeetingRecordings } from "./MeetingRecordings";
import { ProposalSources } from "./ProposalSources";
import { PlanningDocuments } from "./PlanningDocuments";
import { AuthGate } from "./auth/AuthGate";
import { registerServiceWorker } from "./registerServiceWorker";
import { fileLink, useFrameSource } from "./auth/files";
import React, { useEffect, useMemo, useState } from "react";
import ReactDOM from "react-dom/client";
import {
  Badge,
  Box,
  Button,
  ChakraProvider,
  Container,
  Divider,
  FormControl,
  FormHelperText,
  FormLabel,
  Grid,
  Heading,
  HStack,
  IconButton,
  Input,
  Spinner,
  Switch,
  Stack,
  Table,
  Tbody,
  Td,
  Text,
  Textarea,
  Th,
  Thead,
  Tr,
  useToast,
} from "@chakra-ui/react";
import { QueryClient, QueryClientProvider, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bot, BookOpen, Building2, CircleDollarSign, FileSignature, FileText, LayoutDashboard, type LucideIcon, Megaphone, Package, Settings, Trash2, TrendingUp, Users } from "lucide-react";
import { BrowserRouter, Link, Navigate, NavLink, Route, Routes, useNavigate, useParams, useSearchParams } from "react-router-dom";
// errorDetail: the request helper throws Error(<response body>), which FastAPI writes as {"detail": ...}.
import { AgentConfig, AgentRun, api, Campaign, CheckReport, CheckSeverity, Client, DashboardBucket, errorDetail, CompanyProfile, ExportBlockedError, ExportCheckInfo, Exhibit, LlmStatus, GeneratedDocument, LayoutStatus, MSATemplate, PlanningLineItem, PlanningPricingTable, PlanningScopeInputs, Proposal, WriterSettings } from "./api/client";
import "@fontsource-variable/inter";
import "@fontsource-variable/space-grotesk";
import "./styles.css";
import { theme } from "./theme";
import { matchesProposalFilter } from "./proposalFilter";
import { BlockedExportModal, CheckReportModal, DocumentChecks } from "./ExportCheck";
import { GovSettings, GovEditor, GovDraft, DraftHistory } from "./GovProposal";
import { NAV_ITEMS } from "./navigation";
import { PROPOSAL_STATUSES, proposalStatusColor, titleize } from "./proposalStatus";
import { usePhoneLayout } from "./mobile/usePhoneLayout";
import { PhoneShell } from "./mobile/PhoneShell";
import { ProposalCards } from "./mobile/ProposalCards";
import { ProposalReview } from "./mobile/ProposalReview";

const queryClient = new QueryClient();

const LIST_PAGE_SIZE = 10;
// The chart colors of the Northstar tokens (--chart-1 to --chart-5 in styles.css), then a sixth for the one list
// here that has six entries (the pricing methods).
const CHART_COLORS = ["hsl(var(--chart-1))", "hsl(var(--chart-2))", "hsl(var(--chart-3))", "hsl(var(--chart-4))", "hsl(var(--chart-5))", "hsl(265 45% 60%)"];
// A status keeps one color wherever it is drawn, whatever its rank by value: the same meaning as its badge.
const STATUS_CHART_COLORS: Record<string, string> = {
  accepted: "hsl(var(--chart-2))",
  sent: "hsl(var(--chart-1))",
  pending: "hsl(var(--chart-3))",
  draft: "hsl(var(--chart-5))",
  declined: "hsl(var(--destructive))",
};
const PRICING_METHOD_LABELS: Record<string, string> = {
  auto: "Automatic", t_and_m: "Time and materials", fixed_price: "Fixed price", value_pricing: "Value pricing",
  subscription: "Subscription", license: "License",
};
const statusChartColor = (status: string, index: number) => STATUS_CHART_COLORS[status] ?? CHART_COLORS[index % CHART_COLORS.length];
const NAV_ICONS: Record<string, LucideIcon> = {
  "/dashboard": LayoutDashboard, "/proposals": FileText, "/clients": Building2, "/campaigns": Megaphone, "/catalog": Package,
  "/contracts": FileSignature, "/agents": Bot, "/settings": Settings, "/profile": BookOpen,
};

function usePagedItems<T>(items: T[], pageSize = LIST_PAGE_SIZE) {
  const [page, setPage] = useState(1);
  const pageCount = Math.max(1, Math.ceil(items.length / pageSize));

  useEffect(() => {
    setPage((current) => Math.min(current, pageCount));
  }, [pageCount]);

  const start = (page - 1) * pageSize;
  return {
    page,
    pageCount,
    setPage,
    items: items.slice(start, start + pageSize),
    start,
    total: items.length,
  };
}

function App() {
  return (
    <ChakraProvider theme={theme}>
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <AuthGate>
            <AppShell />
          </AuthGate>
        </BrowserRouter>
      </QueryClientProvider>
    </ChakraProvider>
  );
}

/** The readable preview. With sign-in on the page is fetched with it; an <iframe> address cannot carry one.
 *  sandbox="" gives the frame an opaque origin with no scripts, forms, popups or top navigation: a srcDoc frame would
 *  otherwise share this page's origin, and with it the signed-in session in localStorage. */
function ProposalPreviewFrame({ url }: { url: string }) {
  return (
    <iframe
      className="proposal-preview-frame"
      title="Readable proposal preview"
      sandbox=""
      referrerPolicy="no-referrer"
      {...useFrameSource(url)}
    />
  );
}

function AppRoutes() {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/dashboard" replace />} />
      <Route path="/dashboard" element={<DashboardView />} />
      <Route path="/proposals" element={<ProposalsView />} />
      <Route path="/proposals/:proposalId" element={<ProposalRoute />} />
      <Route path="/clients" element={<ClientsView />} />
      <Route path="/campaigns" element={<CampaignsView />} />
      <Route path="/catalog" element={<CatalogPage />} />
      <Route path="/contracts" element={<ContractsView />} />
      <Route path="/agents" element={<AgentsView />} />
      <Route path="/settings" element={<SettingsView />} />
      <Route path="/profile" element={<CompanyProfileView />} />
      <Route path="*" element={<Navigate to="/proposals" replace />} />
    </Routes>
  );
}

function AppShell() {
  const phone = usePhoneLayout();
  if (phone) return <PhoneShell><AppRoutes /></PhoneShell>;
  return (
    <Box className="app-shell">
      <Box as="aside" className="app-sidebar">
        <Box className="app-sidebar-brand">
          <Text className="app-sidebar-name">Northstar</Text>
          <Text className="app-sidebar-module">Proposer</Text>
        </Box>
        <Box as="nav" aria-label="Primary" className="app-sidebar-nav">
          {NAV_ITEMS.map((item) => {
            const Icon = NAV_ICONS[item.to] ?? FileText;
            return (
              <NavLink key={item.to} to={item.to} className={({ isActive }) => `app-nav-link ${isActive ? "active" : ""}`}>
                <Icon size={16} aria-hidden />
                {item.label}
              </NavLink>
            );
          })}
        </Box>
      </Box>
      <Box as="main" className="app-main">
        <Container maxW="1240px" px={0}>
          <AppRoutes />
        </Container>
      </Box>
    </Box>
  );
}

function DashboardView() {
  const navigate = useNavigate();
  const dashboard = useQuery({ queryKey: ["dashboard"], queryFn: api.dashboard });
  const usage = useQuery({ queryKey: ["llm-usage", "7d"], queryFn: () => api.llmUsage({ since: "7d" }) });
  const data = dashboard.data;
  const totals = data?.totals;
  return (
    <Stack spacing={6}>
      <PageHeader
        title="Dashboard"
        description="What is in the pipeline, who it is for, and how the writer has been running."
        actions={<Button colorScheme="blue" onClick={() => navigate("/proposals")}>Go to proposals</Button>}
      />
      <Grid templateColumns={{ base: "1fr 1fr", md: "repeat(4, 1fr)" }} gap={{ base: 2, md: 4 }}>
        <MetricCard label="Pipeline value" value={formatCurrency(totals?.pipeline_value ?? 0)} icon={TrendingUp} emphasis />
        <MetricCard label="Proposals" value={String(totals?.proposal_count ?? 0)} subValue={`${totals?.priced_proposal_count ?? 0} priced`} icon={FileText} />
        <MetricCard label="Clients" value={String(totals?.client_count ?? 0)} icon={Users} />
        <MetricCard label="Average priced value" value={formatCurrency(totals?.average_priced_value ?? 0)} icon={CircleDollarSign} />
      </Grid>
      <Grid templateColumns={{ base: "1fr", xl: "1.1fr 0.9fr" }} gap={5}>
        <Panel title="Pipeline">
          {dashboard.isLoading ? (
            <Text color="gray.600">Loading dashboard...</Text>
          ) : data?.pipeline.length ? (
            <Grid templateColumns={{ base: "1fr", md: "300px 1fr" }} gap={5} alignItems="center">
              <DonutChart buckets={data.pipeline} colorOf={statusChartColor} totalValue={totals?.pipeline_value ?? 0} centerLabel="Pipeline" centerValue={formatCurrency(totals?.pipeline_value ?? 0)} />
              <Stack spacing={3}>
                {data.pipeline.map((bucket, index) => (
                  <DashboardLegendRow key={bucket.label} bucket={bucket} color={statusChartColor(bucket.label, index)} total={totals?.pipeline_value ?? 0} />
                ))}
              </Stack>
            </Grid>
          ) : (
            <Text color="gray.500">No proposal pipeline yet.</Text>
          )}
        </Panel>
        <Panel title="Proposal activity">
          <Grid templateColumns="1fr 1fr" gap={3}>
            <MetricCard label="Generated documents" value={String(totals?.generated_document_count ?? 0)} compact />
            <MetricCard label="Proposals with documents" value={String(totals?.generated_proposal_count ?? 0)} compact />
          </Grid>
          <Box mt={4}>
            <Text className="panel-subtitle">Pricing mix</Text>
            <Stack spacing={2}>
              {(data?.pricing_methods ?? []).map((bucket, index) => (
                <DashboardBar key={bucket.label} bucket={{ ...bucket, label: PRICING_METHOD_LABELS[bucket.label] ?? titleize(bucket.label) }} color={CHART_COLORS[index % CHART_COLORS.length]} total={totals?.pipeline_value ?? 0} />
              ))}
            </Stack>
          </Box>
        </Panel>
      </Grid>
      <Grid templateColumns={{ base: "1fr", xl: "0.9fr 1.1fr" }} gap={5}>
        <Panel title="Top clients">
          {(data?.top_clients ?? []).length ? (
            <Stack spacing={2}>
              {(data?.top_clients ?? []).map((client, index) => (
                <DashboardBar
                  key={client.client_id}
                  bucket={{ label: client.client, value: client.value, count: client.count }}
                  color={CHART_COLORS[index % CHART_COLORS.length]}
                  total={totals?.pipeline_value ?? 0}
                />
              ))}
            </Stack>
          ) : (
            <Text color="gray.500">Client value will appear after proposals are priced.</Text>
          )}
        </Panel>
        <Panel title="Recent proposals">
          {(data?.recent_proposals ?? []).length ? (
            <Box overflowX="auto">
              <Table size="sm">
                <Thead>
                  <Tr>
                    <Th>Proposal</Th>
                    <Th>Client</Th>
                    <Th>Status</Th>
                    <Th isNumeric>Value</Th>
                  </Tr>
                </Thead>
                <Tbody>
                  {(data?.recent_proposals ?? []).map((proposal) => (
                    <Tr key={proposal.id} className="clickable-row" onClick={() => navigate(`/proposals/${proposal.id}`)}>
                      <Td fontWeight="600">{proposal.title}</Td>
                      <Td>{proposal.client}</Td>
                      <Td><Badge colorScheme={proposalStatusColor(proposal.status)}>{titleize(proposal.status)}</Badge></Td>
                      <Td isNumeric>{formatCurrency(proposal.value)}</Td>
                    </Tr>
                  ))}
                </Tbody>
              </Table>
            </Box>
          ) : (
            <Text color="gray.500">No recent proposals.</Text>
          )}
        </Panel>
      </Grid>
      <Panel title="Model usage, last 7 days">
        {usage.isLoading ? (
          <Text color="gray.600">Loading model usage...</Text>
        ) : usage.isError ? (
          <Text color="red.600">{errorDetail(usage.error)}</Text>
        ) : usage.data ? (
          <Stack spacing={4}>
            <Grid templateColumns={{ base: "1fr 1fr", md: "repeat(4, 1fr)" }} gap={3}>
              <MetricCard label="Calls" value={usage.data.totals.calls.toLocaleString()} compact />
              <MetricCard label="Total tokens" value={usage.data.totals.total_tokens.toLocaleString()} compact />
              <MetricCard label="Latency p50" value={`${(usage.data.totals.latency_ms.p50 / 1000).toFixed(1)} s`} subValue={`p95 ${(usage.data.totals.latency_ms.p95 / 1000).toFixed(1)} s`} compact />
              <MetricCard label="Errors" value={usage.data.totals.errors.toLocaleString()} compact />
            </Grid>
            {usage.data.truncated && <Text fontSize="sm" color="orange.600">Window truncated to the newest 50,000 calls.</Text>}
            {usage.data.by_caller.length ? (
              <Box overflowX="auto">
                <Table size="sm">
                  <Thead>
                    <Tr>
                      <Th>Caller</Th>
                      <Th isNumeric>Calls</Th>
                      <Th isNumeric>Tokens</Th>
                      <Th isNumeric>p50</Th>
                      <Th isNumeric>Errors</Th>
                    </Tr>
                  </Thead>
                  <Tbody>
                    {usage.data.by_caller.map((row) => (
                      <Tr key={row.caller}>
                        <Td fontWeight="600">{row.caller}</Td>
                        <Td isNumeric>{row.calls.toLocaleString()}</Td>
                        <Td isNumeric>{row.total_tokens.toLocaleString()}</Td>
                        <Td isNumeric>{(row.latency_ms_p50 / 1000).toFixed(1)} s</Td>
                        <Td isNumeric>{row.errors}</Td>
                      </Tr>
                    ))}
                  </Tbody>
                </Table>
              </Box>
            ) : (
              <Text color="gray.500">No model calls recorded yet.</Text>
            )}
          </Stack>
        ) : null}
      </Panel>
    </Stack>
  );
}

/** The top of a page: its title, what it is for, and its actions (northstar-fe's PageHeader). */
function PageHeader({ title, description, actions }: { title: string; description?: string; actions?: React.ReactNode }) {
  return (
    <Box as="header" className="page-header">
      <Box minW={0}>
        <Heading as="h1" fontSize="2.25rem" className="page-title">{title}</Heading>
        {description && <Text className="page-description">{description}</Text>}
      </Box>
      {actions && <HStack flexShrink={0} flexWrap="wrap">{actions}</HStack>}
    </Box>
  );
}

/** One number with its label (northstar-fe's StatTile). `emphasis` tints the one tile a page leads with. */
function MetricCard({ label, value, subValue, compact = false, icon: Icon, emphasis = false }: {
  label: string; value: string; subValue?: string; compact?: boolean; icon?: LucideIcon; emphasis?: boolean;
}) {
  return (
    <Box className={`metric-card ${compact ? "compact" : ""} ${emphasis ? "emphasis" : ""}`}>
      <Box minW={0}>
        <Text className="metric-label">{label}</Text>
        <Text className="metric-value">{value}</Text>
        {subValue && <Text className="metric-subvalue">{subValue}</Text>}
      </Box>
      {Icon && <Box as="span" className="metric-icon"><Icon size={16} aria-hidden /></Box>}
    </Box>
  );
}

function DonutChart({ buckets, totalValue, centerLabel, centerValue, colorOf }: {
  buckets: DashboardBucket[]; totalValue: number; centerLabel: string; centerValue: string;
  /** The color of a bucket by its label; without it, colors go by position. */
  colorOf?: (label: string, index: number) => string;
}) {
  const chartTotal = totalValue > 0 ? totalValue : buckets.reduce((sum, bucket) => sum + bucket.count, 0);
  let cursor = 0;
  const segments = buckets.map((bucket, index) => {
    const amount = totalValue > 0 ? bucket.value : bucket.count;
    const start = cursor;
    const end = cursor + (chartTotal ? (amount / chartTotal) * 100 : 0);
    cursor = end;
    return `${colorOf ? colorOf(bucket.label, index) : CHART_COLORS[index % CHART_COLORS.length]} ${start}% ${end}%`;
  });
  return (
    <Box className="donut-wrap">
      <Box className="donut-chart" style={{ background: `conic-gradient(${segments.join(", ") || "hsl(var(--muted)) 0% 100%"})` }}>
        <Box className="donut-hole">
          <Text className="donut-label">{centerLabel}</Text>
          <Text className="donut-value">{centerValue}</Text>
        </Box>
      </Box>
    </Box>
  );
}

function DashboardLegendRow({ bucket, color, total }: { bucket: DashboardBucket; color: string; total: number }) {
  const percent = total > 0 ? Math.round((bucket.value / total) * 100) : 0;
  return (
    <HStack justify="space-between" className="dashboard-legend-row">
      <HStack>
        <Box className="legend-swatch" style={{ background: color }} />
        <Box>
          <Text fontWeight="600">{titleize(bucket.label)}</Text>
          <Text color="hsl(var(--muted-foreground))" fontSize="sm">{bucket.count} proposal{bucket.count === 1 ? "" : "s"}</Text>
        </Box>
      </HStack>
      <Box textAlign="right">
        <Text fontWeight="600">{formatCurrency(bucket.value)}</Text>
        <Text color="hsl(var(--muted-foreground))" fontSize="sm">{percent}%</Text>
      </Box>
    </HStack>
  );
}

function DashboardBar({ bucket, color, total }: { bucket: DashboardBucket; color: string; total: number }) {
  const percent = total > 0 ? Math.max(4, Math.round((bucket.value / total) * 100)) : 0;
  return (
    <Box>
      <HStack justify="space-between" mb={1}>
        <Text fontWeight="600">{bucket.label}</Text>
        <Text fontWeight="600">{formatCurrency(bucket.value)}</Text>
      </HStack>
      <Box className="dashboard-bar-track">
        <Box className="dashboard-bar-fill" style={{ width: `${percent}%`, background: color }} />
      </Box>
      <Text color="hsl(var(--muted-foreground))" fontSize="sm">{bucket.count} proposal{bucket.count === 1 ? "" : "s"}</Text>
    </Box>
  );
}

function formatCurrency(value: number) {
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 }).format(value || 0);
}

function ClientsView() {
  return (
    <Grid templateColumns={{ base: "1fr", lg: "360px 1fr" }} gap={6}>
      <CreateClient />
      <ClientManager />
    </Grid>
  );
}

function CampaignsView() {
  return <CampaignManager />;
}

function AgentsView() {
  return <AgentConfigManager />;
}

function SettingsView() {
  return (
    <Stack spacing={10}>
      <ModelPresets />
      <ModelsReview />
    </Stack>
  );
}

function ProposalsView() {
  const navigate = useNavigate();
  const phone = usePhoneLayout();
  const [creating, setCreating] = useState(false);
  const create = <CreateProposal onCreated={(id) => navigate(`/proposals/${id}`)} />;
  if (phone) {
    // On a phone the list comes first; the long create form waits behind a button.
    return (
      <Stack spacing={4}>
        <ProposalList />
        {creating ? create : <Button variant="outline" onClick={() => setCreating(true)}>New proposal</Button>}
      </Stack>
    );
  }
  return (
    <Grid templateColumns={{ base: "1fr", lg: "360px 1fr" }} gap={6}>
      {create}
      <ProposalList />
    </Grid>
  );
}

function ProposalRoute() {
  const { proposalId } = useParams();
  const phone = usePhoneLayout();
  const [search] = useSearchParams();
  if (!proposalId) return <Navigate to="/proposals" replace />;
  // A phone opens the review screen; "?view=full" is its way into the desktop workspace.
  if (phone && search.get("view") !== "full") {
    return <ProposalReview proposalId={proposalId} fullWorkspaceHref={`/proposals/${proposalId}?view=full`} />;
  }
  return (
    <>
      {phone && <Link to={`/proposals/${proposalId}`} className="phone-back-link">Back to the review screen</Link>}
      <ProposalWorkspace proposalId={proposalId} />
    </>
  );
}

function CreateClient() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [companyName, setCompanyName] = useState("");
  const [contactName, setContactName] = useState("");
  const [contactEmail, setContactEmail] = useState("");
  const [address, setAddress] = useState("");
  const [billingRate, setBillingRate] = useState("");
  const mutation = useMutation({
    mutationFn: () =>
      api.createClient({
        company_name: companyName,
        contact_name: contactName || undefined,
        contact_email: contactEmail || undefined,
        address: address || undefined,
        billing_rate: billingRate.trim() ? Number(billingRate) : null,
      }),
    onSuccess: () => {
      setCompanyName("");
      setContactName("");
      setContactEmail("");
      setAddress("");
      setBillingRate("");
      queryClient.invalidateQueries({ queryKey: ["clients"] });
      toast({ status: "success", title: "Client created" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Client creation failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  return (
    <Panel title="New Client">
      <Stack spacing={3}>
        <Input placeholder="Company name" value={companyName} onChange={(event) => setCompanyName(event.target.value)} />
        <Input placeholder="Contact name" value={contactName} onChange={(event) => setContactName(event.target.value)} />
        <Input placeholder="Contact email" value={contactEmail} onChange={(event) => setContactEmail(event.target.value)} />
        <Textarea rows={3} placeholder="Client address" value={address} onChange={(event) => setAddress(event.target.value)} />
        <Input
          type="number"
          min={0}
          step={5}
          placeholder="Blended billing rate (blank uses the organization default)"
          value={billingRate}
          onChange={(event) => setBillingRate(event.target.value)}
        />
        <Button colorScheme="blue" onClick={() => mutation.mutate()} isDisabled={!companyName} isLoading={mutation.isPending}>
          Create Client
        </Button>
      </Stack>
    </Panel>
  );
}

function ClientManager() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const clients = useQuery({ queryKey: ["clients"], queryFn: api.clients });
  const pagedClients = usePagedItems(clients.data ?? []);
  const [selectedClientId, setSelectedClientId] = useState("");
  const selectedClient = useMemo(
    () => (clients.data ?? []).find((client) => client.id === selectedClientId) ?? null,
    [clients.data, selectedClientId],
  );
  const [form, setForm] = useState({
    company_name: "",
    contact_name: "",
    contact_email: "",
    address: "",
    website: "",
    known_context: "",
    billing_rate: "",
    contact_title: "",
    legal_name: "",
    entity_type: "",
    formation_jurisdiction: "",
    source: "",
    source_id: "",
  });

  useEffect(() => {
    if (!selectedClient) return;
    setForm({
      company_name: selectedClient.company_name ?? "",
      contact_name: selectedClient.contact_name ?? "",
      contact_email: selectedClient.contact_email ?? "",
      address: selectedClient.address ?? "",
      website: selectedClient.website ?? "",
      known_context: selectedClient.known_context ?? "",
      billing_rate: selectedClient.billing_rate == null ? "" : String(selectedClient.billing_rate),
      contact_title: selectedClient.contact_title ?? "",
      legal_name: selectedClient.legal_name ?? "",
      entity_type: selectedClient.entity_type ?? "",
      formation_jurisdiction: selectedClient.formation_jurisdiction ?? "",
      source: selectedClient.source ?? "",
      source_id: selectedClient.source_id ?? "",
    });
  }, [selectedClient]);

  const updateMutation = useMutation({
    mutationFn: () => api.updateClient(selectedClientId, { ...form, billing_rate: form.billing_rate.trim() ? Number(form.billing_rate) : null }),
    onSuccess: (client) => {
      queryClient.invalidateQueries({ queryKey: ["clients"] });
      queryClient.invalidateQueries({ queryKey: ["proposals"] });
      queryClient.invalidateQueries({ queryKey: ["proposal"] });
      toast({ status: "success", title: `${client.company_name} updated` });
    },
    onError: (error) => {
      toast({ status: "error", title: "Client update failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });

  return (
    <Panel title="Client Details">
      <Stack spacing={3}>
        {(clients.data ?? []).length ? (
          <>
            <Box overflowX="auto">
              <Table variant="simple" size="sm">
                <Thead>
                  <Tr>
                    <Th>Client</Th>
                    <Th>Contact</Th>
                    <Th>Email</Th>
                    <Th textAlign="right">Rate</Th>
                  </Tr>
                </Thead>
                <Tbody>
                  {pagedClients.items.map((client: Client) => (
                    <Tr
                      key={client.id}
                      className="clickable-row"
                      bg={client.id === selectedClientId ? "blue.50" : undefined}
                      onClick={() => setSelectedClientId(client.id)}
                    >
                      <Td fontWeight="700">{client.company_name}</Td>
                      <Td>{client.contact_name || "None"}</Td>
                      <Td>{client.contact_email || "None"}</Td>
                      <Td textAlign="right">{client.billing_rate == null ? "Organization default" : `$${client.billing_rate}/hr`}</Td>
                    </Tr>
                  ))}
                </Tbody>
              </Table>
            </Box>
            <PaginationControls
              page={pagedClients.page}
              pageCount={pagedClients.pageCount}
              total={pagedClients.total}
              start={pagedClients.start}
              pageSize={LIST_PAGE_SIZE}
              onPageChange={pagedClients.setPage}
            />
          </>
        ) : (
          <Text color="gray.500">No clients yet.</Text>
        )}
        {selectedClient && (
          <>
            <Divider />
            <Input value={form.company_name} onChange={(event) => setForm((current) => ({ ...current, company_name: event.target.value }))} />
            <Input
              placeholder="Contact name"
              value={form.contact_name}
              onChange={(event) => setForm((current) => ({ ...current, contact_name: event.target.value }))}
            />
            <Input
              placeholder="Contact email"
              value={form.contact_email}
              onChange={(event) => setForm((current) => ({ ...current, contact_email: event.target.value }))}
            />
            <Textarea
              rows={3}
              placeholder="Client address"
              value={form.address}
              onChange={(event) => setForm((current) => ({ ...current, address: event.target.value }))}
            />
            <Input
              placeholder="Website"
              value={form.website}
              onChange={(event) => setForm((current) => ({ ...current, website: event.target.value }))}
            />
            <Textarea
              rows={4}
              placeholder="Client context"
              value={form.known_context}
              onChange={(event) => setForm((current) => ({ ...current, known_context: event.target.value }))}
            />
            <Input
              type="number"
              min={0}
              step={5}
              placeholder="Blended billing rate (blank uses the organization default)"
              value={form.billing_rate}
              onChange={(event) => setForm((current) => ({ ...current, billing_rate: event.target.value }))}
            />
            <Text fontWeight="600" mt={2}>Deal source</Text>
            <Input placeholder="Source (upwork, hubspot, campaign, referral, direct)" value={form.source} onChange={(event) => setForm((current) => ({ ...current, source: event.target.value }))} />
            <Input placeholder="Source id (Upwork job number, HubSpot record, campaign id)" value={form.source_id} onChange={(event) => setForm((current) => ({ ...current, source_id: event.target.value }))} />
            <Text fontWeight="600" mt={2}>Contract details (fill the MSA)</Text>
            {selectedClient?.legal_fields_missing?.length ? (
              <Text fontSize="sm" color="orange.600">
                The MSA prints generic words for: {selectedClient.legal_fields_missing.map((f) => ({ entity_type: "entity type", formation_jurisdiction: "state of formation", address: "notice address" })[f] ?? f).join(", ")}. Fill them before signature.
              </Text>
            ) : null}
            <Input placeholder="Signatory title (e.g. President and CEO)" value={form.contact_title} onChange={(event) => setForm((current) => ({ ...current, contact_title: event.target.value }))} />
            <Input placeholder="Legal name (if different from company name)" value={form.legal_name} onChange={(event) => setForm((current) => ({ ...current, legal_name: event.target.value }))} />
            <Input placeholder="Entity type (e.g. corporation, limited liability company)" value={form.entity_type} onChange={(event) => setForm((current) => ({ ...current, entity_type: event.target.value }))} />
            <Input placeholder="State of formation (e.g. Ohio)" value={form.formation_jurisdiction} onChange={(event) => setForm((current) => ({ ...current, formation_jurisdiction: event.target.value }))} />
            <Button colorScheme="blue" onClick={() => updateMutation.mutate()} isDisabled={!form.company_name} isLoading={updateMutation.isPending}>
              Save Client Details
            </Button>
          </>
        )}
      </Stack>
    </Panel>
  );
}

const CAMPAIGN_PRICING_METHODS = ["auto", "t_and_m", "fixed_price", "value_pricing", "subscription", "license"];
const DEFAULT_PRICING_COLUMNS = ["Milestone", "Scope", "Hours", "Estimate", "Notes"];
const PLANNING_KINDS = [
  { value: "", label: "Not a planning engagement" },
  { value: "greenfield", label: "Greenfield planning" },
  { value: "brownfield", label: "Brownfield planning" },
  { value: "audit", label: "Technical audit" },
];
const PLANNING_TIERS = [
  { value: "", label: "Let the calculator decide" },
  { value: "poc", label: "POC plan (16 h floor, day rounding)" },
  { value: "sprint", label: "Planning sprint (100 h minimum)" },
  { value: "program", label: "Planning program (full sprints)" },
];
const PLANNING_GROUP_LABELS: Record<string, string> = {
  discovery: "Discovery and requirements",
  design_specs: "Design specifications",
  code_planning: "Code planning",
  estimation: "Estimation",
};

// The planning scope editor keeps counts as strings while the user types; they are
// coerced (never NaN) when a scope is quoted, saved or sent as an override.
type PlanningScopeForm = {
  functional_areas: string;
  has_ux: boolean;
  ux_views: string;
  prototype: boolean;
  external_integrations: string;
  research_items: string;
  compliance_or_nfr: boolean;
  repos_or_locations: string;
  approx_loc_k: string;
  client_hard_specs: boolean;
  rationale: string;
};
const DEFAULT_PLANNING_SCOPE_FORM: PlanningScopeForm = {
  functional_areas: "1",
  has_ux: true,
  ux_views: "0",
  prototype: false,
  external_integrations: "0",
  research_items: "0",
  compliance_or_nfr: false,
  repos_or_locations: "0",
  approx_loc_k: "0",
  client_hard_specs: false,
  rationale: "",
};

function countField(value: unknown, fallback: number, min = 0): number {
  const parsed = Math.floor(Number(value));
  return Number.isFinite(parsed) && parsed >= min ? parsed : fallback;
}

function planningScopeFormFrom(raw: Record<string, unknown>): PlanningScopeForm {
  return {
    functional_areas: String(countField(raw.functional_areas, 1, 1)),
    has_ux: raw.has_ux === undefined ? true : Boolean(raw.has_ux),
    ux_views: String(countField(raw.ux_views, 0)),
    prototype: Boolean(raw.prototype),
    external_integrations: String(countField(raw.external_integrations, 0)),
    research_items: String(countField(raw.research_items, 0)),
    compliance_or_nfr: Boolean(raw.compliance_or_nfr),
    repos_or_locations: String(countField(raw.repos_or_locations, 0)),
    approx_loc_k: String(countField(raw.approx_loc_k, 0)),
    client_hard_specs: Boolean(raw.client_hard_specs),
    rationale: typeof raw.rationale === "string" ? raw.rationale : "",
  };
}

function planningScopeFromForm(form: PlanningScopeForm, engagementKind: string, tier: string): PlanningScopeInputs {
  return {
    engagement_kind: engagementKind as PlanningScopeInputs["engagement_kind"],
    tier: (tier || null) as PlanningScopeInputs["tier"],
    functional_areas: countField(form.functional_areas, 1, 1),
    has_ux: form.has_ux,
    ux_views: countField(form.ux_views, 0),
    prototype: form.prototype,
    external_integrations: countField(form.external_integrations, 0),
    research_items: countField(form.research_items, 0),
    compliance_or_nfr: form.compliance_or_nfr,
    repos_or_locations: countField(form.repos_or_locations, 0),
    approx_loc_k: countField(form.approx_loc_k, 0),
    client_hard_specs: form.client_hard_specs,
    rationale: form.rationale,
  };
}

type CampaignPricingRow = { milestone: string; scope: string; hours: string; estimate: string; notes: string };
type WorkflowEntry = { key: string; value: string };

type CampaignFormState = {
  name: string;
  description: string;
  philosophy: string;
  voice_and_tone: string;
  target_client_profile: string;
  default_pricing_method: string;
  default_billing_rate: string;
  default_weekly_hours: string;
  is_active: boolean;
  tools: string[];
  win_themes: string[];
  deliverables: string[];
  exclusions: string[];
  client_facing_columns: string[];
  workflow: WorkflowEntry[];
  pricing_table: CampaignPricingRow[];
};

function parseStringArray(raw?: string | null): string[] {
  try {
    const value = JSON.parse(raw || "[]");
    return Array.isArray(value) ? value.map((item) => String(item)) : [];
  } catch {
    return [];
  }
}

function parsePlainObject(raw?: string | null): Record<string, unknown> {
  try {
    const value = JSON.parse(raw || "{}");
    return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

function campaignToForm(campaign?: Campaign | null): CampaignFormState {
  const pricingSchema = parsePlainObject(campaign?.pricing_schema_json);
  const workflow = parsePlainObject(campaign?.workflow_schema_json);
  const columns = pricingSchema.client_facing_columns;
  return {
    name: campaign?.name ?? "",
    description: campaign?.description ?? "",
    philosophy: campaign?.philosophy ?? "",
    voice_and_tone: campaign?.voice_and_tone ?? "",
    target_client_profile: campaign?.target_client_profile ?? "",
    default_pricing_method: campaign?.default_pricing_method ?? "auto",
    default_billing_rate: String(campaign?.default_billing_rate ?? 125),
    default_weekly_hours: pricingSchema.default_weekly_hours != null ? String(pricingSchema.default_weekly_hours) : "15",
    is_active: campaign?.is_active ?? true,
    tools: parseStringArray(campaign?.tools_json),
    win_themes: parseStringArray(campaign?.win_themes_json),
    deliverables: parseStringArray(campaign?.default_deliverables_json),
    exclusions: parseStringArray(campaign?.default_exclusions_json),
    client_facing_columns: Array.isArray(columns) ? columns.map((item) => String(item)) : [...DEFAULT_PRICING_COLUMNS],
    workflow: Object.entries(workflow).map(([key, value]) => ({ key, value: String(value) })),
    pricing_table: [],
  };
}

function campaignPricingRows(campaign?: Campaign | null): CampaignPricingRow[] {
  try {
    const value = JSON.parse(campaign?.default_pricing_table_json || "[]");
    if (!Array.isArray(value)) return [];
    return value.map((row) => ({
      milestone: String(row?.milestone ?? ""),
      scope: String(row?.scope ?? ""),
      hours: row?.hours != null ? String(row.hours) : "",
      estimate: row?.estimate != null ? String(row.estimate) : "",
      notes: String(row?.notes ?? ""),
    }));
  } catch {
    return [];
  }
}

function formToCampaignPayload(form: CampaignFormState, source?: Campaign | null): Partial<Campaign> & { name: string } {
  const pricingSchema = parsePlainObject(source?.pricing_schema_json);
  pricingSchema.default_weekly_hours = Number(form.default_weekly_hours) || 0;
  pricingSchema.client_facing_columns = form.client_facing_columns.map((item) => item.trim()).filter(Boolean);
  const workflow: Record<string, number> = {};
  for (const entry of form.workflow) {
    const key = entry.key.trim();
    if (key) workflow[key] = Number(entry.value) || 0;
  }
  const pricingTable = form.pricing_table
    .filter((row) => row.milestone.trim() || row.scope.trim())
    .map((row) => ({
      milestone: row.milestone,
      scope: row.scope,
      hours: Number(row.hours) || 0,
      estimate: Number(row.estimate) || 0,
      notes: row.notes,
    }));
  return {
    name: form.name,
    description: form.description || null,
    philosophy: form.philosophy || null,
    voice_and_tone: form.voice_and_tone || null,
    target_client_profile: form.target_client_profile || null,
    default_pricing_method: form.default_pricing_method,
    default_billing_rate: Number(form.default_billing_rate) || 125,
    is_active: form.is_active,
    tools_json: JSON.stringify(form.tools.map((item) => item.trim()).filter(Boolean)),
    win_themes_json: JSON.stringify(form.win_themes.map((item) => item.trim()).filter(Boolean)),
    default_deliverables_json: JSON.stringify(form.deliverables.map((item) => item.trim()).filter(Boolean)),
    default_exclusions_json: JSON.stringify(form.exclusions.map((item) => item.trim()).filter(Boolean)),
    default_pricing_table_json: JSON.stringify(pricingTable),
    workflow_schema_json: JSON.stringify(workflow),
    pricing_schema_json: JSON.stringify(pricingSchema),
  };
}

function StringListEditor({
  label,
  items,
  placeholder,
  onChange,
}: {
  label: string;
  items: string[];
  placeholder?: string;
  onChange: (next: string[]) => void;
}) {
  return (
    <FormControl>
      <FormLabel>{label}</FormLabel>
      <Stack spacing={2}>
        {items.map((item, index) => (
          <HStack key={index}>
            <Input
              size="sm"
              value={item}
              placeholder={placeholder}
              onChange={(event) => {
                const next = [...items];
                next[index] = event.target.value;
                onChange(next);
              }}
            />
            <IconButton
              aria-label="Remove item"
              size="sm"
              variant="ghost"
              icon={<Trash2 size={16} />}
              onClick={() => onChange(items.filter((_, i) => i !== index))}
            />
          </HStack>
        ))}
        <Button size="xs" variant="outline" alignSelf="start" onClick={() => onChange([...items, ""])}>
          Add
        </Button>
      </Stack>
    </FormControl>
  );
}

function WorkflowAssumptionsEditor({ entries, onChange }: { entries: WorkflowEntry[]; onChange: (next: WorkflowEntry[]) => void }) {
  return (
    <FormControl>
      <FormLabel>Workflow hour assumptions</FormLabel>
      <Stack spacing={2}>
        {entries.map((entry, index) => (
          <HStack key={index}>
            <Input
              size="sm"
              flex="2"
              value={entry.key}
              placeholder="assumption_key"
              onChange={(event) => {
                const next = [...entries];
                next[index] = { ...next[index], key: event.target.value };
                onChange(next);
              }}
            />
            <Input
              size="sm"
              flex="1"
              type="number"
              value={entry.value}
              placeholder="hours"
              onChange={(event) => {
                const next = [...entries];
                next[index] = { ...next[index], value: event.target.value };
                onChange(next);
              }}
            />
            <IconButton
              aria-label="Remove assumption"
              size="sm"
              variant="ghost"
              icon={<Trash2 size={16} />}
              onClick={() => onChange(entries.filter((_, i) => i !== index))}
            />
          </HStack>
        ))}
        <Button size="xs" variant="outline" alignSelf="start" onClick={() => onChange([...entries, { key: "", value: "" }])}>
          Add assumption
        </Button>
      </Stack>
    </FormControl>
  );
}

function CampaignPricingTableEditor({ rows, onChange }: { rows: CampaignPricingRow[]; onChange: (next: CampaignPricingRow[]) => void }) {
  const update = (index: number, field: keyof CampaignPricingRow, value: string) => {
    const next = [...rows];
    next[index] = { ...next[index], [field]: value };
    onChange(next);
  };
  return (
    <FormControl>
      <FormLabel>Default pricing table</FormLabel>
      <Stack spacing={2}>
        {rows.map((row, index) => (
          <HStack key={index} align="start">
            <Input size="sm" flex="2" placeholder="Milestone" value={row.milestone} onChange={(e) => update(index, "milestone", e.target.value)} />
            <Input size="sm" flex="3" placeholder="Scope" value={row.scope} onChange={(e) => update(index, "scope", e.target.value)} />
            <Input size="sm" flex="1" type="number" placeholder="Hrs" value={row.hours} onChange={(e) => update(index, "hours", e.target.value)} />
            <Input size="sm" flex="1" type="number" placeholder="$" value={row.estimate} onChange={(e) => update(index, "estimate", e.target.value)} />
            <Input size="sm" flex="2" placeholder="Notes" value={row.notes} onChange={(e) => update(index, "notes", e.target.value)} />
            <IconButton
              aria-label="Remove row"
              size="sm"
              variant="ghost"
              icon={<Trash2 size={16} />}
              onClick={() => onChange(rows.filter((_, i) => i !== index))}
            />
          </HStack>
        ))}
        <Button
          size="xs"
          variant="outline"
          alignSelf="start"
          onClick={() => onChange([...rows, { milestone: "", scope: "", hours: "", estimate: "", notes: "" }])}
        >
          Add row
        </Button>
      </Stack>
    </FormControl>
  );
}

function CampaignManager() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const campaigns = useQuery({ queryKey: ["campaigns"], queryFn: api.campaigns });
  const pagedCampaigns = usePagedItems(campaigns.data ?? []);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [form, setForm] = useState<CampaignFormState>(() => campaignToForm(null));

  const selectedCampaign = useMemo(
    () => (campaigns.data ?? []).find((campaign) => campaign.id === selectedId) ?? null,
    [campaigns.data, selectedId],
  );

  const loadCampaign = (campaign: Campaign | null) => {
    setSelectedId(campaign?.id ?? null);
    setForm({ ...campaignToForm(campaign), pricing_table: campaignPricingRows(campaign) });
  };

  const patch = (changes: Partial<CampaignFormState>) => setForm((current) => ({ ...current, ...changes }));

  const onMutationError = (error: unknown, title: string) =>
    toast({ status: "error", title, description: error instanceof Error ? error.message : "Unknown error" });

  const createMutation = useMutation({
    mutationFn: () => api.createCampaign(formToCampaignPayload(form, null)),
    onSuccess: (campaign) => {
      queryClient.invalidateQueries({ queryKey: ["campaigns"] });
      loadCampaign(campaign);
      toast({ status: "success", title: "Campaign created" });
    },
    onError: (error) => onMutationError(error, "Campaign creation failed"),
  });

  const updateMutation = useMutation({
    mutationFn: () => api.updateCampaign(selectedId as string, formToCampaignPayload(form, selectedCampaign)),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["campaigns"] });
      toast({ status: "success", title: "Campaign saved" });
    },
    onError: (error) => onMutationError(error, "Campaign save failed"),
  });

  const deleteMutation = useMutation({
    mutationFn: () => api.deleteCampaign(selectedId as string),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["campaigns"] });
      loadCampaign(null);
      toast({ status: "success", title: "Campaign deleted" });
    },
    onError: (error) => onMutationError(error, "Campaign delete failed"),
  });

  return (
    <Grid templateColumns={{ base: "1fr", lg: "320px 1fr" }} gap={6} alignItems="start">
      <Panel title="Campaigns">
        <Stack spacing={3}>
          <Button colorScheme="blue" size="sm" onClick={() => loadCampaign(null)}>
            + New Campaign
          </Button>
          {(campaigns.data ?? []).length ? (
            <Stack spacing={2}>
              {pagedCampaigns.items.map((campaign: Campaign) => (
                <Box
                  key={campaign.id}
                  as="button"
                  textAlign="left"
                  borderWidth="1px"
                  borderColor={campaign.id === selectedId ? "blue.400" : "gray.200"}
                  bg={campaign.id === selectedId ? "blue.50" : "white"}
                  borderRadius="6px"
                  p={3}
                  onClick={() => loadCampaign(campaign)}
                >
                  <HStack justify="space-between">
                    <Text fontWeight="700">{campaign.name}</Text>
                    {!campaign.is_active && <Badge colorScheme="gray">inactive</Badge>}
                  </HStack>
                  <Text color="gray.600" fontSize="sm">
                    {campaign.default_pricing_method} · ${campaign.default_billing_rate}/hr
                  </Text>
                </Box>
              ))}
              <PaginationControls
                page={pagedCampaigns.page}
                pageCount={pagedCampaigns.pageCount}
                total={pagedCampaigns.total}
                start={pagedCampaigns.start}
                pageSize={LIST_PAGE_SIZE}
                onPageChange={pagedCampaigns.setPage}
              />
            </Stack>
          ) : (
            <Text color="gray.500">No campaigns yet.</Text>
          )}
        </Stack>
      </Panel>

      <Panel title={selectedId ? `Edit: ${selectedCampaign?.name ?? ""}` : "New Campaign"}>
        <Stack spacing={4}>
          <FormControl>
            <FormLabel>Name</FormLabel>
            <Input value={form.name} onChange={(e) => patch({ name: e.target.value })} />
          </FormControl>
          <FormControl>
            <FormLabel>Description</FormLabel>
            <Textarea rows={2} value={form.description} onChange={(e) => patch({ description: e.target.value })} />
          </FormControl>
          <FormControl>
            <FormLabel>Philosophy</FormLabel>
            <Textarea rows={3} value={form.philosophy} onChange={(e) => patch({ philosophy: e.target.value })} />
          </FormControl>

          <Heading size="xs" color="gray.500" textTransform="uppercase">LLM guidance</Heading>
          <FormControl>
            <FormLabel>Voice &amp; tone</FormLabel>
            <Textarea rows={2} placeholder="How proposals for this campaign should sound" value={form.voice_and_tone} onChange={(e) => patch({ voice_and_tone: e.target.value })} />
          </FormControl>
          <FormControl>
            <FormLabel>Target client profile</FormLabel>
            <Textarea rows={2} placeholder="Who this campaign is for" value={form.target_client_profile} onChange={(e) => patch({ target_client_profile: e.target.value })} />
          </FormControl>
          <StringListEditor label="Win themes / value props" items={form.win_themes} placeholder="A differentiator to emphasize" onChange={(win_themes) => patch({ win_themes })} />
          <StringListEditor label="Tools / stack" items={form.tools} placeholder="e.g. Microsoft 365" onChange={(tools) => patch({ tools })} />
          <StringListEditor label="Default deliverables" items={form.deliverables} placeholder="A typical deliverable" onChange={(deliverables) => patch({ deliverables })} />
          <StringListEditor label="Default exclusions" items={form.exclusions} placeholder="A standard exclusion" onChange={(exclusions) => patch({ exclusions })} />

          <Heading size="xs" color="gray.500" textTransform="uppercase">Pricing &amp; workflow</Heading>
          <HStack align="start" spacing={4} flexWrap="wrap">
            <FormControl maxW="220px">
              <FormLabel>Default pricing method</FormLabel>
              <select className="select" value={form.default_pricing_method} onChange={(e) => patch({ default_pricing_method: e.target.value })}>
                {CAMPAIGN_PRICING_METHODS.map((method) => (
                  <option key={method} value={method}>{method}</option>
                ))}
              </select>
            </FormControl>
            <FormControl maxW="160px">
              <FormLabel>Billing rate ($/hr)</FormLabel>
              <Input type="number" min={0} step={5} value={form.default_billing_rate} onChange={(e) => patch({ default_billing_rate: e.target.value })} />
            </FormControl>
            <FormControl maxW="160px">
              <FormLabel>Weekly hours</FormLabel>
              <Input type="number" min={0} step={1} value={form.default_weekly_hours} onChange={(e) => patch({ default_weekly_hours: e.target.value })} />
            </FormControl>
          </HStack>
          <StringListEditor label="Client-facing pricing columns" items={form.client_facing_columns} placeholder="Column header" onChange={(client_facing_columns) => patch({ client_facing_columns })} />
          <WorkflowAssumptionsEditor entries={form.workflow} onChange={(workflow) => patch({ workflow })} />
          <CampaignPricingTableEditor rows={form.pricing_table} onChange={(pricing_table) => patch({ pricing_table })} />
          {selectedCampaign?.offering_key && <OfferingItems key={selectedCampaign.offering_key} offeringKey={selectedCampaign.offering_key} />}

          <FormControl display="flex" alignItems="center" gap={3}>
            <FormLabel mb={0}>Active</FormLabel>
            <Switch isChecked={form.is_active} onChange={(e) => patch({ is_active: e.target.checked })} />
          </FormControl>

          <HStack justify="space-between" pt={2}>
            <HStack>
              {selectedId ? (
                <Button colorScheme="blue" onClick={() => updateMutation.mutate()} isDisabled={!form.name} isLoading={updateMutation.isPending}>
                  Save Changes
                </Button>
              ) : (
                <Button colorScheme="blue" onClick={() => createMutation.mutate()} isDisabled={!form.name} isLoading={createMutation.isPending}>
                  Create Campaign
                </Button>
              )}
              <Button variant="ghost" onClick={() => loadCampaign(null)}>
                Reset
              </Button>
            </HStack>
            {selectedId && (
              <Button
                colorScheme="red"
                variant="outline"
                onClick={() => {
                  if (window.confirm(`Delete campaign "${form.name}"?`)) deleteMutation.mutate();
                }}
                isLoading={deleteMutation.isPending}
              >
                Delete
              </Button>
            )}
          </HStack>
        </Stack>
      </Panel>
    </Grid>
  );
}

const NEW_CONTRACT_BOILERPLATE = "# Master Services Agreement\n\nThis Master Services Agreement (the “Agreement”) is by and between Hoyack LLC and \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_ (“Customer”).\n";

function ContractManager() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const templates = useQuery({ queryKey: ["msa-templates"], queryFn: api.msaTemplates });
  const clients = useQuery({ queryKey: ["clients"], queryFn: api.clients });

  const [isNew, setIsNew] = useState(false);
  const [selectedFilename, setSelectedFilename] = useState<string | null>(null);
  const [filename, setFilename] = useState("");
  const [content, setContent] = useState("");
  const [previewClientId, setPreviewClientId] = useState("");
  const [preview, setPreview] = useState<{ client: string | null; is_sample: boolean; content: string } | null>(null);

  const isDefault = selectedFilename === "MSA-2026.md";

  const onError = (error: unknown, title: string) =>
    toast({ status: "error", title, description: error instanceof Error ? error.message : "Unknown error" });

  const loadContent = useMutation({
    mutationFn: (name: string) => api.msaTemplate(name),
    onSuccess: (data) => setContent(data.content),
    onError: (error) => onError(error, "Could not load template"),
  });

  const selectTemplate = (name: string) => {
    setIsNew(false);
    setSelectedFilename(name);
    setFilename(name);
    setPreview(null);
    loadContent.mutate(name);
  };

  const startNew = () => {
    setIsNew(true);
    setSelectedFilename(null);
    setFilename("");
    setContent(NEW_CONTRACT_BOILERPLATE);
    setPreview(null);
  };

  const saveMutation = useMutation({
    mutationFn: () => api.updateMsaTemplate({ filename, content }),
    onSuccess: (template) => {
      queryClient.invalidateQueries({ queryKey: ["msa-templates"] });
      setIsNew(false);
      setSelectedFilename(template.filename);
      setFilename(template.filename);
      toast({ status: "success", title: "Contract saved" });
    },
    onError: (error) => onError(error, "Save failed"),
  });

  const deleteMutation = useMutation({
    mutationFn: (name: string) => api.deleteMsaTemplate(name),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["msa-templates"] });
      setSelectedFilename(null);
      setFilename("");
      setContent("");
      toast({ status: "success", title: "Contract deleted" });
    },
    onError: (error) => onError(error, "Delete failed"),
  });

  const renameMutation = useMutation({
    mutationFn: (newName: string) => api.renameMsaTemplate(selectedFilename as string, newName),
    onSuccess: (template) => {
      queryClient.invalidateQueries({ queryKey: ["msa-templates"] });
      setSelectedFilename(template.filename);
      setFilename(template.filename);
      toast({ status: "success", title: "Contract renamed" });
    },
    onError: (error) => onError(error, "Rename failed"),
  });

  const previewMutation = useMutation({
    mutationFn: () => api.previewMsaTemplate(selectedFilename as string, previewClientId || undefined),
    onSuccess: (data) => setPreview(data),
    onError: (error) => onError(error, "Preview failed"),
  });

  const editorTitle = isNew ? "New Contract" : selectedFilename ? `Edit: ${selectedFilename}` : "Select a contract";

  return (
    <Grid templateColumns={{ base: "1fr", lg: "320px 1fr" }} gap={6} alignItems="start">
      <Panel title="Contracts (MSA)">
        <Stack spacing={3}>
          <Button colorScheme="blue" size="sm" onClick={startNew}>
            + New Contract
          </Button>
          {(templates.data ?? []).length ? (
            <Stack spacing={2}>
              {(templates.data ?? []).map((template: MSATemplate) => (
                <Box
                  key={template.filename}
                  as="button"
                  textAlign="left"
                  borderWidth="1px"
                  borderColor={template.filename === selectedFilename ? "blue.400" : "gray.200"}
                  bg={template.filename === selectedFilename ? "blue.50" : "white"}
                  borderRadius="6px"
                  p={3}
                  onClick={() => selectTemplate(template.filename)}
                >
                  <HStack justify="space-between">
                    <Text fontWeight="700">{template.label}</Text>
                    {template.is_default && <Badge colorScheme="green">default</Badge>}
                  </HStack>
                  <Text color="gray.600" fontSize="sm">{template.filename}</Text>
                </Box>
              ))}
            </Stack>
          ) : (
            <Text color="gray.500">No contracts yet.</Text>
          )}
        </Stack>
      </Panel>

      <Panel title={editorTitle}>
        {isNew || selectedFilename ? (
          <Stack spacing={4}>
            <FormControl>
              <FormLabel>Filename</FormLabel>
              <Input
                value={filename}
                placeholder="MSA - My Variant.md"
                isReadOnly={!isNew}
                onChange={(e) => setFilename(e.target.value)}
              />
            </FormControl>
            <FormControl>
              <FormLabel>Content (Markdown)</FormLabel>
              <Textarea
                rows={18}
                fontFamily="mono"
                fontSize="sm"
                value={content}
                isDisabled={loadContent.isPending}
                onChange={(e) => setContent(e.target.value)}
              />
            </FormControl>

            <HStack justify="space-between" flexWrap="wrap" gap={2}>
              <Button colorScheme="blue" onClick={() => saveMutation.mutate()} isDisabled={!filename || !content} isLoading={saveMutation.isPending}>
                {isNew ? "Create Contract" : "Save Changes"}
              </Button>
              {selectedFilename && !isNew && (
                <HStack>
                  <Button
                    variant="outline"
                    isDisabled={isDefault}
                    onClick={() => {
                      const next = window.prompt("Rename contract to (filename):", selectedFilename);
                      if (next && next.trim()) renameMutation.mutate(next.trim());
                    }}
                    isLoading={renameMutation.isPending}
                  >
                    Rename
                  </Button>
                  <Button
                    colorScheme="red"
                    variant="outline"
                    isDisabled={isDefault}
                    onClick={() => {
                      if (window.confirm(`Delete contract "${selectedFilename}"?`)) deleteMutation.mutate(selectedFilename);
                    }}
                    isLoading={deleteMutation.isPending}
                  >
                    Delete
                  </Button>
                </HStack>
              )}
            </HStack>

            {selectedFilename && !isNew && (
              <Box borderTopWidth="1px" borderColor="gray.200" pt={4}>
                <Heading size="xs" color="gray.500" textTransform="uppercase" mb={2}>Placeholder preview</Heading>
                <HStack flexWrap="wrap" gap={2}>
                  <select className="select" value={previewClientId} onChange={(e) => setPreviewClientId(e.target.value)} style={{ maxWidth: 260 }}>
                    <option value="">Sample client</option>
                    {(clients.data ?? []).map((client: Client) => (
                      <option key={client.id} value={client.id}>{client.company_name}</option>
                    ))}
                  </select>
                  <Button variant="outline" onClick={() => previewMutation.mutate()} isLoading={previewMutation.isPending}>
                    Preview placeholders
                  </Button>
                </HStack>
                {preview && (
                  <Box mt={3}>
                    <Text color="gray.600" fontSize="sm" mb={1}>
                      Populated with: {preview.client ?? "sample"} {preview.is_sample ? "(sample)" : ""}
                    </Text>
                    <Textarea rows={12} fontFamily="mono" fontSize="sm" isReadOnly value={preview.content} />
                  </Box>
                )}
              </Box>
            )}
          </Stack>
        ) : (
          <Text color="gray.600">Select a contract to view and edit, or create a new one.</Text>
        )}
      </Panel>
    </Grid>
  );
}

function ContractsView() {
  return <ContractManager />;
}

function AgentConfigManager() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const configs = useQuery({ queryKey: ["agent-configs"], queryFn: api.agentConfigs });
  const pagedConfigs = usePagedItems(configs.data ?? []);
  const [selectedConfigId, setSelectedConfigId] = useState("");
  const selectedConfig = useMemo(
    () => (configs.data ?? []).find((config) => config.id === selectedConfigId) ?? null,
    [configs.data, selectedConfigId],
  );
  const [form, setForm] = useState({
    name: "",
    agent_key: "proposal_writer",
    description: "",
    settings_json: "{}",
    is_active: true,
  });
  const [newName, setNewName] = useState("");

  useEffect(() => {
    if (!selectedConfig) return;
    setForm({
      name: selectedConfig.name,
      agent_key: selectedConfig.agent_key,
      description: selectedConfig.description ?? "",
      settings_json: formatJsonText(selectedConfig.settings_json),
      is_active: selectedConfig.is_active,
    });
  }, [selectedConfig]);

  const updateMutation = useMutation({
    mutationFn: () =>
      api.updateAgentConfig(selectedConfigId, {
        ...form,
        settings_json: normalizeJsonText(form.settings_json),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["agent-configs"] });
      toast({ status: "success", title: "Agent settings saved" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Agent settings failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  const createMutation = useMutation({
    mutationFn: () =>
      api.createAgentConfig({
        name: newName,
        agent_key: "proposal_writer",
        description: "Custom proposal writer configuration.",
        settings_json: "{}",
        is_active: false,
      }),
    onSuccess: (config) => {
      setNewName("");
      setSelectedConfigId(config.id);
      queryClient.invalidateQueries({ queryKey: ["agent-configs"] });
      toast({ status: "success", title: "Agent config created" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Agent config creation failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });

  return (
    <Grid templateColumns={{ base: "1fr", lg: "360px 1fr" }} gap={6}>
      <Panel title="Agent Configs">
        <Stack spacing={3}>
          {(configs.data ?? []).length ? (
            <>
              <Box overflowX="auto">
                <Table variant="simple" size="sm">
                  <Thead>
                    <Tr>
                      <Th>Config</Th>
                      <Th>Status</Th>
                    </Tr>
                  </Thead>
                  <Tbody>
                    {pagedConfigs.items.map((config: AgentConfig) => (
                      <Tr
                        key={config.id}
                        className="clickable-row"
                        bg={config.id === selectedConfigId ? "blue.50" : undefined}
                        onClick={() => setSelectedConfigId(config.id)}
                      >
                        <Td>
                          <Text fontWeight="700">{config.name}</Text>
                          <Text color="gray.600" fontSize="sm">{config.agent_key}</Text>
                        </Td>
                        <Td><Badge colorScheme={config.is_active ? "green" : "gray"}>{config.is_active ? "Active" : "Off"}</Badge></Td>
                      </Tr>
                    ))}
                  </Tbody>
                </Table>
              </Box>
              <PaginationControls
                page={pagedConfigs.page}
                pageCount={pagedConfigs.pageCount}
                total={pagedConfigs.total}
                start={pagedConfigs.start}
                pageSize={LIST_PAGE_SIZE}
                onPageChange={pagedConfigs.setPage}
              />
            </>
          ) : (
            <Text color="gray.500">No agent configs yet.</Text>
          )}
          <Divider />
          <Input placeholder="New config name" value={newName} onChange={(event) => setNewName(event.target.value)} />
          <Button colorScheme="blue" onClick={() => createMutation.mutate()} isDisabled={!newName} isLoading={createMutation.isPending}>
            Create Config
          </Button>
        </Stack>
      </Panel>
      <Panel title="Agent Settings">
        {selectedConfig ? (
          <Stack spacing={3}>
            <Input value={form.name} onChange={(event) => setForm((current) => ({ ...current, name: event.target.value }))} />
            <select className="select" value={form.agent_key} onChange={(event) => setForm((current) => ({ ...current, agent_key: event.target.value }))}>
              <option value="proposal_writer">Proposal Writer Crew</option>
              <option value="pricing_model_expert">Pricing Model Expert</option>
              <option value="adversarial_estimator">Adversarial Estimator</option>
              <option value="visual_art_director">Visual Art Director</option>
            </select>
            <Textarea rows={3} value={form.description} onChange={(event) => setForm((current) => ({ ...current, description: event.target.value }))} placeholder="Description" />
            <label>
              <input
                type="checkbox"
                checked={form.is_active}
                onChange={(event) => setForm((current) => ({ ...current, is_active: event.target.checked }))}
              />{" "}
              Active
            </label>
            <Textarea
              className="large-textarea"
              value={form.settings_json}
              onChange={(event) => setForm((current) => ({ ...current, settings_json: event.target.value }))}
              placeholder="JSON settings"
            />
            <Button colorScheme="blue" onClick={() => updateMutation.mutate()} isLoading={updateMutation.isPending}>
              Save Agent Settings
            </Button>
          </Stack>
        ) : (
          <Text color="gray.600">Select an agent config to edit its settings and defaults.</Text>
        )}
      </Panel>
    </Grid>
  );
}

function CreateProposal({ onCreated }: { onCreated: (id: string) => void }) {
  const queryClient = useQueryClient();
  const clients = useQuery({ queryKey: ["clients"], queryFn: api.clients });
  const campaigns = useQuery({ queryKey: ["campaigns"], queryFn: api.campaigns });
  const [clientId, setClientId] = useState("");
  const [campaignIds, setCampaignIds] = useState<string[]>([]);
  const [pricingMethod, setPricingMethod] = useState("auto");
  const [billingRateOverride, setBillingRateOverride] = useState("");
  const [proposalTemplate, setProposalTemplate] = useState<"default" | "gov">("default");
  const [title, setTitle] = useState("");
  const mutation = useMutation({
    mutationFn: () =>
      api.createProposal({
        client_id: clientId,
        proposal_template: proposalTemplate,
        title,
        campaign_ids_json: JSON.stringify(campaignIds),
        pricing_method: pricingMethod,
        billing_rate_override: billingRateOverride ? Number(billingRateOverride) : null,
      }),
    onSuccess: (proposal) => {
      setTitle("");
      setCampaignIds([]);
      setPricingMethod("auto");
      setBillingRateOverride("");
      queryClient.invalidateQueries({ queryKey: ["proposals"] });
      onCreated(proposal.id);
    },
  });
  return (
    <Panel title="New Proposal">
      <Stack spacing={3}>
        <FormControl id="new-proposal-template"><FormLabel>Proposal template</FormLabel><select id="new-proposal-template" className="select" value={proposalTemplate} onChange={e => setProposalTemplate(e.target.value as "default" | "gov")}><option value="default">Default</option><option value="gov">Gov</option></select></FormControl>
        <select className="select" value={clientId} onChange={(event) => setClientId(event.target.value)}>
          <option value="">Select client</option>
          {(clients.data ?? []).map((client) => (
            <option key={client.id} value={client.id}>
              {client.company_name}
            </option>
          ))}
        </select>
        <select
          className="select"
          multiple
          value={campaignIds}
          onChange={(event) => setCampaignIds(Array.from(event.currentTarget.selectedOptions).map((option) => option.value))}
        >
          {(campaigns.data ?? []).map((campaign) => (
            <option key={campaign.id} value={campaign.id}>
              {campaign.name}
            </option>
          ))}
        </select>
        <select className="select" value={pricingMethod} onChange={(event) => setPricingMethod(event.target.value)}>
          <option value="auto">Auto-select pricing</option>
          <option value="t_and_m">Time & Materials</option>
          <option value="fixed_price">Fixed Price</option>
          <option value="value_pricing">Value Pricing</option>
          <option value="subscription">Subscription</option>
          <option value="license">License</option>
        </select>
        <Input type="number" min={0} step={5} placeholder="Optional rate override" value={billingRateOverride} onChange={(event) => setBillingRateOverride(event.target.value)} />
        <Input placeholder="Proposal title" value={title} onChange={(event) => setTitle(event.target.value)} />
        <Button colorScheme="blue" onClick={() => mutation.mutate()} isDisabled={!clientId || !title} isLoading={mutation.isPending}>
          Create Proposal
        </Button>
      </Stack>
    </Panel>
  );
}

function ProposalList() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const navigate = useNavigate();
  const phone = usePhoneLayout();
  const proposals = useQuery({ queryKey: ["proposals"], queryFn: api.proposals });
  const clients = useQuery({ queryKey: ["clients"], queryFn: api.clients });
  const campaigns = useQuery({ queryKey: ["campaigns"], queryFn: api.campaigns });
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const clientNames = useMemo(
    () => new Map((clients.data ?? []).map((client: Client) => [client.id, client.company_name])),
    [clients.data],
  );
  const campaignNames = useMemo(
    () => new Map((campaigns.data ?? []).map((campaign: Campaign) => [campaign.id, campaign.name])),
    [campaigns.data],
  );
  const proposalCampaignNames = (proposal: Proposal) => {
    const names = parseJsonArray(proposal.campaign_ids_json).map((id) => campaignNames.get(id)).filter(Boolean);
    return names.length ? names.join(", ") : "None";
  };
  const filteredProposals = useMemo(
    () =>
      (proposals.data ?? []).filter((proposal: Proposal) =>
        matchesProposalFilter(
          {
            title: proposal.title,
            project_name: proposal.project_name,
            status: proposal.status,
            clientName: clientNames.get(proposal.client_id) ?? "",
            campaignNames: parseJsonArray(proposal.campaign_ids_json).map((id) => campaignNames.get(id) ?? "").join(" "),
          },
          { query: searchQuery, status: statusFilter },
        ),
      ),
    [proposals.data, clientNames, campaignNames, searchQuery, statusFilter],
  );
  const pagedProposals = usePagedItems(filteredProposals);
  const filtersActive = Boolean(searchQuery.trim() || statusFilter);
  useEffect(() => {
    pagedProposals.setPage(1);
  }, [searchQuery, statusFilter]);
  const deleteMutation = useMutation({
    mutationFn: (id: string) => api.deleteProposal(id),
    onSuccess: (_, id) => {
      queryClient.invalidateQueries({ queryKey: ["proposals"] });
      queryClient.removeQueries({ queryKey: ["proposal", id] });
      queryClient.removeQueries({ queryKey: ["proposal-writer-run", id] });
      queryClient.removeQueries({ queryKey: ["interview", id] });
      toast({ status: "success", title: "Proposal deleted" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Delete failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  const statusMutation = useMutation({
    mutationFn: ({ id, status }: { id: string; status: string }) => api.updateProposal(id, { status }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["proposals"] });
      queryClient.invalidateQueries({ queryKey: ["dashboard"] });
      toast({ status: "success", title: "Proposal status updated" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Status update failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  return (
    <Panel title="Proposals">
      {(proposals.data ?? []).length ? (
        <Stack spacing={3}>
          <HStack spacing={2} flexWrap={{ base: "wrap", md: "nowrap" }}>
            <Input
              size={{ base: "md", md: "sm" }}
              type="search"
              placeholder={phone ? "Search proposals" : "Search by title, client, campaign or project"}
              aria-label="Search proposals"
              value={searchQuery}
              onChange={(event) => setSearchQuery(event.target.value)}
            />
            <select
              className="select"
              aria-label="Filter by status"
              value={statusFilter}
              onChange={(event) => setStatusFilter(event.target.value)}
              style={{ maxWidth: 160 }}
            >
              <option value="">All statuses</option>
              {PROPOSAL_STATUSES.map((status) => (
                <option key={status} value={status}>
                  {titleize(status)}
                </option>
              ))}
            </select>
            {filtersActive && (
              <Button size="sm" variant="ghost" onClick={() => { setSearchQuery(""); setStatusFilter(""); }}>
                Clear
              </Button>
            )}
          </HStack>
          {filtersActive && (
            <Text fontSize="sm" color="gray.600">
              {filteredProposals.length} of {(proposals.data ?? []).length} proposals match
            </Text>
          )}
          {filteredProposals.length === 0 ? (
            <Text color="gray.500">No proposals match this search.</Text>
          ) : phone ? (
            <ProposalCards
              proposals={pagedProposals.items}
              clientName={(proposal) => clientNames.get(proposal.client_id) ?? "Unknown client"}
              campaignNames={proposalCampaignNames}
              pendingId={statusMutation.isPending ? statusMutation.variables?.id : undefined}
              onOpen={(id) => navigate(`/proposals/${id}`)}
              onStatusChange={(id, status) => statusMutation.mutate({ id, status })}
            />
          ) : (
          <Box overflowX="auto">
            <Table variant="simple" size="sm">
              <Thead>
                <Tr>
                  <Th>Proposal</Th>
                  <Th>Client</Th>
                  <Th>Campaign</Th>
                  <Th>Status</Th>
                  <Th textAlign="right">Delete</Th>
                </Tr>
              </Thead>
              <Tbody>
                {pagedProposals.items.map((proposal: Proposal) => (
                  <Tr key={proposal.id} className="clickable-row" onClick={() => navigate(`/proposals/${proposal.id}`)}>
                    <Td fontWeight="700">{proposal.title}</Td>
                    <Td>{clientNames.get(proposal.client_id) ?? "Unknown client"}</Td>
                    <Td>{proposalCampaignNames(proposal)}</Td>
                    <Td onClick={(event) => event.stopPropagation()}>
                      <select
                        className="select status-select"
                        value={proposal.status}
                        disabled={statusMutation.isPending && statusMutation.variables?.id === proposal.id}
                        onChange={(event) => statusMutation.mutate({ id: proposal.id, status: event.target.value })}
                      >
                        {PROPOSAL_STATUSES.map((status) => (
                          <option key={status} value={status}>
                            {titleize(status)}
                          </option>
                        ))}
                      </select>
                    </Td>
                    <Td textAlign="right" onClick={(event) => event.stopPropagation()}>
                      <IconButton
                        aria-label={`Delete ${proposal.title}`}
                        icon={<Trash2 size={16} />}
                        colorScheme="red"
                        variant="ghost"
                        size="sm"
                        isLoading={deleteMutation.isPending && deleteMutation.variables === proposal.id}
                        onClick={() => {
                          if (window.confirm(`Delete proposal draft "${proposal.title}"? This will also remove generated exports for this proposal.`)) {
                            deleteMutation.mutate(proposal.id);
                          }
                        }}
                      />
                    </Td>
                  </Tr>
                ))}
              </Tbody>
            </Table>
          </Box>
          )}
          <PaginationControls
            page={pagedProposals.page}
            pageCount={pagedProposals.pageCount}
            total={pagedProposals.total}
            start={pagedProposals.start}
            pageSize={LIST_PAGE_SIZE}
            onPageChange={pagedProposals.setPage}
          />
        </Stack>
      ) : (
        <Text color="gray.500">No proposals yet.</Text>
      )}
    </Panel>
  );
}

function PaginationControls({
  page,
  pageCount,
  total,
  start,
  pageSize,
  onPageChange,
}: {
  page: number;
  pageCount: number;
  total: number;
  start: number;
  pageSize: number;
  onPageChange: (page: number) => void;
}) {
  if (total <= pageSize) return null;
  const end = Math.min(start + pageSize, total);
  return (
    <HStack justify="space-between" align="center">
      <Text color="gray.600" fontSize="sm">
        Showing {start + 1}-{end} of {total}
      </Text>
      <HStack>
        <Button size="sm" variant="outline" onClick={() => onPageChange(Math.max(1, page - 1))} isDisabled={page <= 1}>
          Previous
        </Button>
        <Text color="gray.600" fontSize="sm">
          Page {page} of {pageCount}
        </Text>
        <Button size="sm" variant="outline" onClick={() => onPageChange(Math.min(pageCount, page + 1))} isDisabled={page >= pageCount}>
          Next
        </Button>
      </HStack>
    </HStack>
  );
}

function ProposalWorkspace({ proposalId }: { proposalId: string }) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [answer, setAnswer] = useState("");
  const [generalInput, setGeneralInput] = useState("");
  const [transcriptInput, setTranscriptInput] = useState("");
  const [constraints, setConstraints] = useState("");
  const [constraintNotes, setConstraintNotes] = useState("");
  const [msaFilename, setMsaFilename] = useState("");
  const [openGeneratorPanels, setOpenGeneratorPanels] = useState<Record<string, boolean>>({
    discovery: false,
    smartform: false,
    llm: false,
    modelCalls: false,
    transcript: false,
    general: false,
    constraints: false,
    constraintNotes: false,
  });
  const [writerProfile, setWriterProfile] = useState("");
  const hermesHealth = useQuery({ queryKey: ["hermes-health", "default"], queryFn: () => api.hermesHealth(), enabled: openGeneratorPanels.llm, staleTime: Infinity });
  const llmStatus = useQuery({ queryKey: ["llm-status"], queryFn: api.llmStatus, refetchInterval: 300_000 });
  const modelCalls = useQuery({
    queryKey: ["llm-calls", proposalId],
    queryFn: () => api.llmUsageCalls({ proposal_id: proposalId, limit: 200 }),
    enabled: openGeneratorPanels.modelCalls,
  });
  const gatewayCheck = useMutation({ mutationFn: () => api.hermesHealth(writerProfile.trim() || undefined) });
  const [researchMode, setResearchMode] = useState("plan");
  const [includeExhibits, setIncludeExhibits] = useState(false);
  const [workspaceCampaignIds, setWorkspaceCampaignIds] = useState<string[]>([]);
  const [proposalStatus, setProposalStatus] = useState("draft");
  const [pricingMethod, setPricingMethod] = useState("auto");
  const [billingRateOverride, setBillingRateOverride] = useState("");
  const [engagementKind, setEngagementKind] = useState("");
  const [planningTier, setPlanningTier] = useState("");
  const [planningSeededFor, setPlanningSeededFor] = useState<string | null>(null);
  const [planningScopeForm, setPlanningScopeForm] = useState<PlanningScopeForm>(DEFAULT_PLANNING_SCOPE_FORM);
  const [planningScopeSeededFor, setPlanningScopeSeededFor] = useState<string | null>(null);
  const [planningScopeMode, setPlanningScopeMode] = useState<"ai" | "manual">("ai");
  const [planningQuote, setPlanningQuote] = useState<PlanningPricingTable | null>(null);
  const [upworkSafe, setUpworkSafe] = useState(false);
  const [includeCharts, setIncludeCharts] = useState(true);
  const [includeGlance, setIncludeGlance] = useState(true);
  const [hideScopeLimitations, setHideScopeLimitations] = useState(false);

  const [latestRun, setLatestRun] = useState<AgentRun | null>(null);
  const [sourceGenerating, setSourceGenerating] = useState(false);
  const [latestDocument, setLatestDocument] = useState<GeneratedDocument | null>(null);
  const [previewMode, setPreviewMode] = useState<"markdown" | "pdf">("markdown");
  const [previewRevision, setPreviewRevision] = useState(Date.now().toString());
  const proposal = useQuery({ queryKey: ["proposal", proposalId], queryFn: () => api.proposal(proposalId) });
  const status = useQuery({ queryKey: ["interview", proposalId], queryFn: () => api.interviewStatus(proposalId) });
  const latestWriterRun = useQuery({
    queryKey: ["proposal-writer-run", proposalId],
    queryFn: () => api.latestProposalWriterRun(proposalId),
    retry: false,
    // Poll while a generation run is executing so the page recovers even after
    // a mid-run refresh (the write request itself can take several minutes).
    refetchInterval: (query) => (query.state.data?.status === "running" ? 4000 : false),
  });
  const msaTemplates = useQuery({ queryKey: ["msa-templates"], queryFn: api.msaTemplates });
  const campaigns = useQuery({ queryKey: ["campaigns"], queryFn: api.campaigns });
  // Layout kits apply to standard proposals only: the backend refuses Gov, Planning and retired-variant proposals (engine_pricing.standard_template),
  // the same test the engine-offer status answers as `applies` for a non-Gov proposal.
  const offerStatus = useQuery({
    queryKey: ["engine-offer", proposalId],
    queryFn: () => api.engineOfferStatus(proposalId),
    enabled: Boolean(proposal.data) && proposal.data?.proposal_template !== "gov",
  });
  const layoutApplies = proposal.data?.proposal_template !== "gov" && offerStatus.data?.applies === true;
  // The layout kit the PDF export reads (standard proposals only); polled while the worker prepares it.
  const layout = useQuery({
    queryKey: ["layout", proposalId],
    queryFn: () => api.layoutStatus(proposalId),
    enabled: layoutApplies,
    refetchInterval: (query) => (query.state.data?.state === "running" ? 15000 : false),
  });
  const existingInput = useMemo(() => findQaAnswer(proposal.data?.qa_records, "meeting_notes"), [proposal.data?.qa_records]);
  // A source-backed proposal writes from an immutable definition snapshot; the legacy composed input is not used.
  const sourceBacked = Boolean(proposal.data?.source_backed);
  const visibleRun = latestRun ?? latestWriterRun.data ?? null;
  const runInProgress = visibleRun?.status === "running";
  const outputDraft = useMemo(() => (runInProgress ? null : parseDraft(visibleRun?.output_json)), [visibleRun, runInProgress]);
  const planningTable = outputDraft?.planning_table as PlanningPricingTable | undefined;

  // Reload the preview iframe when an in-flight run finishes; the run id alone
  // does not change between "running" and "completed".
  useEffect(() => {
    if (!runInProgress) setPreviewRevision(Date.now().toString());
  }, [runInProgress, visibleRun?.id]);

  useEffect(() => {
    // Never feed the previously composed aggregate back as fresh input on a source-backed proposal (guide section 7).
    setGeneralInput(sourceBacked ? "" : existingInput);
  }, [existingInput, proposalId, sourceBacked]);

  useEffect(() => {
    setMsaFilename(proposal.data?.msa_template ?? "MSA-2026.md");
  }, [proposal.data?.msa_template, proposalId]);

  useEffect(() => {
    if (!proposal.data) return;
    setWorkspaceCampaignIds(parseJsonArray(proposal.data.campaign_ids_json));
    setProposalStatus(proposal.data.status ?? "draft");
    setPricingMethod(proposal.data.pricing_method ?? "auto");
    setBillingRateOverride(proposal.data.billing_rate_override ? String(proposal.data.billing_rate_override) : "");
    setUpworkSafe(Boolean(proposal.data.upwork_safe));
    setIncludeCharts(proposal.data.include_charts !== false);
    setIncludeGlance(proposal.data.include_glance !== false);
    setHideScopeLimitations(Boolean(proposal.data.hide_scope_limitations));

  }, [proposal.data, proposalId]);

  // Clear the planning controls whenever the proposal changes. Declared before the
  // seed effect below so that, in the same commit, the seed runs after the reset.
  useEffect(() => {
    setEngagementKind("");
    setPlanningTier("");
    setPlanningSeededFor(null);
    setPlanningScopeForm(DEFAULT_PLANNING_SCOPE_FORM);
    setPlanningScopeSeededFor(null);
    setPlanningScopeMode("ai");
    setPlanningQuote(null);
  }, [proposalId]);

  // Seed the planning controls once per proposal from its latest run; later runs
  // (draft saves, regenerations) must not overwrite a choice the user has not generated with yet.
  useEffect(() => {
    if (planningSeededFor === proposalId || !latestWriterRun.data) return;
    const input = parseDraft(latestWriterRun.data.input_json);
    const kind = typeof input?.engagement_kind === "string" ? input.engagement_kind : "";
    if (kind && PLANNING_KINDS.some((option) => option.value === kind)) {
      setEngagementKind(kind);
      setPlanningTier(typeof input?.planning_tier === "string" ? input.planning_tier : "");
      setPricingMethod("fixed_price");
    }
    setPlanningSeededFor(proposalId);
  }, [latestWriterRun.data, planningSeededFor, proposalId]);

  // Prefill the scope editor once per proposal from the latest completed run's
  // planning_scope; later runs must not overwrite counts the user has typed. Reads
  // the query (not visibleRun) so a stale latestRun from the previous proposal
  // cannot seed the new one; a running run is skipped so its completion seeds.
  useEffect(() => {
    if (planningScopeSeededFor === proposalId || !latestWriterRun.data || latestWriterRun.data.status === "running") return;
    const scope = parseDraft(latestWriterRun.data.output_json)?.planning_scope;
    if (scope && typeof scope === "object") {
      setPlanningScopeForm(planningScopeFormFrom(scope as Record<string, unknown>));
      setPlanningQuote(null);
    }
    setPlanningScopeSeededFor(proposalId);
  }, [latestWriterRun.data, planningScopeSeededFor, proposalId]);

  // A quote is only valid for the kind and tier it was priced with.
  useEffect(() => {
    setPlanningQuote(null);
  }, [engagementKind, planningTier]);

  useEffect(() => {
    setConstraints("");
    setConstraintNotes("");
    setTranscriptInput("");
    setLatestRun(null);
    setLatestDocument(null);
  }, [proposalId]);

  const smartformInput = useMemo(() => formatSmartformInput(proposal.data?.qa_records), [proposal.data?.qa_records]);
  const combinedInput = useMemo(
    () => combineBlocks([
      ["Smartform Interrogation", smartformInput],
      ["Transcript Import", transcriptInput],
      ["General Input", generalInput],
    ]),
    [smartformInput, transcriptInput, generalInput],
  );
  const combinedConstraints = useMemo(
    () => combineBlocks([
      ["Explicit Constraints", constraints],
      ["Additional Constraint Notes", constraintNotes],
    ]),
    [constraints, constraintNotes],
  );
  // The rate a planning scope is quoted at: the override typed here, else the
  // saved override, else the client's rate. Proposer never picks a rate itself.
  // The override field mirrors the saved proposal override, so a blank field means "no override" for Quote and Generate alike.
  const effectivePlanningRate = Number(billingRateOverride) || proposal.data?.client?.billing_rate || 0;
  const hasPlanningRate = effectivePlanningRate > 0;
  const updatePlanningScope = (patch: Partial<PlanningScopeForm>) => {
    setPlanningScopeForm((current) => ({ ...current, ...patch }));
    setPlanningQuote(null);
  };
  const planningScopeMeta = engagementKind
    ? `${countField(planningScopeForm.functional_areas, 1, 1)} area${countField(planningScopeForm.functional_areas, 1, 1) === 1 ? "" : "s"} · ${countField(planningScopeForm.ux_views, 0)} view${countField(planningScopeForm.ux_views, 0) === 1 ? "" : "s"}${
        planningQuote ? ` · quoted $${Math.round(planningQuote.fixed_fee).toLocaleString()}` : ""
      }`
    : "no planning engagement";

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["proposal", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["interview", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["proposal-writer-run", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["proposals"] });
    queryClient.invalidateQueries({ queryKey: ["dashboard"] });
    // Payment terms and the Upwork-safe flag feed the offer's stale check.
    queryClient.invalidateQueries({ queryKey: ["engine-offer", proposalId] });
    queryClient.invalidateQueries({ queryKey: ["engine-runs", proposalId] });
    // Whether a draft exists and whether the automatic review is running gate Generate and Regenerate in the Visuals panel.
    queryClient.invalidateQueries({ queryKey: ["visuals", proposalId] });
    // A write, review or visuals run adds llm_call rows; keep the per-proposal Model calls table current.
    queryClient.invalidateQueries({ queryKey: ["llm-calls", proposalId] });
    // An owner edit, a review or an answer pass queues a new layout kit.
    queryClient.invalidateQueries({ queryKey: ["layout", proposalId] });
    // Commercial Terms (payment terms, Upwork-safe) change the advance, so the quote's Due at signing.
    queryClient.invalidateQueries({ queryKey: ["quote", proposalId] });
  };
  const prepareLayout = useMutation({
    mutationFn: () => api.prepareLayout(proposalId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["layout", proposalId] });
      toast({ status: "success", title: "Layout kit queued" });
    },
    // A 409 (a review or answer pass is running, or no standard draft) shows its reason.
    onError: (error) => toast({ status: "error", title: "Layout kit not queued", description: errorDetail(error) }),
  });
  const answerMutation = useMutation({
    mutationFn: () => api.answerInterview(proposalId, answer),
    onSuccess: () => {
      setAnswer("");
      refresh();
    },
  });
  const action = (fn: () => Promise<unknown>, title: string) =>
    fn().then(() => {
      refresh();
      toast({ status: "success", title });
    });
  const saveWorkspaceSettings = () =>
    api.updateProposal(proposalId, {
      campaign_ids_json: JSON.stringify(workspaceCampaignIds),
      status: proposalStatus,
      pricing_method: engagementKind ? "fixed_price" : pricingMethod,
      billing_rate_override: billingRateOverride ? Number(billingRateOverride) : null,
      upwork_safe: upworkSafe,
      include_charts: includeCharts,
      include_glance: includeGlance,
      hide_scope_limitations: hideScopeLimitations,
    });
  // The writer settings both Generate paths send; only the input (input_text or definition_snapshot_id) differs.
  const writerSettings = (): WriterSettings => ({
    adversarial_constraints: combinedConstraints,
    force_llm: true,
    allow_research_plan: researchMode !== "off",
    include_exhibits: includeExhibits,
    ...(writerProfile.trim() ? { hermes_profile: writerProfile.trim() } : {}),
    research_mode: researchMode,
    pricing_method: engagementKind ? "fixed_price" : pricingMethod,
    billing_rate_override: billingRateOverride ? Number(billingRateOverride) : null,
    engagement_kind: engagementKind || null,
    planning_tier: planningTier || null,
    planning_scope_override:
      engagementKind && planningScopeMode === "manual" ? planningScopeFromForm(planningScopeForm, engagementKind, planningTier) : undefined,
  });
  const onRunWritten = (run: AgentRun) => {
    setLatestRun(run);
    setLatestDocument(null);
    refresh();
    if (run.status === "failed") {
      toast({ status: "error", title: "Proposal generation failed", description: run.error_message ?? "Unknown error" });
    } else if (run.status === "needs_review") {
      toast({ status: "warning", title: "Proposal generated, needs review", description: run.error_message ?? "" });
    } else {
      toast({ status: "success", title: "Proposal generated" });
    }
  };
  const onWriteError = (error: unknown) => {
    toast({ status: "error", title: "Proposal generation failed", description: errorDetail(error) });
  };
  const writeMutation = useMutation({
    mutationFn: async () => {
      await saveWorkspaceSettings();
      return api.writeFromInput(proposalId, { ...writerSettings(), input_text: combinedInput });
    },
    onSuccess: onRunWritten,
    onError: onWriteError,
  });
  const planningQuoteMutation = useMutation({
    mutationFn: () => api.planningQuote(planningScopeFromForm(planningScopeForm, engagementKind, planningTier), effectivePlanningRate),
    onSuccess: (table) => setPlanningQuote(table),
    onError: (error) => {
      toast({ status: "error", title: "Planning quote failed", description: errorDetail(error) });
    },
  });
  const planningPricingMutation = useMutation({
    mutationFn: () => api.planningPricing(proposalId, planningScopeFromForm(planningScopeForm, engagementKind, planningTier), effectivePlanningRate),
    onSuccess: () => {
      refresh();
      toast({ status: "success", title: "Planning pricing saved" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Planning pricing failed", description: errorDetail(error) });
    },
  });
  const [blockedExport, setBlockedExport] = useState<{ format: "md" | "pdf" | "docx"; report: CheckReport } | null>(null);
  const [checkReport, setCheckReport] = useState<CheckReport | null>(null);
  const exportMutation = useMutation({
    mutationFn: ({ format, force = false }: { format: "md" | "pdf" | "docx"; force?: boolean }) => {
      if (format === "md") return api.markdown(proposalId, force);
      if (format === "pdf") return api.pdf(proposalId, force);
      return api.docx(proposalId, force);
    },
    onSuccess: (document) => {
      setBlockedExport(null);
      setLatestDocument(document);
      refresh();
      toast({ status: "success", title: `${document.format.toUpperCase()} exported` });
    },
    onError: (error, variables) => {
      if (error instanceof ExportBlockedError) {
        setBlockedExport({ format: variables.format, report: error.report });
        return;
      }
      // A 409 here means the one-time automatic review is still in progress.
      toast({ status: "error", title: "Export failed", description: errorDetail(error) });
    },
  });
  const pdfPreviewMutation = useMutation({
    mutationFn: () => api.pdf(proposalId),
    onSuccess: (document) => {
      setLatestDocument(document);
      setPreviewMode("pdf");
      refresh();
      toast({ status: "success", title: "PDF preview refreshed" });
    },
    onError: (error) => {
      if (error instanceof ExportBlockedError) {
        setBlockedExport({ format: "pdf", report: error.report });
        return;
      }
      toast({ status: "error", title: "PDF preview failed", description: errorDetail(error) });
    },
  });
  const checkMutation = useMutation({
    mutationFn: () => api.checkExport(proposalId, "pdf"),
    onSuccess: (report) => setCheckReport(report),
    onError: (error) => toast({ status: "error", title: "Export check failed", description: errorDetail(error) }),
  });
  const updateMsaMutation = useMutation({
    mutationFn: (filename: string) => api.updateProposal(proposalId, { msa_template: filename }),
    onSuccess: (updated) => {
      setMsaFilename(updated.msa_template);
      refresh();
      toast({ status: "success", title: "MSA selected" });
    },
    onError: (error) => {
      toast({ status: "error", title: "MSA selection failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  const updateProposalSettingsMutation = useMutation({
    mutationFn: () =>
      api.updateProposal(proposalId, {
        campaign_ids_json: JSON.stringify(workspaceCampaignIds),
        status: proposalStatus,
        pricing_method: pricingMethod,
        billing_rate_override: billingRateOverride ? Number(billingRateOverride) : null,
        upwork_safe: upworkSafe,
        include_charts: includeCharts,
        include_glance: includeGlance,
        hide_scope_limitations: hideScopeLimitations,
      }),
    onSuccess: () => {
      refresh();
      toast({ status: "success", title: "Proposal settings saved" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Settings save failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  const createMsaMutation = useMutation({
    mutationFn: (body: { filename: string; content: string }) => api.createMsaTemplate(body),
    onSuccess: (template) => {
      queryClient.invalidateQueries({ queryKey: ["msa-templates"] });
      updateMsaMutation.mutate(template.filename);
      toast({ status: "success", title: "MSA added" });
    },
    onError: (error) => {
      toast({ status: "error", title: "MSA upload failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  const deleteMsaMutation = useMutation({
    mutationFn: (filename: string) => api.deleteMsaTemplate(filename),
    onSuccess: (_, filename) => {
      queryClient.invalidateQueries({ queryKey: ["msa-templates"] });
      if (msaFilename === filename) {
        updateMsaMutation.mutate("MSA-2026.md");
      }
      toast({ status: "success", title: "MSA removed" });
    },
    onError: (error) => {
      toast({ status: "error", title: "MSA removal failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  const uploadClientLogoMutation = useMutation({
    mutationFn: (file: File) => api.uploadClientLogo(proposal.data!.client_id, file),
    onSuccess: () => {
      refresh();
      toast({ status: "success", title: "Client logo uploaded" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Logo upload failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  const nextQuestion = status.data?.next_question as { question?: string } | null | undefined;
  const toggleGeneratorPanel = (key: string) => setOpenGeneratorPanels((current) => ({ ...current, [key]: !current[key] }));
  return (
    <Stack spacing={5}>
      <Panel title={proposal.data?.title ?? "Proposal"}>
        <HStack spacing={3} flexWrap="wrap">
          <Badge colorScheme={proposalStatusColor(proposal.data?.status)}>{proposal.data?.status}</Badge>
          <Badge>v{proposal.data?.version}</Badge>
          <Badge>{proposal.data?.input_mode}</Badge>
          <Badge>{proposal.data?.msa_template ?? "MSA-2026.md"}</Badge>
          <Badge>{proposal.data?.pricing_method ?? "auto"}</Badge>
        </HStack>
      </Panel>
      <Panel title="Interactive Discovery">
        <CollapsibleSection
          title="Discovery Answer Input"
          isOpen={openGeneratorPanels.discovery}
          onToggle={() => toggleGeneratorPanel("discovery")}
          meta={nextQuestion?.question ? "open question" : "complete"}
        >
          <Stack spacing={3}>
            <Text fontWeight="600">{nextQuestion?.question ?? "Discovery interview complete."}</Text>
            <Input
              type="file"
              accept=".txt,.md,.csv,.json,.log,.docx"
              multiple
              onChange={(event) => importFiles(event.currentTarget.files, setAnswer)}
            />
            <Textarea value={answer} onChange={(event) => setAnswer(event.target.value)} placeholder="Answer the current discovery question, or upload supporting documents" />
            <Button colorScheme="blue" onClick={() => answerMutation.mutate()} isDisabled={!answer || !nextQuestion} isLoading={answerMutation.isPending}>
              Save Answer
            </Button>
          </Stack>
        </CollapsibleSection>
      </Panel>
      <Panel title="Proposal Generator">
        <Stack spacing={4}>
          <CollapsibleSection
            title="Smartform Interrogation"
            isOpen={openGeneratorPanels.smartform}
            onToggle={() => toggleGeneratorPanel("smartform")}
            meta={`${Number(status.data?.answered_count ?? 0)} / ${Number(status.data?.total_count ?? 0)} answers`}
          >
            <Text color="gray.600" mb={3}>
              Discovery answers are automatically included as structured input when you generate.
            </Text>
            <Box className="smartform-summary">
              <Text fontWeight="600">{Number(status.data?.answered_count ?? 0)} / {Number(status.data?.total_count ?? 0)} answers captured</Text>
              <Text color="gray.600">{nextQuestion?.question ?? "Smartform complete."}</Text>
            </Box>
          </CollapsibleSection>
          <CollapsibleSection
            title="Writer profile"
            isOpen={openGeneratorPanels.llm}
            onToggle={() => toggleGeneratorPanel("llm")}
            meta={`profile ${writerProfile.trim() || hermesHealth.data?.default_profile || "default"} / ${researchMode}`}
          >
            <Grid templateColumns={{ base: "1fr", md: "1fr 1fr" }} gap={3}>
              <FormControl>
                <FormLabel>Hermes profile</FormLabel>
                <Input
                  value={writerProfile}
                  onChange={(event) => setWriterProfile(event.target.value)}
                  placeholder={hermesHealth.data?.default_profile ?? "proposal-writer"}
                />
                <Text fontSize="xs" color="gray.500" mt={1}>
                  Hermes owns the model and reasoning settings for this profile. Blank uses the default profile.
                </Text>
              </FormControl>
              <FormControl>
                <FormLabel>Gateway</FormLabel>
                <HStack>
                  <Button size="sm" onClick={() => gatewayCheck.mutate()} isLoading={gatewayCheck.isPending}>
                    Check gateway
                  </Button>
                  <LlmStatusChip status={llmStatus.data} error={llmStatus.isError ? errorDetail(llmStatus.error) : undefined} />
                  <Text fontSize="sm" color={gatewayCheck.data ? (gatewayCheck.data.ok ? "green.600" : "red.600") : "gray.600"}>
                    {gatewayCheck.data
                      ? gatewayCheck.data.ok
                        ? `ok: ${gatewayCheck.data.profile}`
                        : (gatewayCheck.data.errors ?? ["not ok"]).join(" ")
                      : gatewayCheck.error
                        ? errorDetail(gatewayCheck.error)
                        : ""}
                  </Text>
                </HStack>
              </FormControl>
              <FormControl>
                <FormLabel>Research Mode</FormLabel>
                <select className="select" value={researchMode} onChange={(event) => setResearchMode(event.target.value)}>
                  <option value="off">off</option>
                  <option value="plan">internal plan</option>
                  <option value="deep">deep internal plan</option>
                </select>
              </FormControl>
              <FormControl>
                <FormLabel>Supporting tables</FormLabel>
                <HStack>
                  <Switch isChecked={includeExhibits} onChange={(event) => setIncludeExhibits(event.target.checked)} />
                  <Text color="gray.600" fontSize="sm">
                    Add supporting tables (milestone task breakdown plus tables from the input; no dollar amounts). They print as SOW schedules under MSA-2026, otherwise as Appendices.
                  </Text>
                </HStack>
              </FormControl>
            </Grid>
          </CollapsibleSection>
          {!sourceBacked && (
            <CollapsibleSection
              title="Transcript Import"
              isOpen={openGeneratorPanels.transcript}
              onToggle={() => toggleGeneratorPanel("transcript")}
              meta={transcriptInput ? `${transcriptInput.length.toLocaleString()} chars` : "empty"}
            >
              <Input
                type="file"
                accept=".txt,.md,.csv,.json,.log,.docx"
                mb={2}
                onChange={(event) => importFiles(event.currentTarget.files, setTranscriptInput)}
              />
              <Textarea
                className="large-textarea"
                value={transcriptInput}
                onChange={(event) => setTranscriptInput(event.target.value)}
                placeholder="Import or paste transcript text, call notes, or conversation exports."
              />
            </CollapsibleSection>
          )}
          {!sourceBacked && (
            <CollapsibleSection
              title="General Input"
              isOpen={openGeneratorPanels.general}
              onToggle={() => toggleGeneratorPanel("general")}
              meta={generalInput ? `${generalInput.length.toLocaleString()} chars` : "empty"}
            >
              <Input
                type="file"
                accept=".txt,.md,.csv,.json,.log,.docx"
                multiple
                mb={2}
                onChange={(event) => importFiles(event.currentTarget.files, setGeneralInput)}
              />
              <Textarea
                className="large-textarea"
                value={generalInput}
                onChange={(event) => setGeneralInput(event.target.value)}
                placeholder="Upload documents or paste meeting notes, requirements, raw notes, or material like inputs/meeting-notes.md."
              />
            </CollapsibleSection>
          )}
          <MeetingRecordings proposalId={proposalId} />
          <ProposalSources
            proposalId={proposalId}
            writerSettings={writerSettings}
            beforeGenerate={saveWorkspaceSettings}
            onGenerated={onRunWritten}
            onGenerateError={onWriteError}
            previousInput={existingInput}
            sourceBacked={sourceBacked}
            onPendingChange={setSourceGenerating}
          />
          <CollapsibleSection
            title="Explicit Constraints"
            isOpen={openGeneratorPanels.constraints}
            onToggle={() => toggleGeneratorPanel("constraints")}
            meta={constraints ? `${constraints.length.toLocaleString()} chars` : "empty"}
          >
            <Textarea
              className="constraints-textarea"
              value={constraints}
              onChange={(event) => setConstraints(event.target.value)}
              placeholder="Paste pricing constraints, scope limits, email commitments, client objections, budget signals, or adversarial notes."
            />
          </CollapsibleSection>
          <CollapsibleSection
            title="Additional Conversation Data for Constraints"
            isOpen={openGeneratorPanels.constraintNotes}
            onToggle={() => toggleGeneratorPanel("constraintNotes")}
            meta={constraintNotes ? `${constraintNotes.length.toLocaleString()} chars` : "empty"}
          >
            <Input
              type="file"
              accept=".txt,.md,.csv,.json,.log,.docx"
              multiple
              mb={2}
              onChange={(event) => importFiles(event.currentTarget.files, setConstraintNotes)}
            />
            <Textarea
              className="constraints-textarea"
              value={constraintNotes}
              onChange={(event) => setConstraintNotes(event.target.value)}
              placeholder="Upload or paste extra emails, conversations, or notes. The writer will treat these as adversarial constraint material."
            />
          </CollapsibleSection>
          <Box className="input-meter">
            <Text>{sourceBacked ? "Input: the definition preview in Proposal Sources" : `${combinedInput.length.toLocaleString()} input characters`}</Text>
            <Text>{combinedConstraints.length.toLocaleString()} constraint characters</Text>
          </Box>
          <HStack flexWrap="wrap">
            {!sourceBacked && (
              <Button colorScheme="blue" onClick={() => writeMutation.mutate()} isDisabled={!combinedInput.trim()} isLoading={writeMutation.isPending}>
                Generate Proposal
              </Button>
            )}
            <Button onClick={() => exportMutation.mutate({ format: "md" })} isDisabled={!outputDraft && !proposal.data?.documents?.length} isLoading={exportMutation.isPending}>
              Export .md
            </Button>
            <Button onClick={() => exportMutation.mutate({ format: "pdf" })} isDisabled={!outputDraft && !proposal.data?.documents?.length} isLoading={exportMutation.isPending}>
              Export PDF
            </Button>
            <Button onClick={() => exportMutation.mutate({ format: "docx" })} isDisabled={!outputDraft && !proposal.data?.documents?.length} isLoading={exportMutation.isPending}>
              Export DOCX
            </Button>
            <Button variant="outline" onClick={() => checkMutation.mutate()} isDisabled={!outputDraft && !proposal.data?.documents?.length} isLoading={checkMutation.isPending}>
              Check export
            </Button>
          </HStack>
          <Panel title="Proposal Preview">
            <Stack spacing={3}>
              {(writeMutation.isPending || sourceGenerating || runInProgress) && (
                <HStack className="generation-banner" spacing={3}>
                  <Spinner size="sm" color="blue.500" />
                  <Box>
                    <Text fontWeight="700">Generating proposal…</Text>
                    <Text color="gray.600" fontSize="sm">
                      The writer crew is drafting all sections. This can take several minutes; the preview below only shows
                      placeholder content until it finishes.
                    </Text>
                  </Box>
                </HStack>
              )}
              <HStack flexWrap="wrap">
                <Button
                  size="sm"
                  colorScheme={previewMode === "markdown" ? "blue" : "gray"}
                  variant={previewMode === "markdown" ? "solid" : "outline"}
                  onClick={() => {
                    setPreviewMode("markdown");
                    setPreviewRevision(Date.now().toString());
                  }}
                  isDisabled={!outputDraft && !proposal.data?.documents?.length}
                >
                  Readable Preview
                </Button>
                <Button
                  size="sm"
                  colorScheme={previewMode === "pdf" ? "blue" : "gray"}
                  variant={previewMode === "pdf" ? "solid" : "outline"}
                  onClick={() => {
                    const latestPdf = latestDocument?.format === "pdf" ? latestDocument : latestGeneratedDocument(proposal.data?.documents, "pdf");
                    if (latestPdf) {
                      setLatestDocument(latestPdf);
                      setPreviewMode("pdf");
                    } else {
                      pdfPreviewMutation.mutate();
                    }
                  }}
                  isLoading={pdfPreviewMutation.isPending}
                  isDisabled={!outputDraft && !proposal.data?.documents?.length}
                >
                  PDF Preview
                </Button>
                <Button size="sm" variant="outline" onClick={() => pdfPreviewMutation.mutate()} isLoading={pdfPreviewMutation.isPending} isDisabled={!outputDraft && !proposal.data?.documents?.length}>
                  Refresh PDF Preview
                </Button>
              </HStack>
              {previewMode === "markdown" ? (
                <ProposalPreviewFrame url={api.previewUrl(proposalId, `${visibleRun?.id ?? ""}-${previewRevision}`)} />
              ) : (
                <PdfPreviewLink proposalId={proposalId} document={latestDocument?.format === "pdf" ? latestDocument : latestGeneratedDocument(proposal.data?.documents, "pdf")} />
              )}
            </Stack>
          </Panel>
          {latestRun && (
            <HStack spacing={3}>
              <Badge colorScheme={latestRun.status === "completed" ? "green" : "orange"}>{latestRun.status}</Badge>
              <Badge>{latestRun.model_used}</Badge>
            </HStack>
          )}
          {!latestRun && latestWriterRun.data && (
            <HStack spacing={3}>
              <Badge colorScheme={latestWriterRun.data.status === "completed" ? "green" : "orange"}>{latestWriterRun.data.status}</Badge>
              <Badge>{latestWriterRun.data.model_used}</Badge>
              <Badge>saved draft</Badge>
            </HStack>
          )}
          {latestDocument && (
            <Box className="download-box">
              <Text fontWeight="600">{latestDocument.filename}</Text>
              {latestDocument.superseded_by ? (
                <Badge>superseded</Badge>
              ) : (
                <a {...fileLink(api.downloadUrl(proposalId, latestDocument.id))} target="_blank" rel="noreferrer">
                  Open generated file
                </a>
              )}
              <DocumentChecks report={latestDocument.check_report} />
            </Box>
          )}
          {visibleRun?.status === "needs_review" && outputDraft?.template_key !== "gov" && (
            <Box borderWidth="1px" borderColor="orange.300" bg="orange.50" borderRadius="md" p={3}>
              {/* Only the planning price guard means a stray figure; other needs_review runs (for example a
                  legacy adversarial selection) carry their own reason in error_message. */}
              <HStack spacing={3} mb={1}><Badge colorScheme="orange">Needs review</Badge><Text fontWeight="600">{planningTable ? "A figure outside the planning fee appeared in the draft." : "This draft was saved for owner review."}</Text></HStack>
              <Text fontSize="sm">{visibleRun.error_message}</Text>
            </Box>
          )}
          {planningTable && <PlanningTableView table={planningTable} />}
          {outputDraft?.template_key === "gov" && (
            <GovEditor draft={outputDraft as unknown as GovDraft} proposalId={proposalId} onSaved={run => { setLatestRun(run); setLatestDocument(null); refresh(); }} />
          )}
          {outputDraft && outputDraft.template_key !== "gov" && (
            <ProposalEditor
              draft={outputDraft}
              proposalId={proposalId}
              beforeRegenerate={() =>
                api.updateProposal(proposalId, {
                  campaign_ids_json: JSON.stringify(workspaceCampaignIds),
                  status: proposalStatus,
                  pricing_method: pricingMethod,
                  billing_rate_override: billingRateOverride ? Number(billingRateOverride) : null,
                  upwork_safe: upworkSafe,
                  include_charts: includeCharts,
                  include_glance: includeGlance,
                  hide_scope_limitations: hideScopeLimitations,
                })
              }
              onSaved={(run) => {
                setLatestRun(run);
                setLatestDocument(null);
                refresh();
              }}
            />
          )}
        </Stack>
      </Panel>
      <AdversarialReview proposalId={proposalId} currentRunId={visibleRun?.id} onSelected={run => { setLatestRun(run); setLatestDocument(null); refresh(); }} />
      <PlanningDocuments proposalId={proposalId} onChanged={refresh} />
      <EngineRuns proposalId={proposalId} offer={proposal.data?.engine_offer ?? null} template={proposal.data?.proposal_template ?? "default"} milestoneScope={(outputDraft?.milestone_scope as Record<string, string> | undefined) ?? undefined}
        onSaved={(run) => { setLatestRun(run); setLatestDocument(null); refresh(); }}
        onOfferChanged={() => { setLatestDocument(null); setPreviewRevision(Date.now().toString()); refresh(); }} />
      {proposal.data?.proposal_template !== "gov" && (
        <VisualsPanel proposalId={proposalId}
          onChanged={() => { setLatestDocument(null); setPreviewRevision(Date.now().toString()); refresh(); }} />
      )}
      <DraftHistory proposalId={proposalId} currentRunId={visibleRun?.id} />
      <Panel title="MVP Actions">
        <HStack flexWrap="wrap">
          <Button onClick={() => action(() => api.crossExamine(proposalId), "Cross-examination complete")}>Cross-Examine</Button>
          <Button onClick={() => action(() => api.painChain(proposalId), "Pain chain generated")}>Pain Chain</Button>
          <Button onClick={() => action(() => api.tAndM(proposalId, 1, billingRateOverride ? Number(billingRateOverride) : proposal.data?.client?.billing_rate ?? undefined), "Pricing generated")}>T&M Pricing</Button>
          <Button colorScheme="blue" onClick={() => exportMutation.mutate({ format: "md" })}>Generate Markdown</Button>
          <Button colorScheme="blue" variant="outline" onClick={() => exportMutation.mutate({ format: "pdf" })}>Generate PDF</Button>
          {layoutApplies && (
            <Button variant="outline" isDisabled={layout.data?.state === "running"} isLoading={prepareLayout.isPending} onClick={() => prepareLayout.mutate()}>Prepare layout</Button>
          )}
        </HStack>
        {layoutApplies && layout.data && <LayoutStatusLine status={layout.data} />}
      </Panel>
      <Panel title="Proposal Settings">
        <Stack spacing={4}>
          {proposal.data && <GovSettings proposal={proposal.data} savedTemplate={outputDraft ? String(outputDraft.template_key ?? "default") : undefined} />}
          <CollapsibleSection
            title="Status"
            isOpen={openGeneratorPanels.settingsStatus ?? false}
            onToggle={() => toggleGeneratorPanel("settingsStatus")}
            meta={titleize(proposalStatus)}
          >
            <Stack spacing={3}>
              <FormControl>
                <FormLabel>Proposal Status</FormLabel>
                <select className="select" value={proposalStatus} onChange={(event) => setProposalStatus(event.target.value)}>
                  {PROPOSAL_STATUSES.map((status) => (
                    <option key={status} value={status}>
                      {titleize(status)}
                    </option>
                  ))}
                </select>
              </FormControl>
              <Button colorScheme="blue" variant="outline" onClick={() => updateProposalSettingsMutation.mutate()} isLoading={updateProposalSettingsMutation.isPending}>
                Save Status
              </Button>
            </Stack>
          </CollapsibleSection>
          <CollapsibleSection
            title="Campaign & Pricing"
            isOpen={openGeneratorPanels.settingsPricing ?? false}
            onToggle={() => toggleGeneratorPanel("settingsPricing")}
            meta={`${engagementKind ? engagementKind + " planning · " : ""}${pricingMethod}${billingRateOverride ? ` @ $${billingRateOverride}/hr` : ""}`}
          >
            <Stack spacing={3}>
              <FormControl>
                <FormLabel>Campaigns</FormLabel>
                <select
                  className="select"
                  multiple
                  value={workspaceCampaignIds}
                  onChange={(event) => setWorkspaceCampaignIds(Array.from(event.currentTarget.selectedOptions).map((option) => option.value))}
                >
                  {(campaigns.data ?? []).map((campaign: Campaign) => (
                    <option key={campaign.id} value={campaign.id}>
                      {campaign.name}
                    </option>
                  ))}
                </select>
              </FormControl>
              <Grid templateColumns={{ base: "1fr", md: "1fr 1fr" }} gap={3}>
                <FormControl>
                  <FormLabel>Pricing Method</FormLabel>
                  <select className="select" value={pricingMethod} onChange={(event) => setPricingMethod(event.target.value)} disabled={Boolean(engagementKind)}>
                    <option value="auto">Auto-select pricing</option>
                    <option value="t_and_m">Time & Materials</option>
                    <option value="fixed_price">Fixed Price</option>
                    <option value="value_pricing">Value Pricing</option>
                    <option value="subscription">Subscription</option>
                    <option value="license">License</option>
                  </select>
                </FormControl>
                <FormControl>
                  <FormLabel>Blended Rate Override</FormLabel>
                  <Input type="number" min={0} step={5} value={billingRateOverride} onChange={(event) => setBillingRateOverride(event.target.value)} placeholder="Use client/campaign default" />
                </FormControl>
              </Grid>
              <Grid templateColumns={{ base: "1fr", md: "1fr 1fr" }} gap={3}>
                <FormControl>
                  <FormLabel>Planning engagement</FormLabel>
                  <select
                    className="select"
                    value={engagementKind}
                    onChange={(event) => {
                      const kind = event.target.value;
                      setEngagementKind(kind);
                      if (kind) setPricingMethod("fixed_price");
                      else setPlanningTier("");
                    }}
                  >
                    {PLANNING_KINDS.map((option) => (
                      <option key={option.value} value={option.value}>{option.label}</option>
                    ))}
                  </select>
                </FormControl>
                <FormControl isDisabled={!engagementKind}>
                  <FormLabel>Planning tier</FormLabel>
                  <select className="select" value={planningTier} onChange={(event) => setPlanningTier(event.target.value)} disabled={!engagementKind}>
                    {PLANNING_TIERS.map((option) => (
                      <option key={option.value} value={option.value}>{option.label}</option>
                    ))}
                  </select>
                </FormControl>
              </Grid>
              {engagementKind && (
                <Text fontSize="sm" color="gray.600">
                  Fixed-price planning: the writer emits scope counts and Proposer prices them from the planning catalog. Implementation is never priced in a planning proposal.
                </Text>
              )}
              <Button colorScheme="blue" variant="outline" onClick={() => updateProposalSettingsMutation.mutate()} isLoading={updateProposalSettingsMutation.isPending}>
                Save Pricing Settings
              </Button>
            </Stack>
          </CollapsibleSection>
          <CollapsibleSection
            title="Planning scope & quote"
            isOpen={openGeneratorPanels.settingsPlanningScope ?? false}
            onToggle={() => toggleGeneratorPanel("settingsPlanningScope")}
            meta={planningScopeMeta}
          >
            {!engagementKind ? (
              <Text fontSize="sm" color="gray.600">
                Choose a planning engagement kind in Campaign &amp; Pricing to size and quote a scope.
              </Text>
            ) : (
              <Stack spacing={3}>
                <Grid templateColumns={{ base: "1fr", md: "1fr 1fr 1fr" }} gap={3}>
                  <FormControl>
                    <FormLabel>Functional areas</FormLabel>
                    <Input type="number" min={1} step={1} value={planningScopeForm.functional_areas} onChange={(event) => updatePlanningScope({ functional_areas: event.target.value })} />
                  </FormControl>
                  <FormControl>
                    <FormLabel>UX views</FormLabel>
                    <Input type="number" min={0} step={1} value={planningScopeForm.ux_views} onChange={(event) => updatePlanningScope({ ux_views: event.target.value })} />
                  </FormControl>
                  <FormControl>
                    <FormLabel>External integrations</FormLabel>
                    <Input type="number" min={0} step={1} value={planningScopeForm.external_integrations} onChange={(event) => updatePlanningScope({ external_integrations: event.target.value })} />
                  </FormControl>
                  <FormControl>
                    <FormLabel>Research items</FormLabel>
                    <Input type="number" min={0} step={1} value={planningScopeForm.research_items} onChange={(event) => updatePlanningScope({ research_items: event.target.value })} />
                  </FormControl>
                  <FormControl>
                    <FormLabel>Repos / locations</FormLabel>
                    <Input type="number" min={0} step={1} value={planningScopeForm.repos_or_locations} onChange={(event) => updatePlanningScope({ repos_or_locations: event.target.value })} />
                  </FormControl>
                  <FormControl>
                    <FormLabel>Existing code (thousands of lines)</FormLabel>
                    <Input type="number" min={0} step={1} value={planningScopeForm.approx_loc_k} onChange={(event) => updatePlanningScope({ approx_loc_k: event.target.value })} />
                  </FormControl>
                </Grid>
                <Grid templateColumns={{ base: "1fr", md: "1fr 1fr" }} gap={3}>
                  <FormControl display="flex" alignItems="center" gap={3}>
                    <FormLabel mb={0}>Has a user experience</FormLabel>
                    <Switch isChecked={planningScopeForm.has_ux} onChange={(event) => updatePlanningScope({ has_ux: event.target.checked })} />
                  </FormControl>
                  <FormControl display="flex" alignItems="center" gap={3}>
                    <FormLabel mb={0}>Non-functional prototype</FormLabel>
                    <Switch isChecked={planningScopeForm.prototype} onChange={(event) => updatePlanningScope({ prototype: event.target.checked })} />
                  </FormControl>
                  <FormControl display="flex" alignItems="center" gap={3}>
                    <FormLabel mb={0}>Compliance / NFR document</FormLabel>
                    <Switch isChecked={planningScopeForm.compliance_or_nfr} onChange={(event) => updatePlanningScope({ compliance_or_nfr: event.target.checked })} />
                  </FormControl>
                  <FormControl display="flex" alignItems="center" gap={3}>
                    <FormLabel mb={0}>Client supplies hard specs</FormLabel>
                    <Switch isChecked={planningScopeForm.client_hard_specs} onChange={(event) => updatePlanningScope({ client_hard_specs: event.target.checked })} />
                  </FormControl>
                </Grid>
                <Text fontSize="sm" color="gray.600">
                  Audits need at least one repo/location and carry no views or prototype; a prototype needs views.
                </Text>
                <FormControl>
                  <FormLabel>Rationale</FormLabel>
                  <Textarea
                    rows={3}
                    value={planningScopeForm.rationale}
                    onChange={(event) => updatePlanningScope({ rationale: event.target.value })}
                    placeholder="One paragraph: why these counts, with the evidence behind them"
                  />
                </FormControl>
                <FormControl display="flex" alignItems="center" gap={3}>
                  <Switch isChecked={planningScopeMode === "manual"} onChange={(event) => setPlanningScopeMode(event.target.checked ? "manual" : "ai")} />
                  <FormLabel mb={0}>Generate from these counts (skip AI sizing)</FormLabel>
                </FormControl>
                <Text fontSize="sm" color="gray.600">
                  {planningScopeMode === "manual"
                    ? "Generate Proposal prices exactly these counts; the writer does not size the scope from the input."
                    : "Generate Proposal lets the writer size the scope from the input; these counts are used only by the buttons below."}
                </Text>
                <HStack flexWrap="wrap" spacing={3}>
                  <Button colorScheme="blue" variant="outline" onClick={() => planningQuoteMutation.mutate()} isLoading={planningQuoteMutation.isPending} isDisabled={!hasPlanningRate}>
                    Quote scope
                  </Button>
                  <Button colorScheme="blue" onClick={() => planningPricingMutation.mutate()} isLoading={planningPricingMutation.isPending} isDisabled={!hasPlanningRate}>
                    Save as pricing row
                  </Button>
                  <Text fontSize="sm" color={hasPlanningRate ? "gray.600" : "red.500"}>
                    {hasPlanningRate ? `Quoting at $${effectivePlanningRate}/hr` : "A billing rate is required: set a rate override above or a billing rate on the client."}
                  </Text>
                </HStack>
                {planningQuote && (
                  <Box>
                    <Text fontSize="xs" color="gray.500" mb={1}>Quote (not saved)</Text>
                    <PlanningTableView table={planningQuote} />
                  </Box>
                )}
              </Stack>
            )}
          </CollapsibleSection>
          <CollapsibleSection
            title="Upwork Safe"
            isOpen={openGeneratorPanels.settingsUpwork ?? false}
            onToggle={() => toggleGeneratorPanel("settingsUpwork")}
            meta={upworkSafe ? "enabled" : "off"}
          >
            <Stack spacing={3}>
              <HStack justify="space-between" align="center">
                <Box>
                  <Text fontWeight="600">Upwork Safe</Text>
                  <Text color="gray.600">
                    Masks mailing addresses, emails, phone numbers, website links, and scheduling links in generated exports and previews.
                  </Text>
                </Box>
                <Switch isChecked={upworkSafe} onChange={(event) => setUpworkSafe(event.target.checked)} />
              </HStack>
              <Button colorScheme="blue" variant="outline" onClick={() => updateProposalSettingsMutation.mutate()} isLoading={updateProposalSettingsMutation.isPending}>
                Save Upwork Safe Setting
              </Button>
            </Stack>
          </CollapsibleSection>
          <CollapsibleSection
            title="Charts and at-a-glance page"
            isOpen={openGeneratorPanels.settingsCharts ?? false}
            onToggle={() => toggleGeneratorPanel("settingsCharts")}
            meta={includeCharts || includeGlance ? "on" : "off"}
          >
            <Stack spacing={3}>
              <Text color="gray.600">
                Every standard proposal gets up to five charts and a one-page Engagement at a Glance summary, computed from the pricing model.
              </Text>
              <HStack justify="space-between" align="center">
                <Text fontWeight="600">Include charts</Text>
                <Switch isChecked={includeCharts} onChange={(event) => setIncludeCharts(event.target.checked)} />
              </HStack>
              <HStack justify="space-between" align="center">
                <Text fontWeight="600">Include Engagement at a Glance</Text>
                <Switch isChecked={includeGlance} onChange={(event) => setIncludeGlance(event.target.checked)} />
              </HStack>
              <Button colorScheme="blue" variant="outline" onClick={() => updateProposalSettingsMutation.mutate()} isLoading={updateProposalSettingsMutation.isPending}>
                Save Charts Settings
              </Button>
            </Stack>
          </CollapsibleSection>
          <CollapsibleSection
            title="Scope Limitations"
            isOpen={openGeneratorPanels.settingsScope ?? false}
            onToggle={() => toggleGeneratorPanel("settingsScope")}
            meta={hideScopeLimitations ? "hidden" : "shown"}
          >
            <Stack spacing={3}>
              <HStack justify="space-between" align="center">
                <Box>
                  <Text fontWeight="600">Hide Scope Limitations section</Text>
                  <Text color="gray.600">
                    Omits the Scope Limitations section and its table-of-contents entry from generated
                    exports and previews. The draft still keeps its scope limitations, so turning this
                    back off restores the section without regenerating.
                  </Text>
                </Box>
                <Switch
                  isChecked={hideScopeLimitations}
                  onChange={(event) => setHideScopeLimitations(event.target.checked)}
                />
              </HStack>
              <Button colorScheme="blue" variant="outline" onClick={() => updateProposalSettingsMutation.mutate()} isLoading={updateProposalSettingsMutation.isPending}>
                Save Scope Limitations Setting
              </Button>
            </Stack>
          </CollapsibleSection>
          <CollapsibleSection
            title="Commercial Terms"
            isOpen={openGeneratorPanels.settingsCommercial ?? false}
            onToggle={() => toggleGeneratorPanel("settingsCommercial")}
            meta={proposal.data?.payment_terms?.type || "from constraints"}
          >
            {proposal.data && <CommercialTerms proposal={proposal.data} onSaved={refresh} />}
          </CollapsibleSection>
          <CollapsibleSection
            title="Quote Lines"
            isOpen={openGeneratorPanels.settingsQuote ?? false}
            onToggle={() => toggleGeneratorPanel("settingsQuote")}
            meta={proposal.data && proposal.data.proposal_template !== "default" ? "standard proposals only" : undefined}
          >
            {proposal.data && <QuotePanel proposal={proposal.data} />}
          </CollapsibleSection>
          <CollapsibleSection
            title="Contract Selector"
            isOpen={openGeneratorPanels.settingsContract ?? false}
            onToggle={() => toggleGeneratorPanel("settingsContract")}
            meta={msaFilename || "MSA-2026.md"}
          >
            <Stack spacing={3}>
              <FormControl>
                <FormLabel>MSA Collection</FormLabel>
                <select
                  className="select"
                  value={msaFilename}
                  onChange={(event) => updateMsaMutation.mutate(event.target.value)}
                  disabled={updateMsaMutation.isPending}
                >
                  {(msaTemplates.data ?? []).map((template: MSATemplate) => (
                    <option key={template.filename} value={template.filename}>
                      {template.label}{template.is_default ? " (Default)" : ""}
                    </option>
                  ))}
                </select>
              </FormControl>
              <HStack flexWrap="wrap">
                <Input
                  type="file"
                  accept=".md,.txt"
                  onChange={(event) => importMsaTemplate(event.currentTarget.files, createMsaMutation.mutate)}
                />
                <Button
                  colorScheme="red"
                  variant="outline"
                  isDisabled={!msaFilename || msaFilename === "MSA-2026.md"}
                  isLoading={deleteMsaMutation.isPending}
                  onClick={() => deleteMsaMutation.mutate(msaFilename)}
                >
                  Remove Selected MSA
                </Button>
              </HStack>
              <Text color="gray.600">
                The selected MSA is appended after the Executive Summary in Markdown, PDF, and DOCX exports.
              </Text>
            </Stack>
          </CollapsibleSection>
          <CollapsibleSection
            title="Client Branding"
            isOpen={openGeneratorPanels.settingsBranding ?? false}
            onToggle={() => toggleGeneratorPanel("settingsBranding")}
            meta={proposal.data?.client?.logo_path ? "logo uploaded" : "no logo"}
          >
            <Stack spacing={3}>
              <HStack spacing={3} flexWrap="wrap">
                <Input
                  type="file"
                  accept=".png,.jpg,.jpeg,.webp"
                  onChange={(event) => {
                    const file = event.currentTarget.files?.[0];
                    if (file && proposal.data?.client_id) uploadClientLogoMutation.mutate(file);
                    event.currentTarget.value = "";
                  }}
                />
                {proposal.data?.client?.logo_path && <Badge colorScheme="green">Logo uploaded</Badge>}
              </HStack>
              <Text color="gray.600">
                When present, the client logo is placed above the Hoyack logo on the proposal cover page.
              </Text>
            </Stack>
          </CollapsibleSection>
        </Stack>
      </Panel>
      <Box>
        <CollapsibleSection
          title="Model calls"
          isOpen={openGeneratorPanels.modelCalls ?? false}
          onToggle={() => toggleGeneratorPanel("modelCalls")}
          meta={modelCalls.data ? `${modelCalls.data.length} calls` : undefined}
        >
          {modelCalls.isLoading ? (
            <Text color="gray.600">Loading model calls...</Text>
          ) : modelCalls.isError ? (
            <Text color="red.600">{errorDetail(modelCalls.error)}</Text>
          ) : modelCalls.data?.length ? (
            <Box overflowX="auto">
              <Table size="sm">
                <Thead>
                  <Tr>
                    <Th>Caller</Th>
                    <Th>Profile</Th>
                    <Th>Model</Th>
                    <Th isNumeric>Tokens</Th>
                    <Th isNumeric>Latency</Th>
                    <Th>Outcome</Th>
                    <Th>Time</Th>
                  </Tr>
                </Thead>
                <Tbody>
                  {modelCalls.data.map((call) => (
                    <Tr key={call.id}>
                      <Td>{call.caller}</Td>
                      <Td>{call.profile}</Td>
                      <Td>{call.effective_model ?? call.requested_model}</Td>
                      <Td isNumeric>{call.total_tokens != null ? call.total_tokens.toLocaleString() : "unknown"}</Td>
                      <Td isNumeric>{(call.latency_ms / 1000).toFixed(1)} s</Td>
                      <Td title={call.error ?? undefined}><Badge colorScheme={call.outcome === "ok" ? "green" : "red"}>{call.outcome}</Badge></Td>
                      <Td>{new Date(call.started_at.endsWith("Z") || /[+-]\d\d:\d\d$/.test(call.started_at) ? call.started_at : `${call.started_at}Z`).toLocaleString()}</Td>
                    </Tr>
                  ))}
                </Tbody>
              </Table>
            </Box>
          ) : (
            <Text color="gray.500">No model calls recorded for this proposal.</Text>
          )}
        </CollapsibleSection>
      </Box>
      <Panel title="Proposal Record">
        <CollapsibleSection title="Raw Proposal JSON" isOpen={openGeneratorPanels.proposalRecord ?? false} onToggle={() => toggleGeneratorPanel("proposalRecord")} meta="debug">
          <pre className="json">{JSON.stringify(proposal.data, null, 2)}</pre>
        </CollapsibleSection>
      </Panel>
      <BlockedExportModal
        report={blockedExport?.report ?? null}
        onClose={() => setBlockedExport(null)}
        onForce={() => blockedExport && exportMutation.mutate({ format: blockedExport.format, force: true })}
        isForcing={exportMutation.isPending}
      />
      <CheckReportModal report={checkReport} onClose={() => setCheckReport(null)} />
    </Stack>
  );
}

function ProposalEditor({
  draft,
  proposalId,
  beforeRegenerate,
  onSaved,
}: {
  draft: Record<string, unknown>;
  proposalId: string;
  beforeRegenerate?: () => Promise<unknown>;
  onSaved: (run: AgentRun) => void;
}) {
  const toast = useToast();
  const queryClient = useQueryClient();
  const [sectionValues, setSectionValues] = useState<Record<string, string>>({});
  const [regenInstructions, setRegenInstructions] = useState<Record<string, string>>({});
  const [openSections, setOpenSections] = useState<Record<string, boolean>>({
    overview_objectives: false,
    issues_you_face: false,
    solutions_that_define_success: false,
    scope_limitations: false,
    pricing: true,
    executive_summary: false,
  });
  const enginePriced = useEnginePriced(proposalId);
  const estimatedRows = (value: string, minimum: number) => Math.max(minimum, Math.ceil(value.length / 95));
  const sections: Array<{ title: string; key: string; value: string; rows: number }> = [
    { title: "Overview & Objectives", key: "overview_objectives", value: stringDraftField(draft.overview_objectives), rows: 10 },
    { title: "Issues You Face", key: "issues_you_face", value: stringDraftField(draft.issues_you_face), rows: 10 },
    { title: "Solutions That Define Success", key: "solutions_that_define_success", value: stringDraftField(draft.solutions_that_define_success), rows: 14 },
    { title: "Scope Limitations (Phase 1)", key: "scope_limitations", value: scopeToText(draft.scope_limitations), rows: 10 },
    { title: "Pricing", key: "pricing", value: stringDraftField(draft.pricing), rows: 10 },
    { title: "Executive Summary", key: "executive_summary", value: stringDraftField(draft.executive_summary), rows: 10 },
  ];
  useEffect(() => {
    setSectionValues(Object.fromEntries(sections.map((section) => [section.key, section.value])));
  }, [draft]);
  const toggleSection = (key: string) => setOpenSections((current) => ({ ...current, [key]: !current[key] }));

  const saveMutation = useMutation({
    mutationFn: () => api.updateProposalDraft(proposalId, draftUpdateFromEditor(sectionValues)),
    onSuccess: (run) => {
      onSaved(run);
      queryClient.invalidateQueries({ queryKey: ["proposal-writer-run", proposalId] });
      toast({ status: "success", title: "Draft saved" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Save failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  const regenerateMutation = useMutation({
    mutationFn: async (sectionKey: string) => {
      await beforeRegenerate?.();
      return api.regenerateProposalSection(proposalId, {
        section_key: sectionKey,
        instruction: regenInstructions[sectionKey],
      });
    },
    onSuccess: (run) => {
      onSaved(run);
      queryClient.invalidateQueries({ queryKey: ["proposal-writer-run", proposalId] });
      toast({ status: "success", title: "Section regenerated" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Regeneration failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });

  return (
    <Box className="preview">
      <HStack justify="space-between" align="center" mb={3}>
        <Heading size="sm">Generated Output</Heading>
        <Button colorScheme="blue" onClick={() => saveMutation.mutate()} isLoading={saveMutation.isPending}>
          Save Edits
        </Button>
      </HStack>
      <Stack spacing={4}>
        {sections.map((section) => (
          <CollapsibleSection
            key={section.key}
            title={section.title}
            isOpen={openSections[section.key] ?? false}
            onToggle={() => toggleSection(section.key)}
            meta={`${(sectionValues[section.key] ?? section.value).length.toLocaleString()} chars`}
          >
            <HStack justify="flex-end" align="center" mb={2}>
              {section.key === "pricing" && enginePriced && <Text fontSize="sm" color="gray.600" mr="auto">{ENGINE_PRICING_NOTE}</Text>}
              <Button size="sm" variant="outline" onClick={() => regenerateMutation.mutate(section.key)} isLoading={regenerateMutation.isPending}
                isDisabled={section.key === "pricing" && enginePriced}>
                Regenerate Section
              </Button>
            </HStack>
            {section.key === "pricing" && !draft.planning_table && !enginePriced && (
              <PricingTableEditor
                markdown={sectionValues.pricing ?? section.value}
                onReplace={(nextMarkdown) => setSectionValues((current) => ({ ...current, pricing: nextMarkdown }))}
              />
            )}
            <Textarea
              className="editor-textarea"
              rows={estimatedRows(sectionValues[section.key] ?? section.value, section.rows)}
              value={sectionValues[section.key] ?? section.value}
              isReadOnly={section.key === "pricing" && enginePriced}
              onChange={(event) => setSectionValues((current) => ({ ...current, [section.key]: event.target.value }))}
            />
            <Input
              mt={2}
              value={regenInstructions[section.key] ?? ""}
              onChange={(event) => setRegenInstructions((current) => ({ ...current, [section.key]: event.target.value }))}
              placeholder="Optional regeneration instruction for this section"
            />
          </CollapsibleSection>
        ))}
        {Array.isArray(draft.exhibits) && draft.exhibits.length > 0 && (
          <CollapsibleSection
            title="Exhibits"
            isOpen={openSections.exhibits ?? false}
            onToggle={() => toggleSection("exhibits")}
            meta={`${(draft.exhibits as Exhibit[]).length} tables · read-only (edit via API/MCP)`}
          >
            <Stack spacing={4}>
              {(draft.exhibits as Exhibit[]).map((exhibit, index) => (
                <Box key={`${exhibit.title}-${index}`}>
                  <Text fontWeight="600">{`Exhibit ${String.fromCharCode(65 + index)} — ${exhibit.title}`}</Text>
                  {exhibit.intro ? <Text color="gray.600" mb={2}>{exhibit.intro}</Text> : null}
                  <Box overflowX="auto">
                    <table className="exhibit-table">
                      <thead>
                        <tr>{exhibit.columns.map((column, c) => <th key={c}>{column}</th>)}</tr>
                      </thead>
                      <tbody>
                        {exhibit.rows.map((row, r) => (
                          <tr key={r}>{row.map((cell, c) => <td key={c}>{cell}</td>)}</tr>
                        ))}
                      </tbody>
                    </table>
                  </Box>
                </Box>
              ))}
            </Stack>
          </CollapsibleSection>
        )}
      </Stack>
    </Box>
  );
}

function PdfPreviewLink({ proposalId, document }: { proposalId: string; document?: GeneratedDocument | null }) {
  if (!document) {
    return <Text color="gray.600">No PDF preview has been generated yet.</Text>;
  }
  return (
    <Box className="pdf-preview-link-box">
      <Text fontWeight="600">{document.filename}</Text>
      {document.superseded_by ? (
        <Badge>superseded</Badge>
      ) : (
        <Button as="a" {...fileLink(api.downloadUrl(proposalId, document.id))} target="_blank" rel="noreferrer" colorScheme="blue">
          Open PDF Preview
        </Button>
      )}
    </Box>
  );
}

type PricingRow = {
  milestone: string;
  scope: string;
  hours: string;
  estimate: string;
  notes: string;
};

function PricingTableEditor({ markdown, onReplace }: { markdown: string; onReplace: (markdown: string) => void }) {
  const [rows, setRows] = useState<PricingRow[]>([]);
  useEffect(() => {
    setRows(parsePricingRows(markdown));
  }, [markdown]);

  const updateRow = (index: number, key: keyof PricingRow, value: string) => {
    setRows((current) => current.map((row, rowIndex) => (rowIndex === index ? { ...row, [key]: value } : row)));
  };
  const replaceTable = () => onReplace(replacePricingTable(markdown, rows));

  return (
    <Box borderWidth="1px" borderColor="gray.200" borderRadius="8px" p={3} mb={3}>
      <HStack justify="space-between" mb={3}>
        <Text fontWeight="600">Pricing Table</Text>
        <HStack>
          <Button size="sm" variant="outline" onClick={() => setRows((current) => [...current, { milestone: "", scope: "", hours: "", estimate: "", notes: "" }])}>
            Add Row
          </Button>
          <Button size="sm" colorScheme="blue" onClick={replaceTable}>
            Replace Pricing Table
          </Button>
        </HStack>
      </HStack>
      <Stack spacing={3}>
        {rows.map((row, index) => (
          <Grid key={index} templateColumns={{ base: "1fr", xl: "1fr 2fr 90px 120px 1.5fr 80px" }} gap={2}>
            <Input placeholder="Milestone" value={row.milestone} onChange={(event) => updateRow(index, "milestone", event.target.value)} />
            <Input placeholder="Scope" value={row.scope} onChange={(event) => updateRow(index, "scope", event.target.value)} />
            <Input placeholder="Hours" value={row.hours} onChange={(event) => updateRow(index, "hours", event.target.value)} />
            <Input placeholder="Estimate" value={row.estimate} onChange={(event) => updateRow(index, "estimate", event.target.value)} />
            <Input placeholder="Notes" value={row.notes} onChange={(event) => updateRow(index, "notes", event.target.value)} />
            <Button size="sm" colorScheme="red" variant="outline" onClick={() => setRows((current) => current.filter((_, rowIndex) => rowIndex !== index))}>
              Remove
            </Button>
          </Grid>
        ))}
        {!rows.length && <Text color="gray.600">No pricing table detected. Add rows, then replace the pricing table.</Text>}
      </Stack>
    </Box>
  );
}

function round2(value: number): number {
  return Math.round(value * 100) / 100;
}

// Mirrors item_caption in backend/app/services/pricing/planning.py so the workspace
// table reads the same as the client document.
function planningItemCaption(item: PlanningLineItem, scope: PlanningScopeInputs): string {
  const qty = item.quantity;
  const plural = (count: number, one: string, many: string) => `${count} ${count === 1 ? one : many}`;
  if (item.key === "ux_views" || item.key === "prototype") return `${item.label} (${plural(qty, "view", "views")})`;
  if (item.key === "backend_spec" && qty) return `${item.label} (${plural(qty, "integration", "integrations")})`;
  if (item.key === "research") return `${item.label} (${plural(qty, "item", "items")})`;
  if (item.key === "inventory" || item.key === "audit_findings") return `${item.label} (${plural(qty, "repo/location", "repos/locations")})`;
  if (item.key === "inventory_loc") return `${item.label} (~${round2(qty * 100)}k lines)`;
  if (item.key === "frd") return `${item.label} (${scope.functional_areas} functional area${scope.functional_areas === 1 ? "" : "s"})`;
  return item.label;
}

function PlanningTableView({ table }: { table: PlanningPricingTable }) {
  const groups = Object.keys(PLANNING_GROUP_LABELS)
    .map((group) => ({ group, items: table.line_items.filter((item) => item.included && item.group === group) }))
    .filter((entry) => entry.items.length > 0);
  const itemized = groups.reduce((sum, entry) => sum + entry.items.reduce((inner, item) => inner + item.hours, 0), 0);
  const reviewHours = round2(table.billed_hours - itemized);
  const usd = (value: number) => `$${value.toLocaleString(undefined, { minimumFractionDigits: Number.isInteger(value) ? 0 : 2, maximumFractionDigits: 2 })}`;
  return (
    <Box borderWidth="1px" borderRadius="md" p={4}>
      <HStack justify="space-between" mb={3} flexWrap="wrap">
        <Heading size="sm">Planning engagement · {table.engagement_kind} {table.tier}</Heading>
        <HStack spacing={2}>
          <Badge colorScheme="blue">{table.billed_hours} billed hours</Badge>
          <Badge colorScheme="green">{usd(table.fixed_fee)} fixed fee</Badge>
          <Badge>{table.timeline_weeks} week{table.timeline_weeks === 1 ? "" : "s"}</Badge>
          {table.audit_flags.map((flag) => (
            <Badge key={flag} colorScheme="orange">{flag}</Badge>
          ))}
        </HStack>
      </HStack>
      <Table size="sm">
        <Thead>
          <Tr><Th>Deliverable group</Th><Th>Deliverables</Th><Th isNumeric>Hours</Th></Tr>
        </Thead>
        <Tbody>
          {groups.map((entry) => {
            const hours = round2(entry.items.reduce((sum, item) => sum + item.hours, 0));
            return (
              <Tr key={entry.group}>
                <Td fontWeight="600">{PLANNING_GROUP_LABELS[entry.group]}</Td>
                <Td>{entry.items.map((item) => planningItemCaption(item, table.scope)).join("; ")}</Td>
                <Td isNumeric>{hours}</Td>
              </Tr>
            );
          })}
          <Tr>
            <Td fontWeight="600">Review and iteration</Td>
            <Td>{table.review_scope || table.rounding_note}</Td>
            <Td isNumeric>{reviewHours}</Td>
          </Tr>
        </Tbody>
      </Table>
      <Text mt={3} fontSize="sm">
        {usd(table.billing_rate)}/hr · {table.sprints} sprint{table.sprints === 1 ? "" : "s"} · efficiency factor {table.efficiency_factor} · catalog {table.catalog_version}
      </Text>
      <Text mt={2} fontSize="sm" color="gray.700">{table.implementation_pricing_note}</Text>
    </Box>
  );
}

function LlmStatusChip({ status, error }: { status?: LlmStatus; error?: string }) {
  if (error) return <Badge colorScheme="red" title={error} textTransform="none" data-testid="llm-status-chip">Gateway status unavailable</Badge>;
  if (!status) return <Badge colorScheme="gray">Gateway checking...</Badge>;
  const view = llmStatusView(status);
  return (
    <Badge colorScheme={view.bad ? "red" : "green"} title={view.tip} textTransform="none" whiteSpace="normal" data-testid="llm-status-chip">
      {view.text}
    </Badge>
  );
}

function CollapsibleSection({
  title,
  meta,
  isOpen,
  onToggle,
  children,
}: {
  title: string;
  meta?: string;
  isOpen: boolean;
  onToggle: () => void;
  children: React.ReactNode;
}) {
  return (
    <Box className="collapsible-section">
      <Button className="collapsible-trigger" variant="ghost" onClick={onToggle}>
        <HStack justify="space-between" width="100%">
          <HStack>
            <Text className="collapse-icon">{isOpen ? "v" : ">"}</Text>
            <Text fontWeight="700">{title}</Text>
          </HStack>
          {meta && <Text color="gray.500" fontSize="sm">{meta}</Text>}
        </HStack>
      </Button>
      {isOpen && <Box className="collapsible-body">{children}</Box>}
    </Box>
  );
}

function stringDraftField(value: unknown): string {
  return typeof value === "string" ? value : String(value ?? "");
}

function scopeToText(value: unknown): string {
  if (Array.isArray(value)) return value.map((item) => `- ${item}`).join("\n");
  return stringDraftField(value);
}

function draftUpdateFromEditor(values: Record<string, string>) {
  return {
    overview_objectives: values.overview_objectives ?? "",
    issues_you_face: values.issues_you_face ?? "",
    solutions_that_define_success: values.solutions_that_define_success ?? "",
    scope_limitations: textToScope(values.scope_limitations ?? ""),
    pricing: values.pricing ?? "",
    executive_summary: values.executive_summary ?? "",
  };
}

function textToScope(value: string): string[] {
  return value
    .split("\n")
    .map((line) => line.trim().replace(/^[-*]\s+/, ""))
    .filter(Boolean);
}

function parsePricingRows(markdown: string): PricingRow[] {
  const lines = markdown.split("\n");
  const start = lines.findIndex((line) => /^\|\s*Milestone\s*\|\s*Scope\s*\|\s*Hours\s*\|\s*Estimate\s*\|\s*Notes\s*\|/i.test(line.trim()));
  if (start < 0 || start + 2 >= lines.length) return [];
  const rows: PricingRow[] = [];
  for (let index = start + 2; index < lines.length; index += 1) {
    const line = lines[index].trim();
    if (!line.startsWith("|")) break;
    const cells = splitMarkdownRow(line);
    if (cells.length < 5) break;
    rows.push({
      milestone: cells[0],
      scope: cells[1],
      hours: cells[2],
      estimate: cells[3],
      notes: cells[4],
    });
  }
  return rows;
}

function replacePricingTable(markdown: string, rows: PricingRow[]): string {
  const lines = markdown.split("\n");
  const table = [
    "| Milestone | Scope | Hours | Estimate | Notes |",
    "| --- | --- | ---: | ---: | --- |",
    ...rows.map((row) => `| ${tableCell(row.milestone)} | ${tableCell(row.scope)} | ${tableCell(row.hours)} | ${tableCell(row.estimate)} | ${tableCell(row.notes)} |`),
  ];
  const start = lines.findIndex((line) => /^\|\s*Milestone\s*\|\s*Scope\s*\|\s*Hours\s*\|\s*Estimate\s*\|\s*Notes\s*\|/i.test(line.trim()));
  if (start < 0) return [table.join("\n"), markdown.trim()].filter(Boolean).join("\n\n");
  let end = start + 1;
  while (end < lines.length && lines[end].trim().startsWith("|")) end += 1;
  return [...lines.slice(0, start), ...table, ...lines.slice(end)].join("\n").replace(/\n{3,}/g, "\n\n").trim();
}

function splitMarkdownRow(line: string): string[] {
  return line
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split(/(?<!\\)\|/)
    .map((cell) => cell.replace(/\\\|/g, "|").trim());
}

function tableCell(value: string): string {
  return value.replace(/\n/g, " ").replace(/\|/g, "\\|").trim();
}

function latestGeneratedDocument(documents: Array<Record<string, unknown>> | undefined, format: string): GeneratedDocument | null {
  const matches = (documents ?? [])
    .filter((document) => document.format === format && !document.superseded_by)
    .sort((left, right) => String(right.created_at ?? "").localeCompare(String(left.created_at ?? "")));
  return (matches[0] as GeneratedDocument | undefined) ?? null;
}

function parseJsonArray(value: string | undefined): string[] {
  if (!value) return [];
  try {
    const parsed = JSON.parse(value);
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch {
    return [];
  }
}

function formatJsonText(value: string): string {
  try {
    return JSON.stringify(JSON.parse(value || "{}"), null, 2);
  } catch {
    return value || "{}";
  }
}

function normalizeJsonText(value: string): string {
  return JSON.stringify(JSON.parse(value || "{}"), null, 2);
}

function findQaAnswer(records: Array<Record<string, unknown>> | undefined, key: string): string {
  const record = records?.find((item) => item.question_key === key);
  return typeof record?.answer === "string" ? record.answer : "";
}

function parseDraft(outputJson: string | undefined): Record<string, unknown> | null {
  if (!outputJson) return null;
  try {
    const parsed = JSON.parse(outputJson) as Record<string, unknown>;
    // A running or failed run stores "{}" — treat that as no draft.
    return Object.keys(parsed).length ? parsed : null;
  } catch {
    return null;
  }
}

function formatSmartformInput(records: Array<Record<string, unknown>> | undefined): string {
  const usable = (records ?? []).filter((record) => record.question_key !== "meeting_notes" && typeof record.answer === "string");
  if (!usable.length) return "";
  return usable
    .map((record) => {
      const question = typeof record.question === "string" ? record.question : String(record.question_key ?? "Question");
      return `Q: ${question}\nA: ${record.answer}`;
    })
    .join("\n\n");
}

function combineBlocks(blocks: Array<[string, string]>): string {
  return blocks
    .map(([label, value]) => [label, value.trim()] as const)
    .filter(([, value]) => value.length > 0)
    .map(([label, value]) => `## ${label}\n\n${value}`)
    .join("\n\n---\n\n");
}

async function importFiles(files: FileList | null, setter: React.Dispatch<React.SetStateAction<string>>) {
  if (!files?.length) return;
  const failures: string[] = [];
  const imported = await Promise.all(
    Array.from(files).map(async (file) => {
      try {
        const text = await readImportFileText(file);
        return `## Imported: ${file.name}\n\n${text}`;
      } catch (error) {
        failures.push(`${file.name}: ${error instanceof Error ? error.message : "import failed"}`);
        return "";
      }
    }),
  );
  setter((current) => [current.trim(), ...imported].filter(Boolean).join("\n\n---\n\n"));
  if (failures.length) {
    window.alert(`Some files could not be imported:\n${failures.join("\n")}`);
  }
}

async function readImportFileText(file: File): Promise<string> {
  if (/\.docx$/i.test(file.name)) {
    const result = await api.extractImportText(file);
    return result.text;
  }
  // Strip NUL bytes so an unexpected binary file cannot poison the input text.
  return (await file.text()).replace(/\u0000/g, "");
}

async function importMsaTemplate(files: FileList | null, save: (body: { filename: string; content: string }) => void) {
  const file = files?.[0];
  if (!file) return;
  save({ filename: file.name, content: await file.text() });
}

function EmptyState() {
  return (
    <Panel title="Workspace">
      <Text color="gray.600">Create or select a proposal to start the discovery workflow.</Text>
    </Panel>
  );
}

const LAYOUT_COLORS: Record<LayoutStatus["state"], string> = { ready: "green", running: "orange", stale: "orange", failed: "red", absent: "gray" };

function LayoutStatusLine({ status }: { status: LayoutStatus }) {
  const { counts } = status;
  const declined = status.declined.map((item) => `${item.item} - ${item.reason}`).join("\n");
  return (
    <Text fontSize="sm" mt={3}>
      layout kit <Badge colorScheme={LAYOUT_COLORS[status.state]}>{status.state}</Badge>
      {status.prepared_at && ` prepared ${status.prepared_at}`}
      {` ${counts.candidates} charts · ${counts.tightened} tightened · ${counts.fillers} fillers · ${counts.pull_lines} pull lines`}
      {status.declined.length > 0 && <span title={declined}>{` · ${status.declined.length} declined`}</span>}
      {status.error && <Text as="span" color="red.600">{` · ${status.error}`}</Text>}
    </Text>
  );
}

function Panel({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <Box className="panel">
      <Heading as="h2" size="sm" className="panel-title">{title}</Heading>
      {children}
    </Box>
  );
}

registerServiceWorker();

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);

function CompanyProfileView() {
  const toast = useToast();
  const queryClient = useQueryClient();
  const profile = useQuery({ queryKey: ["company-profile"], queryFn: api.companyProfile });
  const [policies, setPolicies] = useState("");
  const [library, setLibrary] = useState("");
  const [support, setSupport] = useState("");
  const [preparedBy, setPreparedBy] = useState("");
  const checks = useQuery({ queryKey: ["export-checks"], queryFn: api.exportChecks });
  const [severities, setSeverities] = useState<Record<string, CheckSeverity>>({});
  useEffect(() => {
    if (!profile.data) return;
    setPolicies(profile.data.policies.join("\n"));
    setLibrary(JSON.stringify(profile.data.past_performance, null, 2));
    setSupport(profile.data.default_support_annual_percent == null ? "" : String(profile.data.default_support_annual_percent));
    setPreparedBy(profile.data.prepared_by);
    setSeverities(profile.data.check_severities ?? {});
  }, [profile.data]);
  const save = useMutation({
    mutationFn: () => {
      // Spread the stored profile first so fields this form does not edit (internal pricing settings) survive a save.
      const body: CompanyProfile = {
        ...profile.data,
        policies: policies.split("\n").map((line) => line.trim()).filter(Boolean),
        past_performance: JSON.parse(library),
        // PUT is a full replace: an omitted prepared_by would reset to the default.
        prepared_by: preparedBy.trim(),
        default_support_annual_percent: support === "" ? null : Number(support),
        default_payment_terms: profile.data?.default_payment_terms ?? null,
        check_severities: Object.fromEntries(
          Object.entries(severities).filter(([id, value]) => value !== checks.data?.find((check) => check.id === id)?.default),
        ),
      };
      return api.updateCompanyProfile(body);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["company-profile"] });
      // The company profile feeds every engine offer's stale check.
      queryClient.invalidateQueries({ queryKey: ["engine-offer"] });
      queryClient.invalidateQueries({ queryKey: ["engine-runs"] });
      toast({ status: "success", title: "Company profile saved" });
    },
    onError: (error) => toast({ status: "error", title: "Save failed", description: error instanceof Error ? error.message : "Unknown error" }),
  });
  return (
    <Panel title="Company Profile">
      <Stack spacing={4}>
        <Text color="gray.600">Policies the writer always follows, the past performance library it picks relevant experience from, and defaults for new proposals.</Text>
        <FormControl isRequired>
          <FormLabel>Prepared by</FormLabel>
          <Input maxLength={120} value={preparedBy} onChange={(event) => setPreparedBy(event.target.value)} />
          <FormHelperText>Your own name. Every proposal prints it as "Prepared by" on the cover and as the author in the version history.</FormHelperText>
        </FormControl>
        <FormControl>
          <FormLabel>Policies (one per line)</FormLabel>
          <Textarea rows={8} value={policies} onChange={(event) => setPolicies(event.target.value)} />
        </FormControl>
        <FormControl>
          <FormLabel>Past performance library (JSON; entries are anonymous unless may_name_client is true)</FormLabel>
          <Textarea rows={18} fontFamily="mono" fontSize="sm" value={library} onChange={(event) => setLibrary(event.target.value)} />
        </FormControl>
        <FormControl>
          <FormLabel>Default ongoing support (% per year)</FormLabel>
          <Input type="number" min={0} max={100} value={support} onChange={(event) => setSupport(event.target.value)} />
        </FormControl>
        <FormControl>
          <FormLabel>Export checks</FormLabel>
          <Stack spacing={2}>
            {(checks.data ?? []).map((check: ExportCheckInfo) => (
              <HStack key={check.id} justify="space-between" align="start">
                <Box>
                  <Text fontWeight="600" fontSize="sm">{check.id}</Text>
                  <Text fontSize="sm" color="gray.600">{check.description}</Text>
                </Box>
                <select
                  className="select"
                  value={severities[check.id] ?? check.default}
                  onChange={(event) => setSeverities({ ...severities, [check.id]: event.target.value as CheckSeverity })}
                >
                  <option value="block">block</option>
                  <option value="warn">warn</option>
                  <option value="off">off</option>
                </select>
              </HStack>
            ))}
          </Stack>
        </FormControl>
        <Button colorScheme="blue" onClick={() => save.mutate()} isLoading={save.isPending} isDisabled={!profile.data || !preparedBy.trim()}>Save Company Profile</Button>
      </Stack>
    </Panel>
  );
}
