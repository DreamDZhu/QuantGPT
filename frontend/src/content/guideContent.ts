/**
 * 使用指南页的正文内容（T30）。
 *
 * 约定：界面骨架文案（Tab 名、区块标题、按钮、徽章、错误码标签）登记在
 * `contexts/LangContext.tsx`（guide_* 前缀）；这里的长文正文 / 表格行 / 代码块
 * 以结构化 zh+en 双份保存在本文件，组件一律用 `useLang().lang` 选语言。
 *
 * 内容不是抄文档：字段/算子清单来自 `quantgpt/expression_parser.py` 与
 * `quantgpt/fundamental_data.py` 的实测白名单，MCP 工具表来自 `quantgpt/mcp_server.py`，
 * 案例表达式逐条用 `parse_expression(expr, mode="local")` 实测通过。
 * 权威清单运行时以 MCP `list_operators` / `list_universes` 为准。
 */

export interface Bi {
  zh: string;
  en: string;
}

export interface NamedRow {
  name: string;
  desc: Bi;
}

export interface FieldGroup {
  title: Bi;
  note: Bi;
  items: NamedRow[];
}

export interface ErrorRow {
  symptom: Bi;
  cause: Bi;
  fix: Bi;
}

export interface ArgRow {
  name: string;
  type: string;
  def: string;
  desc: Bi;
}

export interface ReturnRow {
  name: string;
  desc: Bi;
}

export const MCP_URL = "http://127.0.0.1:8003/mcp";
export const OPENAPI_URL = "http://127.0.0.1:8003/openapi.json";
export const DOC_MINING_URL = "https://github.com/Miasyster/QuantGPT/blob/main/docs/FACTOR_MINING.md";
export const DOC_QUICKSTART_URL = "https://github.com/Miasyster/QuantGPT/blob/main/docs/QUICKSTART.md";

// ─── 手动使用 ──────────────────────────────────────────────────────
export const MANUAL_STEPS: { title: Bi; body: Bi[]; code?: Bi }[] = [
  {
    title: { zh: "1. 启动服务", en: "1. Start the server" },
    body: [
      {
        zh: "在项目根目录执行 restart.sh：它会停掉 8003 上的旧进程与残留 worker、构建前端、用 .venv 解释器启动服务，最后自检 /api/v1/health。只想重启不重新构建前端时加 --no-build。",
        en: "Run restart.sh from the project root: it stops the old process on port 8003 plus leftover pool workers, builds the frontend, starts the service with the project .venv interpreter, then self-checks /api/v1/health. Add --no-build to skip the frontend build.",
      },
      {
        zh: "服务地址是 http://127.0.0.1:8003（REST + 界面 + MCP 同一端口）。uvicorn 没有热重载：改过后端代码必须重启才生效。",
        en: "The service listens on http://127.0.0.1:8003 (REST + UI + MCP on the same port). uvicorn has no hot reload: backend changes require a restart.",
      },
    ],
    code: {
      zh: [
        "# 启动 / 重启（含前端构建）",
        "cd G:/ptrade/tools/QuantGPT && bash restart.sh",
        "# 只重启，不重新构建前端",
        "bash restart.sh --no-build",
        "# 健康检查",
        "curl http://127.0.0.1:8003/api/v1/health",
      ].join("\n"),
      en: [
        "# start / restart (frontend included)",
        "cd G:/ptrade/tools/QuantGPT && bash restart.sh",
        "# restart only, skip the frontend build",
        "bash restart.sh --no-build",
        "# health check",
        "curl http://127.0.0.1:8003/api/v1/health",
      ].join("\n"),
    },
  },
  {
    title: { zh: "2. 打开界面", en: "2. Open the UI" },
    body: [
      {
        zh: "浏览器打开 http://127.0.0.1:8003。顶栏依次是：研究总览、单因子回测、多因子组合、因子对比、因子库、数据健康、使用指南。右上角切换语言（中/英）与深浅色，选择会记住。",
        en: "Open http://127.0.0.1:8003. The top tabs are: Research Overview, Single Factor, Composite, Comparison, Factor Library, Data Health, User Guide. The header switches language (zh/en) and light/dark; the choice is persisted.",
      },
      {
        zh: "不需要登录也能回测（访客身份）。日期与股票池的默认值取自数据健康接口，不要自己写死日期。",
        en: "Backtests work without login (guest). Date and universe defaults come from the data-health endpoints, so nothing is hard-coded.",
      },
    ],
  },
  {
    title: { zh: "3. 单因子回测", en: "3. Single-factor backtest" },
    body: [
      {
        zh: "在「单因子回测」输入一条表达式（例如 rank(pe)），选股票池与持仓周期，提交后会看到进度阶段与结果：Rank IC / ICIR / 多空 Sharpe / 分组收益与单调性 / 换手 / 综合评分与评级 / 反过拟合与对抗验证。",
        en: "Type one expression (e.g. rank(pe)) in Single Factor, pick a universe and holding period. The result shows Rank IC / ICIR / long-short Sharpe / group returns and monotonicity / turnover / composite score and grade / anti-overfit and adversarial checks.",
      },
      {
        zh: "报告是异步生成的：指标先出，QuantStats HTML 稍后出现在「查看完整报告」。报告只含基准 vs 策略的收益指标表，IC / ICIR / 分组收益在结果面板与 API 里，不在 HTML 里。",
        en: "The report is rendered asynchronously: metrics appear first, the QuantStats HTML shows up under View Full Report once ready. The HTML only carries the benchmark-vs-strategy table; IC / ICIR / group returns live in the result panel and the API.",
      },
      {
        zh: "点「保存因子」把这条因子写进因子库（含当时评级快照），之后可在「因子库」浏览、搜索、改分类，或在「单因子回测」的导入面板里复用表达式。",
        en: "Save Factor stores the expression in the factor library (with the rating snapshot at save time); you can then browse, search, re-categorise it, or reuse it from the import panel in Single Factor.",
      },
      {
        zh: "「数据健康」看三源清单、18:00 同步状态、星耀↔stockdb 对账与异常明细；「因子对比」看多条因子的横向对比与相关性。",
        en: "Data Health lists the three sources, the 18:00 sync status, xingyao-vs-stockdb reconciliation and anomalies; Comparison lines several factors up side by side with correlations.",
      },
    ],
    code: {
      zh: [
        "# 不经过界面，直接提交一条因子",
        "curl -X POST http://127.0.0.1:8003/api/v1/auto_backtest \\",
        '  -H "Content-Type: application/json" \\',
        '  -d \'{"prompt": "rank(pe)", "universe": "hs300"}\'',
        "# 轮询结果",
        "curl http://127.0.0.1:8003/api/v1/tasks/<task_id>",
      ].join("\n"),
      en: [
        "# submit a factor without the UI",
        "curl -X POST http://127.0.0.1:8003/api/v1/auto_backtest \\",
        '  -H "Content-Type: application/json" \\',
        '  -d \'{"prompt": "rank(pe)", "universe": "hs300"}\'',
        "# poll the task",
        "curl http://127.0.0.1:8003/api/v1/tasks/<task_id>",
      ].join("\n"),
    },
  },
];

