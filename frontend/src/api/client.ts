import type { BidContext, GovUpdate } from "../GovProposal";
const API_BASE = import.meta.env.VITE_API_BASE ?? "/api/v1";
const REQUEST_TIMEOUT_MS = 600_000;

export async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(`${API_BASE}${path}`, {
      headers: {
        "Content-Type": "application/json",
        ...(options.headers ?? {}),
      },
      ...options,
      signal: controller.signal,
    });
    if (!response.ok) {
      const detail = await response.text();
      throw new Error(detail || response.statusText);
    }
    return response.json() as Promise<T>;
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw new Error("Request timed out. The model provider did not return within 10 minutes.");
    }
    throw error;
  } finally {
    window.clearTimeout(timeout);
  }
}

async function uploadRequest<T>(path: string, body: FormData): Promise<T> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      body,
      signal: controller.signal,
    });
    if (!response.ok) {
      const detail = await response.text();
      throw new Error(detail || response.statusText);
    }
    return response.json() as Promise<T>;
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw new Error("Request timed out. The server did not return within 10 minutes.");
    }
    throw error;
  } finally {
    window.clearTimeout(timeout);
  }
}

export type Client = {
  id: string;
  company_name: string;
  contact_name?: string | null;
  contact_email?: string | null;
  contact_title?: string | null;
  address?: string | null;
  industry?: string | null;
  website?: string | null;
  location?: string | null;
  known_context?: string | null;
  logo_path?: string | null;
  billing_rate: number;
};

export type Proposal = {
  id: string;
  client_id: string;
  title: string;
  project_name?: string;
  status: string;
  version: string;
  prepared_by: string;
  input_mode: string;
  notes?: string;
  proposal_template: "default" | "gov";
  bid_context: BidContext;
  gov_attach_msa: boolean;
  msa_template: string;
  campaign_ids_json: string;
  pricing_method: string;
  billing_rate_override?: number | null;
  upwork_safe: boolean;
  hide_scope_limitations: boolean;
};

export type ProposalDetail = Proposal & {
  client?: Client | null;
  qa_records: Array<Record<string, unknown>>;
  cross_examination?: Record<string, unknown>;
  pain_chain_analysis?: Record<string, unknown>;
  pricing: Array<Record<string, unknown>>;
  documents: Array<Record<string, unknown>>;
  campaigns: Campaign[];
};

export type Campaign = {
  id: string;
  name: string;
  description?: string | null;
  philosophy?: string | null;
  tools_json: string;
  workflow_schema_json: string;
  pricing_schema_json: string;
  voice_and_tone?: string | null;
  win_themes_json: string;
  target_client_profile?: string | null;
  default_deliverables_json: string;
  default_exclusions_json: string;
  default_pricing_table_json: string;
  default_pricing_method: string;
  default_billing_rate: number;
  is_active: boolean;
};

export type PricingTableRow = {
  milestone: string;
  scope: string;
  hours: number | string;
  estimate: number | string;
  notes: string;
};

export type PlanningScopeInputs = {
  engagement_kind: "greenfield" | "brownfield" | "audit";
  tier?: "poc" | "sprint" | "program" | null;
  functional_areas: number;
  has_ux: boolean;
  ux_views: number;
  prototype: boolean;
  external_integrations: number;
  research_items: number;
  compliance_or_nfr: boolean;
  repos_or_locations: number;
  approx_loc_k: number;
  client_hard_specs: boolean;
  rationale: string;
};

export type PlanningLineItem = {
  key: string;
  label: string;
  group: string;
  quantity: number;
  unit: string;
  fixed_hours: number;
  unit_hours: number;
  hours: number;
  included: boolean;
  basis: string;
};

export type PlanningPricingTable = {
  engagement_kind: string;
  tier: string;
  tier_source: string;
  billing_rate: number;
  scope: PlanningScopeInputs;
  line_items: PlanningLineItem[];
  subtotal_hours: number;
  review_iteration_pct: number;
  review_iteration_hours: number;
  raw_hours: number;
  billed_hours: number;
  fixed_fee: number;
  sprints: number;
  timeline_weeks: number;
  efficiency_factor: number;
  rounding_note: string;
  review_scope: string;
  catalog_version: string;
  implementation_pricing_note: string;
  audit_flags: string[];
};

export type GeneratedDocument = {
  id: string;
  proposal_id: string;
  document_type: string;
  format: string;
  storage_key: string;
  filename: string;
  version: string;
  created_at: string;
  created_by: string;
};

