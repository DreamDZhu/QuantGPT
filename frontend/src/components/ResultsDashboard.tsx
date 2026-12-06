import type { BacktestResult } from "../types/backtest";
import type { ReactNode } from "react";
import { Star } from "lucide-react";
import MetricCard from "./MetricCard";
import GroupReturnsTable from "./GroupReturnsTable";
import ReportViewer from "./ReportViewer";
import StockFactorPanel from "./StockFactorPanel";
import FactorInterpretationCard from "./FactorInterpretationCard";
import ShareCardButton from "./ShareCardButton";
import WQBrainCard from "./WQBrainCard";
import RobustnessCard from "./RobustnessCard";
import ProfileVersionLine from "./ProfileVersionLine";
import { useColorMode } from "../contexts/ColorModeContext";
import { useLang } from "../contexts/LangContext";

interface Props {
  result: BacktestResult;
  iterationSlot?: ReactNode;
  onSaveFactor?: () => void;
  isSaving?: boolean;
  isSaved?: boolean;
  /** T24(P4)：口径预览需要任务 id（不传则预览里手填） */
  taskId?: string;
}

function pct(n: number): string {
  return (n * 100).toFixed(2) + "%";
}

function num(n: number): string {
  return n.toFixed(4);
}

/** 基准从哪来（T23/P3）：explicit=显式选的，paired=随股票池配对，fallback=没配对才兜底。
 *  T24(P4)：这段文案改走 LangContext，中英两套都在册；未知来源不猜，返回空串。 */
function benchmarkSourceLabel(source: string | null | undefined, t: (key: string) => string): string {
  if (source === "paired") return t("bench_src_paired");
  if (source === "fallback") return t("bench_src_fallback");
  if (source === "explicit") return t("bench_src_explicit");
  return "";
}

/** 三档回撤是「幅度」（正数）；缺字段一律显示占位符，不猜数值。 */
function drawdownText(value?: number | null): string {
  return value == null ? "—" : pct(value);
}