// ─── Agent 使用 ────────────────────────────────────────────────────
export const MCP_CLIENT_CONFIG = [
  "# Hermes",
  "hermes mcp add quantgpt --url http://127.0.0.1:8003/mcp",
  "",
  "# Codex CLI",
  "codex mcp add quantgpt --url http://127.0.0.1:8003/mcp",
  "",
  "# Claude Desktop / 通用 streamable-http 客户端",
  "{",
  '  "mcpServers": {',
  '    "quantgpt": {',
  '      "type": "http",',
  '      "url": "http://127.0.0.1:8003/mcp"',
  "    }",
  "  }",
  "}",
].join("\n");

export const RESEARCH_SKILLS: NamedRow[] = [
  {
    name: "quantgpt-local",
    desc: {
      zh: "本地部署与排障：启动/重启、MCP 接入、数据源纪律、表达式白名单陷阱、PIT 语义。研究开始前先加载它。",
      en: "Local deployment and troubleshooting: start/restart, MCP wiring, data-source discipline, expression-whitelist traps, PIT semantics. Load it before research.",
    },
  },
  {
    name: "quantgpt-night-factor-research",
    desc: {
      zh: "批次/夜间研究：读计划文件 → 预检表达式 → 串行批跑 → 台账与断点续跑 → 结果回收与入库去重。",
      en: "Batch / overnight research: read the plan file, pre-validate expressions, run serially, keep a ledger with resume, then collect results and de-duplicate before saving.",
    },
  },
];

export const AGENT_CHAIN: Bi[] = [
  { zh: "注入提示词（研究目标、股票池、区间、验收口径）", en: "Inject the prompt (research goal, universe, window, acceptance criteria)" },
  { zh: "加载 skills：quantgpt-local、quantgpt-night-factor-research", en: "Load the skills: quantgpt-local, quantgpt-night-factor-research" },
  { zh: "连接 MCP：http://127.0.0.1:8003/mcp（16 个工具）", en: "Connect MCP: http://127.0.0.1:8003/mcp (16 tools)" },
  { zh: "读 docs/FACTOR_MINING.md：六阶段研究循环与因子设计纪律", en: "Read docs/FACTOR_MINING.md: the six-phase research loop and factor-design discipline" },
  { zh: "调 MCP run_batch 批跑；逐条预检 → 逐条记录 → 台账续跑", en: "Call MCP run_batch: per-item pre-check, per-item records, resume from the ledger" },
];

export const MCP_TOOLS: NamedRow[] = [
  { name: "list_operators", desc: { zh: "返回全部算子与用法说明（权威清单，含本地/WQ 域标注）", en: "All operators with usage notes (authoritative list, local vs WQ domain)" } },
  { name: "list_universes", desc: { zh: "可用股票池列表与说明", en: "Available stock universes with notes" } },
  { name: "validate_expression", desc: { zh: "校验表达式语法，返回 OK 或错误（保留 OK/ERROR 文本契约）", en: "Validate an expression, returns OK or the error (text contract kept)" } },
  { name: "run_backtest", desc: { zh: "单条因子回测，生成 QuantStats 报告", en: "Backtest one factor, renders the QuantStats report" } },
  { name: "score_factor", desc: { zh: "回测并返回综合评分(0-100)与评级(A/B/C/D)，默认不渲染报告", en: "Backtest and return score (0-100) and grade (A/B/C/D), no report by default" } },
  { name: "diagnose_factor", desc: { zh: "按 IC/ICIR/单调性/评分诊断问题并推荐突变方向", en: "Diagnose a factor from IC/ICIR/monotonicity/score and suggest mutations" } },
  { name: "run_anti_overfit", desc: { zh: "反过拟合检测（IC 稳定性、子样本、安慰剂等 4 项）", en: "Anti-overfit suite (IC stability, subsample, placebo, … 4 tests)" } },
  { name: "run_rolling_validation", desc: { zh: "Walk-Forward 滚动验证", en: "Walk-forward rolling validation" } },
  { name: "compute_factor_values", desc: { zh: "计算因子截面值（逐交易日逐股票的因子得分）", en: "Compute cross-sectional factor values per trading day" } },
  { name: "run_batch", desc: { zh: "批量研究唯一入口：串行跑一批表达式，逐条预检/记录/续跑", en: "The only batch entry point: run a plan serially with pre-check, records and resume" } },
  { name: "wq_brain_submit", desc: { zh: "提交表达式到 WorldQuant BRAIN 仿真（远端字段在这里才有数据）", en: "Submit an expression to WorldQuant BRAIN (WQ-only fields only have data remotely)" } },
  { name: "wq_brain_batch_submit", desc: { zh: "多参数组合扫描同一表达式的 BRAIN 表现", en: "Sweep one expression across BRAIN parameter combinations" } },
  { name: "wq_brain_submit_by_ids", desc: { zh: "按 alpha_id 直接提交已模拟的 alpha", en: "Submit already-simulated alphas by alpha_id" } },
  { name: "wq_brain_list_alphas", desc: { zh: "列出 BRAIN 平台上的 alpha（含已模拟未提交）", en: "List alphas on BRAIN (including simulated, unsubmitted)" } },
  { name: "wq_brain_check_alphas", desc: { zh: "批量查询 alpha 状态", en: "Query alpha statuses in bulk" } },
  { name: "wq_brain_finalize_submissions", desc: { zh: "查询已提交 alpha 的最终 SC 检查结果", en: "Fetch final super-check results for submitted alphas" } },
];