export type AgentRun = {
  id: string;
  proposal_id: string;
  agent_name: string;
  input_json: string;
  output_json: string;
  model_used: string;
  status: string;
  error_message?: string | null;
  created_at: string;
};

export type ProposalDraftUpdate = {
  overview_objectives?: string;
  issues_you_face?: string;
  solutions_that_define_success?: string;
  scope_limitations?: string[];
  pricing?: string;
  executive_summary?: string;
};

export type MSATemplate = {
  filename: string;
  label: string;
  is_default: boolean;
};

export type AgentConfig = {
  id: string;
  name: string;
  agent_key: string;
  description?: string | null;
  settings_json: string;
  is_active: boolean;
};

export type DashboardBucket = {
  label: string;
  value: number;
  count: number;
};

export type DashboardRecentProposal = {
  id: string;
  title: string;
  client: string;
  status: string;
  pricing_method: string;
  value: number;
  updated_at: string;
  campaign_ids: string[];
};

export type DashboardSummary = {
  totals: {
    pipeline_value: number;
    proposal_count: number;
    priced_proposal_count: number;
    client_count: number;
    generated_document_count: number;
    generated_proposal_count: number;
    average_priced_value: number;
  };
  pipeline: DashboardBucket[];
  pricing_methods: DashboardBucket[];
  top_clients: Array<{ client_id: string; client: string; value: number; count: number }>;
  recent_proposals: DashboardRecentProposal[];
};