export default function ResultsDashboard({ result, iterationSlot, onSaveFactor, isSaving, isSaved, taskId }: Props) {
  const { isDark } = useColorMode();
  const { t } = useLang();
  const { metrics, backtest_summary, report_url, params } = result;

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h3 className={`text-sm font-medium ${isDark ? "text-gray-300" : "text-gray-700"}`}>回测结果</h3>
        <div className="flex items-center gap-3">
          <ShareCardButton result={result} />
          {onSaveFactor && (
            <button
              onClick={onSaveFactor}
              disabled={isSaving || isSaved}
              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors disabled:opacity-50 ${
                isSaved
                  ? "text-amber-600 bg-amber-50 cursor-default"
                  : "text-amber-700 bg-amber-50 hover:bg-amber-100"
              }`}
            >
              <Star className={`h-3.5 w-3.5 ${isSaved ? "fill-amber-400" : ""}`} />
              {isSaved ? "已收藏" : isSaving ? "保存中..." : "收藏因子"}
            </button>
          )}
          <span className="text-xs text-gray-400">
            {params.universe} · {params.start_date} ~ {params.end_date} · {params.stock_count} 只股票
            {params.benchmark ? ` · 基准 ${params.benchmark}${benchmarkSourceLabel(params.benchmark_source, t)}` : ""}
          </span>
        </div>
      </div>

      <div className={`rounded-xl border ${isDark ? "border-gray-700" : "border-gray-200"} ${isDark ? "bg-gray-900" : "bg-white"} px-4 py-3`}>
        <p className={`text-xs font-medium ${isDark ? "text-gray-400" : "text-gray-500"} mb-1`}>因子表达式</p>
        <code className={`text-sm ${isDark ? "text-amber-400" : "text-blue-700"} font-mono break-all leading-relaxed`}>{params.expression}</code>
      </div>

      {result.interpretation && Object.keys(result.interpretation).length > 0 && (
        <FactorInterpretationCard interpretation={result.interpretation} />
      )}

      {/* T22(P2) 口径版本行：在指标卡之前，旧任务显示「历史默认（未冻结）」；
          T24(P4) 行尾的「口径」入口打开编辑器，taskId 让 preview 自动带入当前任务 */}
      <ProfileVersionLine
        profileVersion={result.scoring?.profile_version ?? null}
        taskId={taskId ?? null}
      />

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <MetricCard label="总收益" value={pct(metrics.total_return)} color={metrics.total_return >= 0 ? "green" : "red"} sub={metrics.benchmark_total_return != null ? pct(metrics.benchmark_total_return) : undefined} />
        <MetricCard label="年化收益" value={pct(metrics.cagr)} color={metrics.cagr >= 0 ? "green" : "red"} sub={metrics.benchmark_cagr != null ? pct(metrics.benchmark_cagr) : undefined} />
        <MetricCard label="Sharpe" value={num(metrics.sharpe)} color={metrics.sharpe >= 1 ? "green" : "default"} />
        <MetricCard label="Sortino" value={num(metrics.sortino)} />
        <MetricCard label="最大回撤" value={pct(metrics.max_drawdown)} color="red" />
        <MetricCard label="波动率" value={pct(metrics.volatility)} />
        <MetricCard label="胜率" value={pct(metrics.win_rate)} />
        <MetricCard label="盈亏比" value={num(metrics.profit_factor)} />
      </div>

      {/* T23(P3) 三档回撤 + 超额指标：只做展示参考，不进评分/评级（drawdown_policy.gate 为空）。
          T24(P4)：三档齐全（绝对 / 超额 / 多空）并补上「口径不同、不可互比」的说明，文案走中英两套。 */}
      {(metrics.ls_max_drawdown != null || metrics.excess_max_drawdown != null || metrics.tracking_error != null) && (
        <>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3" data-testid="drawdown-trio">
            <MetricCard label={t("dd_abs_label")} value={drawdownText(Math.abs(metrics.max_drawdown))} color="red" subLabel={t("dd_abs_hint")} />
            <MetricCard label={t("dd_excess_label")} value={drawdownText(metrics.excess_max_drawdown)} color="red" subLabel={t("dd_excess_hint")} />
            <MetricCard label={t("dd_ls_label")} value={drawdownText(metrics.ls_max_drawdown)} color="red" subLabel={t("dd_ls_hint")} />
            <MetricCard label={t("dd_te_label")} value={drawdownText(metrics.tracking_error)} />
          </div>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <MetricCard label={t("dd_ir_label")} value={metrics.information_ratio == null ? "—" : num(metrics.information_ratio)} />
          </div>
          <p className="text-xs text-gray-400" data-testid="drawdown-note">
            {t("dd_note")}
          </p>
        </>
      )}

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <MetricCard label="多头 Sharpe" value={num(backtest_summary.top_group_sharpe ?? backtest_summary.long_short_sharpe)} color={(backtest_summary.top_group_sharpe ?? backtest_summary.long_short_sharpe) >= 1 ? "green" : "default"} />
        <MetricCard label="多空年化" value={pct(backtest_summary.long_short_annual ?? 0)} color={(backtest_summary.long_short_annual ?? 0) >= 0 ? "green" : "red"} />
        <MetricCard label="单调性" value={num(backtest_summary.monotonicity_score)} color={backtest_summary.monotonicity_score >= 0.8 ? "green" : "default"} />
        <MetricCard label="分组价差" value={pct(backtest_summary.spread)} color={backtest_summary.spread >= 0 ? "green" : "red"} />
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <MetricCard label="IC 均值" value={num(backtest_summary.ic_mean ?? 0)} color={(backtest_summary.ic_mean ?? 0) > 0.03 ? "green" : (backtest_summary.ic_mean ?? 0) < -0.03 ? "red" : "default"} />
        <MetricCard label="Rank IC" value={num(backtest_summary.rank_ic_mean ?? 0)} color={(backtest_summary.rank_ic_mean ?? 0) > 0.03 ? "green" : (backtest_summary.rank_ic_mean ?? 0) < -0.03 ? "red" : "default"} />
        <MetricCard label="IR (IC/std)" value={num(backtest_summary.ic_ir ?? 0)} color={Math.abs(backtest_summary.ic_ir ?? 0) >= 0.5 ? "green" : "default"} />
        <MetricCard label="IC 胜率" value={pct(backtest_summary.ic_win_rate ?? 0)} color={(backtest_summary.ic_win_rate ?? 0) >= 0.55 ? "green" : "default"} />
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <MetricCard label="换手率" value={pct(backtest_summary.turnover ?? 0)} />
        <MetricCard label="WQ Fitness" value={num(backtest_summary.wq_fitness ?? 0)} color={(backtest_summary.wq_fitness ?? 0) >= 1.0 ? "green" : "default"} />
      </div>

      <RobustnessCard
        antiOverfit={result.anti_overfit}
        adversarial={result.adversarial}
        scoring={result.scoring}
      />

      {result.wq_brain && Object.keys(result.wq_brain.wq_is_tests ?? {}).length > 0 && (
        <WQBrainCard wqBrain={result.wq_brain} />
      )}

      {iterationSlot}

      {result.stock_factor_data && (
        <StockFactorPanel
          data={result.stock_factor_data}
          expression={params.expression}
          topGroupAnnualReturn={
            Object.values(backtest_summary.group_returns)
              .reduce((best, g) => g.annual_return > best ? g.annual_return : best, -Infinity)
          }
        />
      )}

      <GroupReturnsTable groupReturns={backtest_summary.group_returns} />
      <ReportViewer
        reportUrl={report_url}
        reportStatus={result.report_status}
        reportError={result.report_error}
      />
    </div>
  );
}