// ─── 因子表达式：字段 ──────────────────────────────────────────────
export const FIELD_GROUPS: FieldGroup[] = [
  {
    title: { zh: "行情字段（本地可写，9 个）", en: "Market fields (local, 9)" },
    note: {
      zh: "价格是前复权（qfq）口径；pct_change 是百分数（1 表示 1%）。float_market_cap、turnover_rate 不在本地白名单，换手率请写 volume / adv20。",
      en: "Prices are front-adjusted (qfq); pct_change is a percentage (1 means 1%). float_market_cap and turnover_rate are not in the local whitelist — write turnover as volume / adv20.",
    },
    items: [
      { name: "open / high / low / close", desc: { zh: "开高低收（前复权）", en: "OHLC (front-adjusted)" } },
      { name: "volume", desc: { zh: "成交量", en: "Volume" } },
      { name: "amount", desc: { zh: "成交额", en: "Turnover value" } },
      { name: "pct_change", desc: { zh: "涨跌幅（百分数）", en: "Daily change in percent" } },
      { name: "market_cap", desc: { zh: "总市值（等价写法 cap）", en: "Market capitalisation (alias of cap)" } },
      { name: "shares", desc: { zh: "总股本（等价写法 total_share）", en: "Total shares (alias of total_share)" } },
    ],
  },
  {
    title: { zh: "派生变量（不是列，引擎现算）", en: "Derived variables (computed by the engine)" },
    note: { zh: "这些不是数据列，解析器现场生成。", en: "These are not columns; the parser generates them." },
    items: [
      { name: "vwap", desc: { zh: "成交额 / 成交量", en: "amount / volume" } },
      { name: "returns", desc: { zh: "日收益率（小数）", en: "Daily returns (decimal)" } },
      { name: "cap", desc: { zh: "市值", en: "Market capitalisation" } },
      { name: "adv{N}", desc: { zh: "N 日平均成交量，例如 adv20", en: "N-day average volume, e.g. adv20" } },
      { name: "day / weekday / month", desc: { zh: "月内日 / 星期 / 月份（日历效应）", en: "Day of month / weekday / month (calendar effects)" } },
    ],
  },
  {
    title: { zh: "基本面字段 · 通用与派生口径（27 个）", en: "Fundamentals · general & derived (27)" },
    note: {
      zh: "pe / pb / ps / dividend_yield / total_share / float_share 在合并层由「PIT 财报 × 当日 raw_close / 本地面板列」派生，属于日频估值口径，不是 PIT 长表指标；估值一律用未复权收盘价。",
      en: "pe / pb / ps / dividend_yield / total_share / float_share are derived in the merge layer from PIT filings × same-day raw_close or local panel columns — daily valuation, not PIT long-table indicators; valuation always uses unadjusted close.",
    },
    items: [
      { name: "roe / np_margin / gp_margin", desc: { zh: "净资产收益率 / 净利率 / 毛利率", en: "ROE / net margin / gross margin" } },
      { name: "net_profit / revenue / eps_ttm", desc: { zh: "净利润、营业收入（绝对额）、每股收益 TTM", en: "Net profit, revenue (absolute), EPS TTM" } },
      { name: "yoy_ni / yoy_pni / yoy_equity / yoy_asset", desc: { zh: "净利润 / 归母净利 / 净资产 / 总资产同比", en: "YoY growth: net profit / attributable / equity / assets" } },
      { name: "current_ratio / debt_ratio / equity_multiplier", desc: { zh: "流动比率 / 资产负债率 / 权益乘数", en: "Current ratio / leverage ratio / equity multiplier" } },
      { name: "asset_turnover / inv_turnover", desc: { zh: "总资产周转率 / 存货周转率", en: "Asset turnover / inventory turnover" } },
      { name: "dupont_roe / dupont_asset_turn", desc: { zh: "杜邦 ROE / 杜邦资产周转（与 roe_ttm / asset_turnover_ttm 逐值相同）", en: "Dupont ROE / Dupont asset turnover (identical to roe_ttm / asset_turnover_ttm)" } },
      { name: "cfo_to_np", desc: { zh: "经营现金流 / 净利润", en: "Operating cash flow to net profit" } },
      { name: "pe / pb / ps / dividend_yield", desc: { zh: "市盈率 / 市净率 / 市销率 / 股息率（日频派生）", en: "PE / PB / PS / dividend yield (daily derived)" } },
      { name: "bps / nav / roa", desc: { zh: "每股净资产 / 净资产（= equity）/ 总资产收益率", en: "Book value per share / net assets (= equity) / ROA" } },
      { name: "total_share / float_share", desc: { zh: "总股本 / 流通股本（由市值 ÷ 收盘价派生）", en: "Total / float shares (derived from market cap ÷ close)" } },
    ],
  },
  {
    title: { zh: "基本面字段 · PIT 面板独有口径（21 个）", en: "Fundamentals · PIT-panel only (21)" },
    note: {
      zh: "这些只在本地 PIT 面板里存在（按公告日 ANN_DATE+1 生效，无前视）。写它们不会联网取数；面板缺该口径时回退 baostock 慢链路或直接报错。",
      en: "These exist only in the local PIT panel (effective on ANN_DATE+1, no look-ahead). Using them triggers no network fetch; if the panel lacks the indicator the engine falls back to the slow baostock path or fails explicitly.",
    },
    items: [
      { name: "roe_ttm / roa_ttm", desc: { zh: "TTM 口径 ROE / ROA（roe 是 roe_ttm 的别名）", en: "TTM ROE / ROA (roe is an alias of roe_ttm)" } },
      { name: "gross_margin / net_margin / operating_margin", desc: { zh: "毛利率 / 净利率 / 营业利润率", en: "Gross / net / operating margin" } },
      { name: "revenue_ttm / net_profit_ttm / equity / assets", desc: { zh: "营收 / 净利 / 股东权益 / 总资产（绝对额）", en: "Revenue / net profit / equity / assets (absolute amounts)" } },
      { name: "revenue_yoy / net_profit_yoy", desc: { zh: "营收 / 净利同比（PIT 口径）", en: "YoY revenue / net profit (PIT basis)" } },
      { name: "asset_turnover_ttm / inventory_turnover_ttm / receivables_turnover_ttm", desc: { zh: "总资产 / 存货 / 应收账款周转率 TTM", en: "Asset / inventory / receivables turnover TTM" } },
      { name: "quick_ratio / ocf_to_netprofit / accruals", desc: { zh: "速动比率 / 现金流质量 / 应计项", en: "Quick ratio / cash-flow quality / accruals" } },
      { name: "rd_ratio / non_recurring_ratio", desc: { zh: "研发强度 / 非经常损益占比", en: "R&D intensity / non-recurring ratio" } },
      { name: "dps_ttm / dividend_payout", desc: { zh: "每股分红 TTM / 分红率", en: "Dividends per share TTM / payout ratio" } },
    ],
  },
  {
    title: { zh: "WQ-only 字段（本地没有数据）", en: "WQ-only fields (no local data)" },
    note: {
      zh: "只在 mode=\"wq\" 合法，只能走 BRAIN 远端仿真（本机账号只能仿真 USA）。本地替代写法是语义近似，不能声称等价。",
      en: "Legal only with mode=\"wq\" and only runnable on BRAIN (this account may simulate USA only). Local replacements are approximations, never equivalents.",
    },
    items: [
      { name: "debt / enterprise_value / ebit / ebitda", desc: { zh: "常见误用：rank(debt / enterprise_value) 本地一定 422", en: "Common mistake: rank(debt / enterprise_value) always 422 locally" } },
      { name: "total_debt / net_debt / cash_and_equivalents", desc: { zh: "有息负债 / 净债务 / 现金及等价物", en: "Total debt / net debt / cash and equivalents" } },
      { name: "free_cash_flow / capex / book_value / goodwill", desc: { zh: "自由现金流 / 资本开支 / 账面价值 / 商誉", en: "FCF / capex / book value / goodwill" } },
      { name: "est_eps / price_target / fam_* / mdf_* / snt_*", desc: { zh: "分析师预期、因子族、新闻情绪等 BRAIN 数据", en: "Analyst estimates, factor families, news sentiment on BRAIN" } },
    ],
  },
];

