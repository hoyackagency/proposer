import type { BidContext, GovUpdate } from "../GovProposal";
import { authHeaders, UNAUTHORIZED_EVENT } from "../auth/supabase";
import type { Billing, ItemKind } from "../quoteFormat";
const API_BASE = import.meta.env.VITE_API_BASE ?? "/api/v1";
const REQUEST_TIMEOUT_MS = 600_000;
// A write is up to three sequential Hermes calls at the writer profile's reasoning level.
export const WRITE_TIMEOUT_MS = 1_200_000;

/** A non-2xx API response; `message` stays the raw body text so errorDetail() keeps working. */
export class HttpError extends Error {
  constructor(public status: number, message: string) {
    super(message);
    this.name = "HttpError";
  }
}

export async function request<T>(path: string, options: RequestInit = {}, timeoutMs = REQUEST_TIMEOUT_MS): Promise<T> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const credentials = await authHeaders();
    const response = await fetch(`${API_BASE}${path}`, {
      ...options,
      headers: {
        "Content-Type": "application/json",
        ...credentials,
        ...(options.headers ?? {}),
      },
      signal: controller.signal,
    });
    if (!response.ok) {
      const detail = await response.text();
      if (response.status === 401 && credentials.Authorization) window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
      if (response.status === 422) {
        let parsed: { check_report?: CheckReport } | null = null;
        try {
          parsed = JSON.parse(detail);
        } catch {
          parsed = null;
        }
        if (parsed?.check_report) throw new ExportBlockedError(parsed.check_report);
      }
      throw new HttpError(response.status, detail || response.statusText);
    }
    if (response.status === 204) return undefined as T;
    return response.json() as Promise<T>;
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") {
      throw new Error(
        `Request timed out after ${Math.round(timeoutMs / 60_000)} minutes. The server keeps working on it; refresh the page to see the result.`,
      );
    }
    throw error;
  } finally {
    window.clearTimeout(timeout);
  }
}

async function requestText(path: string): Promise<string> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(`${API_BASE}${path}`, { headers: await authHeaders(), signal: controller.signal });
    if (!response.ok) {
      const detail = await response.text();
      throw new HttpError(response.status, detail || response.statusText);
    }
    return response.text();
  } finally {
    window.clearTimeout(timeout);
  }
}

/** Readable message from a failed request: FastAPI returns {"detail": ...} bodies. */
export function errorDetail(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error ?? "");
  try {
    const parsed = JSON.parse(message) as { detail?: unknown };
    if (typeof parsed?.detail === "string") return parsed.detail;
    if (parsed?.detail !== undefined) return JSON.stringify(parsed.detail);
  } catch {
    // not a JSON body
  }
  return message || "Unknown error";
}

/** Absolute URL for a backend-relative visual image path (state preview_url / print_url). */
export function visualImageUrl(path: string): string {
  return `${API_BASE}${path}`;
}

/** GET /session: who the API takes this caller for. `auth` is "off" when the API asks for no sign-in. */
export type SessionInfo = {
  auth: "on" | "off";
  via?: "user" | "api_key";
  role?: string;
  organization?: { id: string; slug: string };
  person?: { id: string; email: string | null; display_name: string } | null;
};

export type VisualCandidate = {
  id: string;
  status: "queued" | "submitted" | "ready" | "failed";
  error?: string | null;
  created_at?: string | null;
  approved: boolean;
  preview_url?: string | null;
  print_url?: string | null;
  batch_id?: string | null;
};

export type CoverJudgement = {
  status: "pending" | "running" | "picked" | "rejected" | "failed" | "skipped";
  decision?: string | null;
  index?: number | null;
  candidate_id?: string | null;
  reason?: string | null;
  revised_scene?: string | null;
  retry_number?: number | null;
  error?: string | null;
  batch_id?: string | null;
  kept_earlier_pick: boolean;
};

export type VisualBudget = { used: number; max: number; left: number };

export type VisualSlot = {
  slot: string;
  label: string;
  kind: "wide" | "concept";
  status: "approved" | "skipped" | "generating" | "choose" | "failed" | "empty";
  scene?: string | null;
  caption?: string | null;
  approved_candidate_id?: string | null;
  picked_by?: "owner" | "agent" | "judge" | null;
  /** The automatic cover judge's latest verdict; null for a legacy slot or before any batch was judged. */
  judgement?: CoverJudgement | null;
  budget?: VisualBudget | null;
  skipped: boolean;
  /** A retired slot an older proposal still holds: shown read-only, never placed, only its pick can be cleared. */
  legacy?: boolean;
  candidates: VisualCandidate[];
};

export type VisualRequest = { id: string; status: "queued" | "writing" | "done" | "failed"; slots: string[]; error?: string | null; active: boolean };

export type VisualState = {
  proposal_id: string;
  include_visuals: boolean;
  standard: boolean;
  applies: boolean;
  review_in_progress: boolean;
  request: VisualRequest | null;
  slots: VisualSlot[];
  counts: { choose: number; generating: number; failed: number };
};

async function uploadRequest<T>(path: string, body: FormData): Promise<T> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      body,
      headers: await authHeaders(),
      signal: controller.signal,
    });
    if (!response.ok) {
      const detail = await response.text();
      throw new HttpError(response.status, detail || response.statusText);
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
  billing_rate: number | null;
  legal_name?: string | null;
  entity_type?: string | null;
  formation_jurisdiction?: string | null;
  source?: string | null;
  source_id?: string | null;
  legal_fields_missing?: string[];
};

export type Proposal = {
  id: string;
  engine_offer?: { run_id: string; row_id: string } | null;
  client_id: string;
  title: string;
  project_name?: string;
  status: string;
  version: string;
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
  include_charts?: boolean;
  include_glance?: boolean;
  include_visuals?: boolean;
  hide_scope_limitations: boolean;
  msa_fields?: Record<string, unknown>;
  support_annual_percent?: number | null;
  payment_terms?: PaymentTerms | null;
  experience?: ExperienceSelection;
  source_backed?: boolean;
  document_profile?: DocumentProfile;
  planning_document_kinds?: PlanningDocumentKind[];
  bidding_methodology?: BiddingMethodology;
  max_block_hours?: number | null;
  offering_id?: string | null;
};

export type DateRange = { start: string; end: string; label?: "Freeze" | "Blackout" };
export type EngagementTerm = { initial_months?: number | null; then?: "month_to_month" | "renew" | "end" };

export type PaymentTerms = {
  type: "upwork_escrow" | "upwork_hourly" | "deposit_monthly" | "substantial_completion" | "net" | "monthly_fee";
  monthly_amount?: number | null;
  term_months?: number | null;
  monthly_ceiling?: number | null;
  weekly_hours_limit?: number | null;
  advance_percent?: number;
  review_days?: number | null;
  net_days?: number | null;
};

export type ExperienceSelection = { pinned: string[]; excluded: string[] };

export type ExperienceEntry = {
  id: string;
  title: string;
  client_type: string;
  client_name?: string | null;
  may_name_client: boolean;
  summary: string;
  outcomes: string[];
  tags: string[];
  active: boolean;
};

