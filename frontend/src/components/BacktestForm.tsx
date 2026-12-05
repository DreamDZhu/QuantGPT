import { useEffect, useState } from "react";
import { Send, Loader2 } from "lucide-react";
import type { BacktestRequest } from "../types/backtest";
import { useColorMode } from "../contexts/ColorModeContext";
import { fetchDateDefaults } from "../api/dataHealth";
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
    benchmark: "sh000001",
    neutralize_industry: true,
    neutralize_cap: true,
  });
  const [minStartDate, setMinStartDate] = useState(FALLBACK_MIN_START);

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
      <AdvancedSettings values={settings} onChange={setSettings} minStartDate={minStartDate} />
    </form>
  );
}
