import { useState } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";

export interface AdvancedSettingsValues {
  universe: string;
  start_date: string;
  end_date: string;
  n_groups: number;
  holding_period: number;
  benchmark: string;
  neutralize_industry?: boolean;
  neutralize_cap?: boolean;
}

interface Props {
  values: AdvancedSettingsValues;
  onChange: (values: AdvancedSettingsValues) => void;
  /** 后端 data-health 给出的最早可研究日期（作为开始日期的 min）。 */
  minStartDate?: string;
  showNeutralization?: boolean;
}

/**
 * 股票池顺序（T10）：上证50 → 沪深300 → 中证500 → 中证1000。
 * csi2000 / small_scale 保留在末尾：它们走旧推导链路 / 静态调试名单，不属于默认口径。
 */
export const UNIVERSE_OPTIONS: { value: string; labelKey: string }[] = [
  { value: "sz50", labelKey: "univ_sz50" },
  { value: "hs300", labelKey: "univ_hs300" },
  { value: "zz500", labelKey: "univ_zz500" },
  { value: "csi1000", labelKey: "univ_csi1000" },
  { value: "csi2000", labelKey: "univ_csi2000" },
  { value: "small_scale", labelKey: "univ_small" },
];

/**
 * 基准顺序（T23/P3）：默认「自动（随股票池）」= 后端 resolve_benchmark 的配对口径
 * （hs300→沪深300、zz500→中证500、csi1000→中证1000、sz50→上证50）。
 * 上证指数只作为**对照基准**：它只有被显式选中才生效，不再是缺省。
 */
const BENCHMARK_OPTIONS: { value: string; labelKey: string }[] = [
  { value: "auto", labelKey: "bench_auto" },
  { value: "hs300", labelKey: "bench_hs300" },
  { value: "zz500", labelKey: "bench_zz500" },
  { value: "csi1000", labelKey: "bench_csi1000" },
  { value: "sz50", labelKey: "bench_sz50" },
  { value: "sh000001", labelKey: "bench_sh000001" },
];

/** 长区间只提示性能，不阻止提交（与后端 schemas.date_range_hint 同一口径）。 */
const LONG_RANGE_YEARS = 10;

function rangeYears(start: string, end: string): number | null {
  if (!start || !end) return null;
  const a = new Date(`${start}T00:00:00`);
  const b = new Date(`${end}T00:00:00`);
  if (Number.isNaN(a.getTime()) || Number.isNaN(b.getTime())) return null;
  const years = (b.getTime() - a.getTime()) / (365.25 * 24 * 3600 * 1000);
  return years > 0 ? years : null;
}