export type CompanyProfile = {
  policies: string[];
  past_performance: ExperienceEntry[];
  /** The vendor's own name: "Prepared by" on every cover and the version history's Author. */
  prepared_by: string;
  default_support_annual_percent: number | null;
  default_payment_terms: PaymentTerms | null;
  check_severities?: Record<string, CheckSeverity>;
  upwork_fee_percent?: number;
  rate_floor?: number;
  labor_cost_rates?: Record<string, number> | null;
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
  kind?: string;
  offering_key?: string | null;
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

export type PlanningDocumentKind =
  | "lean_canvas"
  | "brd"
  | "frd"
  | "nfr"
  | "ux"
  | "backend"
  | "openapi"
  | "database"
  | "jira_register"
  | "jira_plan";
export type DocumentProfile = "general" | "software_development" | "planning" | "gov";
export type BiddingMethodology = "sfp" | "story_points" | "bottom_up" | "mixed";
export type PlanningDownloadFormat = "markdown" | "json" | "yaml" | "svg" | "csv";

export type PlanningSettings = {
  profile: DocumentProfile;
  kinds: PlanningDocumentKind[];
  methodology: BiddingMethodology;
  max_block_hours: number | null;
};

export type PlanningSettingsUpdate = Partial<Omit<PlanningSettings, "max_block_hours">> & {
  max_block_hours?: number | null;
  apply_profile?: boolean;
};

export type PlanningCatalogItem = {
  kind: PlanningDocumentKind;
  title: string;
  order: number;
  formats: PlanningDownloadFormat[];
  dependencies: PlanningDocumentKind[];
};

export type PlanningCatalog = { settings: PlanningSettings; items: PlanningCatalogItem[] };

export type PlanningDocumentVersion = {
  id: string;
  version: number;
  status: "draft" | "reviewed" | string;
  content_sha256: string;
  definition_snapshot_id: string | null;
  agent_run_id: string | null;
  channel: "owner" | "agent" | string;
  created_at: string;
  reviewed_at: string | null;
};

export type PlanningDocument = {
  id: string;
  proposal_id: string;
  kind: PlanningDocumentKind;
  title: string;
  selected: boolean;
  current_version: number;
  created_at: string;
  updated_at: string;
  formats: PlanningDownloadFormat[];
  content: Record<string, unknown> | null;
  source_id: string | null;
  versions: PlanningDocumentVersion[];
};

export type WriteJob = {
  id: string;
  proposal_id: string;
  kind: string;
  status: "queued" | "running" | "completed" | "failed" | string;
  agent_run_id: string | null;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  held: string | null;
};

export type PlanningGenerateRequest = {
  definition_snapshot_id: string;
  kinds: PlanningDocumentKind[];
  hermes_profile?: string;
};

export type PlanningSourceRef = {
  source_id: string;
  title: string;
  locator: string;
  excerpt: string;
};
export type PlanningEvidenceBasis = {
  status: EvidenceStatus | "not_provided" | string;
  note: string;
  sources: PlanningSourceRef[];
};
export type AcceptanceCriterion = {
  id: string;
  statement: string;
  verification: string;
};
export type RequirementTrace = { id: string; title: string };
export type ComplexityDriver = {
  name: string;
  description: string;
  evidence: PlanningEvidenceBasis;
};
export type StoryPointMethodology = {
  name: "story_points";
  assumptions: string[];
  calibration_status: "not_calibrated";
  sources: PlanningSourceRef[];
};
export type JiraTask = {
  id: string;
  epic_id: string;
  requirement_ids: string[];
  title: string;
  prd_description: string;
  acceptance_criteria: AcceptanceCriterion[];
  dependencies: string[];
  primary_role: string;
  coverage_key: string;
  story_points: string;
  hours_per_story_point: string;
  evidence_basis: PlanningEvidenceBasis;
};
export type JiraEpic = {
  id: string;
  title: string;
  outcome: string;
  requirement_ids: string[];
};
export type DeliveryBlock = {
  id: string;
  title: string;
  epic_id: string;
  primary_role: string;
  task_ids: string[];
  acceptance_criteria: AcceptanceCriterion[];
  dependencies: string[];
  story_points: string;
  hours: string;
};
export type JiraPlan = {
  functional_requirements: RequirementTrace[];
  epics: JiraEpic[];
  tasks: JiraTask[];
  delivery_blocks: DeliveryBlock[];
  complexity_drivers: ComplexityDriver[];
  methodology: StoryPointMethodology;
  sources: PlanningSourceRef[];
};
export type JiraRegisterRow = JiraTask & { hours: string; delivery_block_id: string };
export type JiraRegister = { plan: JiraPlan };
export type ComplexityFactor = {
  name: string;
  document_kind: PlanningDocumentKind;
  weight: string;
  score: string | null;
  status: "provided" | "not_provided";
  evidence: PlanningEvidenceBasis;
  calibration_status: "not_calibrated";
};
export type ComplexityAnalysis = {
  factors: ComplexityFactor[];
  missing_documents: PlanningDocumentKind[];
  calibration_status: "not_calibrated";
  notes: string[];
};
export type StoryPointTask = Omit<JiraTask, "epic_id" | "prd_description"> & { hours: string };
export type StoryPointDeliveryBlock = Omit<DeliveryBlock, "task_ids"> & {
  package_id: string;
  tasks: StoryPointTask[];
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
  check_report?: CheckReport | null;
  // Set when a later pre-WS15 export wrote over this row's file; its download answers 410.
  superseded_by: string | null;
};

export type CheckFinding = { id: string; severity: "block" | "warn"; section: string; message: string; excerpt: string };
// The PDF export's layout report (spec §5.6): every page's fill, the repairs made, the pages left under 75% with the reason,
// and the client-facing wording the layout pass placed. It is data on the check report, never a finding.
export type LayoutRung = "glance_fit" | "move_up" | "chart" | "tightened" | "filler" | "pull_line" | "labelled_figure" | "resize";
export type LayoutPage = { page: number; fill: number; sections: string[] };
export type LayoutRepair = { page: number; section: string; rung: LayoutRung; detail: string; kind: string | null; planned_page?: number | null; render?: number | null };
export type LayoutLeft = { page: number; fill: number; reason: string; scope?: "body" | "front_matter" | "contract" };
export type LayoutDeclined = { item: string; reason: string; excerpt?: string | null; render?: number | null };
export type LayoutWording = { rung: string; section: string; text: string };
export type LayoutReport = {
  kit_state: "ready" | "stale" | "failed" | "absent" | "running";
  renders: number;
  pages: LayoutPage[];
  repairs: LayoutRepair[];
  declined: LayoutDeclined[];
  kinds_used: string[];
  left: LayoutLeft[];
  wording: LayoutWording[];
  repaginated?: boolean;
  note?: string | null;
};
export type CheckReport = { checked_at: string; format: string; forced: boolean; findings: CheckFinding[]; overridden: string[]; layout?: LayoutReport | null };
export type ExportCheckInfo = { id: string; default: "block" | "warn"; description: string };
export type CheckSeverity = "block" | "warn" | "off";

export class ExportBlockedError extends Error {
  report: CheckReport;
  constructor(report: CheckReport) {
    super("Export blocked by the export check");
    this.name = "ExportBlockedError";
    this.report = report;
  }
}

export type EngineRunSummary = {
  id: string; created_at: string; created_by: string; status: string; reason: string | null; p70_hours: string | null;
  adopted: boolean; scenario_only: boolean;
};
export type EngineMenuRow = {
  row_id: string; resources: number; pace: string; priced: boolean; selectable: boolean; advice: string | null;
  unit?: string; fee?: string; weeks?: string; end_date?: string; meets_target?: boolean; recommended: boolean;
};
export type EngineUseStatus = "committed" | "scenario_only";
export type EngineApplicability = "unreviewed" | "reviewed_scenario" | "approved_for_offer";
export type EngineAiTarget = { package_id: string; coverage_key: string; r_id: string | null };
export type EngineAiApplication = {
  assumption_id: string;
  parameter_type?: "throughput_multiplier" | "time_ratio" | null;
  effect?: string | null;
  targets: EngineAiTarget[];
  transfer_rationale: string;
  applicability: { status: EngineApplicability; rationale: string; reviewer: string | null };
  incremental_evidence?: string | null;
  oversight: Array<{
    key: "ai_oversight.orchestration" | "ai_oversight.review" | "ai_oversight.rework";
    disposition: "source_included" | "package" | "not_applicable";
    package_id?: string | null;
    reason: string;
  }>;
};
export type EngineAiAdjustment = {
  target: EngineAiTarget;
  application_index: number;
  item_id?: string;
  line_index?: number;
  assumption_id: string;
  assumption_version: string;
  parameter_type: "throughput_multiplier" | "time_ratio";
  effect: string;
  original_metric: string;
  baseline_eligible: string;
  adjusted_eligible: string;
  unaffected: string;
  baseline: string;
  resultant: string;
  savings: string;
  added: string;
  adjustment: string;
  evidence_status: EvidenceStatus;
  use_status: EngineUseStatus;
  warnings: string[];
  formula: string;
  assertion: string;
};
export type EngineAiOutput = { adjustments: EngineAiAdjustment[]; use_status: EngineUseStatus; warnings: string[] };
export type EngineRiskBasis = { status: EvidenceStatus; note: string; source_id: string | null; locator: string | null };
export type EngineRiskAllocation = { package_id: string; share: string };
export type EnginePackageUncertainty = {
  package_id: string;
  distribution: "point_mass" | "split_lognormal";
  p50: string;
  p10: string | null;
  p90: string | null;
  rationale: string | null;
  basis: EngineRiskBasis;
  driver_id: string | null;
  loading: string;
};
export type EngineRiskEvent = {
  risk_id: string;
  title: string;
  driver: string;
  owner: string;
  probability: string;
  low_hours: string;
  mode_hours: string;
  high_hours: string;
  treatment: string;
  allocations: EngineRiskAllocation[];
  impact_basis: EngineRiskBasis;
  overlap: "included_baseline" | "separate" | "unknown";
};
export type EngineRiskAllowance = {
  hours: string;
  allocations: EngineRiskAllocation[];
  basis: EngineRiskBasis;
  risk_ids: string[];
};
export type EngineRiskModel = {
  trials: number | null;
  seed: number | null;
  packages: EnginePackageUncertainty[];
  drivers: Array<{ driver_id: string; title: string }>;
  events: EngineRiskEvent[];
  allowances: EngineRiskAllowance[];
};
export type EngineRiskOutput = {
  method: "monte_carlo";
  model: EngineRiskModel;
  algorithm: string;
  quantile_rule: string;
  allocation_rule: string;
  trials: number;
  seed: number;
  totals: Record<string, string>;
  allocation_weights: Record<string, string>;
  converged: boolean;
  convergence: {
    converged: boolean;
    rule: string;
    threshold: string;
    batches: Record<string, { batch_quantiles: string[]; relative_spread: string }>;
  };
  use_status: EngineUseStatus;
  warnings: string[];
};
export type EngineUncertainty = {
  method: string;
  label: string;
  quote_policy: { version: string; percentile: 50 | 70 | 80 };
  modeled_percentile: 50 | 70 | 80;
  scenario_range: Record<string, string>;
  measured_coverage: "not_assessed";
  calibration: "not_validated";
  use_status: EngineUseStatus;
};
export type EngineScenario = {
  base_run_id: string;
  comparison_id: string;
  driver: ComparisonDriverKind;
  parameters: Record<string, string>;
  preserve_legacy_ai?: boolean;
  use_status: "scenario_only";
};
export type EngineComputeLine = {
  usage_id: string;
  kind: string;
  status: "calculated" | "not_calculated";
  reason: string | null;
  quantity: string | null;
  unit: string;
  price_id: string | null;
  price_version: string | null;
  provider: string | null;
  model: string | null;
  price_per_unit: string | null;
  currency: string | null;
  effective_from: string | null;
  effective_to: string | null;
  price_basis: string | null;
  billing_role: string | null;
  bundle_id: string | null;
  basis: string | null;
  amount: string | null;
  display_amount: string | null;
};
export type EngineComputeBudget = {
  purpose: "proposal" | "implementation" | "operation";
  catalog_version: string;
  status: "calculated" | "not_calculated";
  currency: string | null;
  lines: EngineComputeLine[];
  known_subtotal: string;
  display_known_subtotal: string;
  allowance: string;
  display_allowance: string;
  total: string | null;
  display_total: string | null;
  reasons: string[];
};
export type EngineRun = EngineRunSummary & {
  proposal_id: string;
  baseline_id?: string | null;
  schema_version?: number;
  legacy_evidence_status?: string | null;
  inputs_sha256?: string | null;
  outputs_sha256?: string | null;
  artifacts_sha256?: string | null;
  versions?: Record<string, string>;
  inputs?: {
    ai?: { applications: EngineAiApplication[] } | null;
    capacity?: { role_availability?: Partial<Record<EngineRole, string>> | null };
    packages?: Array<{ package_id: string; method: string }>;
    bidding_methodology?: "story_points";
    delivery_block_cap_hours?: string;
    delivery_blocks?: StoryPointDeliveryBlock[];
  };
  outputs: {
    client?: {
      hours: Record<string, string>;
      menu: EngineMenuRow[];
      recommended: string | null;
      target_date: string | null;
      bidding_methodology?: BiddingMethodology;
      delivery_blocks?: StoryPointDeliveryBlock[];
    };
    internal?: {
      rows: Array<Record<string, unknown>>;
      economics?: EngineEconomics[];
      economics_note?: string;
      correlated_diagnostic?: CorrelatedDiagnostic;
      compute?: EngineComputeBudget[];
    };
    packages?: EnginePackage[];
    coverage?: EngineCoverageOutput;
    benchmarks?: EngineBenchmarks;
    ai?: EngineAiOutput | null;
    risk?: EngineRiskOutput | null;
    uncertainty?: EngineUncertainty;
    scenario?: EngineScenario;
  };
};

export type EnginePackage = {
  package_id: string; title: string; package_class: string; method: string; rationale: string;
  alternatives_rejected?: Array<{ method: string; reason: string }>;
  r_ids: string[]; coverage: string[]; base_hours: string; role_hours?: Record<string, string>;
  evidence_status: EvidenceStatus; warnings?: string[];
  size_sfp?: string; cohort_id?: string | null;
  counting?: { method: string; edition: string; boundary?: string | null };
};
export type CoverageCell = { coverage_key: string; scope: string; owner: string; source: string };
export type CoverageIssue = {
  code: string; severity: "block" | "warn" | "info"; coverage_key: string | null; scope: string | null; package_ids: string[]; message: string;
};
export type EngineCoverageOutput = { lane: string; cells: CoverageCell[]; issues: CoverageIssue[] };
export type EngineBenchmarks = {
  decision: {
    status: string; selected: string | null; reason: string;
    normalization?: { from_unit: string; to_unit: string; factor: string; factor_constant?: string | null; evidence_status: EvidenceStatus } | null;
  } | null;
  assessments: Array<{ cohort_id: string; eligible: boolean; reasons: string[]; size_unit?: string; normalized_size?: string | null }>;
};
export type EngineEconomics = {
  row_id: string; status: string; reason: string | null; sell_unit: string; delivery_cost: string | null;
  price: string; margin: string | null; markup: string | null; note?: string;
};
export type CorrelatedDiagnostic = { independence: string; rho: string; mean: string; sigma: string; percentiles: Record<string, string>; note: string };
export type AiAssumption = {
  assumption_id: string;
  version: string;
  parameter_type: "throughput_multiplier" | "time_ratio";
  original_metric: string;
  effect: string;
  uncertainty: string;
  source: string;
  study_dates: string;
  population: string;
  tool: string;
  harness: string;
  model: string;
  task_class: string;
  measurement_boundary: string[];
  evidence_status: EvidenceStatus;
  evidence_strength: string;
  default_applicability: EngineApplicability;
};
export type AiAssumptionCatalog = { version: string; assumptions: AiAssumption[] };
export type ComputePrice = {
  price_id: string;
  version: string;
  provider: string;
  model: string | null;
  unit: string;
  price_per_unit: string;
  currency: string;
  effective_from: string;
  effective_to: string | null;
  basis: string;
  billing_role: string;
  bundle_id: string | null;
  note: string;
};
export type ComputePriceCatalog = { version: string; prices: ComputePrice[] };
export type EngineRole = "project_management" | "senior" | "engineer_qa" | "devops";
export type NoAiDriver = { kind: "no_ai" };
export type AiEffectDriver = { kind: "ai_effect"; assumption_id: string; parameter_type: "throughput_multiplier" | "time_ratio"; effect: string };
export type SfpSizeMultiplierDriver = { kind: "sfp_size_multiplier"; multiplier: string };
export type PdrMultiplierDriver = { kind: "pdr_multiplier"; multiplier: string };
export type PackageHoursMultiplierDriver = { kind: "package_hours_multiplier"; package_id: string; multiplier: string };
export type RiskProbabilityDriver = { kind: "risk_probability"; risk_id: string; probability: string };
export type RiskImpactMultiplierDriver = { kind: "risk_impact_multiplier"; risk_id: string; multiplier: string };
export type RoleAvailabilityDriver = { kind: "role_availability"; role: EngineRole; hours_per_week: string };
export type PackageWaitWeeksDriver = { kind: "package_wait_weeks"; package_id: string; wait_weeks: string };
export type ComparisonDriver = NoAiDriver | AiEffectDriver | SfpSizeMultiplierDriver | PdrMultiplierDriver
  | PackageHoursMultiplierDriver | RiskProbabilityDriver | RiskImpactMultiplierDriver | RoleAvailabilityDriver | PackageWaitWeeksDriver;
export type ComparisonDriverKind = ComparisonDriver["kind"];
export type CreateEstimateComparisonInput = { base_run_id: string; row_id: string; driver: ComparisonDriver };
export type ComparisonMetric = {
  status: "calculated" | "not_calculated";
  unit: string;
  before: string | null;
  after: string | null;
  delta: string | null;
  reason: string | null;
};
export type ComparisonDelta = {
  row_id: string;
  quote_percentile: 50 | 70 | 80;
  use_status: "scenario_only";
  effort: ComparisonMetric;
  schedule: { elapsed_weeks: ComparisonMetric; end_date: ComparisonMetric };
  internal_delivery_cost: ComparisonMetric;
  selling_price: ComparisonMetric;
};
export type EstimateComparison = {
  id: string;
  proposal_id: string;
  base_run_id: string;
  scenario_run_id: string;
  row_id: string;
  driver: ComparisonDriver;
  delta: ComparisonDelta;
  driver_sha256: string;
  delta_sha256: string;
  base_run_sha256: string;
  scenario_run_sha256: string;
  channel: string;
  created_at: string;
};
export type EngineCheckReconciliation = { id: string; check_id: string; explanation: string; action: string; channel: string; created_at: string };
export type EngineCheck = {
  id: string; run_id: string; method: string; author: string; independence: "independent" | "dependent";
  shared_inputs: string[]; total_hours: string; primary_p50_hours: string; divergence: string; threshold: string; status: string;
  state: "within_threshold" | "reconciled" | "divergent_unreconciled"; channel: string; created_at: string;
  latest_reconciliation: EngineCheckReconciliation | null;
};
export type ReconcileAction = "accept_primary" | "revise_primary" | "accept_check_conditional";
export type EngineRunFindings = { run_id: string; offered: boolean; findings: EngineFinding[] };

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

export type Exhibit = {
  title: string;
  intro?: string;
  columns: string[];
  rows: string[][];
  source?: "computed" | "writer";
};

export type ProposalDraftUpdate = {
  overview_objectives?: string;
  issues_you_face?: string;
  solutions_that_define_success?: string;
  scope_limitations?: string[];
  pricing?: string;
  executive_summary?: string;
  exhibits?: Exhibit[];
  milestone_scope?: Record<string, string>;
};

export type MilestoneScopeUpdate = { template_key?: "gov"; milestone_scope: Record<string, string> };

export type EvidenceStatus = "measured" | "published" | "inferred" | "judgment";
export type CalculationInput = {
  name: string; value: string; unit: string | null;
  from_node: string | null; constant_id: string | null; assertion_id: string | null;
};
export type CalculationNode = {
  node_id: string; formula_id: string; inputs: CalculationInput[];
  output: { value: string; unit: string | null }; display: { value: string; unit: string | null } | null;
  evidence_status: EvidenceStatus; use_status: string | null; calibration_status: string | null; note: string | null;
};
export type EngineCalculationsPage = {
  total: number; offset: number; nodes: CalculationNode[]; reconciliation: string[];
  trace_status: "recorded" | "not_recorded" | "altered"; reason?: string; node?: CalculationNode & { children: string[] };
};
export type EngineVerify = { status: "intact" | "altered" | "legacy_unhashed"; mismatches: unknown[] };
export type EngineReplay = {
  status: "reproduced" | "differs" | "not_replayable"; reason: string | null; basis: string | null;
  recorded_sha256: string | null; replayed_sha256: string | null; differences: unknown[];
};
export type EstimateBaseline = { id: string; purpose: string; revision: number; status: string; [key: string]: unknown };
export type EngineFinding = { code: string; severity: "block" | "warn" | "info"; message: string; ids: string[] };

export type EngineOfferStatus = {
  offer: { run_id: string; row_id: string } | null;
  findings?: EngineFinding[];
  exception?: Record<string, unknown> | string | null;
  stale_reason: string | null;
  // False when this proposal's variant ignores offers (Planning, Thunderstaff, Gov planning/thunderstaff).
  applies: boolean;
  draft_run_mismatch: boolean;
  milestones: { id: string; titles: string[]; label?: string; note?: string }[];
};

export type MSATemplate = {
  filename: string;
  label: string;
  is_default: boolean;
};

// One-pass adversarial review: one review round, then one master revision by the writer.
// Shapes follow GET /proposals/{id}/automatic-review and GET .../adversarial-reviews/{panel}.

/** Statuses of GET /proposals/{id}/automatic-review. needs_review / redrafting are legacy panel states. */
export type AutomaticReviewStatus =
  | "queued"
  | "running"
  | "revising"
  | "completed"
  | "failed"
  | "cancelled"
  | "blocked"
  | "superseded"
  | "disabled"
  | "not_requested"
  | "draft_running"
  | "draft_failed"
  | "needs_review"
  | "redrafting";

export type RevisionStatus = "not_needed" | "applied" | "no_applicable_changes" | "failed" | "skipped";

export type ReviewDecisionCounts = {
  applied: number;
  declined_outside_offer: number;
  owner_needed: number;
  not_sent: number;
};

export type AnswerStatus = "unanswered" | "pending" | "applied" | "still_needed";

/** One owner-needed claim: the cluster of findings that make the same point. */
export type OwnerNeededClaim = {
  /** Null on items from older reviews: they carry no claim to answer. */
  cluster_key: string | null;
  severity: string;
  section: string;
  summary: string;
  rationale: string;
  reviewers: number | null;
  /** Stable keys of the findings in the claim. */
  members: string[];
  answer: string | null;
  answer_status: AnswerStatus;
};

export type AnswerPassStatus = "queued" | "running" | "completed" | "no_changes" | "failed";

export type AnswersStatus = {
  /** Every answered claim of the round. */
  answered: number;
  pending: number;
  owner_needed: number;
  /** The owner-needed claims that carry an answer ("N of M answered"). */
  owner_needed_answered?: number;
  can_apply: boolean;
  last_pass: {
    id: string;
    status: AnswerPassStatus;
    run_id: string | null;
    counts: Record<string, number> | null;
    error: string | null;
    /** New wording the pass saved in the finalized draft (completed passes only): the owner reads it before sending. */
    authored_sentences?: AuthoredSentence[];
    authored_count?: number;
  } | null;
};

/** A claim: findings from several reviewers that make the same point about one place in the draft. */
export type ReviewCluster = {
  cluster_key: string;
  section: string;
  editable: boolean;
  field: string | null;
  severity: string;
  dimension: string | null;
  reviewers: number;
  /** Stable keys of the findings in the claim. */
  members: string[];
  /** Stable key of the representative finding (not text); the headline comes from quote or explanation. */
  representative: string;
  quote: string | null;
  explanation: string;
  fixes: string[];
  owner_evidence_required: boolean;
  material: boolean;
  categories: string[];
  quoted_in: string[];
};

/** True while the automatic review or an owner-answer pass is running (gates Generate, Visuals and offer changes). */
export const reviewInProgress = (review?: Pick<AutomaticReview, "terminal" | "answers"> | null) =>
  !!review && (!review.terminal || review.answers?.last_pass?.status === "queued" || review.answers?.last_pass?.status === "running");

export type AutomaticReview = {
  automatic_enabled: boolean;
  writer_run_id: string | null;
  status: AutomaticReviewStatus;
  terminal: boolean;
  panel_id: string | null;
  /** Round-1 verdict and score are informational; they never block the draft or export. */
  verdict: string | null;
  score: number | null;
  coverage_complete?: boolean | null;
  valid_reviews?: number | null;
  expected_reviews?: number | null;
  revision_status?: RevisionStatus | null;
  revision_run_id?: string | null;
  /** Same as revision_run_id; kept for the draft refresh. */
  selected_run_id: string | null;
  /** The revision run when applied, otherwise the reviewed (base) run once terminal. */
  finalized_run_id?: string | null;
  finalized_is_current?: boolean;
  decisions?: ReviewDecisionCounts | null;
  /** Every owner-needed claim, uncapped. */
  owner_needed?: OwnerNeededClaim[] | null;
  /** Owner answers recorded and the latest answer pass. */
  answers?: AnswersStatus | null;
  /** Sentences the writer authored in the finalized draft (not word for word from the reviewed draft).
   * More than zero means the owner reads them (panel revision.authored_sentences) before sending. */
  authored_count?: number;
  /** Writer sentences the commitment auditor judged to add a commitment; removed before saving. */
  commitment_flags?: number;
  report_path: string | null;
  error: string | null;
};

/** The commitment auditor's result on a master revision (flags were removed before saving). */
export type CommitmentAuditSummary = {
  status: "completed" | "not_needed" | string;
  model?: string | null;
  prompt_bytes?: number;
  sentences: number;
  flag_count: number;
  flags?: { id?: string; section: string; sentence: string; category: string; reason?: string }[];
  /** Round 8: original sentences the edits removed, and the removals that dropped a protective
   * qualifier (each one kept its section unchanged). */
  removed_sentences?: number;
  removal_flag_count?: number;
  removal_flags?: { id?: string; section: string; sentence: string; reason?: string }[];
};

/** One sentence the writer wrote in its master revision, in the section where it now stands. */
export type AuthoredSentence = { section: string; sentence: string };

export type FindingDecisionKind = "apply" | "decline_outside_offer" | "owner_needed" | "not_sent";

export type FindingDecision = {
  /** Per-claim decisions carry cluster_key and members; old panels carry only stable_key. */
  cluster_key?: string;
  members?: string[];
  section?: string;
  stable_key?: string;
  decision: FindingDecisionKind;
  rationale?: string | null;
  /** Required for decline_outside_offer: the deliverable, exclusion, constraint, budget or scope limit cited. */
  offer_basis?: string | null;
  severity?: string | null;
  category?: string | null;
  summary?: string | null;
  /** Why the server settled on this decision (writer, missing, owner_evidence, edit_dropped, ...). */
  source?: string | null;
};

/** One edit of a master revision: master_revision/2 lists the claims it addresses (cluster_keys);
 * master_revision/1 records listed findings (finding_keys). */
export type RevisionEditRecord = { section: string; reason?: string; cluster_keys?: string[]; finding_keys?: string[]; item?: string };

export type MasterRevision = {
  status: string | null;
  run_id: string | null;
  summary: string | null;
  model_used?: string | null;
  /** Decision counts keyed by decision kind (apply, decline_outside_offer, owner_needed, not_sent). */
  counts?: Partial<Record<FindingDecisionKind, number>> | null;
  decisions: FindingDecision[];
  /** Per-finding decisions keyed by stable_key. */
  decisions_by_finding?: Record<string, FindingDecision>;
  edits_applied: RevisionEditRecord[];
  edits_dropped: (RevisionEditRecord & { reason: string })[];
  /** New wording in the finalized draft (applied revisions only): the revision guard is a backstop, so the owner reads it before sending. */
  authored_sentences?: AuthoredSentence[];
  /** The commitment auditor's result: how many authored sentences it read and flagged (removed). */
  commitment_audit?: CommitmentAuditSummary | null;
  tokens_used: number | null;
  tokens_estimated?: boolean;
  /** The writer's context was trimmed (long notes, Q&A, transcripts, RFP text) to fit the revision prompt. */
  context_truncated?: boolean | null;
  /** Even after trimming, the revision prompt exceeded its size cap. */
  prompt_over_cap?: boolean | null;
  error: string | null;
};

export type ReviewFinding = {
  id: string;
  stable_key: string;
  cluster_key?: string;
  severity: string;
  category: string;
  location: string;
  claim: string;
  source_location: string | null;
  source_quote: string | null;
  /** The reviewer's source citation did not resolve in the evidence packet, so it was cleared. */
  source_unverified?: boolean;
  explanation: string;
  client_impact: string;
  required_fix: string;
  verification_step: string;
  provenance: string[];
  answer: string | null;
};

export type ReviewAttempt = { id: string; status: string; effective_model: string | null; result: { verdict: string } | null };

export type ReviewJob = {
  id: string;
  role: string;
  profile: string;
  expected_model: string;
  shot: number;
  status: string;
  error: string | null;
  attempts: ReviewAttempt[];
};

export type ReviewRound = {
  id: string;
  number: number;
  score: number | null;
  verdict: string;
  revision_id: string;
  packet_hash: string;
  jobs: ReviewJob[];
  findings: ReviewFinding[];
  report: {
    summary?: string;
    dimensions?: Record<string, number>;
    score_explanation?: string;
    /** Citation checks: findings dropped because their proposal quote did not resolve. */
    dropped_findings?: number;
    /** Citation locations corrected to where the quote was found. */
    corrected_locations?: number;
    /** Findings kept with their source citation cleared as unverified. */
    source_unverified?: number;
    clusters?: ReviewCluster[];
    cluster_count?: number;
    material_clusters?: number;
  };
};

/** Panel statuses: queued, running, revising, completed, failed, cancelled (legacy: needs_review, redrafting). */
export type ReviewPanel = {
  id: string;
  /** The writer run this panel reviewed. */
  base_run_id: string;
  status: string;
  verdict: string;
  revision_status?: RevisionStatus | null;
  selected_round_id: string | null;
  /** The master revision run, when one was saved. */
  selected_run_id: string | null;
  error: string | null;
  cancel_requested: boolean;
  tokens_used: number | null;
  reserved_tokens: number;
  created_at?: string | null;
  /** When a worker started the panel; the panel's time budget counts from here, not from queueing. */
  started_at?: string | null;
  rounds: ReviewRound[];
  revision?: MasterRevision | null;
};

export type ReviewConfig = { enabled: boolean; auto_review_on_draft?: boolean; master_revision?: boolean; [key: string]: unknown };

export type ReviewPreflight = { ready: boolean; reviewers: { profile: string; ready: boolean; error: string | null }[] };

export type StartReviewBody = { shots_per_role_model: 1 | 3; master_revision: boolean };

export type AgentConfig = {
  id: string;
  name: string;
  agent_key: string;
  description?: string | null;
  settings_json: string;
  is_active: boolean;
};

export type HermesHealth = {
  api_base: string | null;
  profile: string;
  default_profile: string;
  key_configured: boolean;
  profile_url: string | null;
  gateway_health: number | string | null;
  models_status: number | string | null;
  models: string[];
  toolsets_status: number | string | null;
  tools_enabled: number | null;
  writer_allowed: boolean;
  ok: boolean;
  errors?: string[];
  message_cap_chars?: number;
  message_cap_source?: string;
  message_cap_manifest?: string;
};

export type LlmUsageGroup = {
  caller?: string;
  profile?: string;
  model?: string;
  calls: number;
  total_tokens: number;
  latency_ms_p50: number;
  errors: number;
};

export type LlmUsage = {
  window: { since: string; until: string | null; proposal_id: string | null };
  totals: {
    calls: number;
    prompt_tokens: number;
    completion_tokens: number;
    reasoning_tokens: number;
    total_tokens: number;
    errors: number;
    latency_ms: { p50: number; p95: number };
  };
  by_caller: LlmUsageGroup[];
  by_profile: LlmUsageGroup[];
  by_model: LlmUsageGroup[];
  truncated: boolean;
};

export type LlmCall = {
  id: string;
  started_at: string;
  completed_at: string | null;
  latency_ms: number;
  caller: string;
  profile: string;
  requested_model: string;
  effective_model: string | null;
  reasoning_effort: string | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  reasoning_tokens: number | null;
  total_tokens: number | null;
  usage_source: string;
  outcome: string;
  http_status: number | null;
  error: string | null;
  proposal_id: string | null;
  agent_run_id: string | null;
  panel_id: string | null;
};

export type LlmProfileStatus = { name: string; attested: boolean; model: string | null; reasoning_effort: string | null };

export type LlmRoleStatus = { role: string; profile: string | null; attested: boolean; model: string | null; verified_at: string | null };

export type ModelFields = {
  model: string;
  provider: string;
  base_url: string;
  reasoning_effort: string;
};

export type ModelBindingRow = {
  name: string;
  section: "writing" | "panel";
  job: string;
  role: string | null;
  lens: string | null;
  family: string | null;
  declared: ModelFields;
  override: Partial<ModelFields> | null;
  effective: ModelFields;
  manifest_model: string | null;
  manifest_reasoning_effort: string | null;
};

export type ModelBindings = {
  profiles: ModelBindingRow[];
  override_names: string[];
  apply_command: string;
};

export type SaveModelBindings = {
  profiles: string[];
  model: string;
  provider: string;
  base_url: string;
  reasoning_effort: string;
};

/** POST /llm/model-rotation queues the rotation for the Hermes host and answers 202 with its id. */
/** POST /llm/model-rotation: the queued request id and warnings such as a less diverse review panel. */
export type ModelRotationRequest = { id: string; warnings: string[] };

/** GET /llm/model-rotation/{id}: waiting, being applied on the host, or the host's final answer. */
export type ModelRotationStatus =
  | { state: "queued" }
  | { state: "running" }
  | { state: "done"; ok: boolean; status: number; message: string };

export type ModelPresetChange = { profile: string; from: ModelFields; to: ModelFields };
export type ModelPreset = { name: string; label: string; description: string; changes: ModelPresetChange[] };
/** GET /llm/model-presets: the declared presets, which one is active (null when custom) and the closest one. */
export type ModelPresets = { presets: ModelPreset[]; active: string | null; closest: string };

export type LlmStatus = {
  gateway: { ok: boolean; health_status: number | string | null };
  manifest: { present: boolean; age_seconds: number | null; fresh: boolean; verified_at: string | null };
  message_cap: { chars: number | null; source: string | null };
  profiles: {
    writer: LlmProfileStatus;
    art_director: LlmProfileStatus;
    // quarantined: seats that run no review until an operator clears them; absent on an older backend.
    reviewers: { attested: number; expected: number; missing: string[]; quarantined?: { profile: string; slots: number; since: string | null }[] };
  };
  roles: LlmRoleStatus[];
  checked_at: string;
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

export type LayoutStatus = {
  state: "ready" | "stale" | "failed" | "absent" | "running";
  run_id: string | null;
  prepared_at: string | null;
  counts: { candidates: number; tightened: number; fillers: number; pull_lines: number };
  declined: { item: string; reason: string }[];
  error: string | null;
};

/** The writer settings shared by both write-from-input modes. */
export type WriterSettings = {
  target_budget?: number | null;
  target_monthly_budget?: number | null;
  start_date?: string | null;
  target_date?: string | null;
  target_milestone?: string | null;
  blackouts?: DateRange[];
  weekly_hours?: number | null;
  engagement_term?: EngagementTerm | null;
  short_bid?: boolean | null;
  adversarial_constraints?: string;
  force_llm?: boolean;
  allow_research_plan?: boolean;
  include_exhibits?: boolean;
  hermes_profile?: string;
  research_mode?: string;
  pricing_method?: string;
  billing_rate_override?: number | null;
  engagement_kind?: string | null;
  planning_tier?: string | null;
  planning_scope_override?: PlanningScopeInputs | null;
};

/** Exactly one input: legacy composed text, or an immutable definition snapshot of a source-backed proposal. */
export type WriteFromInputBody =
  | (WriterSettings & { input_text: string; definition_snapshot_id?: never })
  | (WriterSettings & { definition_snapshot_id: string; input_text?: never });

export type ConchStatus = {
  enabled: boolean;
  ok: boolean;
  error?: string | null;
  max_upload_bytes?: number | null;
  approval_required?: boolean | null;
};

export type Recording = {
  id: string;
  filename: string;
  title?: string | null;
  size_bytes: number;
  outcome: "uploading" | "unknown" | "submitted" | "rejected" | "lost" | string;
  job_id?: string | null;
  attempt: number;
  remote_status?: string | null;
  execution_state?: "held" | "queued" | "running" | "cancel_requested" | "interrupted" | "terminal" | string | null;
  approved_attempt?: number | null;
  approved_at?: string | null;
  cancel_requested_at?: string | null;
  error?: string | null;
  stale: boolean;
  transcript_source_ids: string[];
  import_state: "none" | "pending" | "imported" | "failed";
  import_error?: string | null;
};

export type ProposalSource = {
  id: string;
  proposal_id: string;
  kind: "document" | "notes" | "conch_transcript" | string;
  title: string;
  text: string;
  chars: number;
  revision: string;
  service_id?: string | null;
  job_id?: string | null;
  attempt?: number | null;
  duration_seconds?: number | null;
  warnings: string[];
  selected: boolean;
  position: number;
  reviewed: boolean;
  reviewed_at?: string | null;
  archived: boolean;
  supersedes_id?: string | null;
  created_at: string;
};

export type DefinitionPreview = {
  text: string;
  manifest: Array<Record<string, unknown>>;
  definition_hash: string;
  chars: number;
};

export type DefinitionSnapshot = { id: string; definition_hash: string; chars: number };

export type SourceUpdate = { selected?: boolean; position?: number; reviewed?: boolean; archived?: boolean };

// Quote lines, the item catalog and quote terms (internal: unit_cost never reaches a client-facing document).
export type CatalogItem = {
  id: string;
  sku: string | null;
  name: string;
  description: string;
  kind: ItemKind;
  unit: string;
  billing: Billing;
  unit_price: number;
  unit_cost: number | null;
  taxable: boolean;
  default_term_months: number | null;
  deposit_included: boolean;
  active: boolean;
  source: string;
  created_at: string;
  updated_at: string;
};
export type CatalogItemCreate = {
  sku?: string | null;
  name: string;
  description?: string;
  kind: ItemKind;
  unit?: string;
  billing: Billing;
  unit_price: number;
  unit_cost?: number | null;
  taxable?: boolean;
  default_term_months?: number | null;
  deposit_included?: boolean;
  active?: boolean;
};
/** PATCH body: a field left out is unchanged; sku, unit_cost and default_term_months sent as null are cleared. */
export type CatalogItemUpdate = Partial<CatalogItemCreate>;
export type OfferingItemWrite = {
  item_id: string;
  quantity?: number;
  requirement?: "required" | "optional";
  position?: number;
  scope_note?: string;
  unit_price?: number | null;
  term_months?: number | null;
};
export type OfferingItemDetail = {
  id: string;
  offering_id: string;
  item_id: string;
  quantity: number;
  requirement: "required" | "optional";
  position: number;
  scope_note: string;
  unit_price: number | null;
  term_months: number | null;
  item: CatalogItem;
};
/** A line of GET /quote: a stored line (id and unit_cost set) or a projected labor line (id null, no cost). */
export type QuoteLine = {
  id: string | null;
  kind: string;
  name: string;
  description: string;
  unit: string;
  billing: string;
  quantity: number;
  unit_price: number;
  unit_cost: number | null;
  amount: number;
  term_months: number | null;
  periods: number | null;
  contract_value: number;
  taxable: boolean;
  deposit_included: boolean;
  optional: boolean;
  quantity_basis: string;
  scope_ref: string;
  clin: string | null;
};
export type QuoteLineFields = {
  name: string;
  description: string;
  kind: ItemKind;
  unit: string;
  billing: Billing;
  quantity: number;
  unit_price: number;
  unit_cost: number | null;
  taxable: boolean;
  term_months: number | null;
  deposit_included: boolean;
  optional: boolean;
  quantity_basis: string;
  scope_ref: string;
  clin: string | null;
  position: number;
};
/** From a catalog item (item_id plus overrides) or ad hoc (name, kind, billing, unit_price); scope_ref always. */
export type QuoteLineCreate = Partial<QuoteLineFields> & { item_id?: string | null; scope_ref: string };
/** PATCH body: a field left out is unchanged; unit_cost, term_months and clin sent as null are cleared. */
export type QuoteLineUpdate = Partial<QuoteLineFields>;
export type QuoteLineRead = QuoteLineFields & { id: string; proposal_id: string; item_id: string | null };
export type QuoteTerms = {
  term_months: number;
  renewal: "renew" | "month_to_month" | "end";
  deposit_basis: "labor_only" | "one_time_percent" | "contract_value_percent" | "recurring_periods";
  deposit_period: "month" | "quarter" | "half" | "year" | null;
};
export type QuoteTotals = {
  labor_total: number;
  one_time_lines: number;
  one_time_total: number;
  monthly_recurring: number;
  annual_recurring: number;
  first_year_total: number;
  contract_value: number;
  term_months: number;
  labor_deposit: number;
  lines_deposit: number;
  due_at_signing: number;
  advance_percent: number;
  has_taxable: boolean;
};
export type QuotePreset = { label: string; terms: QuoteTerms };
export type Quote = { lines: QuoteLine[]; terms: QuoteTerms; totals: QuoteTotals; presets: QuotePreset[] };
export type QuoteVersionSummary = {
  id: string;
  proposal_id: string;
  number: number;
  reason: string;
  draft_run_id: string | null;
  content_hash: string;
  created_at: string;
};
export type QuoteVersion = QuoteVersionSummary & { content_json: string };

export const api = {
  conchCapabilities: () => request<ConchStatus>("/integrations/conch/capabilities"),
  listRecordings: (proposalId: string) => request<Recording[]>(`/proposals/${proposalId}/recordings`),
  /** Uploads a held recording; never starts it. A 202 means the outcome is unknown and is being reconciled. */
  uploadRecording: (
    proposalId: string,
    file: File,
    hints: { title?: string; language_hint?: string; speaker_count_hint?: number | null } = {},
  ) => {
    const body = new FormData();
    body.append("file", file);
    if (hints.title?.trim()) body.append("title", hints.title.trim());
    if (hints.language_hint?.trim()) body.append("language_hint", hints.language_hint.trim());
    if (hints.speaker_count_hint != null) body.append("speaker_count_hint", String(hints.speaker_count_hint));
    return uploadRequest<Recording>(`/proposals/${proposalId}/recordings`, body);
  },
  /** The only call that starts GPU work: explicit approval of the attempt the user saw. */
  startRecording: (proposalId: string, id: string, attempt: number) =>
    request<Recording>(`/proposals/${proposalId}/recordings/${id}/start`, {
      method: "POST",
      body: JSON.stringify({ attempt, approved: true }),
    }),
  cancelRecording: (proposalId: string, id: string) =>
    request<Recording>(`/proposals/${proposalId}/recordings/${id}/cancel`, { method: "POST" }),
  retryRecording: (proposalId: string, id: string) =>
    request<Recording>(`/proposals/${proposalId}/recordings/${id}/retry`, { method: "POST" }),
  reconcileRecording: (proposalId: string, id: string) =>
    request<Recording>(`/proposals/${proposalId}/recordings/${id}/reconcile`, { method: "POST" }),
  listSources: (proposalId: string) => request<ProposalSource[]>(`/proposals/${proposalId}/sources`),
  addDocumentSource: (proposalId: string, file: File) => {
    const body = new FormData();
    body.append("file", file);
    return uploadRequest<ProposalSource>(`/proposals/${proposalId}/sources/documents`, body);
  },
  /** selected=false creates the note excluded from the definition (text to review first); omitted means selected. */
  addNoteSource: (proposalId: string, note: { title: string; text: string; supersedes_id?: string | null; selected?: boolean }) =>
    request<ProposalSource>(`/proposals/${proposalId}/sources/notes`, { method: "POST", body: JSON.stringify(note) }),
  importRecordingSource: (proposalId: string, jobId: string) =>
    request<ProposalSource>(`/proposals/${proposalId}/sources/recordings`, { method: "POST", body: JSON.stringify({ job_id: jobId }) }),
  updateSource: (proposalId: string, sourceId: string, patch: SourceUpdate) =>
    request<ProposalSource>(`/proposals/${proposalId}/sources/${sourceId}`, { method: "PATCH", body: JSON.stringify(patch) }),
  previewDefinition: (proposalId: string) => request<DefinitionPreview>(`/proposals/${proposalId}/definition`),
  createDefinitionSnapshot: (proposalId: string, expectedHash: string) =>
    request<DefinitionSnapshot>(`/proposals/${proposalId}/definition/snapshots`, {
      method: "POST",
      body: JSON.stringify({ expected_hash: expectedHash }),
    }),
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
  createProposal: (body: { client_id: string; title: string; proposal_template?: "default" | "gov"; project_name?: string; campaign_ids_json?: string; pricing_method?: string; billing_rate_override?: number | null; document_profile?: DocumentProfile; planning_document_kinds?: PlanningDocumentKind[]; bidding_methodology?: BiddingMethodology; max_block_hours?: number | null }) =>
    request<Proposal>("/proposals", { method: "POST", body: JSON.stringify(body) }),
  proposal: (id: string) => request<ProposalDetail>(`/proposals/${id}`),
  updateProposal: (id: string, body: Partial<Pick<Proposal, "proposal_template" | "bid_context" | "gov_attach_msa" | "title" | "project_name" | "status" | "version" | "input_mode" | "notes" | "msa_template" | "campaign_ids_json" | "pricing_method" | "billing_rate_override" | "upwork_safe" | "include_charts" | "include_glance" | "include_visuals" | "hide_scope_limitations" | "msa_fields" | "support_annual_percent" | "payment_terms" | "experience" | "document_profile" | "planning_document_kinds" | "bidding_methodology" | "max_block_hours">>) =>
    request<Proposal>(`/proposals/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  companyProfile: () => request<CompanyProfile>("/company-profile"),
  updateCompanyProfile: (body: CompanyProfile) => request<CompanyProfile>("/company-profile", { method: "PUT", body: JSON.stringify(body) }),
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
    body: WriteFromInputBody,
  ) =>
    request<AgentRun>(
      `/proposals/${id}/agents/write-from-input`,
      { method: "POST", body: JSON.stringify(body) },
      WRITE_TIMEOUT_MS,
    ),
  latestProposalWriterRun: (id: string) => request<AgentRun>(`/proposals/${id}/agents/runs/latest/proposal-writer`),
  proposalRuns: (id: string) => request<AgentRun[]>(`/proposals/${id}/agents/runs`),
  updateProposalDraft: (id: string, body: ProposalDraftUpdate | GovUpdate | MilestoneScopeUpdate) =>
    request<AgentRun>(`/proposals/${id}/agents/draft`, { method: "PATCH", body: JSON.stringify(body) }),
  // A standard-path section regeneration reruns the whole writer crew, so it waits as long as a write.
  regenerateProposalSection: (id: string, body: { section_key: string; instruction?: string }) =>
    request<AgentRun>(
      `/proposals/${id}/agents/draft/regenerate-section`,
      { method: "POST", body: JSON.stringify(body) },
      WRITE_TIMEOUT_MS,
    ),
  tAndM: (id: string, sprint_blocks = 1, hourlyRate?: number) =>
    request<Record<string, unknown>>(`/proposals/${id}/pricing/t-and-m`, {
      method: "POST",
      body: JSON.stringify({ sprint_blocks, hourly_rate: hourlyRate ?? null, deposit_percentage: 0.25 }),
    }),
  planningCatalog: () => request<Record<string, unknown>>("/pricing/planning/catalog"),
  planningQuote: (scope: PlanningScopeInputs, billing_rate: number) =>
    request<PlanningPricingTable>("/pricing/planning/quote", { method: "POST", body: JSON.stringify({ scope, billing_rate }) }),
  planningPricing: (proposalId: string, scope: PlanningScopeInputs, billing_rate?: number | null) =>
    request<Record<string, unknown>>(`/proposals/${proposalId}/pricing/planning`, {
      method: "POST",
      body: JSON.stringify({ scope, billing_rate: billing_rate ?? null }),
    }),
  planningDocumentCatalog: (proposalId: string) =>
    request<PlanningCatalog>(`/proposals/${proposalId}/planning-documents/catalog`),
  planningDocuments: (proposalId: string) =>
    request<PlanningDocument[]>(`/proposals/${proposalId}/planning-documents`),
  updatePlanningDocumentSettings: (proposalId: string, body: PlanningSettingsUpdate) =>
    request<PlanningSettings>(`/proposals/${proposalId}/planning-documents/settings`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  generatePlanningDocuments: (proposalId: string, body: PlanningGenerateRequest) =>
    request<WriteJob>(`/proposals/${proposalId}/planning-documents/generate?background=true`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  writeJob: (proposalId: string, jobId: string) =>
    request<WriteJob>(`/proposals/${proposalId}/agents/write-jobs/${jobId}`),
  planningDocument: (proposalId: string, documentId: string) =>
    request<PlanningDocument>(`/proposals/${proposalId}/planning-documents/${documentId}`),
  editPlanningDocument: (
    proposalId: string,
    documentId: string,
    content: Record<string, unknown>,
    expectedVersion?: number,
  ) =>
    request<PlanningDocument>(`/proposals/${proposalId}/planning-documents/${documentId}`, {
      method: "PUT",
      body: JSON.stringify({ content, channel: "owner", ...(expectedVersion === undefined ? {} : { expected_version: expectedVersion }) }),
    }),
  reviewPlanningDocument: (proposalId: string, documentId: string, channel: "owner" | "agent" = "owner") =>
    request<PlanningDocument>(`/proposals/${proposalId}/planning-documents/${documentId}/review`, {
      method: "POST",
      body: JSON.stringify({ channel }),
    }),
  setPlanningDocumentSelection: (proposalId: string, documentId: string, selected: boolean) =>
    request<PlanningDocument>(`/proposals/${proposalId}/planning-documents/${documentId}/selection`, {
      method: "POST",
      body: JSON.stringify({ selected }),
    }),
  planningDocumentDownload: (proposalId: string, documentId: string, format: PlanningDownloadFormat) =>
    requestText(`/proposals/${proposalId}/planning-documents/${documentId}/download?format=${encodeURIComponent(format)}`),
  planningDocumentDownloadUrl: (proposalId: string, documentId: string, format: PlanningDownloadFormat) =>
    `${API_BASE}/proposals/${proposalId}/planning-documents/${documentId}/download?format=${encodeURIComponent(format)}`,
  createJiraEngineRun: (proposalId: string, documentId: string, versionId: string) =>
    request<EngineRun>(`/proposals/${proposalId}/planning-documents/${documentId}/versions/${versionId}/engine-run`, { method: "POST" }),
  markdown: (id: string, force = false) => request<GeneratedDocument>(`/proposals/${id}/documents/markdown${force ? "?force=true" : ""}`, { method: "POST" }),
  pdf: (id: string, force = false) => request<GeneratedDocument>(`/proposals/${id}/documents/pdf${force ? "?force=true" : ""}`, { method: "POST" }),
  docx: (id: string, force = false) => request<GeneratedDocument>(`/proposals/${id}/documents/docx${force ? "?force=true" : ""}`, { method: "POST" }),
  checkExport: (id: string, format: "markdown" | "pdf" | "docx") => request<CheckReport>(`/proposals/${id}/documents/check?format=${format}`, { method: "POST" }),
  exportChecks: () => request<ExportCheckInfo[]>("/company-profile/export-checks"),
  engineRuns: (proposalId: string) => request<EngineRunSummary[]>(`/proposals/${proposalId}/engine-runs`),
  engineRun: (proposalId: string, runId: string) => request<EngineRun>(`/proposals/${proposalId}/engine-runs/${runId}`),
  adoptEngineRun: (proposalId: string, runId: string) => request<EngineRun>(`/proposals/${proposalId}/engine-runs/${runId}/adopt`, { method: "POST" }),
  engineOfferStatus: (proposalId: string) => request<EngineOfferStatus>(`/proposals/${proposalId}/engine-offer`),
  setEngineOffer: (proposalId: string, runId: string, rowId: string, exceptionReason?: string) =>
    request<{ run_id: string; row_id: string }>(`/proposals/${proposalId}/engine-offer`, {
      method: "PUT",
      body: JSON.stringify(exceptionReason === undefined ? { run_id: runId, row_id: rowId } : { run_id: runId, row_id: rowId, exception_reason: exceptionReason }),
    }),
  estimateBaseline: (proposalId: string, baselineId: string) =>
    request<EstimateBaseline>(`/proposals/${proposalId}/estimate-baselines/${baselineId}`),
  engineRunCalculations: (proposalId: string, runId: string, nodeId?: string) =>
    request<EngineCalculationsPage>(`/proposals/${proposalId}/engine-runs/${runId}/calculations${nodeId ? `?node_id=${encodeURIComponent(nodeId)}` : ""}`),
  verifyEngineRun: (proposalId: string, runId: string) => request<EngineVerify>(`/proposals/${proposalId}/engine-runs/${runId}/verify`),
  replayEngineRun: (proposalId: string, runId: string) => request<EngineReplay>(`/proposals/${proposalId}/engine-runs/${runId}/replay`, { method: "POST" }),
  getEngineRunFindings: (proposalId: string, runId: string) => request<EngineRunFindings>(`/proposals/${proposalId}/engine-runs/${runId}/findings`),
  listEngineChecks: (proposalId: string, runId: string) => request<EngineCheck[]>(`/proposals/${proposalId}/engine-runs/${runId}/checks`),
  reconcileEngineCheck: (proposalId: string, checkId: string, body: { explanation: string; action: ReconcileAction }) =>
    request<EngineCheckReconciliation>(`/proposals/${proposalId}/estimate-checks/${checkId}/reconcile`, { method: "POST", body: JSON.stringify(body) }),
  listAiAssumptions: () => request<AiAssumptionCatalog>("/estimation/ai-assumptions"),
  listComputePrices: () => request<ComputePriceCatalog>("/estimation/compute-prices"),
  createEstimateComparison: (proposalId: string, body: CreateEstimateComparisonInput) =>
    request<EstimateComparison>(`/proposals/${proposalId}/estimate-comparisons`, { method: "POST", body: JSON.stringify(body) }),
  getEstimateComparison: (proposalId: string, comparisonId: string) =>
    request<EstimateComparison>(`/proposals/${proposalId}/estimate-comparisons/${comparisonId}`),
  listEstimateComparisons: (proposalId: string) =>
    request<EstimateComparison[]>(`/proposals/${proposalId}/estimate-comparisons`),
  clearEngineOffer: (proposalId: string) => request<{ offer: null }>(`/proposals/${proposalId}/engine-offer`, { method: "DELETE" }),
  session: () => request<SessionInfo>("/session"),
  previewUrl: (proposalId: string, revision = "") =>
    `${API_BASE}/proposals/${proposalId}/documents/preview${revision ? `?revision=${encodeURIComponent(revision)}` : ""}`,
  downloadUrl: (proposalId: string, documentId: string) => `${API_BASE}/proposals/${proposalId}/documents/${documentId}`,
  reviewConfig: () => request<ReviewConfig>("/adversarial/config"),
  updateReviewConfig: (body: ReviewConfig) => request<ReviewConfig>("/adversarial/config", { method: "PUT", body: JSON.stringify(body) }),
  reviewPreflight: () => request<ReviewPreflight>("/adversarial/preflight", { method: "POST" }),
  hermesHealth: (profile?: string) =>
    request<HermesHealth>(`/llm/hermes/health${profile ? `?profile=${encodeURIComponent(profile)}` : ""}`),
  llmUsage: (params: { since?: string; until?: string; proposal_id?: string } = {}) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, v]) => v) as [string, string][]).toString();
    return request<LlmUsage>(`/llm/usage${query ? `?${query}` : ""}`);
  },
  llmUsageCalls: (params: { proposal_id?: string; panel_id?: string; agent_run_id?: string; limit?: number } = {}) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, v]) => v).map(([k, v]) => [k, String(v)])).toString();
    return request<LlmCall[]>(`/llm/usage/calls${query ? `?${query}` : ""}`);
  },
  llmStatus: () => request<LlmStatus>("/llm/status"),
  modelBindings: () => request<ModelBindings>("/llm/model-bindings"),
  rotateModels: (body: SaveModelBindings) =>
    request<ModelRotationRequest>("/llm/model-rotation", { method: "POST", body: JSON.stringify(body) }),
  modelPresets: () => request<ModelPresets>("/llm/model-presets"),
  applyPreset: (preset: string) =>
    request<{ id: string }>("/llm/model-presets/apply", { method: "POST", body: JSON.stringify({ preset }) }),
  modelRotationStatus: (id: string) => request<ModelRotationStatus>(`/llm/model-rotation/${encodeURIComponent(id)}`),
  prepareLayout: (proposalId: string) =>
    request<{ run_id: string; state: string }>(`/proposals/${proposalId}/layout/prepare`, { method: "POST" }),
  layoutStatus: (proposalId: string) => request<LayoutStatus>(`/proposals/${proposalId}/layout`),
  automaticReview: (proposalId: string, runId?: string) =>
    request<AutomaticReview>(`/proposals/${proposalId}/automatic-review${runId ? `?run_id=${encodeURIComponent(runId)}` : ""}`),
  reviewPanels: (proposalId: string) => request<ReviewPanel[]>(`/proposals/${proposalId}/adversarial-reviews`),
  visuals: (proposalId: string) => request<VisualState>(`/proposals/${proposalId}/visuals`),
  generateVisuals: (proposalId: string) =>
    request<VisualState>(`/proposals/${proposalId}/visuals/generate`, { method: "POST", body: JSON.stringify({ actor: "owner" }) }),
  regenerateVisual: (proposalId: string, slot: string, scene?: string) =>
    request<VisualState>(`/proposals/${proposalId}/visuals/${slot}/regenerate`, { method: "POST", body: JSON.stringify({ ...(scene ? { scene } : {}), actor: "owner" }) }),
  updateVisualSlot: (proposalId: string, slot: string, body: { scene?: string; caption?: string; skipped?: boolean }) =>
    request<VisualState>(`/proposals/${proposalId}/visuals/${slot}`, { method: "PUT", body: JSON.stringify({ ...body, actor: "owner" }) }),
  pickVisual: (proposalId: string, slot: string, candidateId: string | null) =>
    request<VisualState>(`/proposals/${proposalId}/visuals/${slot}/pick`, { method: "POST", body: JSON.stringify({ candidate_id: candidateId, actor: "owner" }) }),
  retryCover: (proposalId: string, scene?: string) =>
    request<VisualState>(`/proposals/${proposalId}/visuals/cover/retry`, { method: "POST", body: JSON.stringify(scene ? { scene } : {}) }),
  startReview: (proposalId: string, body: StartReviewBody) =>
    request<ReviewPanel>(`/proposals/${proposalId}/adversarial-reviews`, { method: "POST", body: JSON.stringify(body) }),
  cancelReview: (proposalId: string, panelId: string) =>
    request<ReviewPanel>(`/proposals/${proposalId}/adversarial-reviews/${panelId}/cancel`, { method: "POST" }),
  answerReviewFinding: (proposalId: string, panelId: string, findingId: string, answer: string) =>
    request<Record<string, unknown>>(`/proposals/${proposalId}/adversarial-reviews/${panelId}/findings/${findingId}/answer`, {
      method: "POST",
      body: JSON.stringify({ answer }),
    }),
  answerReviewCluster: (proposalId: string, panelId: string, clusterKey: string, answer: string) =>
    request<{ recorded: boolean; cluster_key: string; members: number; answer_status: AnswerStatus }>(
      `/proposals/${proposalId}/adversarial-reviews/${panelId}/clusters/${encodeURIComponent(clusterKey)}/answer`,
      { method: "POST", body: JSON.stringify({ answer }) },
    ),
  applyReviewAnswers: (proposalId: string, panelId: string) =>
    request<{ pass_id: string; status: string }>(`/proposals/${proposalId}/adversarial-reviews/${panelId}/answers/apply`, { method: "POST" }),
  reviewReportUrl: (proposalId: string, panelId: string) => `${API_BASE}/proposals/${proposalId}/adversarial-reviews/${panelId}/report`,
  reviewPacketUrl: (proposalId: string, panelId: string, roundId: string) =>
    `${API_BASE}/proposals/${proposalId}/adversarial-reviews/${panelId}/rounds/${roundId}/packet`,
  catalogItems: (params: { kind?: string; active?: boolean; q?: string } = {}) => {
    const query = new URLSearchParams();
    if (params.kind) query.set("kind", params.kind);
    if (params.active !== undefined) query.set("active", String(params.active));
    if (params.q?.trim()) query.set("q", params.q.trim());
    const text = query.toString();
    return request<CatalogItem[]>(`/catalog/items${text ? `?${text}` : ""}`);
  },
  catalogItem: (id: string) => request<CatalogItem>(`/catalog/items/${id}`),
  createCatalogItem: (body: CatalogItemCreate) =>
    request<CatalogItem>("/catalog/items", { method: "POST", body: JSON.stringify(body) }),
  /** Send only the changed fields; null clears sku, unit_cost or default_term_months. */
  updateCatalogItem: (id: string, patch: CatalogItemUpdate) =>
    request<CatalogItem>(`/catalog/items/${id}`, { method: "PATCH", body: JSON.stringify(patch) }),
  deleteCatalogItem: (id: string) => request<void>(`/catalog/items/${id}`, { method: "DELETE" }),
  offeringItems: (key: string) => request<OfferingItemDetail[]>(`/offerings/${encodeURIComponent(key)}/items`),
  putOfferingItem: (key: string, itemId: string, body: OfferingItemWrite) =>
    request<OfferingItemDetail>(`/offerings/${encodeURIComponent(key)}/items/${itemId}`, { method: "PUT", body: JSON.stringify(body) }),
  deleteOfferingItem: (key: string, itemId: string) =>
    request<void>(`/offerings/${encodeURIComponent(key)}/items/${itemId}`, { method: "DELETE" }),
  quote: (proposalId: string) => request<Quote>(`/proposals/${proposalId}/quote`),
  addQuoteLine: (proposalId: string, body: QuoteLineCreate) =>
    request<QuoteLineRead>(`/proposals/${proposalId}/quote/lines`, { method: "POST", body: JSON.stringify(body) }),
  /** Send only the changed fields; null clears unit_cost, term_months or clin. */
  updateQuoteLine: (proposalId: string, lineId: string, patch: QuoteLineUpdate) =>
    request<QuoteLineRead>(`/proposals/${proposalId}/quote/lines/${lineId}`, { method: "PATCH", body: JSON.stringify(patch) }),
  deleteQuoteLine: (proposalId: string, lineId: string) =>
    request<void>(`/proposals/${proposalId}/quote/lines/${lineId}`, { method: "DELETE" }),
  reorderQuoteLines: (proposalId: string, lineIds: string[]) =>
    request<Quote>(`/proposals/${proposalId}/quote/lines/order`, { method: "PUT", body: JSON.stringify({ line_ids: lineIds }) }),
  setQuoteTerms: (proposalId: string, terms: QuoteTerms) =>
    request<Quote>(`/proposals/${proposalId}/quote/terms`, { method: "PUT", body: JSON.stringify(terms) }),
  applyOfferingItems: (proposalId: string) =>
    request<Quote>(`/proposals/${proposalId}/quote/apply-offering`, { method: "POST" }),
  freezeQuote: (proposalId: string, reason = "manual") =>
    request<QuoteVersion>(`/proposals/${proposalId}/quote/versions`, { method: "POST", body: JSON.stringify({ reason }) }),
  quoteVersions: (proposalId: string) => request<QuoteVersionSummary[]>(`/proposals/${proposalId}/quote/versions`),
  quoteVersion: (proposalId: string, number: number) => request<QuoteVersion>(`/proposals/${proposalId}/quote/versions/${number}`),
};
