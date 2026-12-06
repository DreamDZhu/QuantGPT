/**
 * PIT 只读面板 API 封装（T32）。
 * 形状对齐 quantgpt/routes/pit.py 的真实响应（GET /api/v1/pit/status、/api/v1/pit/catalog）。
 * 所有字段按「可能缺失」处理：缺面板/缺 meta 时后端返回 available=false + reason，不抛 404/500，
 * 前端必须照实显示「未提供」，不得猜数字。
 */

const BASE = "/api/v1/pit";

async function getJson(path: string): Promise<any> {
  const res = await fetch(`${BASE}${path}`);
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${text || res.statusText}`);
  }
  return res.json();
}

/** 双语块（后端 catalog 的 label / note / description 都是 {zh,en}）。 */
export interface BiText {
  zh?: string;
  en?: string;
}

// ─── /status ─────────────────────────────────────────────────────
export interface PitStatusCache {
  hit?: boolean;
  ttl_seconds?: number | null;
  cached_at?: string | null;
  scans_total?: number | null;
}

export interface PitStatus {
  available: boolean;
  reason?: string | null;
  rows?: number | null;
  codes?: number | null;
  indicators?: number | null;
  window?: (number | string | null)[] | null;
  last_ann_date?: number | string | null;
  future_violations?: number | null;
  generated_at?: string | null;
  schema_version?: string | null;
  meta_available?: boolean;
  meta_indicators?: number | null;
  coverage_rule?: string | null;
  build_mode?: string | null;
  last_build_at?: string | null;
  degradation_note?: string | null;
  cache?: PitStatusCache;
}

// ─── /catalog ────────────────────────────────────────────────────
export interface PitCoverage {
  periods?: number | null;
  usable_periods?: number | null;
  latest_period?: number | string | null;
  latest_coverage?: number | null;
  latest_financial_coverage?: number | null;
}

export type PitKind = "pit" | "daily_derived" | string;

export interface PitIndicator {
  name: string;
  category?: string | null;
  kind?: PitKind;
  formula?: string | null;
  source_tables?: string[] | null;
  unit?: string | null;
  aliases?: string[] | null;
  description?: BiText | null;
  coverage?: PitCoverage | null;
  usable?: boolean | null;
}

export interface PitCategory {
  id: string;
  label?: BiText | null;
  note?: BiText | null;
  indicator_count?: number | null;
  indicators?: PitIndicator[] | null;
}

export interface PitDerivedSource {
  zh?: string;
  en?: string;
  primary?: string | null;
  fallback?: string | null;
}

export interface PitValuationDaily {
  fields?: string[] | null;
  deriver?: string | null;
  raw_close?: BiText | null;
  sources?: Record<string, PitDerivedSource> | null;
  pit_panel_note?: BiText | null;
}

export interface PitTotals {
  categories?: number | null;
  indicators?: number | null;
  pit?: number | null;
  daily_derived?: number | null;
}

export interface PitCatalog {
  available: boolean;
  reason?: string | null;
  schema_version?: string | null;
  coverage_source?: string | null;
  categories?: PitCategory[] | null;
  totals?: PitTotals | null;
  missing_coverage_from_meta?: string[] | null;
  valuation_daily?: PitValuationDaily | null;
  missing_semantics?: BiText | null;
}

// ─── fetchers ────────────────────────────────────────────────────
export function fetchPitStatus(refresh = false): Promise<PitStatus> {
  return getJson(`/status${refresh ? "?refresh=true" : ""}`);
}

export function fetchPitCatalog(): Promise<PitCatalog> {
  return getJson("/catalog");
}

export interface PitPanelData {
  status: PitStatus | null;
  catalog: PitCatalog | null;
  /** 每个端点各自的失败原因；两个都失败才是「整页不可用」。 */
  errors: { status?: string; catalog?: string };
}

/**
 * 两个端点并行取（Promise.allSettled）：一个失败不影响另一个渲染，
 * 失败原因原样带回来供页面显示「可重试」。
 */
export async function fetchPitPanel(refresh = false): Promise<PitPanelData> {
  const [status, catalog] = await Promise.allSettled([
    fetchPitStatus(refresh),
    fetchPitCatalog(),
  ]);
  const errors: { status?: string; catalog?: string } = {};
  if (status.status === "fulfilled") {
    // fulfilled 分支再取一次 value 会丢类型收窄，显式判空
    errors.status = undefined;
  } else {
    errors.status = reasonText(status.reason);
  }
  if (catalog.status === "fulfilled") {
    errors.catalog = undefined;
  } else {
    errors.catalog = reasonText(catalog.reason);
  }
  return {
    status: status.status === "fulfilled" ? (status.value as PitStatus) : null,
    catalog: catalog.status === "fulfilled" ? (catalog.value as PitCatalog) : null,
    errors,
  };
}

function reasonText(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason);
}