export interface OperatorGroup {
  local: boolean;
  title: Bi;
  note: Bi;
  items: string[];
}

export const OPERATOR_GROUPS: OperatorGroup[] = [
  {
    local: true,
    title: { zh: "本地可用算子（46）", en: "Operators runnable locally (46)" },
    note: {
      zh: "横截面 rank/zscore/scale/group_*、时序 ts_*、平滑 ema/sma/wma/decay_linear、技术指标 ema/rsi/macd/atr/boll_*、非线性 tanh/sigmoid/sign_power/clip、条件 where/trade_when。",
      en: "Cross-sectional rank/zscore/scale/group_*, time-series ts_*, smoothing ema/sma/wma/decay_linear, technical ema/rsi/macd/atr/boll_*, non-linear tanh/sigmoid/sign_power/clip, conditional where/trade_when.",
    },
    items: [
      "abs", "atr", "boll_lower", "boll_mid", "boll_upper", "clip", "decay_linear", "ema",
      "exp", "group_rank", "group_zscore", "indneutralize", "log", "macd", "max", "min",
      "obv", "power", "product", "rank", "rsi", "scale", "sigmoid", "sign", "sign_power",
      "sma", "sqrt", "tanh", "trade_when", "ts_argmax", "ts_argmin", "ts_av_diff", "ts_corr",
      "ts_cov", "ts_delta", "ts_max", "ts_mean", "ts_min", "ts_rank", "ts_shift", "ts_std",
      "ts_sum", "ts_zscore", "where", "wma", "zscore",
    ],
  },
  {
    local: false,
    title: { zh: "仅 WQ 模式（30）——本地直接 422", en: "WQ-mode only (30) — 422 locally" },
    note: {
      zh: "ts_ir / ts_skewness / ts_kurtosis / ts_regression / ts_decay_exp_window / ts_backfill / normalize / quantile / bucket / pasteurize / humpdecay / group_neutralize / group_mean / group_vector_neut / vector_neut / vec_*。这些只能提交到 BRAIN 远端。",
      en: "ts_ir / ts_skewness / ts_kurtosis / ts_regression / ts_decay_exp_window / ts_backfill / normalize / quantile / bucket / pasteurize / humpdecay / group_neutralize / group_mean / group_vector_neut / vector_neut / vec_*. These run only on BRAIN.",
    },
    items: [
      "bucket", "days_from_last_change", "group_mean", "group_neutralize", "group_vector_neut",
      "humpdecay", "last_diff_value", "normalize", "pasteurize", "quantile", "ts_backfill",
      "ts_decay_exp_window", "ts_ir", "ts_kurtosis", "ts_regression", "ts_skewness", "vec_avg",
      "vec_choose", "vec_count", "vec_ir", "vec_kurtosis", "vec_max", "vec_min", "vec_norm",
      "vec_percentage", "vec_range", "vec_skewness", "vec_stddev", "vec_sum", "vector_neut",
    ],
  },
];

export const EXPRESSION_LIMITS: Bi = {
  zh: "长度 ≤300 字符，嵌套 ≤8 层，窗口 N 有上下限校验；未定义函数（例如 ts_ret）直接 422。要收益率写 ts_delta(x, n) / ts_shift(x, n)。",
  en: "Max 300 characters, max 8 nesting levels, window sizes are validated; unknown functions (e.g. ts_ret) fail with 422. Write returns as ts_delta(x, n) / ts_shift(x, n).",
};

export const EXAMPLES: { expr: string; note: Bi }[] = [
  {
    expr: "rank(pe)",
    note: { zh: "价值因子：做多低市盈率。pe 由本地派生，单条 hs300 半窗约 6 秒。", en: "Value factor: long low PE. pe is derived locally; one hs300 half-window run takes ~6s." },
  },
  {
    expr: "rank(pb)",
    note: { zh: "账面市值比。pb 同样来自本地面板列优先派生。", en: "Book-to-price. pb is derived the same way, preferring panel columns." },
  },
  {
    expr: "rank(-1*ts_std(pct_change,20))",
    note: { zh: "低波动：波动率用收益率标准差（尺度无关），不要用 ts_std(close) —— 后者是价格水平/低价股代理。", en: "Low volatility: use return dispersion (scale-free). ts_std(close) is a price-level / small-cap proxy instead." },
  },
  {
    expr: "rank(roe) + rank(-debt_ratio)",
    note: { zh: "质量复合：高 ROE + 低杠杆。两个 rank 相加会放大尾部噪声，更稳的写法是 rank(roe/(debt_ratio+eps))。", en: "Quality composite: high ROE plus low leverage. Adding two ranks amplifies tail noise; rank(roe/(debt_ratio+eps)) is more stable." },
  },
  {
    expr: "rank(revenue)",
    note: { zh: "规模代理（营收绝对额）。它更像「大公司」而不是因子，用作对照基准而非候选。", en: "Size proxy (absolute revenue). It measures bigness rather than alpha — use it as a control." },
  },
  {
    expr: "rank(ps)",
    note: { zh: "市销率：total_mv / revenue_ttm，负营收为 NaN。", en: "Price-to-sales: total_mv / revenue_ttm, NaN for negative revenue." },
  },
  {
    expr: "rank(nav)",
    note: { zh: "净资产（nav ≡ equity，PIT 绝对额口径）。", en: "Net assets (nav ≡ equity, PIT absolute amount)." },
  },
  {
    expr: "-1*rank(ts_delta(close,20))",
    note: { zh: "20 日反转。引擎固定方向（高因子值 = 多头），不会替你翻符号。", en: "20-day reversal. The engine keeps a fixed direction (high value = long) — it will not flip the sign for you." },
  },
];

