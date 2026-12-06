/**
 * 界面原子样式与只读格式化工具（T30 起共享）。
 * 与 components/DataHealth.tsx 里的同名内部实现保持同一套色板，
 * 新页面统一从这里取，避免每个页面各写一份深浅色映射。
 */

export interface UiTheme {
  isDark: boolean;
  surface: string;
  border: string;
  inner: string;
  textPrimary: string;
  textSecondary: string;
  th: string;
  td: string;
  divide: string;
}

export function uiTheme(isDark: boolean): UiTheme {
  return {
    isDark,
    surface: isDark ? "bg-[#0d1117]" : "bg-white",
    border: isDark ? "border-[#21262d]" : "border-gray-200",
    inner: isDark ? "bg-[#161b22]" : "bg-gray-50/80",
    textPrimary: isDark ? "text-gray-100" : "text-gray-900",
    textSecondary: isDark ? "text-gray-400" : "text-gray-500",
    th: `text-left px-4 py-2 text-[11px] font-semibold uppercase tracking-wider ${isDark ? "text-gray-500" : "text-gray-400"}`,
    td: `px-4 py-2 text-sm ${isDark ? "text-gray-100" : "text-gray-900"}`,
    divide: isDark ? "divide-y divide-[#21262d]" : "divide-y divide-gray-100",
  };
}

export const DASH = "—";

export const fmtInt = (n: number | null | undefined): string =>
  n == null || !Number.isFinite(n) ? DASH : n.toLocaleString("en-US");

export const fmtText = (v: string | number | null | undefined): string =>
  v == null || v === "" ? DASH : String(v);

/** 20261204 → 2026-12-04；已带分隔符的串原样返回。 */
export const fmtDay = (v: string | number | null | undefined): string => {
  if (v == null || v === "") return DASH;
  const raw = String(v);
  const digits = raw.replace(/\D/g, "");
  if (digits.length === 8) return `${digits.slice(0, 4)}-${digits.slice(4, 6)}-${digits.slice(6, 8)}`;
  return raw;
};
