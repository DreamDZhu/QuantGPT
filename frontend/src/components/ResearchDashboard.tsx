import { taskPerformance } from "../utils/taskPerformance";
import { researchInstruction } from "../utils/researchInstruction";
import { useState, useEffect, useCallback } from "react";
import { ChevronLeft, ChevronRight, ExternalLink, Star } from "lucide-react";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";
import { authFetch, getTask, parseError } from "../api/client";
import { getReportUrl } from "../api/client";
import { ApiError, saveFactorFromTask } from "../api/factorLibrary";
import {
  EMPTY_REPORT_FILTERS,
  activeFilterCount,
  formatNumber,
  formatPercent,
  reportFilterQuerySuffix,
} from "../api/taskFilters";
import type { ReportFilterKey, ReportFilterState } from "../api/taskFilters";
import { categoryLabel } from "../utils/factorCategories";
import RobustnessCard from "./RobustnessCard";
import ResearchWQSimulation from "./ResearchWQSimulation";
import type { Task } from "../types/backtest";

interface Stats {
  total: number;
  completed: number;
  failed: number;
  running: number;
  success_rate: number;
  rating_distribution: Record<string, number>;
}

type StatusFilter = "all" | "completed" | "failed" | "running";
type RatingFilter = "all" | "A" | "B" | "C" | "D";

// Report metrics use inclusive minimum or maximum filters.
interface MetricFilterSpec {
  key: ReportFilterKey;
  labelKey: string;
  kind: "min" | "max";
  percent?: boolean;
  width: string;
}

const METRIC_FILTERS: MetricFilterSpec[] = [
  { key: "minLsSharpe", labelKey: "m_ls_sharpe", kind: "min", width: "w-[104px]" },
  { key: "minLsAnnualPct", labelKey: "m_ls_annual", kind: "min", percent: true, width: "w-[104px]" },
  { key: "minIc", labelKey: "m_ic", kind: "min", width: "w-[104px]" },
  { key: "minIcIr", labelKey: "m_ic_ir", kind: "min", width: "w-[104px]" },
  { key: "maxTurnoverPct", labelKey: "m_turnover", kind: "max", percent: true, width: "w-[112px]" },
  { key: "maxDrawdownPct", labelKey: "m_max_drawdown", kind: "max", percent: true, width: "w-[112px]" },
  { key: "minScore", labelKey: "m_score", kind: "min", width: "w-[104px]" },
];

const IconTasks = () => (
  <svg className="w-5 h-5" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <rect x="3" y="3" width="14" height="14" rx="2" /><path d="M7 7h6M7 10h6M7 13h4" />
  </svg>
);
const IconCheck = () => (
  <svg className="w-5 h-5" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="10" cy="10" r="7" /><path d="M7 10l2 2 4-4" />
  </svg>
);
const IconPulse = () => (
  <svg className="w-5 h-5" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <path d="M2 10h4l2-5 3 10 2-5h5" />
  </svg>
);
const IconAlert = () => (
  <svg className="w-5 h-5" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <path d="M10 3l7 12H3L10 3z" /><path d="M10 9v2M10 13v.5" />
  </svg>
);
const IconPercent = () => (
  <svg className="w-5 h-5" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="7" cy="7" r="2" /><circle cx="13" cy="13" r="2" /><path d="M15 5L5 15" />
  </svg>
);
const IconBrain = () => (
  <svg className="w-4 h-4" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
    <path d="M10 2C7.5 2 5 4 5 7c0 1.5.5 2.5 1 3.5S5 13 5 14c0 2 2 4 5 4s5-2 5-4c0-1-.5-2.5 0-3.5S15 8.5 15 7c0-3-2.5-5-5-5z" />
    <path d="M10 2v16M7 5c1 1 2 1 3 0M7 9c1 1 2 1 3 0M7 13c1 1 2 1 3 0M13 5c-1 1-2 1-3 0M13 9c-1 1-2 1-3 0M13 13c-1 1-2 1-3 0" />
  </svg>
);
const IconSpinner = () => (
  <svg className="w-3.5 h-3.5 animate-spin" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2">
    <circle cx="8" cy="8" r="6" strokeOpacity="0.25" /><path d="M14 8a6 6 0 00-6-6" />
  </svg>
);
const IconSuccessDot = () => (
  <svg className="w-3.5 h-3.5" viewBox="0 0 14 14" fill="none"><circle cx="7" cy="7" r="6" stroke="currentColor" strokeWidth="1.5" /><path d="M4.5 7l2 2 3.5-3.5" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /></svg>
);
const IconFailDot = () => (
  <svg className="w-3.5 h-3.5" viewBox="0 0 14 14" fill="none"><circle cx="7" cy="7" r="6" stroke="currentColor" strokeWidth="1.5" /><path d="M5 5l4 4M9 5l-4 4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" /></svg>
);