export const COMMON_ERRORS: ErrorRow[] = [
  {
    symptom: { zh: "422：Unknown column or variable: 'debt'（该字段仅在 WQ BRAIN 模式下可用）", en: "422: Unknown column or variable: 'debt' (only available in WQ BRAIN mode)" },
    cause: { zh: "把 BRAIN 字段当本地字段。debt / enterprise_value / ebit / total_debt 等本地没有数据。", en: "A BRAIN field used as a local field. debt / enterprise_value / ebit / total_debt have no local data." },
    fix: { zh: "换本地口径（debt_ratio、market_cap、pb、ps 是语义近似，报告里必须注明近似）；或走 wq_brain_submit 远端仿真。", en: "Switch to a local indicator (debt_ratio, market_cap, pb, ps are approximations and must be labelled as such), or run it remotely via wq_brain_submit." },
  },
  {
    symptom: { zh: "422：Unknown function: ts_ret / 仅 WQ 模式下可用", en: "422: Unknown function: ts_ret / not available locally" },
    cause: { zh: "ts_ret 不存在；ts_ir、ts_regression、group_neutralize 等 30 个算子只在 mode=\"wq\" 合法。", en: "ts_ret does not exist; ts_ir, ts_regression, group_neutralize and the other 30 WQ-only operators need mode=\"wq\"." },
    fix: { zh: "收益率写 ts_delta(x,n)/ts_shift(x,n)，ts_ir 写 ts_mean(x,n)/ts_std(x,n)；批量前用 validate_expression 或 run_batch 预检。", en: "Use ts_delta(x,n)/ts_shift(x,n) for returns and ts_mean(x,n)/ts_std(x,n) for ts_ir; pre-check with validate_expression or let run_batch pre-flight the plan." },
  },
  {
    symptom: { zh: "422：日期 / 参数校验失败（含「因子研究最早 2014-01-01」）", en: "422: date or parameter validation failed (includes “research starts 2014-01-01”)" },
    cause: { zh: "开始日期早于 2014-01-01、格式非法、start ≥ end，或未知请求字段（请求体 extra=forbid）。", en: "Start date before 2014-01-01, bad format, start ≥ end, or an unknown request field (bodies use extra=forbid)." },
    fix: { zh: "默认日期从 GET /api/v1/data-health/summary 的 default_start_date / default_end_date 取，不要自己写死。", en: "Take defaults from GET /api/v1/data-health/summary (default_start_date / default_end_date) instead of hard-coding dates." },
  },
  {
    symptom: { zh: "503：可用内存低于阈值，新任务被拒绝", en: "503: available memory below the admission threshold, new tasks refused" },
    cause: { zh: "内存准入闸门（默认 1500MB，QUANTGPT_MIN_FREE_MEM_MB 可调）。本机常驻进程多时可用内存常只剩几百 MB。", en: "The memory admission gate (1500MB by default, QUANTGPT_MIN_FREE_MEM_MB). With resident processes hogging RAM, only a few hundred MB stay available." },
    fix: { zh: "退避重试（等 60s 再提交，不要立刻重投）；腾出内存；必要时用 QUANTGPT_MIN_FREE_MEM_MB=600 启动（只改启动命令，不写 .env）。已在跑的任务不受影响。", en: "Back off and retry (wait ~60s instead of re-submitting at once), free memory, or start with QUANTGPT_MIN_FREE_MEM_MB=600 (launch flag only, never .env). Running tasks are unaffected." },
  },
  {
    symptom: { zh: "基本面字段不可用 / 某字段走了 baostock 慢链路（1000 码约 50 分钟）", en: "Fundamentals field unavailable / a field fell back to the slow baostock path (~50 min for 1000 codes)" },
    cause: { zh: "PIT 面板缺该口径、窗口内整列无有效值，或 QUANTGPT_FUNDAMENTALS_SOURCE=baostock 逃生口生效。", en: "The PIT panel lacks that indicator, the column has no valid values in the window, or the QUANTGPT_FUNDAMENTALS_SOURCE=baostock escape hatch is on." },
    fix: { zh: "读任务 params.fundamentals_plan 的 fields_pit / fields_local_derived / fields_baostock 判断走了哪条路；要快速失败就用 QUANTGPT_FUNDAMENTALS_SOURCE=pit（缺口直接 422）。低覆盖度本身不是错误：默认保留 NaN，覆盖率只作诊断。", en: "Read the task's params.fundamentals_plan (fields_pit / fields_local_derived / fields_baostock) to see which path ran; for fail-fast use QUANTGPT_FUNDAMENTALS_SOURCE=pit (gaps 422 immediately). Low coverage is not an error by default: NaN is kept and coverage is diagnostic only." },
  },
  {
    symptom: { zh: "提交 rank(ts_delta(rd_ratio,20)) 后结果里的 expression 被改写了", en: "Submitted rank(ts_delta(rd_ratio,20)) but the returned expression was rewritten" },
    cause: { zh: "输入被判定为自然语言时会走 LLM 改写路径。", en: "Input classified as natural language gets rewritten by the LLM path." },
    fix: { zh: "验收前先读任务返回的 expression 字段确认没被改写；纯表达式输入会被严格拒绝而不是改写。", en: "Check the returned expression field before accepting a result; a strict expression input is rejected rather than rewritten." },
  },
];