export default function AdvancedSettings({ values, onChange, minStartDate, showNeutralization = true }: Props) {
  const [open, setOpen] = useState(true);
  const { isDark } = useColorMode();
  const { t } = useLang();

  const set = <K extends keyof AdvancedSettingsValues>(key: K, val: AdvancedSettingsValues[K]) =>
    onChange({ ...values, [key]: val });

  const fieldClass = `mt-1 block w-full rounded-lg border px-3 py-2 text-sm focus:outline-none focus:ring-2 ${
    isDark
      ? "border-gray-700 bg-gray-800 text-gray-100 focus:ring-blue-500/20 focus:border-blue-500"
      : "border-gray-200 bg-white focus:ring-blue-500/20 focus:border-blue-500"
  }`;
  const labelClass = `text-xs ${isDark ? "text-gray-400" : "text-gray-500"}`;

  const years = rangeYears(values.start_date, values.end_date);
  const longRange = years != null && years >= LONG_RANGE_YEARS;

  return (
    <div className={`border rounded-xl overflow-hidden ${
      isDark ? "border-gray-700 bg-gray-900" : "border-gray-200 bg-white"
    }`}>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className={`w-full px-4 py-3 flex items-center justify-between text-sm font-medium transition-colors ${
          isDark
            ? "text-gray-300 hover:bg-gray-800"
            : "text-gray-700 hover:bg-gray-50"
        }`}
      >
        {t("adv_title")}
        {open ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
      </button>
      {open && (
        <div className="px-4 pb-4 space-y-3">
          <div className="grid grid-cols-2 gap-3">
            <label className="block">
              <span className={labelClass}>
                {t("adv_universe")}
              </span>
              <select
                value={values.universe}
                onChange={(e) => set("universe", e.target.value)}
                className={fieldClass}
              >
                {UNIVERSE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {t(opt.labelKey)}
                  </option>
                ))}
              </select>
            </label>
            <label className="block">
              <span className={labelClass}>
                {t("adv_benchmark")}
              </span>
              <select
                value={values.benchmark}
                onChange={(e) => set("benchmark", e.target.value)}
                className={fieldClass}
              >
                {BENCHMARK_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {t(opt.labelKey)}
                  </option>
                ))}
              </select>
            </label>
            <label className="block">
              <span className={labelClass}>{t("adv_start_date")}</span>
              <input
                type="date"
                min={minStartDate}
                value={values.start_date}
                onChange={(e) => set("start_date", e.target.value)}
                className={fieldClass}
              />
            </label>
            <label className="block">
              <span className={labelClass}>{t("adv_end_date")}</span>
              <input
                type="date"
                value={values.end_date}
                onChange={(e) => set("end_date", e.target.value)}
                className={fieldClass}
              />
            </label>
            <p className={`text-[10px] mt-1 col-span-2 ${isDark ? "text-gray-500" : "text-gray-400"}`}>
              {t("adv_min_start_note")}
            </p>
            {longRange && years != null ? (
              <p className={`text-[11px] ${isDark ? "text-amber-400" : "text-amber-700"}`}>
                {t("adv_range_long").replace("%YEARS%", years.toFixed(1))}
              </p>
            ) : null}
            <label className="block">
              <span className={labelClass}>{t("adv_n_groups")}</span>
              <input
                type="number"
                min={2}
                max={20}
                value={values.n_groups}
                onChange={(e) => set("n_groups", Number(e.target.value))}
                className={fieldClass}
              />
            </label>
            <label className="block">
              <span className={labelClass}>
                {t("adv_holding_period")}
              </span>
              <input
                type="number"
                min={1}
                max={60}
                value={values.holding_period}
                onChange={(e) => set("holding_period", Number(e.target.value))}
                className={fieldClass}
              />
            </label>
          </div>

          {/* Neutralization options */}
          {showNeutralization && <div className={`border-t pt-3 ${isDark ? "border-gray-800" : "border-gray-100"}`}>
            <p className={`text-xs mb-2 ${isDark ? "text-gray-400" : "text-gray-500"}`}>
              {t("adv_neutralize_title")} <span className={`text-[10px] ${isDark ? "text-gray-600" : "text-gray-400"}`}>{t("adv_neutralize_default")}</span>
            </p>
            <div className="flex gap-4">
              <label className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={!values.neutralize_industry}
                  onChange={(e) => set("neutralize_industry", !e.target.checked)}
                  className="rounded border-gray-300 text-blue-600 focus:ring-blue-500/20"
                />
                <span className={`text-xs ${isDark ? "text-gray-400" : "text-gray-600"}`}>{t("adv_no_industry")}</span>
              </label>
              <label className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={!values.neutralize_cap}
                  onChange={(e) => set("neutralize_cap", !e.target.checked)}
                  className="rounded border-gray-300 text-blue-600 focus:ring-blue-500/20"
                />
                <span className={`text-xs ${isDark ? "text-gray-400" : "text-gray-600"}`}>{t("adv_no_cap")}</span>
              </label>
            </div>
            <p className={`text-[10px] mt-1 ${isDark ? "text-gray-600" : "text-gray-400"}`}>
              {t("adv_neutralize_hint")}
            </p>
          </div>}
        </div>
      )}
    </div>
  );
}
