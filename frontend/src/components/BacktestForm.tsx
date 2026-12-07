import { useEffect, useState } from "react";
import { Send, Loader2, Library } from "lucide-react";
import type { BacktestRequest } from "../types/backtest";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import { FACTOR_CATEGORIES, fetchFactors } from "../api/factorLibrary";
import type { FactorCategory, SavedFactor } from "../api/factorLibrary";
import { CATEGORY_LABEL_KEY } from "../utils/factorCategories";
import { fetchDateDefaults } from "../api/dataHealth";
import FactorSearchInput from "./FactorSearchInput";
import { matchesSavedFactor } from "../utils/factorSearch";
import AdvancedSettings, { type AdvancedSettingsValues } from "./AdvancedSettings";

interface Props {
  onSubmit: (req: BacktestRequest) => void;
  isLoading: boolean;
}

/**
 * 兜底区间（T10）：只有当 /api/v1/data-health/summary 不可达时才用 ——
 * 下限 2014-01-01，结束日用「今天」这个运行时值，绝不写死某个历史日期。
 * 正常路径下 start/end 与开始日期的 min 都来自后端。
 */
const FALLBACK_MIN_START = "2014-01-01";
const todayIso = () => new Date().toISOString().slice(0, 10);


export default function BacktestForm({ onSubmit, isLoading }: Props) {
  const { isDark } = useColorMode();
  const [prompt, setPrompt] = useState("");
  const [settings, setSettings] = useState<AdvancedSettingsValues>({
    universe: "hs300",
    start_date: FALLBACK_MIN_START,
    end_date: todayIso(),
    n_groups: 5,
    holding_period: 5,
    // T23(P3)：基准默认「随股票池」（后端 resolve_benchmark 配对），不再硬写上证指数。
    // 前端继续传 sh000001 会让配对永远不生效，所以这里的默认必须是 auto。
    benchmark: "auto",
    neutralize_industry: true,
    neutralize_cap: true,
  });
  const [minStartDate, setMinStartDate] = useState(FALLBACK_MIN_START);
  const { t } = useLang();
  const [importCategory, setImportCategory] = useState<FactorCategory | "all">("all");
  const [libraryFactors, setLibraryFactors] = useState<SavedFactor[]>([]);
  const [importId, setImportId] = useState("");
  const [importQuery, setImportQuery] = useState("");
  const visibleFactors = libraryFactors.filter((factor) => factor.id === importId || matchesSavedFactor(factor, importQuery));

  useEffect(() => {
    let alive = true;
    fetchDateDefaults().then((defaults) => {
      if (!alive) return;
      const floor = defaults.minStartDate || defaults.start || FALLBACK_MIN_START;
      setMinStartDate(floor);
      setSettings((prev) => ({
        ...prev,
        start_date: defaults.start || floor,
        end_date: defaults.end || todayIso(),
      }));
    });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    void fetchFactors(importCategory === "all" ? {} : { category: importCategory })
      .then((data) => { if (active) setLibraryFactors(data.factors); })
      .catch(() => { if (active) setLibraryFactors([]); });
    return () => { active = false; };
  }, [importCategory]);

  const selectClass = `mt-1 block w-full rounded-lg border px-3 py-2 text-sm focus:outline-none focus:ring-2 ${
    isDark
      ? "border-gray-700 bg-gray-800 text-gray-100 focus:ring-teal-500/20 focus:border-teal-500"
      : "border-gray-200 bg-white focus:ring-teal-500/20 focus:border-teal-500"
  }`;

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!prompt.trim() || isLoading) return;
    onSubmit({ prompt: prompt.trim(), ...settings });
  };

  return (
    <form onSubmit={handleSubmit} className="space-y-3">
      <div className={`rounded-xl border overflow-hidden transition-shadow ${
        isDark
          ? "border-gray-700 bg-gray-900 focus-within:ring-2 focus-within:ring-blue-500/20 focus-within:border-blue-500"
          : "border-gray-200 bg-white focus-within:ring-2 focus-within:ring-blue-500/20 focus-within:border-blue-500"
      }`}>
        <textarea
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
          placeholder="输入因子表达式，例如：rank(close / ts_mean(close, 20))"
          rows={3}
          className={`w-full px-4 pt-4 pb-2 text-sm resize-none focus:outline-none ${
            isDark
              ? "bg-gray-900 text-gray-100 placeholder:text-gray-500"
              : "placeholder:text-gray-400"
          }`}
        />
        <div className="px-4 pb-3 flex justify-end">
          <button
            type="submit"
            disabled={!prompt.trim() || isLoading}
            className="inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium text-white disabled:opacity-50 disabled:cursor-not-allowed transition-colors bg-blue-600 hover:bg-blue-700"
          >
            {isLoading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
            {isLoading ? "回测中..." : "开始回测"}
          </button>
        </div>
      </div>
      {/* T11：从因子库导入 —— 选中因子即把表达式填进输入框 */}
      <div className={`rounded-xl border px-4 py-3 ${
        isDark ? "border-gray-700 bg-gray-900" : "border-gray-200 bg-white"
      }`}>
        <div className="flex items-center gap-2 mb-2">
          <Library className={`h-4 w-4 ${isDark ? "text-teal-400" : "text-teal-600"}`} />
          <p className={`text-sm font-medium ${isDark ? "text-gray-200" : "text-gray-700"}`}>{t("import_title")}</p>
        </div>
        <FactorSearchInput value={importQuery} onChange={setImportQuery} />
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <label className="block">
            <span className={`text-xs ${isDark ? "text-gray-400" : "text-gray-500"}`}>{t("import_category")}</span>
            <select
              value={importCategory}
              onChange={(e) => { setImportCategory(e.target.value as FactorCategory | "all"); setImportId(""); }}
              className={selectClass}
            >
              <option value="all">{t("cat_all")}</option>
              {FACTOR_CATEGORIES.map((category) => (
                <option key={category} value={category}>{t(CATEGORY_LABEL_KEY[category])}</option>
              ))}
            </select>
          </label>
          <label className="block">
            <span className={`text-xs ${isDark ? "text-gray-400" : "text-gray-500"}`}>{t("import_pick")}</span>
            <select
              value={importId}
              disabled={visibleFactors.length === 0}
              onChange={(e) => {
                const chosen = libraryFactors.find((f) => f.id === e.target.value);
                setImportId(e.target.value);
                if (chosen) setPrompt(chosen.expression);
              }}
              className={selectClass}
            >
              <option value="">{visibleFactors.length === 0 ? t("import_empty") : "—"}</option>
              {visibleFactors.map((factor) => (
                <option key={factor.id} value={factor.id}>
                  {(factor.name || factor.expression).slice(0, 70)}
                </option>
              ))}
            </select>
          </label>
        </div>
      </div>

      <AdvancedSettings values={settings} onChange={setSettings} minStartDate={minStartDate} />
    </form>
  );
}