// ─── run_batch ─────────────────────────────────────────────────────
export const RUN_BATCH_INTRO: Bi = {
  zh: "批量研究的唯一入口是 MCP 工具 run_batch：没有 CLI 批跑器，也没有页面按钮。它串行执行，逐条预检（表达式 + 股票池 + 日期 + 参数），非法项不提交，一条失败不影响其余。",
  en: "MCP run_batch is the only batch entry point: no CLI runner, no UI button. It runs serially, pre-checks every item (expression, universe, dates, parameters), never submits an invalid item, and one failure does not stop the rest.",
};

export const RUN_BATCH_ARGS: ArgRow[] = [
  { name: "plan_json", type: "string", def: "必填", desc: { zh: "JSON 数组：元素是表达式字符串，或 {expression, universe, benchmark, start_date, end_date, n_groups, holding_period, tag}；对象里的参数优先于全局参数。", en: "JSON array: either expression strings or {expression, universe, benchmark, start_date, end_date, n_groups, holding_period, tag}; per-item parameters override the global ones." } },
  { name: "universe / benchmark / start_date / end_date / n_groups / holding_period", type: "string | int", def: "全局默认", desc: { zh: "不传即默认口径；benchmark 默认 auto = 随股票池配对（hs300→hs300、zz500→zz500）。", en: "Omit for defaults; benchmark defaults to auto (paired with the universe: hs300→hs300, zz500→zz500)." } },
  { name: "max_items", type: "int", def: "50", desc: { zh: "单次最多几条（硬上限 500）；超出整批不跑，请分批提交。", en: "Maximum items per call (hard cap 500); a larger plan is rejected instead of partially run." } },
  { name: "include_report", type: "bool", def: "false", desc: { zh: "true 时每条额外渲染 QuantStats HTML，明显更慢，批研究会等报告。", en: "true renders a QuantStats HTML per item — much slower, batches stall on rendering." } },
  { name: "ledger_path", type: "string", def: "可选", desc: { zh: "JSONL 台账：已 completed 的条目下次直接跳过（断点续跑）。非法项不写台账。", en: "JSONL ledger: completed items are skipped on the next call (resume). Invalid items are never written to it." } },
  { name: "summary_path", type: "string", def: "可选", desc: { zh: "CSV 汇总，每条一行（含失败项）。", en: "CSV summary, one row per item (failures included)." } },
  { name: "retry_transient", type: "int", def: "1", desc: { zh: "每条瞬态错误（worker_crash / memory / timeout）的重试次数；validation / data_unavailable 不重试。", en: "Retries per item for transient errors (worker_crash / memory / timeout); validation / data_unavailable are never retried." } },
];

export const RUN_BATCH_RETURN: ReturnRow[] = [
  { name: "ok", desc: { zh: "整个计划全部完成才为 true；有条目失败时 false，但这批已经跑完。", en: "true only when the whole plan completed; false if any item failed, though the batch did finish." } },
  { name: "total / completed / failed / invalid", desc: { zh: "计划条数 / 完成数 / 失败数 / 预检不通过数（invalid 不提交，不占任务槽）。", en: "Planned / completed / failed / pre-check-rejected counts (invalid items are never submitted)." } },
  { name: "resumed", desc: { zh: "从台账跳过、直接复用历史结果并被计为完成的条数。", en: "Items skipped from the ledger and counted as completed using stored results." } },
  { name: "items[]", desc: { zh: "逐条：{index, expression, status, task_id, ic, ls_sharpe, score, grade, error, error_code, retryable, attempts}；status 为 completed / failed / invalid / skipped_existing。", en: "Per item: {index, expression, status, task_id, ic, ls_sharpe, score, grade, error, error_code, retryable, attempts}; status is completed / failed / invalid / skipped_existing." } },
  { name: "error / error_code / retryable / stage / details", desc: { zh: "整批级错误信封。error_code ∈ validation / data_unavailable / memory / worker_crash / timeout / internal；只有 memory / worker_crash / timeout 是 retryable=true。error 字段保留原文，老客户端照旧能读。", en: "Batch-level error envelope. error_code ∈ validation / data_unavailable / memory / worker_crash / timeout / internal; only memory / worker_crash / timeout are retryable=true. The legacy error string is kept for old clients." } },
  { name: "ledger_path / summary_path", desc: { zh: "回显写入位置（若传了参数）。", en: "Echoed when the corresponding parameter was passed." } },
];

export const PLAN_JSON_SAMPLE = [
  '{',
  '  "plan_json": [',
  '    "rank(pe)",',
  '    {"expression": "rank(-1*ts_std(pct_change,20))", "tag": "lowvol_20d"},',
  '    {"expression": "rank(roe)+rank(-debt_ratio)", "universe": "zz500", "holding_period": 10}',
  '  ],',
  '  "universe": "hs300",',
  '  "start_date": "2021-01-01",',
  '  "end_date": "2024-12-31",',
  '  "n_groups": 5,',
  '  "holding_period": 5,',
  '  "max_items": 50,',
  '  "ledger_path": "G:/ptrade/reports/factor_research/ledger.jsonl",',
  '  "summary_path": "G:/ptrade/reports/factor_research/summary.csv",',
  '  "retry_transient": 1',
  '}',
].join("\n");

export const RUN_BATCH_NOTES: Bi[] = [
  { zh: "先看 ok 与 invalid：invalid>0 说明有表达式在预检阶段就被拒，修好再提交那几条，其余已经跑完。", en: "Read ok and invalid first: invalid>0 means some expressions were rejected at pre-check; fix only those and resubmit them, the rest already ran." },
  { zh: "断点续跑靠 ledger_path：同一条 ledger 再跑一次，已完成的条目返回 skipped_existing（resumed 计数），不会重复消耗算力。", en: "Resume depends on ledger_path: re-running the same ledger returns skipped_existing for finished items (counted in resumed) without re-spending compute." },
  { zh: "批量前先量内存（本机常被常驻进程吃满）；503 时退避重试，不要并行开多批。", en: "Measure available memory before a batch (this machine is often near-full); on 503 back off instead of starting parallel batches." },
  { zh: "报告只在需要人工复核时打开（include_report=true），否则批研究会卡在渲染上。", en: "Only enable include_report=true when a human will read the report, otherwise the batch stalls on rendering." },
];

