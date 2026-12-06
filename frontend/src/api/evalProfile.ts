/**
 * 评价口径档案 API（T22/P2，计划 v2 §6）。
 *
 * payload 的字段名与层级逐值等于后端 quantgpt/eval_profile.py 的 EvalProfile.payload()
 * —— 口径只有一份实现，这里不复制默认值，也不写死内置默认指纹（builtin_default_fingerprint
 * 由接口给出）。契约由 tests/test_frontend_eval_profile_contract.py 静态锁住。
 */

const BASE = "/api/v1/eval-profiles";

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    // 后端错误一律是 {"detail": "中文 / english"}：把 detail 取出来给界面用，别把整个 JSON 甩给用户
    let detail = text;
    try {
      const parsed = JSON.parse(text);
      if (typeof parsed?.detail === "string") detail = parsed.detail;
      else if (Array.isArray(parsed?.detail)) detail = parsed.detail.map((d: { msg?: string }) => d.msg ?? "").join("; ");
    } catch {
      /* 非 JSON 错误体（网关之类）就原样显示 */
    }
    throw new Error(`${res.status} ${detail || res.statusText}`);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

// ─── 口径 payload（= 后端 DEFAULT_PROFILE.payload() 的形状）───────────────

export interface WeightsPolicy {
  ic_mean: number;
  ic_ir: number;
  stability: number;
  anti_overfit: number;
  group_backtest: number;
}

export interface AnchorsPolicy {
  ic_mean: number;
  ic_ir: number;
  ls_consistency: number;
  ls_group: number;
  ic_win_rate_excess: number;
}

export interface GradeBandsPolicy {
  A: number;
  B: number;
  C: number;
}

export interface NegativeNavCapPolicy {
  enabled: boolean;
  cap_score: number;
  demote_to: "A" | "B" | "C" | "D";
}

export interface ScoringPolicy {
  weights: WeightsPolicy;
  anchors: AnchorsPolicy;
  grade_bands: GradeBandsPolicy;
  negative_nav_cap: NegativeNavCapPolicy;
}

export interface AntiOverfitPolicy {
  ic_positive_rate_min: number;
  ic_abs_min: number;
  forbid_yearly_reversal: boolean;
  recommend_bands: number[];
}

export interface ReportMetricsPolicy {
  risk_free: number;
  periods_per_year: number;
}

export interface DrawdownPolicy {
  display: string[];
  gate: number[];
  optional_gates: string[];
}

export interface BenchmarkPolicy {
  pairing: Record<string, string>;
  reference_only: string[];
  fallback_when_unpaired: string;
}

export interface DedupePolicy {
  correlation_threshold: number;
  keep: string;
}

export interface LibraryGatePolicy {
  max_corr_with_library: number | null;
}

export interface EvalProfilePayload {
  scoring: ScoringPolicy;
  anti_overfit: AntiOverfitPolicy;
  report_metrics: ReportMetricsPolicy;
  drawdown_policy: DrawdownPolicy;
  benchmark_policy: BenchmarkPolicy;
  dedupe_policy: DedupePolicy;
  library_gate: LibraryGatePolicy;
}

// ─── 档案记录与列表 ───────────────────────────────────────────────────────

export interface EvalProfileRecord {
  id: string;
  name: string;
  payload: EvalProfilePayload;
  fingerprint: string;
  is_default: boolean;
  /** true = 这套口径就是系统内置默认（结果页据此显示「默认」而不是「自定义」） */
  is_builtin_default: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface EvalProfilesResponse {
  profiles: EvalProfileRecord[];
  total: number;
  active_id: string | null;
  active_fingerprint: string | null;
  /** 内置默认口径的指纹：判断某个 profile_version 是不是默认口径用这个，不写死在前端 */
  builtin_default_fingerprint: string;
}

/** 用另一套口径重算已存结果的评分：后端不重跑回测、不算回撤、也不写回。 */
export interface ProfilePreviewResult {
  task_id: string;
  profile_id: string;
  profile_name: string;
  profile_version: string;
  profile_is_builtin: boolean;
  old_profile_version: string | null;
  old_score: number | null;
  old_grade: string | null;
  capped_old: boolean | null;
  components_old: Record<string, number>;
  new_score: number;
  new_grade: string;
  capped_new: boolean;
  components_new: Record<string, number>;
  changed: boolean;
}

// ─── 调用 ─────────────────────────────────────────────────────────────────

export async function fetchEvalProfiles(): Promise<EvalProfilesResponse> {
  return requestJson<EvalProfilesResponse>("");
}

export async function getEvalProfile(profileId: string): Promise<EvalProfileRecord> {
  return requestJson<EvalProfileRecord>(`/${profileId}`);
}

export async function createEvalProfile(
  name: string,
  payload: Partial<EvalProfilePayload>,
): Promise<EvalProfileRecord> {
  return requestJson<EvalProfileRecord>("", {
    method: "POST",
    body: JSON.stringify({ name, payload }),
  });
}

export async function updateEvalProfile(
  profileId: string,
  patch: { name?: string; payload?: Partial<EvalProfilePayload> },
): Promise<EvalProfileRecord> {
  return requestJson<EvalProfileRecord>(`/${profileId}`, {
    method: "PUT",
    body: JSON.stringify(patch),
  });
}

export async function deleteEvalProfile(profileId: string): Promise<void> {
  await requestJson<void>(`/${profileId}`, { method: "DELETE" });
}

export async function activateEvalProfile(profileId: string): Promise<{
  profile: EvalProfileRecord;
  active_id: string;
  active_fingerprint: string;
  builtin_default_fingerprint: string;
}> {
  return requestJson(`/${profileId}/activate`, { method: "POST" });
}

export async function previewEvalProfile(
  taskId: string,
  profileId: string,
): Promise<ProfilePreviewResult> {
  return requestJson<ProfilePreviewResult>("/preview", {
    method: "POST",
    body: JSON.stringify({ task_id: taskId, profile_id: profileId }),
  });
}

/** 某个已冻结的 profile_version 是不是内置默认口径（拿不到档案时返回 null = 未知）。 */
export function classifyProfileVersion(
  version: string | null | undefined,
  response: EvalProfilesResponse | null,
): "builtin" | "custom" | "unknown" {
  if (!version) return "unknown";
  if (!response) return "unknown";
  if (version === response.builtin_default_fingerprint) return "builtin";
  if (response.profiles.some((p) => p.fingerprint === version)) return "custom";
  return "unknown";
}

/** 自定义口径的名称（档案可能已被改名/删除，取不到就返回 null）。 */
export function profileNameForVersion(
  version: string | null | undefined,
  response: EvalProfilesResponse | null,
): string | null {
  if (!version || !response) return null;
  const hit = response.profiles.find((p) => p.fingerprint === version);
  return hit?.name ?? null;
}
