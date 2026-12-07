import type { BacktestMetrics } from "../types/backtest";

/** T11：因子库新前缀（旧前缀 /api/v1/factor-library 后端仍兼容）。 */
const BASE = "/api/v1/factors";

export type FactorCategory =
  | "momentum"
  | "reversal"
  | "volatility"
  | "volume_price"
  | "fundamental"
  | "custom";

export const FACTOR_CATEGORIES: FactorCategory[] = [
  "momentum",
  "reversal",
  "volatility",
  "volume_price",
  "fundamental",
  "custom",
];

export interface FactorReportLink {
  id: string;
  factor_id: string;
  task_id: string;
  report_url: string | null;
  created_at: string | null;
}

export interface SavedFactor {
  id: string;
  task_id: string | null;
  expression: string;
  name: string | null;
  note: string | null;
  tags: string[];
  metrics: BacktestMetrics | null;
  backtest_summary: Record<string, unknown> | null;
  params: Record<string, unknown> | null;
  report_url: string | null;
  category: FactorCategory;
  /** 保存当时的评级快照（来自任务结果的 interpretation.rating / wq_rating），可能为空。 */
  rating: string | null;
  auto_category: FactorCategory;
  auto_confidence: number;
  auto_matched: string[];
  category_source: "auto" | "manual";
  reports: FactorReportLink[];
  report_count: number;
  universes?: string[];
  created_at: string | null;
}

export interface FactorListParams {
  category?: FactorCategory;
  q?: string;
  tag?: string;
  universe?: string;
}

export interface FactorListResponse {
  factors: SavedFactor[];
  /** 恒为该用户的全量分类计数（不随过滤变化）。 */
  categories: Record<FactorCategory, number>;
  total: number;
}

export interface SaveFactorPayload {
  task_id?: string;
  expression: string;
  name?: string;
  note?: string;
  tags?: string[];
  category?: FactorCategory;
  metrics?: Record<string, unknown>;
  backtest_summary?: Record<string, unknown>;
  params?: Record<string, unknown>;
  report_url?: string | null;
}

export interface CreateFactorPayload {
  expression: string;
  name?: string;
  note?: string;
  tags?: string[];
  category?: FactorCategory;
}

export interface UpdateFactorPayload {
  name?: string;
  note?: string;
  tags?: string[];
  category?: FactorCategory;
}

export interface SaveFromTaskResponse {
  created: boolean;
  factor: SavedFactor;
}

/** 带 HTTP 状态码的错误：调用方要区分 409（已收藏）与真正的失败。 */
export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function getAccessToken(): string | null {
  return localStorage.getItem("quantgpt_access_token");
}

function authHeaders(): Record<string, string> {
  const token = getAccessToken();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (token) headers["Authorization"] = `Bearer ${token}`;
  return headers;
}

async function authFetch(url: string, options: RequestInit = {}): Promise<Response> {
  const headers = { ...authHeaders(), ...options.headers };
  return fetch(url, { ...options, headers });
}

function detailOf(body: unknown, status: number): string {
  if (body && typeof body === "object") {
    const detail = (body as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail) return detail;
    if (detail && typeof detail === "object") {
      const message = (detail as { message?: unknown }).message;
      if (typeof message === "string" && message) return message;
    }
  }
  return `请求失败 (${status})`;
}

async function requestJson<T>(url: string, options: RequestInit = {}, fallback: string): Promise<T> {
  const res = await authFetch(url, options);
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    throw new ApiError(res.status, detailOf(body, res.status) || fallback);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export async function fetchFactors(params: FactorListParams = {}): Promise<FactorListResponse> {
  const search = new URLSearchParams();
  if (params.category) search.set("category", params.category);
  if (params.q) search.set("q", params.q);
  if (params.tag) search.set("tag", params.tag);
  if (params.universe) search.set("universe", params.universe);
  const qs = search.toString();
  const url = qs ? `${BASE}?${qs}` : BASE;
  const data = await requestJson<Partial<FactorListResponse>>(url, {}, "获取因子库失败");
  return {
    factors: data.factors ?? [],
    categories: data.categories ?? ({} as Record<FactorCategory, number>),
    total: data.total ?? data.factors?.length ?? 0,
  };
}

export async function saveFactor(payload: SaveFactorPayload): Promise<SavedFactor> {
  return requestJson<SavedFactor>(BASE, { method: "POST", body: JSON.stringify(payload) }, "保存失败");
}

export async function createFactor(payload: CreateFactorPayload): Promise<SavedFactor> {
  return requestJson<SavedFactor>(BASE, { method: "POST", body: JSON.stringify(payload) }, "新建失败");
}

export async function updateFactor(factorId: string, updates: UpdateFactorPayload): Promise<SavedFactor> {
  return requestJson<SavedFactor>(
    `${BASE}/${factorId}`,
    { method: "PATCH", body: JSON.stringify(updates) },
    "更新失败",
  );
}

export async function deleteFactor(factorId: string): Promise<void> {
  const res = await authFetch(`${BASE}/${factorId}`, { method: "DELETE" });
  if (!res.ok && res.status !== 204) {
    const body = await res.json().catch(() => null);
    throw new ApiError(res.status, detailOf(body, res.status));
  }
}

export async function listFactorReports(factorId: string): Promise<FactorReportLink[]> {
  const data = await requestJson<{ reports?: FactorReportLink[] }>(
    `${BASE}/${factorId}/reports`,
    {},
    "获取关联报告失败",
  );
  return data.reports ?? [];
}

export async function linkFactorReport(
  factorId: string,
  taskId: string,
  reportUrl?: string | null,
): Promise<FactorReportLink> {
  return requestJson<FactorReportLink>(
    `${BASE}/${factorId}/reports`,
    { method: "POST", body: JSON.stringify({ task_id: taskId, report_url: reportUrl ?? null }) },
    "关联报告失败",
  );
}

export async function saveFactorFromTask(
  taskId: string,
  payload: { name?: string; note?: string; tags?: string[]; category?: FactorCategory } = {},
): Promise<SaveFromTaskResponse> {
  return requestJson<SaveFromTaskResponse>(
    `/api/v1/tasks/${taskId}/save_factor`,
    { method: "POST", body: JSON.stringify(payload) },
    "保存因子失败",
  );
}