// ─── 排障 ──────────────────────────────────────────────────────────
export const TROUBLESHOOT: { title: Bi; body: Bi[]; code?: Bi }[] = [
  {
    title: { zh: "重启服务后 Agent 看不到新 MCP 工具", en: "MCP tools missing after a restart" },
    body: [
      { zh: "改过 quantgpt/mcp_server.py 后必须 bash restart.sh --no-build 重启服务，然后在 Agent 会话里执行 /reload mcp（或开一个新会话）才会重新枚举工具。uvicorn 没有热重载，MCP 工具表在进程启动时快照。", en: "After editing quantgpt/mcp_server.py you must restart with bash restart.sh --no-build, then run /reload mcp in the agent session (or start a new session) before the tool list refreshes. uvicorn has no hot reload; the MCP tool table is snapshotted at process start." },
      { zh: "验证：列出工具应当有 16 个（含 run_batch）；看不到就先确认监听进程是不是新 PID。", en: "Verify: the tool list should show 16 entries including run_batch; if it does not, confirm the listening process is the new PID." },
    ],
    code: {
      zh: [
        "bash restart.sh --no-build",
        'curl http://127.0.0.1:8003/api/v1/health   # 应当返回 {"status":"ok"}',
        "# 然后在 Agent 会话里输入：/reload mcp",
      ].join("\n"),
      en: [
        "bash restart.sh --no-build",
        'curl http://127.0.0.1:8003/api/v1/health   # should return {"status":"ok"}',
        "# then run in the agent session: /reload mcp",
      ].join("\n"),
    },
  },
  {
    title: { zh: "503（内存准入）与退避", en: "503 (memory admission) and back-off" },
    body: [
      { zh: "提交面的闸门：可用物理内存低于阈值就返回 503 + 双语文案，已在跑的任务不受影响。先读实际可用内存再决定并发，不要靠猜。", en: "The submission-side gate returns 503 with a bilingual message when free physical memory is below the threshold; running tasks keep going. Read the actual available memory before choosing concurrency." },
      { zh: "正确处置：等 60 秒再提交；腾内存；或用 QUANTGPT_MIN_FREE_MEM_MB=600 作为启动参数重启（不要写进 .env）。run_batch 内部对 memory/worker_crash/timeout 只按 retry_transient 重试一次。", en: "Correct handling: wait ~60s before resubmitting, free memory, or restart with QUANTGPT_MIN_FREE_MEM_MB=600 as a launch flag (never in .env). run_batch retries memory/worker_crash/timeout only up to retry_transient." },
    ],
  },
  {
    title: { zh: "404：任务查不到了", en: "404: the task is gone" },
    body: [
      { zh: "服务重启后，运行中的任务在内存里丢掉，轮询它会 404；历史任务仍在数据库，列表与详情照常可查（/api/v1/tasks、/api/v1/tasks/stats）。", en: "After a restart, in-memory running tasks are gone so polling them 404s; persisted tasks stay in the database and remain listable and readable (/api/v1/tasks, /api/v1/tasks/stats)." },
      { zh: "处置：这条表达式重新提交（有 ledger 就按 ledger 跳过已完成的），不要以为回测坏了。重启前先看 active_tasks，确认没有在跑的任务会被打断。", en: "Action: resubmit that expression (with a ledger, finished items are skipped); nothing broke. Before restarting, check active_tasks so you do not interrupt running work." },
    ],
    code: {
      zh: [
        "curl http://127.0.0.1:8003/api/v1/health          # active_tasks 应为 0",
        'curl "http://127.0.0.1:8003/api/v1/tasks?limit=5"  # 历史任务仍可查',
      ].join("\n"),
      en: [
        "curl http://127.0.0.1:8003/api/v1/health          # active_tasks should be 0",
        'curl "http://127.0.0.1:8003/api/v1/tasks?limit=5"  # persisted tasks remain readable',
      ].join("\n"),
    },
  },
  {
    title: { zh: "改动没生效 / 结果像旧的", en: "Changes seem not to take effect" },
    body: [
      {
        zh: "先核对进程启动时间与文件修改时间，确认运行进程加载的是哪份代码；再判断“补丁没生效”。改过后端代码后必须重启（bash restart.sh --no-build）再跑真实回测，旧进程还拿着旧代码与旧面板。",
        en: "Compare process start time against file mtime to learn which code the running process actually loaded before concluding a patch did not apply. After backend changes, restart (bash restart.sh --no-build) and only then run a real backtest — the old process still holds the old code and the old panel.",
      },
      {
        zh: "只改前端：cd frontend && npm run build，然后刷新页面（restart.sh 默认会重建前端）。",
        en: "Frontend only: cd frontend && npm run build, then reload the page (restart.sh rebuilds the frontend by default).",
      },
    ],
  },
];

// 计数不在这里预置：页面一律从上面的实际清单现算（字段/算子的权威口径是运行时
// MCP list_operators，硬编码数字会随白名单变化失真）。

// ─── T32：PIT 只读页的命令块与口径说明 ────────────────────────────
// 命令逐字对照 quantgpt/routes/pit.py（只读端点）与 scripts/ops/rebuild_pit_panel.py；
// T33 的计划命令按计划 v1 §5.3 的原文占位，页面上明确标「T33 才上线」。

/** 本页数据的全部来源：两条只读命令（页面不代跑，只给可复制的命令）。 */
export const PIT_READ_COMMANDS: Bi = {
  zh: [
    "# 本页的数据来源：两条只读命令（不触发构建；/status 的全表扫描服务端缓存 60s）",
    "curl http://127.0.0.1:8003/api/v1/pit/status",
    "curl http://127.0.0.1:8003/api/v1/pit/catalog",
    'curl "http://127.0.0.1:8003/api/v1/pit/catalog?category=quality"   # 只要一个分类（非法分类 → 422）',
  ].join("\n"),
  en: [
    "# everything this page shows comes from these two read-only endpoints (no build is triggered; /status scans are cached 60s server-side)",
    "curl http://127.0.0.1:8003/api/v1/pit/status",
    "curl http://127.0.0.1:8003/api/v1/pit/catalog",
    'curl "http://127.0.0.1:8003/api/v1/pit/catalog?category=quality"   # a single category (unknown category → 422)',
  ].join("\n"),
};

