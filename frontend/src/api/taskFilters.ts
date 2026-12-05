// T12 报告过滤：把界面输入映射成 GET /api/v1/tasks 的过滤参数。
// 界面按「%」问用户（年化 12 = 12%），接口与存储一致用小数（0.12）。换算只在这里做一次。
// 空输入 = 不限制：不发送该参数，服务端就不会用它筛掉任何任务。

export interface ReportFilterState {
  minLsSharpe: string;
  maxLsSharpe: string;
  minLsAnnualPct: string;
  maxLsAnnualPct: string;
  minIc: string;
  maxIc: string;
  minIcIr: string;
  maxIcIr: string;
  maxTurnoverPct: string;
  maxDrawdownPct: string;
  minScore: string;
}

export const EMPTY_REPORT_FILTERS: ReportFilterState = {
  minLsSharpe: "",
  maxLsSharpe: "",
  minLsAnnualPct: "",
  maxLsAnnualPct: "",
  minIc: "",
  maxIc: "",
  minIcIr: "",
  maxIcIr: "",
  maxTurnoverPct: "",
  maxDrawdownPct: "",
  minScore: "",
};

export type ReportFilterKey = keyof ReportFilterState;

// [界面字段, 界面单位是否百分比, 服务端参数名]
const PARAM_MAP: Array<[ReportFilterKey, boolean, string]> = [
  ["minLsSharpe", false, "min_ls_sharpe"],
  ["maxLsSharpe", false, "max_ls_sharpe"],
  ["minLsAnnualPct", true, "min_ls_annual"],
  ["maxLsAnnualPct", true, "max_ls_annual"],
  ["minIc", false, "min_ic"],
  ["maxIc", false, "max_ic"],
  ["minIcIr", false, "min_ic_ir"],
  ["maxIcIr", false, "max_ic_ir"],
  ["maxTurnoverPct", true, "max_turnover"],
  ["maxDrawdownPct", true, "max_drawdown"],
  ["minScore", false, "min_score"],
];

// 界面成对区间：任一端非法（下限 > 上限）就整对都不发送，并在界面上提示
const INTERVAL_PAIRS: Array<[ReportFilterKey, ReportFilterKey, string]> = [
  ["minLsSharpe", "maxLsSharpe", "m_ls_sharpe"],
  ["minLsAnnualPct", "maxLsAnnualPct", "m_ls_annual"],
  ["minIc", "maxIc", "m_ic"],
  ["minIcIr", "maxIcIr", "m_ic_ir"],
];

export function parseNumber(raw: string): number | null {
  const text = (raw ?? "").trim();
  if (!text) return null;
  const value = Number(text);
  if (!Number.isFinite(value)) return null;
  return value;
}

/** 哪些界面字段填了非法内容（空串不算）；返回 null 表示全部合法。 */
export function invalidFilterKeys(state: ReportFilterState): ReportFilterKey[] {
  const bad: ReportFilterKey[] = [];
  for (const key of Object.keys(EMPTY_REPORT_FILTERS) as ReportFilterKey[]) {
    const raw = (state[key] ?? "").trim();
    if (raw && parseNumber(raw) === null) bad.push(key);
  }
  for (const [lo, hi] of INTERVAL_PAIRS) {
    const loValue = parseNumber(state[lo]);
    const hiValue = parseNumber(state[hi]);
    if (loValue !== null && hiValue !== null && loValue > hiValue) {
      bad.push(lo, hi);
    }
  }
  return Array.from(new Set(bad));
}

export function badRangeLabelKeys(state: ReportFilterState): string[] {
  const labels: string[] = [];
  for (const [lo, hi, labelKey] of INTERVAL_PAIRS) {
    const loValue = parseNumber(state[lo]);
    const hiValue = parseNumber(state[hi]);
    if (loValue !== null && hiValue !== null && loValue > hiValue) labels.push(labelKey);
  }
  return labels;
}

export function activeFilterCount(state: ReportFilterState): number {
  let count = 0;
  for (const [key] of PARAM_MAP) {
    if ((state[key] ?? "").trim()) count += 1;
  }
  return count;
}

/** 追加到查询串上的过滤片段（以 & 开头；无有效条件时为空串）。 */
export function reportFilterQuerySuffix(state: ReportFilterState): string {
  const parts: string[] = [];
  for (const [key, isPercent, param] of PARAM_MAP) {
    const value = parseNumber(state[key]);
    if (value === null) continue;
    const sent = isPercent ? value / 100 : value;
    parts.push(`${param}=${encodeURIComponent(sent)}`);
  }
  return parts.length ? `&${parts.join("&")}` : "";
}

/** 列表接口返回的小数 → 界面百分比文本；null 保持 null（显示为 —）。 */
export function formatPercent(value: number | null | undefined, digits = 1): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return `${(value * 100).toFixed(digits)}%`;
}

export function formatNumber(value: number | null | undefined, digits = 2): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return value.toFixed(digits);
}
