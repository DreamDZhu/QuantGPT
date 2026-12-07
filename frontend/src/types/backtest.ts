export type TaskStatus =
  | "pending"
  | "generating_expression"
  | "validating"
  | "fetching_data"
  | "fetching_fundamentals"
  | "backtesting"
  | "analyzing"
  | "generating_report"
  | "completed"
  | "failed"
  | "cancelled"
  | "iterating"
  | "iteration_completed";

export interface BacktestRequest {
  prompt: string;
  universe?: string;
  start_date?: string;
  end_date?: string;
  n_groups?: number;
  holding_period?: number;
  /** T23(P3)：基准。缺省/auto/null = 随股票池配对（后端 resolve_benchmark）；只有显式写
   *  sh000001 才用上证指数作对照基准。 */
  benchmark?: string;
  neutralize_industry?: boolean;
  neutralize_cap?: boolean;
  /** 完整报告语言：跟随当前界面语言，缺省 zh（服务端同款缺省） */
  lang?: "zh" | "en";
}

export interface BacktestMetrics {
  total_return: number;
  cagr: number;
  sharpe: number;
  sortino: number;
  max_drawdown: number;
  volatility: number;
  win_rate: number;
  profit_factor: number;
  benchmark_total_return?: number | null;
  benchmark_cagr?: number | null;
  /** T23(P3) 三档回撤与超额指标（只展示，不进评分）。回撤是**正数幅度**；
   *  没有基准时后三项为 null，多空回撤缺省退化成主序列自身回撤。 */
  ls_max_drawdown?: number | null;
  excess_max_drawdown?: number | null;
  information_ratio?: number | null;
  tracking_error?: number | null;
}

export interface GroupReturn {
  group: string;
  annual_return: number;
  sharpe: number;
  max_drawdown: number;
}

export interface IterationCandidate {
  expression: string;
  score: number;
  grade: "A" | "B" | "C" | "D";
  component_scores: Record<string, number>;
  backtest_summary: {
    strategy_kind?: "top_group";
    long_short_sharpe: number;
    long_short_annual?: number;
    top_group_sharpe?: number;
    monotonicity_score: number;
    spread: number;
    group_returns: Record<string, GroupReturn>;
    ic_mean?: number;
    rank_ic_mean?: number;
    ic_ir?: number;
    ic_win_rate?: number;
    turnover?: number;
    wq_fitness?: number;
  };
  report_metrics: BacktestMetrics;
  report_url: string;
  status: "success" | "failed";
  error?: string;
}

export interface StockFactorInfo {
  stock_code: string;
  factor_value: number;
  factor_rank: number;
  group: number;
  group_label: string;
  period_return: number;
}

export interface StockFactorData {
  rebalance_date: string;
  flipped: boolean;
  total_stock_count: number;
  stocks: StockFactorInfo[];
}

export interface FactorInterpretation {
  logic: string;
  source: string;
  guidance: string;
  risk: string;
  rating?: string;
  rating_reason?: string;
  conclusion?: string;
  suggestions?: string[];
}

export interface WQISTest {
  value: number;
  threshold?: number;
  threshold_min?: number;
  threshold_max?: number;
  label: string;
  pass: boolean;
}

export interface WQSubUniverse {
  sub_sharpe_a: number;
  sub_sharpe_b: number;
  sub_sharpe_min: number;
  threshold: number;
  pass: boolean;
}

export interface WQBrain {
  wq_sharpe: number;
  wq_turnover: number;
  wq_returns: number;
  wq_fitness: number;
  wq_max_weight: number;
  wq_rating: string;
  margin_bps: number;
  submittable: boolean;
  sub_universe: WQSubUniverse;
  wq_is_tests: Record<string, WQISTest>;
}

export interface RobustnessTest {
  name: string;
  passed: boolean;
  details: Record<string, unknown>;
}

export interface RobustnessResult {
  score: number;
  recommendation: string;
  passed_count: number;
  total_count: number;
  tests: RobustnessTest[];
}

export interface ScoringResult {
  score: number;
  grade: "A" | "B" | "C" | "D";
  component_scores: Record<string, number>;
  capped?: boolean;
  cap_reason?: string;
  /** T21 起冻结的评价口径指纹；T21 之前的旧任务没有这个字段 */
  profile_version?: string | null;
}

export type ReportStatus = "generating" | "ready" | "failed";

export interface BacktestResult {
  /** Q3: 报告异步生成 —— 任务完成时可能还没有 HTML，故可为 null */
  report_url: string | null;
  /** 报告渲染状态；旧任务无此字段时按 report_url 是否存在推断 */
  report_status?: ReportStatus;
  report_error?: string | null;
  /** T36：MCP score_factor 的初筛标记 —— true 表示这条任务只有评分、不会有报告。
   *  run_backtest / run_batch 写 false，旧任务没有这个字段。 */
  score_only?: boolean;
  /** score_factor 下发的说明文案（界面只展示，不自己编造） */
  report_note?: string | null;
  report_rendered?: boolean;
  metrics: BacktestMetrics;
  wq_brain?: WQBrain;
  anti_overfit?: RobustnessResult | null;
  adversarial?: RobustnessResult | null;
  scoring?: ScoringResult | null;
  backtest_summary: {
    long_short_sharpe: number;
    long_short_annual?: number;
    top_group_sharpe?: number;
    monotonicity_score: number;
    spread: number;
    group_returns: Record<string, GroupReturn>;
    ic_mean?: number;
    rank_ic_mean?: number;
    ic_ir?: number;
    ic_win_rate?: number;
    turnover?: number;
    wq_fitness?: number;
  };
  params: {
    expression: string;
    universe: string;
    start_date: string;
    end_date: string;
    n_groups: number;
    holding_period: number;
    benchmark: string;
    /** T23(P3)：这个基准是怎么来的 —— explicit / paired / fallback（历史任务可能没有这个字段） */
    benchmark_source?: string;
    stock_count: number;
  };
  llm: {
    prompt: string;
    generated_expression: string;
  };
  interpretation?: FactorInterpretation;
  analysis_status?: "pending" | "running" | "completed" | "failed" | "unavailable";
  stock_factor_data?: StockFactorData | null;
  nav_series?: { date: string; value: number }[];
}

export interface Session {
  id: string;
  name: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface TaskReportSummary {
  // T12：列表接口附带的报告摘要。缺失指标是 null，不会用 0 冒充。
  // 单位与存储一致：ls_annual / turnover / max_drawdown 是小数（0.12 = 12%）。
  ls_sharpe: number | null;
  ls_annual: number | null;
  ic_mean: number | null;
  ic_ir: number | null;
  turnover: number | null;
  max_drawdown: number | null;
  score: number | null;
  grade: string | null;
  status: string | null;
  created_at: string | null;
  expression: string | null;
}

export interface Task {
  task_id: string;
  status: TaskStatus;
  session_id?: string;
  params?: BacktestRequest;
  expression?: string;
  error?: string;
  result?: BacktestResult;
  task_type?: "backtest" | "iteration" | "composite";
  parent_task_id?: string;
  candidates?: IterationCandidate[];
  candidates_done?: number;
  candidates_total?: number;
  selected_candidate_index?: number;
  ls_sharpe?: number | null;
  ls_annual?: number | null;
  ic_mean?: number | null;
  ic_ir?: number | null;
  turnover?: number | null;
  max_drawdown?: number | null;
  score?: number | null;
  grade?: string | null;
  created_at?: string | null;
  duration_seconds?: number | null;
}