/** 当前真实存在的手动全量重建入口（单进程、约 65 分钟、先备份）。 */
export const PIT_MAINT_NOW: Bi = {
  zh: [
    "# 现在实际存在的手动全量重建（单进程，约 65 分钟；会先备份 panel.parquet + meta.json）",
    "cd G:/ptrade/tools/QuantGPT",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --verify-only   # 只读校验，不重建",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --restore <backup_dir>",
  ].join("\n"),
  en: [
    "# the manual full rebuild that actually exists today (single process, ~65 min; backs up panel.parquet + meta.json first)",
    "cd G:/ptrade/tools/QuantGPT",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --verify-only   # read-only check, no rebuild",
    ".venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --restore <backup_dir>",
  ].join("\n"),
};

/** T33 才上线的统一维护入口：先把命令文案占住，页面上明确标注 T33。 */
export const PIT_MAINT_T33: Bi = {
  zh: [
    "# T33 才上线的统一维护入口（此刻还不能执行，先在这里对齐命令文案）",
    "python -m quantgpt.pit_maintenance --verify      # 校验：增量面板 vs 全量重算（不一致才全量）",
    "python -m quantgpt.pit_maintenance --full        # 全量重建（约 65 分钟，先备份）",
    "python -m quantgpt.pit_maintenance --incremental # 每日增量：只重算 ANN_DATE > 水位 的 (code, 报告期)",
    "python -m quantgpt.pit_maintenance --restore <backup_dir>",
  ].join("\n"),
  en: [
    "# the unified maintenance entry that lands with T33 (it cannot run yet; the wording is fixed here on purpose)",
    "python -m quantgpt.pit_maintenance --verify      # compare the incremental panel against a full re-derivation",
    "python -m quantgpt.pit_maintenance --full        # full rebuild (~65 min, backup first)",
    "python -m quantgpt.pit_maintenance --incremental # daily increment: only (code, report_period) pairs with ANN_DATE above the watermark",
    "python -m quantgpt.pit_maintenance --restore <backup_dir>",
  ].join("\n"),
};

/** 日频派生字段（pe/pb/ps/dividend_yield）与 PIT 长表指标的区别。 */
export const PIT_DAILY_VS_PIT: Bi[] = [
  {
    zh: "生效时点：PIT 长表指标的值在「公告日的下一个交易日」才生效，值本身来自财报派生；日频派生字段每天用当日 raw_close 现算，财报部分只借用 PIT 已生效的 TTM 分子/分母。",
    en: "Effective timing: a PIT panel indicator only takes effect on the trading day after its announcement date, and its value comes from filing-derived math; a daily-derived field is recomputed every day from that day's raw_close, borrowing only already-effective TTM numerators/denominators from PIT.",
  },
  {
    zh: "覆盖率语义：PIT 指标在 meta.json 里有逐报告期的覆盖率与 usable；日频派生字段在面板里没有行，因此没有期数、没有覆盖率——表格里这类字段一律显示「无覆盖率」，不是缺数据。",
    en: "Coverage semantics: PIT indicators carry per-reporting-period coverage and usable in meta.json; daily-derived fields have no rows in the panel, so they have no periods and no coverage — the tables show \u201cno coverage\u201d for them, which is by design, not missing data.",
  },
  {
    zh: "请求路径：PIT 指标进 PIT 请求与 PIT missing 统计；pe/pb/ps/dividend_yield 不进 PIT 请求，只在行情与 PIT 合并层由 derive_valuation_fields 现算（只算不取数）。",
    en: "Request path: PIT indicators enter PIT requests and PIT missing-statistics; pe/pb/ps/dividend_yield never enter a PIT request and are computed in the merge layer by derive_valuation_fields (compute only, no extra fetching).",
  },
];

/** 缺数据语义：与接口返回的 missing_semantics 配在一起显示（三条口径各自独立）。 */
export const PIT_MISSING_RULES: { title: Bi; body: Bi }[] = [
  {
    title: { zh: "源字段缺失 → NaN", en: "Missing source field → NaN" },
    body: {
      zh: "某指标某期所需报表字段缺失，指标行仍然生成，值为 NaN：不补 0、不取均值、不猜。整张来源表没有该 code 的公告时，相关指标不生成行。整张源表缺失时派生直接报错，不会静默产出空面板。",
      en: "When a filing field an indicator needs for a period is absent, the row is still produced with value NaN: never zero-filled, never averaged, never guessed. If a source table has no filing for that code, the related indicators produce no rows. A wholly missing source table raises an error instead of yielding a silently empty panel.",
    },
  },
  {
    title: {
      zh: "覆盖率 < 60% ⇒ usable=false（仅作提示）",
      en: "coverage < 60% ⇒ usable=false (a flag, not a deletion)",
    },
    body: {
      zh: "覆盖率分母排除金融行业（结构性缺失单列）。低于 60% 只把该期标成 usable=false，用于诊断与页面提示；默认 lenient 口径仍保留这些期的 NaN，不删数据。年报期次（YYYY1231）天然只有约 2,700 只，季度期次约 5,000+，逐期看覆盖率才有意义。",
      en: "Coverage denominators exclude the financial sector (structural absence reported separately). Below 60% a period is only flagged usable=false, for diagnosis and page hints; the default lenient read keeps those NaNs and drops nothing. Annual periods (YYYY1231) naturally hold only ~2,700 codes while quarterly periods hold ~5,000+, so coverage is only meaningful period by period.",
    },
  },
  {
    title: { zh: "lenient / strict 两种读取口径", en: "lenient vs strict read policy" },
    body: {
      zh: "默认 lenient：保留 NaN（rank / zscore / IC 本来就跳过 NaN），仅当某期覆盖率 < 10% 或有效样本 < 5 才剔期。strict（QUANTGPT_PIT_COVERAGE_POLICY=strict）复现旧口径：按 meta 的 usable 整期剔除。需要稠密矩阵时另有 QUANTGPT_PIT_IMPUTE=industry_median（交易日 × 申万一级行业中位数，金融单列，并标 _imputed）。这些都是读取层开关，不改动面板里的数据。",
      en: "Default lenient: NaNs are kept (rank / zscore / IC already skip NaN) and a period is dropped only below 10% coverage or fewer than 5 valid samples. strict (QUANTGPT_PIT_COVERAGE_POLICY=strict) reproduces the old behaviour, dropping whole periods per meta usable. A dense matrix is available via QUANTGPT_PIT_IMPUTE=industry_median (median per trading day within the SW level-1 industry, financials separate, flagged _imputed). All of these are read-layer switches; the panel data itself is untouched.",
    },
  },
];
