// Mirror of the JSON emitted by /v2/api/overview. The shape is a pure transcription of
// metsuke.viewmodel.overview.OverviewModel via to_jsonable, wrapped with request/freshness
// metadata by metsuke.dashboard2.web.overview_payload. Keep this in lock-step with the
// committed test/fixture.json (which is generated from the real serializer).

export interface Money {
  raw: number | null;
  display: string;
}

export interface Comparison {
  current: number;
  previous: number;
  percent_change: number | null;
  display: string;
}

export interface Kpi {
  name: string;
  value: number;
  display: string;
  subdisplay: string | null;
  comparison: Comparison;
}

export interface CostPart {
  name: string;
  amount: Money;
}

export interface DailyCost {
  day: string;
  amount: Money;
  selected: boolean;
}

export interface RankedPrompt {
  prompt_id: string;
  session_id: string;
  project: string | null;
  ts: number;
  text: string | null;
  request_count: number;
  context_peak: number;
  amount: Money;
  dominant_term: string;
}

export interface RankedSession {
  session_id: string;
  project: string | null;
  first_ts: number;
  last_ts: number;
  request_count: number;
  prompt_count: number;
  amount: Money;
  cache_rebuild_amount: Money;
}

export interface CacheRebuild {
  cause: string;
  request_count: number;
  amount: Money;
}

export interface NextCheck {
  kind: "prompt" | "session";
  target_id: string;
  amount: Money;
  label: string;
  note: string;
}

export interface WindowModel {
  start: string;
  end: string;
  project: string | null;
  provider: string | null;
  label: string;
}

export interface OverviewModel {
  window: WindowModel;
  previous_window: WindowModel;
  timezone: string;
  kpis: Kpi[];
  daily_costs: DailyCost[];
  cost_parts: CostPart[];
  provider_costs: CostPart[];
  top_prompts: RankedPrompt[];
  top_prompt_count: number;
  prompt_total_amount: Money;
  top_sessions: RankedSession[];
  top_session_count: number;
  session_total_amount: Money;
  cache_rebuilds: CacheRebuild[];
  next_checks: NextCheck[];
  unknown_cost_request_count: number;
  assumed_price_cost: Money;
  assumed_price_models: string[];
}

export interface RequestMeta {
  view: string;
  id?: string;
  preset: string;
  from: string;
  to: string;
  project: string | null;
  provider: string | null;
  limit: number;
  order: string;
  canonical_query: string;
}

export interface Freshness {
  stale: boolean;
  last_ingest: number | null;
  age_seconds: number | null;
}

export interface OverviewResponse {
  request: RequestMeta;
  freshness: Freshness;
  model: OverviewModel;
}

// --- Serialized node tree (period / dist) ------------------------------------
// A pure transcription of metsuke.viewmodel.common's Node/Cell/Column/Row via to_jsonable.
// The Python view models (period.query / dist.query) return a LegacyViewModel whose `body`
// is a Node tree; the client renders it generically with the NodeView component. Keep this
// in lock-step with the committed test/fixture-{period,dist}.json (real-serializer output).

export interface SNode {
  kind: string;
  args: unknown[];
  kwargs: Record<string, unknown>;
}

export interface SColumn {
  label: string;
  cls: string;
  sortable: boolean;
  sort_dir: string;
}

export interface SCell {
  text: string | Money;
  cls: string;
  sort: string | number | null;
  title: string | null;
  bar: number | null;
  content: SNode | null;
  clip: string;
  dot: string | null;
  warn: boolean;
}

export interface SRow {
  cells: SCell[];
  highlight: boolean;
}

export interface NodeViewModel {
  title: string;
  period: string;
  total: SNode | string;
  body: SNode;
  timezone: string;
}

export interface ViewResponse {
  request: RequestMeta;
  freshness: Freshness;
  model: NodeViewModel;
}

export interface PromptRequest {
  request_id: string;
  ts: number;
  model: string | null;
  agent_id: string | null;
  input_tok: number | null;
  cache_read_tok: number | null;
  cache_w5m_tok: number | null;
  cache_w1h_tok: number | null;
  output_tok: number | null;
  interrupted: boolean;
  tool_count: number;
  amount: Money;
}

export interface PromptModel {
  prompt_id: string;
  session_id: string;
  text: string | null;
  timezone: string;
  amount: Money;
  unknown_cost_request_count: number;
  dominant: { term: string; share_pct: number };
  requests: PromptRequest[];
}

export interface SessionPrompt {
  prompt_id: string;
  ts: number;
  text: string | null;
  request_count: number;
  amount: Money;
  unknown_cost_request_count: number;
}

export interface SessionModel {
  session_id: string;
  project: string | null;
  first_ts: number;
  last_ts: number;
  timezone: string;
  request_count: number;
  amount: Money;
  unknown_cost_request_count: number;
  models: Array<[string, number]>;
  prompts: SessionPrompt[];
}

interface DetailEnvelope<T> {
  request: RequestMeta;
  freshness: Freshness;
  model: T;
  csrf_token: string | null;
}

export type PromptResponse = DetailEnvelope<PromptModel>;
export type SessionResponse = DetailEnvelope<SessionModel>;