export const api = {
  dashboard: () => request<DashboardSummary>("/dashboard/summary"),
  clients: () => request<Client[]>("/clients"),
  createClient: (body: Partial<Client> & { company_name: string }) =>
    request<Client>("/clients", { method: "POST", body: JSON.stringify(body) }),
  updateClient: (id: string, body: Partial<Client>) =>
    request<Client>(`/clients/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  campaigns: () => request<Campaign[]>("/campaigns"),
  campaign: (id: string) => request<Campaign>(`/campaigns/${id}`),
  createCampaign: (body: Partial<Campaign> & { name: string }) =>
    request<Campaign>("/campaigns", { method: "POST", body: JSON.stringify(body) }),
  updateCampaign: (id: string, body: Partial<Campaign>) =>
    request<Campaign>(`/campaigns/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteCampaign: (id: string) =>
    request<Record<string, unknown>>(`/campaigns/${id}`, { method: "DELETE" }),
  agentConfigs: () => request<AgentConfig[]>("/agent-configs"),
  createAgentConfig: (body: Partial<AgentConfig> & { name: string; agent_key: string }) =>
    request<AgentConfig>("/agent-configs", { method: "POST", body: JSON.stringify(body) }),
  updateAgentConfig: (id: string, body: Partial<AgentConfig>) =>
    request<AgentConfig>(`/agent-configs/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  uploadClientLogo: (clientId: string, logo: File) => {
    const body = new FormData();
    body.append("logo", logo);
    return uploadRequest<Client>(`/clients/${clientId}/logo`, body);
  },
  extractImportText: (file: File) => {
    const body = new FormData();
    body.append("file", file);
    return uploadRequest<{ filename: string; text: string }>("/imports/extract-text", body);
  },
  proposals: () => request<Proposal[]>("/proposals"),
  createProposal: (body: { client_id: string; title: string; proposal_template?: "default" | "gov"; project_name?: string; campaign_ids_json?: string; pricing_method?: string; billing_rate_override?: number | null }) =>
    request<Proposal>("/proposals", { method: "POST", body: JSON.stringify(body) }),
  proposal: (id: string) => request<ProposalDetail>(`/proposals/${id}`),
  updateProposal: (id: string, body: Partial<Pick<Proposal, "proposal_template" | "bid_context" | "gov_attach_msa" | "title" | "project_name" | "status" | "version" | "input_mode" | "notes" | "msa_template" | "campaign_ids_json" | "pricing_method" | "billing_rate_override" | "upwork_safe" | "hide_scope_limitations">>) =>
    request<Proposal>(`/proposals/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteProposal: (id: string) => request<Record<string, unknown>>(`/proposals/${id}`, { method: "DELETE" }),
  msaTemplates: () => request<MSATemplate[]>("/msa-templates"),
  msaTemplate: (filename: string) =>
    request<{ filename: string; content: string }>(`/msa-templates/${encodeURIComponent(filename)}`),
  createMsaTemplate: (body: { filename: string; content: string }) =>
    request<MSATemplate>("/msa-templates", { method: "POST", body: JSON.stringify(body) }),
  updateMsaTemplate: (body: { filename: string; content: string }) =>
    request<MSATemplate>("/msa-templates", { method: "POST", body: JSON.stringify(body) }),
  renameMsaTemplate: (filename: string, newFilename: string) =>
    request<MSATemplate>(`/msa-templates/${encodeURIComponent(filename)}/rename`, {
      method: "POST",
      body: JSON.stringify({ new_filename: newFilename }),
    }),
  previewMsaTemplate: (filename: string, clientId?: string) =>
    request<{ filename: string; client: string | null; is_sample: boolean; content: string }>(
      `/msa-templates/${encodeURIComponent(filename)}/preview${clientId ? `?client_id=${encodeURIComponent(clientId)}` : ""}`,
    ),
  deleteMsaTemplate: (filename: string) =>
    request<Record<string, unknown>>(`/msa-templates/${encodeURIComponent(filename)}`, { method: "DELETE" }),
  interviewStatus: (id: string) => request<Record<string, unknown>>(`/proposals/${id}/interview/status`),
  startInterview: (id: string) => request<Record<string, unknown>>(`/proposals/${id}/interview/start`, { method: "POST" }),
  answerInterview: (id: string, answer: string) =>
    request<Record<string, unknown>>(`/proposals/${id}/interview/answer`, { method: "POST", body: JSON.stringify({ answer }) }),
  crossExamine: (id: string) => request<Record<string, unknown>>(`/proposals/${id}/agents/cross-examine`, { method: "POST" }),
  painChain: (id: string) => request<Record<string, unknown>>(`/proposals/${id}/agents/pain-chain`, { method: "POST" }),
  writeFromInput: (
    id: string,
    body: {
      input_text: string;
      adversarial_constraints?: string;
      force_llm?: boolean;
      allow_research_plan?: boolean;
      llm_provider?: string;
      llm_model?: string;
      reasoning_effort?: string;
      thinking_mode?: string;
      thinking_budget_tokens?: number | null;
      research_mode?: string;
      pricing_method?: string;
      billing_rate_override?: number | null;
      engagement_kind?: string | null;
      planning_tier?: string | null;
      planning_scope_override?: PlanningScopeInputs | null;
    },
  ) =>
    request<AgentRun>(`/proposals/${id}/agents/write-from-input`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  latestProposalWriterRun: (id: string) => request<AgentRun>(`/proposals/${id}/agents/runs/latest/proposal-writer`),
  proposalRuns: (id: string) => request<AgentRun[]>(`/proposals/${id}/agents/runs`),
  updateProposalDraft: (id: string, body: ProposalDraftUpdate | GovUpdate) =>
    request<AgentRun>(`/proposals/${id}/agents/draft`, { method: "PATCH", body: JSON.stringify(body) }),
  regenerateProposalSection: (id: string, body: { section_key: string; instruction?: string }) =>
    request<AgentRun>(`/proposals/${id}/agents/draft/regenerate-section`, { method: "POST", body: JSON.stringify(body) }),
  tAndM: (id: string, sprint_blocks = 1, hourlyRate = 125) =>
    request<Record<string, unknown>>(`/proposals/${id}/pricing/t-and-m`, {
      method: "POST",
      body: JSON.stringify({ sprint_blocks, hourly_rate: hourlyRate, deposit_percentage: 0.25 }),
    }),
  planningCatalog: () => request<Record<string, unknown>>("/pricing/planning/catalog"),
  planningQuote: (scope: PlanningScopeInputs, billing_rate: number) =>
    request<PlanningPricingTable>("/pricing/planning/quote", { method: "POST", body: JSON.stringify({ scope, billing_rate }) }),
  planningPricing: (proposalId: string, scope: PlanningScopeInputs, billing_rate?: number | null) =>
    request<Record<string, unknown>>(`/proposals/${proposalId}/pricing/planning`, {
      method: "POST",
      body: JSON.stringify({ scope, billing_rate: billing_rate ?? null }),
    }),
  markdown: (id: string) => request<GeneratedDocument>(`/proposals/${id}/documents/markdown`, { method: "POST" }),
  pdf: (id: string) => request<GeneratedDocument>(`/proposals/${id}/documents/pdf`, { method: "POST" }),
  docx: (id: string) => request<GeneratedDocument>(`/proposals/${id}/documents/docx`, { method: "POST" }),
  previewUrl: (proposalId: string, revision = "") =>
    `${API_BASE}/proposals/${proposalId}/documents/preview${revision ? `?revision=${encodeURIComponent(revision)}` : ""}`,
  downloadUrl: (proposalId: string, documentId: string) => `${API_BASE}/proposals/${proposalId}/documents/${documentId}`,
};