export default function ResearchDashboard() {
  const { isDark } = useColorMode();
  const { lang, setLang, t } = useLang();
  const [stats, setStats] = useState<Stats | null>(null);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [page, setPage] = useState(1);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [ratingFilter, setRatingFilter] = useState<RatingFilter>("all");
  // T12：报告指标过滤（空输入 = 不限制；指标缺失的任务会被服务端排除，不会当成 0）
  const [sort, setSort] = useState({ by: "created_at", direction: "desc" });
  const [showId, setShowId] = useState(false);
  const [showInstruction, setShowInstruction] = useState(false);
  const [reportFilters, setReportFilters] = useState<ReportFilterState>({ ...EMPTY_REPORT_FILTERS });
  const [matchTotal, setMatchTotal] = useState<number | null>(null);
  const [selectedTask, setSelectedTask] = useState<Task | null>(null);
  const [analysisRetryError, setAnalysisRetryError] = useState("");
  const selectedId = selectedTask?.task_id;

  useEffect(() => {
    setAnalysisRetryError("");
    if (!selectedId) return;
    let active = true;
    const refresh = () => {
      void getTask(selectedId).then((task) => {
        if (active) setSelectedTask((current) => current?.task_id === selectedId ? { ...current, ...task } : current);
      }).catch(() => {});
    };
    refresh();
    const timer = setInterval(refresh, 3000);
    return () => { active = false; clearInterval(timer); };
  }, [selectedId]);

  async function retryAnalysis(taskId: string) {
    setAnalysisRetryError("");
    try {
      const response = await authFetch(`/api/v1/tasks/${taskId}/analysis/retry`, { method: "POST" });
      if (!response.ok) throw new Error(await parseError(response));
      const task = await getTask(taskId);
      setSelectedTask((current) => current?.task_id === taskId ? { ...current, ...task } : current);
    } catch (error) {
      setAnalysisRetryError(String(error));
    }
  }
  // T11：任务详情里的「保存因子」按钮状态（成功 / 已存在 409 / 失败都要有提示）
  const [saveState, setSaveState] = useState<{ status: "idle" | "saving" | "ok" | "exists" | "err"; text: string }>({
    status: "idle",
    text: "",
  });
  const pageSize = 20;

  const loadStats = useCallback(async () => {
    try {
      const res = await authFetch("/api/v1/tasks/stats");
      if (res.ok) setStats(await res.json());
    } catch { /* ignore */ }
  }, []);

  const loadTasks = useCallback(async () => {
    try {
      let url = `/api/v1/tasks?page=${page}&page_size=${pageSize}&sort_by=${sort.by}&sort_dir=${sort.direction}`;
      if (statusFilter !== "all") url += `&status=${statusFilter}`;
      if (ratingFilter !== "all") url += `&grade=${ratingFilter}`;
      url += reportFilterQuerySuffix(reportFilters);
      const res = await authFetch(url);
      if (res.ok) {
        const data = await res.json();
        setTasks(data.tasks || []);
        setMatchTotal(typeof data.total === "number" ? data.total : (data.tasks || []).length);
      }
    } catch { /* ignore */ }
  }, [page, statusFilter, ratingFilter, reportFilters, sort]);

  useEffect(() => { loadStats(); }, [loadStats]);
  // 输入即生效（350ms 去抖：一次输入一串数字不要发一串请求）
  useEffect(() => {
    const timer = setTimeout(() => { void loadTasks(); }, 350);
    return () => clearTimeout(timer);
  }, [loadTasks]);

  const hasActiveTasks = tasks.some((t) => t.status !== "completed" && t.status !== "failed");
  useEffect(() => {
    const interval = hasActiveTasks ? 5000 : 15000;
    const id = setInterval(() => { loadStats(); loadTasks(); }, interval);
    return () => clearInterval(id);
  }, [hasActiveTasks, loadStats, loadTasks]);

  useEffect(() => {
    setSaveState({ status: "idle", text: "" });
  }, [selectedTask?.task_id]);

  const handleSaveFactor = async (task: Task) => {
    setSaveState({ status: "saving", text: "" });
    try {
      const saved = await saveFactorFromTask(task.task_id);
      setSaveState({
        status: "ok",
        text: t("saved_factor_ok").replace("%CATEGORY%", categoryLabel(t, saved.factor.category)),
      });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setSaveState({ status: "exists", text: t("saved_factor_exists") });
      } else {
        const reason = err instanceof Error ? err.message : String(err);
        setSaveState({ status: "err", text: t("saved_factor_failed").replace("%REASON%", reason) });
      }
    }
  };

  const handleFilterChange = (f: StatusFilter) => { setStatusFilter(f); setPage(1); };
  const handleRatingFilter = (r: RatingFilter) => { setRatingFilter(r); setPage(1); };
  const handleMetricFilter = (key: ReportFilterKey, value: string) => {
    setReportFilters((prev) => ({ ...prev, [key]: value }));
    setPage(1);
  };
  const resetAllFilters = () => {
    setReportFilters({ ...EMPTY_REPORT_FILTERS });
    setStatusFilter("all");
    setRatingFilter("all");
    setPage(1);
  };
  const activeMetricFilterCount = activeFilterCount(reportFilters);
  const filtersActive = activeMetricFilterCount > 0 || statusFilter !== "all" || ratingFilter !== "all";

  const surface = isDark ? "bg-[#0d1117]" : "bg-white";
  const surfaceAlt = isDark ? "bg-[#161b22]" : "bg-gray-50/80";
  const border = isDark ? "border-[#21262d]" : "border-gray-200";
  const textPrimary = isDark ? "text-gray-100" : "text-gray-900";
  const textSecondary = isDark ? "text-gray-400" : "text-gray-500";
  const textMuted = isDark ? "text-gray-500" : "text-gray-400";
  const hoverRow = isDark ? "hover:bg-[#1c2128]" : "hover:bg-slate-50";

  const ratingColor = (rating: string) => {
    if (rating === "A") return "bg-emerald-50 text-emerald-700 border-emerald-200";
    if (rating === "B") return "bg-sky-50 text-sky-700 border-sky-200";
    if (rating === "C") return "bg-amber-50 text-amber-700 border-amber-200";
    if (rating === "D") return "bg-orange-50 text-orange-600 border-orange-200";
    return "bg-gray-50 text-gray-500 border-gray-200";
  };
  const ratingColorDark = (rating: string) => {
    if (rating === "A") return "bg-emerald-500/10 text-emerald-400 border-emerald-500/30";
    if (rating === "B") return "bg-sky-500/10 text-sky-400 border-sky-500/30";
    if (rating === "C") return "bg-amber-500/10 text-amber-400 border-amber-500/30";
    if (rating === "D") return "bg-orange-500/10 text-orange-400 border-orange-500/30";
    return "bg-gray-800 text-gray-500 border-gray-700";
  };

  const statusBadge = (status: string) => {
    if (status === "completed") return (
      <span className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-md text-sm font-medium border ${isDark ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/30" : "bg-emerald-50 text-emerald-700 border-emerald-200"}`}>
        <IconSuccessDot />成功
      </span>
    );
    if (status === "failed") return (
      <span className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-md text-sm font-medium border ${isDark ? "bg-red-500/10 text-red-400 border-red-500/30" : "bg-red-50 text-red-600 border-red-200"}`}>
        <IconFailDot />失败
      </span>
    );
    return (
      <span className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-md text-sm font-medium border ${isDark ? "bg-blue-500/10 text-blue-400 border-blue-500/30" : "bg-blue-50 text-blue-600 border-blue-200"}`}>
        <IconSpinner />运行中
      </span>
    );
  };

  const formatTime = (task: Task) => {
    const ca = (task as unknown as Record<string, unknown>).created_at as string | undefined;
    if (!ca) return "—";
    try {
      const d = new Date(ca);
      const Y = d.getFullYear();
      const M = String(d.getMonth() + 1).padStart(2, "0");
      const D = String(d.getDate()).padStart(2, "0");
      const h = String(d.getHours()).padStart(2, "0");
      const m = String(d.getMinutes()).padStart(2, "0");
      const s = String(d.getSeconds()).padStart(2, "0");
      return `${Y}/${M}/${D} ${h}:${m}:${s}`;
    } catch { return "—"; }
  };
  const formatDuration = (task: Task) => {
    const r = task as unknown as Record<string, unknown>;
    const dur = r.duration_seconds as number | undefined;
    if (dur != null && dur >= 0) {
      if (dur < 60) return `${dur.toFixed(1)}s`;
      return `${Math.floor(dur / 60)}m${Math.round(dur % 60)}s`;
    }
    if (task.status !== "completed" && task.status !== "failed") {
      const ca = r.created_at as string | undefined;
      if (ca) {
        const elapsed = (Date.now() - new Date(ca).getTime()) / 1000;
        if (elapsed > 0 && elapsed < 3600) return `${elapsed.toFixed(0)}s...`;
      }
    }
    return "—";
  };
  const getExpression = (task: Task) => task.expression || task.result?.params?.expression || (task.params as unknown as Record<string, unknown>)?.expression as string || "—";
  const performance = taskPerformance(selectedTask?.result);
  const getPrompt = (task: Task) => researchInstruction(task, t);
  const getTag = (task: Task) => (task.params as unknown as Record<string, unknown>)?.tag as string || "";
  // T35：评级回退链与后端 task_filters 同一条顺序：interpretation.rating → scoring.grade
  // → 任务摘要 grade → backtest_summary.wq_rating。MCP 跑出来的任务只有 scoring.grade，
  // 以前这里只读 interpretation.rating / wq_rating，评级列因此整列空白。
  const getRating = (task: Task): string => {
    const wqFallback = (task.result?.backtest_summary as unknown as Record<string, unknown>)?.wq_rating;
    const rating = task.result?.interpretation?.rating
      || task.result?.scoring?.grade
      || task.grade
      || (typeof wqFallback === "string" ? wqFallback : "");
    return typeof rating === "string" ? rating : "";
  };
  // T36：「仅评分」徽标。判据只有一个：`result.score_only === true`（MCP score_factor 写 true，
  // run_backtest / run_batch 写 false，旧任务没有这个字段 → 不打徽标）。徽标挂在已有的评级单元格
  // 与详情面板的评级行里，不新增表格列、不参与任何筛选，所以既有列宽与过滤语义都不受影响。
  const isScoreOnly = (task: Task) => task.result?.score_only === true;
  // 说明文案只有一处出口：中文优先用服务端下发的 report_note（权威文案），英文界面用本地化文案
  const scoreOnlyNote = (task: Task) =>
    lang === "en" ? t("score_only_hint") : task.result?.report_note || t("score_only_hint");
  const scoreOnlyBadge = (task: Task, testId: string) => (
    <span
      data-testid={testId}
      title={scoreOnlyNote(task)}
      className={`inline-block px-2 py-0.5 rounded-md text-[11px] font-medium border whitespace-nowrap ${isDark ? "bg-gray-800 text-gray-400 border-gray-700" : "bg-gray-50 text-gray-500 border-gray-200"}`}
    >
      {t("score_only_badge")}
    </span>
  );
  // T12：列表里的报告指标。null 一律显示 —（不显示 0，避免把「没有指标」读成「指标为 0」）
  const metricText = (value: string | null) => value === null
    ? <span className={textMuted}>—</span>
    : <span className={`font-mono text-xs tabular-nums ${textSecondary}`}>{value}</span>;
  const taskMetrics = (task: Task) => [
    metricText(formatNumber(task.ls_sharpe, 2)),
    metricText(formatPercent(task.ls_annual, 1)),
    metricText(formatNumber(task.ic_mean, 4)),
    metricText(formatNumber(task.ic_ir, 2)),
    metricText(formatPercent(task.turnover, 1)),
    metricText(formatPercent(task.max_drawdown, 1)),
    metricText(formatNumber(task.score, 1)),
  ];

  const changeOptionalColumn = (by: string, shown: boolean, setter: (shown: boolean) => void) => {
    setter(shown);
    if (!shown && sort.by === by) {
      setSort({ by: "created_at", direction: "desc" });
      setPage(1);
    }
  };
  const sortHeader = (by: string, label: string, className: string) => (
    <th className={className} scope="col" aria-sort={sort.by === by ? (sort.direction === "asc" ? "ascending" : "descending") : undefined}>
      <button type="button" className="cursor-pointer hover:underline" onClick={() => {
        setSort((current) => ({ by, direction: current.by === by && current.direction === "desc" ? "asc" : "desc" }));
        setPage(1);
      }}>
        {t(label)} {sort.by === by && <span aria-hidden="true">{sort.direction === "asc" ? "↑" : "↓"}</span>}
      </button>
    </th>
  );

  const thClass = `text-left px-6 py-3.5 text-xs font-semibold uppercase tracking-wider ${isDark ? "text-gray-500" : "text-gray-400"}`;
  const thCenter = `text-center px-5 py-3.5 text-xs font-semibold uppercase tracking-wider ${isDark ? "text-gray-500" : "text-gray-400"}`;

  const statCards = stats ? [
    { label: t("total_tasks"), value: stats.total, icon: <IconTasks />, accent: isDark ? "text-gray-100" : "text-gray-900" },
    { label: t("completed"), value: stats.completed, icon: <IconCheck />, accent: "text-emerald-500" },
    { label: t("running"), value: stats.running, icon: <IconPulse />, accent: "text-blue-500" },
    { label: t("failed"), value: stats.failed, icon: <IconAlert />, accent: "text-red-500" },
    { label: t("success_rate"), value: `${stats.success_rate}%`, icon: <IconPercent />, accent: isDark ? "text-gray-100" : "text-gray-900" },
  ] : [];

  return (
    <div className="space-y-5">
      {/* 语言切换（默认中文） */}
      <div className="flex items-center justify-end gap-1.5">
        <span className={`text-xs ${textMuted}`}>{t("lang_switch")}</span>
        {(["zh", "en"] as const).map((l) => (
          <button
            key={l}
            onClick={() => setLang(l)}
            className={`px-2.5 py-1 rounded-md text-xs font-medium transition-colors ${
              lang === l
                ? isDark ? "bg-blue-500/15 text-blue-400" : "bg-blue-50 text-blue-700"
                : isDark ? "text-gray-400 hover:text-gray-200 hover:bg-[#1c2128]" : "text-gray-500 hover:text-gray-900 hover:bg-gray-100"
            }`}
          >
            {l === "zh" ? "中文" : "English"}
          </button>
        ))}
      </div>
      {/* Stats */}
      {stats && (
        <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
          {statCards.map(({ label, value, icon, accent }) => (
            <div key={label} className={`rounded-lg border ${border} ${surface} p-4 flex items-start gap-3`}>
              <div className={`mt-0.5 ${textMuted}`}>{icon}</div>
              <div>
                <p className={`text-xs font-medium uppercase tracking-wider ${textMuted}`}>{label}</p>
                <p className={`text-2xl font-bold tabular-nums mt-0.5 ${accent}`}>{value}</p>
              </div>
            </div>
          ))}
          {Object.keys(stats.rating_distribution).length > 0 && (
            <div className={`col-span-2 md:col-span-5 rounded-lg border ${border} ${surface} p-4`}>
              <p className={`text-xs font-medium uppercase tracking-wider mb-3 ${textMuted}`}>{t("rating_distribution")}</p>
              <div className="flex gap-2.5 flex-wrap">
                {["A", "B", "C", "D"].map((r) => {
                  const count = stats.rating_distribution[r] || 0;
                  if (!count) return null;
                  const isActive = ratingFilter === r;
                  return (
                    <button
                      key={r}
                      onClick={() => handleRatingFilter(isActive ? "all" : r as RatingFilter)}
                      className={`inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-sm font-semibold border transition-all cursor-pointer ${isDark ? ratingColorDark(r) : ratingColor(r)} ${isActive ? "ring-2 ring-offset-1 ring-blue-500 shadow-sm" : "hover:shadow-sm"}`}
                    >
                      {r} <span className="font-mono">{count}</span>
                    </button>
                  );
                })}
                {ratingFilter !== "all" && (
                  <button
                    onClick={() => handleRatingFilter("all")}
                    className={`inline-flex items-center px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${isDark ? "text-gray-400 hover:bg-gray-800" : "text-gray-500 hover:bg-gray-100"}`}
                  >
                    {t("reset")}
                  </button>
                )}
              </div>
            </div>
          )}
        </div>
      )}

      {/* Filters */}
      <div className={`flex items-center gap-1.5 flex-wrap rounded-lg border ${border} ${surface} px-3 py-2`}>
        {(["all", "completed", "running", "failed"] as StatusFilter[]).map((f) => (
          <button
            key={f}
            onClick={() => handleFilterChange(f)}
            className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors ${
              statusFilter === f
                ? isDark ? "bg-blue-500/15 text-blue-400" : "bg-blue-50 text-blue-700"
                : isDark ? "text-gray-400 hover:text-gray-200 hover:bg-[#1c2128]" : "text-gray-500 hover:text-gray-900 hover:bg-gray-100"
            }`}
          >
            {f === "all" ? t("filter_all") : f === "completed" ? t("filter_completed") : f === "running" ? t("filter_running") : t("filter_failed")}
          </button>
        ))}

        <div className={`w-px h-5 mx-1.5 ${isDark ? "bg-[#21262d]" : "bg-gray-200"}`} />

        {(["all", "A", "B", "C", "D"] as RatingFilter[]).map((r) => (
          <button
            key={`r-${r}`}
            onClick={() => handleRatingFilter(r)}
            className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors ${
              ratingFilter === r
                ? r === "all"
                  ? isDark ? "bg-blue-500/15 text-blue-400" : "bg-blue-50 text-blue-700"
                  : `border ${isDark ? ratingColorDark(r) : ratingColor(r)} ring-1 ring-blue-500`
                : isDark ? "text-gray-400 hover:text-gray-200 hover:bg-[#1c2128]" : "text-gray-500 hover:text-gray-900 hover:bg-gray-100"
            }`}
          >
            {r === "all" ? t("filter_all_ratings") : `${t("filter_grade")} ${r}`}
          </button>
        ))}
      </div>

      {/* T12 第二行：报告指标过滤（区间 / 上限 / 下限）。空输入 = 不限制。 */}
      <div className={`rounded-lg border ${border} ${surface} px-3 py-2.5`}>
        <div className="flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-2">
            <span className={`text-xs font-semibold uppercase tracking-wider ${textMuted}`}>{t("filter_metrics")}</span>
            {activeMetricFilterCount > 0 && (
              <span className={`px-2 py-0.5 rounded-md text-[11px] font-mono ${isDark ? "bg-blue-500/15 text-blue-400" : "bg-blue-50 text-blue-700"}`}>
                {activeMetricFilterCount}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2.5 flex-wrap">
            <span className={`text-xs font-mono tabular-nums ${textMuted}`} data-testid="filter-hits">
              {t("filter_hits")} <span className={`font-semibold ${textPrimary}`}>{matchTotal ?? "—"}</span>
              {" / "}
              {t("filter_total")} <span className={`font-semibold ${textPrimary}`}>{stats?.total ?? "—"}</span>
            </span>
            <select
              value={statusFilter}
              onChange={(e) => handleFilterChange(e.target.value as StatusFilter)}
              aria-label={t("filter_status_label")}
              className={`px-2 py-1.5 rounded-md border text-xs font-medium ${border} ${surfaceAlt} ${textPrimary}`}
            >
              <option value="all">{t("filter_status_all")}</option>
              <option value="completed">{t("filter_completed")}</option>
              <option value="running">{t("filter_running")}</option>
              <option value="failed">{t("filter_failed")}</option>
            </select>
            <button
              onClick={resetAllFilters}
              disabled={!filtersActive}
              className={`px-3 py-1.5 rounded-md text-xs font-medium transition-colors ${!filtersActive ? "opacity-30 cursor-not-allowed" : isDark ? "text-gray-300 hover:bg-[#1c2128]" : "text-gray-600 hover:bg-gray-100"}`}
            >
              {t("reset")}
            </button>
          </div>
        </div>

        <div className="flex items-end gap-2 flex-wrap mt-2.5">
          {METRIC_FILTERS.map((spec) => (
            <label key={spec.key} className="flex flex-col gap-1">
              <span className={`text-[11px] font-medium whitespace-nowrap ${textSecondary}`}>
                {t(spec.labelKey)} {spec.kind === "min" ? t("filter_min_prefix") : t("filter_max_prefix")}
                {spec.percent ? ` ${t("filter_unit_pct")}` : ""}
              </span>
              <input
                type="number"
                step="any"
                inputMode="decimal"
                value={reportFilters[spec.key]}
                onChange={(e) => handleMetricFilter(spec.key, e.target.value)}
                placeholder={t("filter_no_limit")}
                data-testid={`filter-${spec.key}`}
                className={`${spec.width} px-2 py-1.5 rounded-md border text-xs font-mono tabular-nums ${border} ${surfaceAlt} ${textPrimary}`}
              />
            </label>
          ))}
        </div>

      </div>

      <details className={`mb-2 text-sm ${textSecondary}`}>
        <summary className="cursor-pointer">{t("task_columns")}</summary>
        <label className="mr-4"><input type="checkbox" checked={showId} onChange={(e) => changeOptionalColumn("task_id", e.target.checked, setShowId)} /> {t("col_task_id")}</label>
        <label><input type="checkbox" checked={showInstruction} onChange={(e) => changeOptionalColumn("instruction", e.target.checked, setShowInstruction)} /> {t("col_prompt")}</label>
      </details>

      {/* Table */}
      <div className={`rounded-lg border overflow-hidden ${border} ${surface}`}>
        <div className="overflow-x-auto">
          <table className="w-full">
            <thead>
              <tr className={`${surfaceAlt} border-b ${border}`}>
                {showId && sortHeader("task_id", "col_task_id", thClass)}
                {showInstruction && sortHeader("instruction", "col_prompt", thClass)}
                {sortHeader("expression", "col_expression", thClass)}
                {sortHeader("tag", "col_tag", thCenter)}
                {sortHeader("grade", "col_grade", thCenter)}
                {sortHeader("ls_sharpe", "m_ls_sharpe", thCenter)}
                {sortHeader("ls_annual", "m_ls_annual", thCenter)}
                {sortHeader("ic_mean", "m_ic", thCenter)}
                {sortHeader("ic_ir", "m_ic_ir", thCenter)}
                {sortHeader("turnover", "m_turnover", thCenter)}
                {sortHeader("max_drawdown", "m_max_drawdown", thCenter)}
                {sortHeader("score", "m_score", thCenter)}
                {sortHeader("status", "col_status", thCenter)}
                {sortHeader("duration", "col_duration", thCenter)}
                {sortHeader("created_at", "col_timestamp", thCenter)}
              </tr>
            </thead>
            <tbody className={isDark ? "divide-y divide-[#21262d]" : "divide-y divide-gray-100"}>
              {tasks.length === 0 && (
                <tr><td colSpan={13 + Number(showId) + Number(showInstruction)} className={`text-center py-20 ${textMuted}`}>
                  <div className="flex flex-col items-center gap-2">
                    <IconBrain />
                    <span className="text-sm">{t("no_tasks")}</span>
                  </div>
                </td></tr>
              )}
              {tasks.map((task) => {
                const rating = getRating(task);
                const expression = getExpression(task);
                const metrics = taskMetrics(task);
                return (
                  <tr
                    key={task.task_id}
                    onClick={() => setSelectedTask(task)}
                    className={`cursor-pointer transition-colors ${hoverRow}`}
                  >
                    {showId && <td className={`px-6 py-4 font-mono text-sm ${textMuted} whitespace-nowrap`}>{task.task_id}</td>}
                    {showInstruction && <td className={`px-6 py-4 max-w-[360px] truncate text-sm ${textPrimary}`}>{getPrompt(task)}</td>}
                    <td className={`px-6 py-4 max-w-[380px] truncate font-mono text-sm ${textSecondary}`}>{expression}</td>
                    <td className={`px-5 py-4 text-center whitespace-nowrap`}>
                      {getTag(task) ? (
                        <span className={`inline-block px-2 py-0.5 rounded-md text-xs font-medium border ${isDark ? "bg-violet-500/10 text-violet-400 border-violet-500/30" : "bg-violet-50 text-violet-700 border-violet-200"}`}>{getTag(task)}</span>
                      ) : (
                        <span className={textMuted}>-</span>
                      )}
                    </td>
                    <td className="px-5 py-4 text-center">
                      <div className="flex flex-col items-center gap-1">
                        {rating ? (
                          <span className={`inline-block px-2.5 py-0.5 rounded-md text-xs font-bold border ${isDark ? ratingColorDark(rating) : ratingColor(rating)}`}>{rating}</span>
                        ) : (
                          <span className={textMuted}>-</span>
                        )}
                        {/* T36：仅评分徽标（score_factor 的初筛任务）——放在已有评级列里，不加新列 */}
                        {isScoreOnly(task) && scoreOnlyBadge(task, `score-only-${task.task_id}`)}
                      </div>
                    </td>
                    {metrics.map((cell, index) => (
                      <td key={index} className="px-3 py-4 text-center whitespace-nowrap">{cell}</td>
                    ))}
                    <td className="px-5 py-4 text-center whitespace-nowrap">{statusBadge(task.status)}</td>
                    <td className={`px-5 py-4 text-center font-mono text-sm tabular-nums ${textMuted} whitespace-nowrap`}>{formatDuration(task)}</td>
                    <td className={`px-5 py-4 text-center font-mono text-sm tabular-nums ${textMuted} whitespace-nowrap`}>{formatTime(task)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      {/* Pagination */}
      <div className="flex items-center justify-center gap-4">
        <button
          onClick={() => setPage((p) => Math.max(1, p - 1))}
          disabled={page === 1}
          className={`p-1.5 rounded-md transition-colors ${page === 1 ? "opacity-30 cursor-not-allowed" : isDark ? "hover:bg-[#1c2128] text-gray-400" : "hover:bg-gray-100 text-gray-600"}`}
        >
          <ChevronLeft className="h-4 w-4" />
        </button>
        <span className={`text-xs font-mono uppercase tracking-wider ${textMuted}`}>{t("page")} {page}{t("page_suffix")}</span>
        <button
          onClick={() => setPage((p) => p + 1)}
          disabled={tasks.length < pageSize}
          className={`p-1.5 rounded-md transition-colors ${tasks.length < pageSize ? "opacity-30 cursor-not-allowed" : isDark ? "hover:bg-[#1c2128] text-gray-400" : "hover:bg-gray-100 text-gray-600"}`}
        >
          <ChevronRight className="h-4 w-4" />
        </button>
      </div>

      {/* Detail modal */}
      {selectedTask && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm" onClick={() => setSelectedTask(null)}>
          <div
            className={`w-full max-w-2xl max-h-[80vh] overflow-y-auto rounded-xl border shadow-2xl ${border} ${surface} p-6`}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between mb-5">
              <div className="flex items-center gap-2.5">
                <div className={`p-1.5 rounded-md ${isDark ? "bg-blue-500/10 text-blue-400" : "bg-blue-50 text-blue-600"}`}>
                  <IconBrain />
                </div>
                <h3 className={`text-lg font-semibold ${textPrimary}`}>{t("task_detail")}</h3>
                <span className={`font-mono text-xs ${textMuted}`}>{selectedTask.task_id}</span>
              </div>
              <button onClick={() => setSelectedTask(null)} className={`p-1.5 rounded-md transition-colors ${isDark ? "text-gray-400 hover:bg-[#1c2128]" : "text-gray-400 hover:bg-gray-100"}`}>
                <svg className="w-4 h-4" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M4 4l8 8M12 4l-8 8" /></svg>
              </button>
            </div>

            <div className="space-y-5">
              <div>
                <p className={`text-xs font-medium uppercase tracking-wider mb-1.5 ${textMuted}`}>{t("col_prompt")}</p>
                <p className={`text-sm leading-relaxed ${textPrimary}`}>{getPrompt(selectedTask)}</p>
              </div>

              <div>
                <p className={`text-xs font-medium uppercase tracking-wider mb-1.5 ${textMuted}`}>{t("col_expression")}</p>
                <div className={`font-mono text-sm p-3 rounded-lg border ${border} ${surfaceAlt} ${textPrimary}`}>{getExpression(selectedTask)}</div>
              </div>

              {getTag(selectedTask) && (
                <div>
                  <p className={`text-xs font-medium uppercase tracking-wider mb-1.5 ${textMuted}`}>{t("col_tag")}</p>
                  <span className={`inline-block px-2.5 py-1 rounded-md text-sm font-medium border ${isDark ? "bg-violet-500/10 text-violet-400 border-violet-500/30" : "bg-violet-50 text-violet-700 border-violet-200"}`}>{getTag(selectedTask)}</span>
                </div>
              )}

              <div className="flex items-center gap-3 flex-wrap">
                {statusBadge(selectedTask.status)}
                {getRating(selectedTask) && (
                  <span className={`px-2.5 py-0.5 rounded-md text-xs font-bold border ${isDark ? ratingColorDark(getRating(selectedTask)) : ratingColor(getRating(selectedTask))}`}>{getRating(selectedTask)}</span>
                )}
                {/* T36：卡片详情同样标注「仅评分」 */}
                {isScoreOnly(selectedTask) && scoreOnlyBadge(selectedTask, "detail-score-only")}
              </div>
              {isScoreOnly(selectedTask) && (
                <div className={`text-sm p-3 rounded-lg border ${isDark ? "bg-amber-500/10 text-amber-400 border-amber-500/20" : "bg-amber-50 text-amber-700 border-amber-200"}`}>
                  {scoreOnlyNote(selectedTask)}
                </div>
              )}
              {selectedTask.error && (
                <div className={`text-sm p-3 rounded-lg border ${isDark ? "bg-red-500/10 text-red-400 border-red-500/20" : "bg-red-50 text-red-600 border-red-200"}`}>
                  {typeof selectedTask.error === "string" ? selectedTask.error : JSON.stringify(selectedTask.error)}
                </div>
              )}

              {selectedTask.result?.backtest_summary && (
                <div>
                  <p className={`text-xs font-medium uppercase tracking-wider mb-2.5 ${textMuted}`}>{t("key_metrics")}</p>
                  <div className="grid grid-cols-2 md:grid-cols-4 gap-2.5">
                    {[
                      { label: t("m_top_sharpe"), value: performance.topSharpe?.toFixed(2) ?? "—" },
                      { label: t("m_top_annual"), value: performance.topAnnual == null ? "—" : `${(performance.topAnnual * 100).toFixed(1)}%` },
                      { label: t("m_ls_sharpe"), value: performance.longShortSharpe?.toFixed(2) ?? "—" },
                      { label: t("m_ls_annual"), value: performance.longShortAnnual == null ? "—" : `${(performance.longShortAnnual * 100).toFixed(1)}%` },
                      { label: t("m_rank_ic"), value: (selectedTask.result.backtest_summary.rank_ic_mean as number | undefined)?.toFixed(4) },
                      { label: t("m_ic_ir"), value: (selectedTask.result.backtest_summary.ic_ir as number | undefined)?.toFixed(2) },
                      { label: t("m_turnover"), value: (selectedTask.result.backtest_summary.turnover as number | undefined)?.toFixed(3) },
                      { label: t("m_fitness"), value: (selectedTask.result.backtest_summary.wq_fitness as number | undefined)?.toFixed(3) },
                      { label: t("m_monotonicity"), value: selectedTask.result.backtest_summary.monotonicity_score?.toFixed(2) },
                      { label: t("m_spread"), value: selectedTask.result.backtest_summary.spread?.toFixed(2) },
                    ].map(({ label, value }) => value != null ? (
                      <div key={label} className={`p-2.5 rounded-lg border ${border} ${surfaceAlt}`}>
                        <p className={`text-xs ${textMuted}`}>{label}</p>
                        <p className={`text-sm font-mono font-semibold tabular-nums mt-0.5 ${textPrimary}`}>{value}</p>
                      </div>
                    ) : null)}
                  </div>
                </div>
              )}

              {selectedTask.result?.wq_brain && Object.keys(selectedTask.result.wq_brain).length > 0 ? (
                <div>
                  <p className={`text-xs font-medium uppercase tracking-wider mb-2.5 ${textMuted}`}>{t("wq_local_estimate")}</p>
                  <div className="grid grid-cols-2 md:grid-cols-4 gap-2.5">
                    {[
                      { label: t("m_wq_sharpe"), value: selectedTask.result.wq_brain.wq_sharpe?.toFixed(2) ?? "—" },
                      { label: t("m_wq_fitness"), value: selectedTask.result.wq_brain.wq_fitness?.toFixed(3) ?? "—" },
                      { label: t("m_wq_returns"), value: selectedTask.result.wq_brain.wq_returns != null ? `${(selectedTask.result.wq_brain.wq_returns * 100).toFixed(1)}%` : "—" },
                      { label: t("m_wq_rating"), value: selectedTask.result.wq_brain.wq_rating ?? "—" },
                    ].map(({ label, value }) => (
                      <div key={label} className={`p-2.5 rounded-lg border ${border} ${surfaceAlt}`}>
                        <p className={`text-xs ${textMuted}`}>{label}</p>
                        <p className={`text-sm font-mono font-semibold tabular-nums mt-0.5 ${textPrimary}`}>{value}</p>
                      </div>
                    ))}
                  </div>
                </div>
              ) : selectedTask.result?.backtest_summary && (
                <p className={`text-sm ${textMuted}`}>{t("wq_local_missing")}</p>
              )}

              {(selectedTask.result?.scoring || selectedTask.result?.anti_overfit || selectedTask.result?.adversarial) && (
                <RobustnessCard
                  scoring={selectedTask.result.scoring}
                  antiOverfit={selectedTask.result.anti_overfit}
                  adversarial={selectedTask.result.adversarial}
                />
              )}

              {getRating(selectedTask) === "A" && selectedTask.status === "completed" && !isScoreOnly(selectedTask) && (
                <ResearchWQSimulation key={selectedTask.task_id} taskId={selectedTask.task_id} />
              )}

              {getRating(selectedTask) === "A" && !(
                selectedTask.result?.interpretation?.conclusion ||
                selectedTask.result?.interpretation?.logic ||
                selectedTask.result?.interpretation?.guidance
              ) && (
                <div className={`text-sm p-3 rounded-lg border ${border} ${surfaceAlt}`}>
                  {t(selectedTask.result?.analysis_status === "running" ? "analysis_running"
                    : selectedTask.result?.analysis_status === "pending" ? "analysis_pending"
                    : selectedTask.result?.analysis_status === "failed" ? "analysis_failed"
                    : selectedTask.result?.analysis_status === "unavailable" ? "analysis_unavailable" : "analysis_missing")}
                  {["failed", "unavailable"].includes(selectedTask.result?.analysis_status ?? "") && (
                    <button className="ml-3 underline" onClick={() => void retryAnalysis(selectedTask.task_id)}>
                      {t("analysis_retry")}
                    </button>
                  )}
                  {analysisRetryError && <p role="alert">{analysisRetryError}</p>}
                </div>
              )}
              {(selectedTask.result?.interpretation?.conclusion
                || selectedTask.result?.interpretation?.logic
                || selectedTask.result?.interpretation?.guidance) && (
                <div>
                  <div className={`flex items-center gap-1.5 mb-2.5 ${textMuted}`}>
                    <IconBrain />
                    <p className="text-xs font-medium uppercase tracking-wider">{t("ai_analysis")}</p>
                  </div>
                  <div className={`p-3.5 rounded-lg border space-y-2.5 text-sm ${border} ${surfaceAlt}`}>
                    {selectedTask.result.interpretation.conclusion && (
                      <p className={textPrimary}><span className={`font-semibold ${textSecondary}`}>{t("conclusion")}</span>{selectedTask.result.interpretation.conclusion}</p>
                    )}
                    {selectedTask.result.interpretation.logic && (
                      <p className={textPrimary}><span className={`font-semibold ${textSecondary}`}>{t("logic")}</span>{selectedTask.result.interpretation.logic}</p>
                    )}
                    {selectedTask.result.interpretation.guidance && (
                      <p className={textPrimary}><span className={`font-semibold ${textSecondary}`}>{t("guidance")}</span>{selectedTask.result.interpretation.guidance}</p>
                    )}
                  </div>
                </div>
              )}

              {selectedTask.result?.report_url ? (
                <a
                  href={getReportUrl(selectedTask.result.report_url)}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-blue-600 text-white text-sm font-medium hover:bg-blue-500 transition-colors shadow-sm"
                >
                  <ExternalLink className="h-4 w-4" />
                  {t("view_report")}
                </a>
              ) : selectedTask.result?.report_status === "generating" ? (
                <span
                  className={`inline-flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium ${isDark ? "bg-gray-800 text-gray-400" : "bg-gray-100 text-gray-500"}`}
                >
                  {t("report_generating")}
                </span>
              ) : selectedTask.result?.report_status === "failed" ? (
                <span className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-red-50 text-sm font-medium text-red-600">
                  {t("report_failed")}
                </span>
              ) : null}

              {selectedTask.status === "completed" && getExpression(selectedTask) !== "—" && (
                <div className="flex items-center gap-3 flex-wrap">
                  <button
                    type="button"
                    disabled={saveState.status === "saving"}
                    onClick={() => void handleSaveFactor(selectedTask)}
                    className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-teal-600 text-white text-sm font-medium hover:bg-teal-700 transition-colors disabled:opacity-50"
                  >
                    <Star className="h-4 w-4" />
                    {saveState.status === "saving" ? t("saving_factor") : t("save_factor")}
                  </button>
                  {saveState.status === "ok" && (
                    <span className={`text-sm ${isDark ? "text-emerald-400" : "text-emerald-700"}`}>{saveState.text}</span>
                  )}
                  {saveState.status === "exists" && (
                    <span className={`text-sm ${isDark ? "text-amber-400" : "text-amber-700"}`}>{saveState.text}</span>
                  )}
                  {saveState.status === "err" && (
                    <span className="text-sm text-red-500">{saveState.text}</span>
                  )}
                </div>
              )}

              {selectedTask.result?.params && (
                <div>
                  <p className={`text-xs font-medium uppercase tracking-wider mb-1.5 ${textMuted}`}>{t("parameters")}</p>
                  <p className={`text-xs font-mono tabular-nums ${textSecondary}`}>
                    {selectedTask.result.params.universe} · {selectedTask.result.params.start_date} ~ {selectedTask.result.params.end_date} · {selectedTask.result.params.n_groups}G · {selectedTask.result.params.holding_period}D hold · {selectedTask.result.params.stock_count} stocks
                  </p>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
