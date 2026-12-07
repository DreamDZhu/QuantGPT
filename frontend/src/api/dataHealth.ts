/**
 * 数据健康 v2 API 封装（T6）。
 * 形状对齐 quantgpt/routes/data_health.py 的真实响应；所有字段按“可能缺失”处理，
 * 前端不得假设某个数据集一定存在。
 */

const BASE = "/api/v1/data-health";

async function getJson(path: string): Promise<any> {
  const res = await fetch(`${BASE}${path}`);
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${text || res.statusText}`);
  }
  return res.json();
}

// ─── 通用小块 ─────────────────────────────────────────────────────
export interface DhState {
  available?: boolean;
  path?: string | null;
  reason?: string | null;
  windows_total?: number | null;
  done_batches?: number | null;
  failed_batches?: number | null;
}

export interface DhNamedItem {
  available?: boolean;
  index_code?: string | null;
  path?: string | null;
  rows?: number | null;
  records?: number | null;
  current_members?: number | null;
  first?: number | string | null;
  last?: number | string | null;
  first_indate?: number | null;
  last_indate?: number | null;
  state?: DhState | null;
  reason?: string | null;
}

export interface DhStats {
  n: number;
  median: number | null;
  p95: number | null;
  max: number | null;
}

// ─── /summary（保留） ─────────────────────────────────────────────
export interface Summary {
  /** T10：回测表单默认日期口径（结束日 = 镜像最新交易日，前端不得写死日期） */
  min_start_date?: string | null;
  default_start_date?: string | null;
  default_end_date?: string | null;
  built_at: string | null;
  files: number | null;
  total_rows: number | null;
  codes_in_snapshot: number;
  codes_in_mirror: number;
  missing_count: number;
  missing_from_mirror: string[];
  extra_in_mirror?: number;
  first_year_histogram: Record<string, number>;
  latest_date: string | null;
  short_history_count: number;
  short_history_sample: { code: string; rows: number; first: number | null }[];
  audit: {
    file: string | null;
    mtime: number | null;
    anomaly_files: number | null;
    latest_date: string | null;
  };
  /** 方案A：停牌占位行单列，不与真异常混算 */
  placeholder_rows: number | null;
  placeholder: PlaceholderStats;
}

export interface PlaceholderKindLabels {
  zh?: string;
  en?: string;
}

export interface PlaceholderStats {
  available: boolean;
  reason?: string | null;
  source?: string | null;
  generated_at?: string | number | null;
  rows: number | null;
  files?: number | null;
  files_scanned?: number | null;
  rows_scanned?: number | null;
  by_kind?: Record<string, number>;
  by_year?: Record<string, { total?: number; ohl_zero?: number; zero_volume_frozen?: number }>;
  unclassified_zero_volume?: number | null;
  unmarked_placeholder_rows?: number | null;
  samples?: {
    file?: string;
    code?: string;
    date?: number;
    kind?: string;
    open?: number | null;
    high?: number | null;
    low?: number | null;
    close?: number | null;
    volume?: number | null;
  }[];
  definition?: { zh: string; en: string } | Record<string, string>;
  kind_labels?: Record<string, PlaceholderKindLabels>;
}

export interface Anomaly {
  code: string;
  ohlc_violations?: number;
  error?: string;
  kind?: string;
}

export interface AnomaliesPayload {
  count: number;
  true_anomaly_rows?: number;
  items: Anomaly[];
  definition?: string;
  definition_en?: string;
  placeholder_rows: number | null;
  placeholder: PlaceholderStats;
}

// ─── /sources ─────────────────────────────────────────────────────
export interface StockdbSource {
  role?: string;
  available?: boolean;
  mirror_dir?: string | null;
  meta?: {
    available?: boolean;
    path?: string | null;
    reason?: string | null;
    built_at?: string | null;
    files?: number | null;
    rows?: number | null;
    mode?: string | null;
    age_hours?: number | null;
  };
  daily?: {
    available?: boolean;
    dir?: string | null;
    files?: number | null;
    rows?: number | null;
    latest?: number | null;
    start?: number | null;
    end?: number | null;
    coverage?: {
      daily_start?: number | null;
      daily_end?: number | null;
      codes_with_data?: number | null;
      note?: string | null;
    } | null;
    reason?: string | null;
  };
  panel?: {
    available?: boolean;
    dir?: string | null;
    files?: number | null;
    years?: number[] | null;
    reason?: string | null;
  };
  minute?: {
    available?: boolean;
    dir?: string | null;
    files?: number | null;
    rows?: number | null;
    by_design?: boolean;
    reason?: string | null;
  };
  adjustment?: {
    available?: boolean;
    method?: string | null;
    columns?: string[] | null;
    factor_column?: string | null;
    note?: string | null;
    reason?: string | null;
  };
  codes?: { snapshot?: number | null; mirror?: number | null };
  missing?: { count?: number | null; sample?: string[] | null };
}

export interface XingyaoSource {
  role?: string;
  available?: boolean;
  base_url?: string | null;
  health?: {
    online?: boolean;
    latency_ms?: number | null;
    reason?: string | null;
    detail?: Record<string, unknown> | null;
  };
  minute_60m?: {
    available?: boolean;
    dir?: string | null;
    files?: number | null;
    rows?: number | null;
    first?: string | null;
    last?: string | null;
    built_at?: string | null;
    meta_available?: boolean;
    state?: DhState | null;
    note?: string | null;
    reason?: string | null;
  };
  index_constituent?: {
    available?: boolean;
    dir?: string | null;
    as_of?: number | null;
    rule?: string | null;
    items?: Record<string, DhNamedItem> | null;
    reason?: string | null;
  };
  benchmark?: {
    available?: boolean;
    dir?: string | null;
    items?: Record<string, DhNamedItem> | null;
    reason?: string | null;
  };
  financials?: {
    available?: boolean;
    dir?: string | null;
    items?: Record<string, DhNamedItem> | null;
    reason?: string | null;
  };
  fundamentals_pit?: {
    available?: boolean;
    panel_path?: string | null;
    panel_rows?: number | null;
    meta?: {
      available?: boolean;
      path?: string | null;
      reason?: string | null;
      generated_at?: string | null;
      window?: (number | string)[] | null;
      coverage_rule?: string | null;
      indicator_count?: number | null;
      periods_total?: number | null;
      periods_usable?: number | null;
      indicators_with_usable?: number | null;
    } | null;
    reason?: string | null;
  };
  fundamentals_snapshots?: {
    available?: boolean;
    dir?: string | null;
    items?: {
      period?: string | null;
      available?: boolean;
      rows?: number | null;
      path?: string | null;
      state_available?: boolean;
      reason?: string | null;
    }[] | null;
    reason?: string | null;
  };
}

export interface BaostockSource {
  role?: string;
  available?: boolean;
  date?: string | null;
  used?: number | null;
  limit?: number | null;
  remaining?: number | null;
  blocked_until?: number | null;
  blocked_until_iso?: string | null;
  blocked_now?: boolean;
  year_blacklist_events?: number | null;
  state_file?: string | null;
  reason?: string | null;
}

export interface SourcesResponse {
  available: boolean;
  generated_at?: number;
  ttl_seconds?: number;
  cache_age_seconds?: number | null;
  data_root?: Record<string, string>;
  problems?: string[];
  sources?: {
    stockdb?: StockdbSource;
    xingyao?: XingyaoSource;
    baostock?: BaostockSource;
  };
}

// ─── /sync-status ─────────────────────────────────────────────────
export interface SyncStatusResponse {
  available: boolean;
  generated_at?: number;
  expected_schedule?: string | null;
  problems?: string[];
  sync_status?: {
    available?: boolean;
    has_run?: boolean;
    path?: string | null;
    reason?: string | null;
    ran_at?: string | null;
    started_at?: string | null;
    date?: string | number | null;
    duration_seconds?: number | null;
    steps?: Record<string, { status?: string; detail?: string; error?: string } & Record<string, unknown>>;
    failed_steps?: string[];
    extra_fields?: string[];
  };
  mirror?: {
    available?: boolean;
    built_at?: string | null;
    age_hours?: number | null;
    files?: number | null;
    rows?: number | null;
    latest_date?: number | null;
    panel_years?: number[] | null;
    missing_count?: number | null;
    reason?: string | null;
  };
  xingyao_60m?: {
    available?: boolean;
    built_at?: string | null;
    files?: number | null;
    rows?: number | null;
    first?: string | null;
    last?: string | null;
    state?: DhState | null;
    reason?: string | null;
  };
  baostock?: BaostockSource;
}

// ─── /compare ─────────────────────────────────────────────────────
export interface CompareWorst {
  code: string;
  date?: number | null;
  close_rel?: number | null;
  volume_rel?: number | null;
  amount_rel?: number | null;
  max_rel?: number | null;
}

export interface CompareResult {
  available: boolean;
  reason?: string | null;
  error?: string | null;
  date?: number | null;
  source?: string | null;
  codes_requested?: number;
  codes_returned?: number;
  sample_codes?: number;
  rows_compared?: number;
  skipped?: { no_xingyao_row?: number; no_mirror_row?: number };
  close?: DhStats;
  volume?: DhStats;
  amount?: DhStats;
  worst?: CompareWorst[];
  worst_rank_basis?: string | null;
  flagged_over_1pct?: number;
  ttl_seconds?: number;
  cached?: boolean;
  cache_age_seconds?: number;
  generated_at?: number;
}

// ─── fetchers ─────────────────────────────────────────────────────
/**
 * 回测表单的默认日期（T10）：从 /summary 取 min_start_date / default_start_date /
 * default_end_date。接口不可用或字段缺失时返回 null，由调用方决定回退。
 */
export interface DateDefaults {
  minStartDate: string | null;
  start: string | null;
  end: string | null;
}

export async function fetchDateDefaults(): Promise<DateDefaults> {
  try {
    const body = (await getJson("/summary")) as Summary;
    return {
      minStartDate: body?.min_start_date ?? null,
      start: body?.default_start_date ?? null,
      end: body?.default_end_date ?? null,
    };
  } catch {
    return { minStartDate: null, start: null, end: null };
  }
}

export function fetchSummary(refresh = false): Promise<Summary> {
  return getJson(`/summary${refresh ? "?refresh=true" : ""}`);
}

export function fetchSources(refresh = false): Promise<SourcesResponse> {
  return getJson(`/sources${refresh ? "?refresh=true" : ""}`);
}

export function fetchSyncStatus(): Promise<SyncStatusResponse> {
  return getJson("/sync-status");
}

export function fetchCompare(date: string, sample: number, refresh = false): Promise<CompareResult> {
  const params = new URLSearchParams();
  if (date) params.set("date", date);
  params.set("sample", String(sample));
  if (refresh) params.set("refresh", "true");
  return getJson(`/compare?${params.toString()}`);
}

export async function fetchAnomalies(limit = 50): Promise<AnomaliesPayload> {
  const body = await getJson(`/anomalies?limit=${limit}`);
  const placeholder: PlaceholderStats = body?.placeholder ?? {
    available: false,
    reason: "response has no placeholder block",
    rows: null,
  };
  return {
    count: Number(body?.count ?? 0),
    true_anomaly_rows: Number(body?.true_anomaly_rows ?? 0),
    items: Array.isArray(body?.items) ? body.items : [],
    definition: body?.definition,
    definition_en: body?.definition_en,
    placeholder_rows: body?.placeholder_rows ?? placeholder.rows ?? null,
    placeholder,
  };
}

export async function runMirrorAudit(): Promise<void> {
  const res = await fetch(`${BASE}/audit`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${text || res.statusText}`);
  }
}
