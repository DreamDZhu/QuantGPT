# Architecture

QuantGPT 是 Agent-Driven 的因子研究引擎。核心架构分为六层：Agent 接口、表达式引擎、回测引擎、验证体系、数据管道、进化引擎。

## System Overview

```
LLM Agent (Claude Code / Claude Desktop / Codex CLI)
    │
    ├── MCP Tools (18 个)            ← Agent 的工具箱（真源 quantgpt/mcp_server.py）
    │   ├── list_operators / list_universes / validate_expression
    │   ├── run_backtest              ← 全市场分组回测 + 同步报告
    │   ├── score_factor              ← 0-100 初筛评分（score_only=true，报告三态恒 skipped）
    │   ├── run_batch                 ← 批量研究：逐条预检 / 逐条错误 / 瞬态重试 / 断点续跑 / 默认异步报告
    │   ├── diagnose_factor           ← 失败模式诊断
    │   ├── iterate_factor            ← 已完成任务的三阶段进化迭代（复用 iteration_service）
    │   ├── run_anti_overfit          ← 4 项反过拟合检验
    │   ├── run_rolling_validation    ← Walk-forward 验证
    │   ├── compute_factor_values     ← 因子截面值（≤750 天，预热 260 天）
    │   ├── evolve_factors            ← 多轮自动进化（复用 iteration_service + evolution_service）
    │   ├── wq_brain_submit           ← WQ BRAIN 单因子提交
    │   ├── wq_brain_batch_submit     ← 批量参数扫描提交（≤36 组合）
    │   ├── wq_brain_submit_by_ids    ← 按 ID 提交
    │   ├── wq_brain_list_alphas      ← 查询已提交 alpha
    │   ├── wq_brain_check_alphas     ← 检查 alpha 状态
    │   └── wq_brain_finalize_submissions ← 最终提交确认
    │       （WQ BRAIN 6 个工具是可选通路，需要自备账号）
    │
    ├── REST API                      ← 程序化访问（无认证；完整清单见 GET /openapi.json）
    │   ├── /api/v1/auto_backtest     ← 必填字段只有 prompt
    │   ├── /api/v1/tasks、/tasks/stats、/tasks/{id}/report
    │   ├── /api/v1/eval-profiles      ← 评价口径档案 + sha256 指纹
    │   ├── /api/v1/pit/status、/api/v1/pit/catalog
    │   ├── /api/v1/data-health/*、/api/v1/admin/scheduled-jobs
    │   └── /api/v1/wq-brain/*
    │
    └── Web UI (monitoring)           ← 任务监控 + 报告查看
```

## 1. Expression Parser (`expression_parser.py`)

将因子表达式字符串解析为可作用于 DataFrame 的函数。

**关键设计**：
- **截面 vs 时序分离**：`rank()`, `zscore()` 按 `trade_date` 分组计算（截面算子）；`ts_mean()`, `ts_corr()` 按 `stock_code` 分组计算（时序算子）
- **递归下降解析**：支持嵌套、运算符优先级、比较/逻辑操作
- **安全约束**：`MAX_WINDOW=500`、`MAX_DEPTH=100`、`MAX_EXPRESSION_LENGTH=1000`；窗口参数必须是整数（`ts_mean(close, 10+2)` 直接报错）

**算子规模**：解析器分派 **76 个算子名**（本地分派 46 个：45 个真正本地可算 + `indneutralize` 仅语法通过；仅 WQ 远程 30 个），另有 14 个 Alpha101 兼容别名（`Sub`/`Max`/`Log`/`IndNeutralize` …）。

**算子分类**：

| 类型 | 算子 | 分组方式 |
|------|------|----------|
| 截面 | rank, zscore, scale, sign | 按 trade_date |
| 时序 | ts_mean, ts_std, ts_corr, ts_delta, decay_linear, … | 按 stock_code |
| 双序列时序 | ts_corr, ts_cov, ts_regression | 按 stock_code（成对） |
| 分组 | group_rank, group_zscore（本地）；group_neutralize, group_mean（仅 WQ） | 按 group × trade_date |
| 技术指标 | ema, sma, wma, rsi, macd, obv, atr, boll_*, ts_zscore | 按 stock_code |
| 无状态 | abs, log, sqrt, tanh, sigmoid, exp, clip, where | 无分组 |
| WQ-only 远程（30） | vector_neut, pasteurize, bucket, vec_*, ts_decay_exp_window, ts_ir, normalize, … | 仅语法校验 |

注意两处语义差异与一处不可用：`scale(x)` 本地是 min-max 归一到 [0,1]，与 BRAIN 的「除以绝对值最大」不同；
`trade_when` 与 `indneutralize` 不属同一类 —— `trade_when` 本地可用，`indneutralize` 本地直接报错（缺行业分类数据，仅 `mode="wq"` 接受）。

**双模式**：`mode="wq"` 接受全部 76 个算子与 WQ 专有字段（价量 + 基本面 + MDF + 新闻 + 期权 + 关系数据），只做语法校验并给出 `tanh`/`sigmoid`/`ema`/`ts_zscore` 等的本地替换写法；`mode="local"` 只允许本地可计算算子，WQ-only 算子直接抛错。

## 2. Backtest Engine (`backtest.py`)

Rank-based 分组回测引擎。

**流程**：
1. 应用因子表达式到全市场 DataFrame（滚动股票池取并集，因子历史保留）
2. 每个调仓日按**当月点时成分**过滤，按因子值排序并分为 N 个 quantile 组
3. 调仓日收盘按等权建仓；持有期内权重随个股收益漂移，**不做每日免费再平衡**
4. 计算每组日组合收益序列；下一调仓日换仓并扣换手成本
5. Top 组作为策略收益，Bottom 组作为对照；Top−Bottom 多空仅作诊断
6. 报告/评分 Sharpe 统一使用 `EvalProfile.report_metrics.risk_free`（默认 3%）

**关键防偏措施**：
- **Lookahead bias 防护**：`searchsorted(..., side="left")` 延迟组分配到 T+1
- **点时股票池**：默认按月读取 `INDATE`/`OUTDATE` 成分；`in_universe=False` 的行只提供因子历史，不进入当日分组/IC/收益
- **交易成本**：基于换手率的单边成本模型，在调仓日次日扣除；多空成本按两腿分别扣，不把空头成本加回
- **IC 计算**：因子 T 与 forward N-day return 的 Pearson/Spearman 相关
- **API Context Guard**：`_require_api_context()` 强制所有回测走 API 路径

## 3. Validation Suite

三层验证体系，每层独立评估因子质量。

### 3.1 Anti-Overfit (`anti_overfit.py`)

四项统计检验：
- **IC 稳定性**：滚动 IC 的变异系数
- **子样本压力测试**：牛市/熊市/震荡市分段表现
- **安慰剂检验**：随机打乱因子值，验证原始因子是否显著优于随机
- **半衰期估计**：IC 自相关衰减速度

### 3.2 Walk-Forward (`rolling_validator.py`)

滚动窗口验证：
- 数据切分为 train/valid/test 窗口
- 每个窗口独立计算 IC/IR
- 评估样本外衰减程度

### 3.3 WQ BRAIN Simulation (`wq_simulate.py`)

对齐 WorldQuant BRAIN 的回测逻辑：
- Dollar-neutral 多空组合
- Fitness = Sharpe × √(|Returns| / max(Turnover, 0.125))
- IS test compatibility scoring

## 4. Data Pipeline

三个数据源 + 只读镜像 + 每日同步编排（真源 `quantgpt/market_data.py`、`quantgpt/sync_orchestrator.py`）。

```
Request
  │
  ├──▶ stockdb 本地 parquet 镜像（QUANTGPT_MIRROR_DIR，默认 G:/ptrade/data/mirror）
  │       权威源：日K + 复权 + 指数；只读，产品侧不写镜像
  │       缺失时按 stale_data / missing_data / data_unavailable 明确报错，不静默补零
  ├──▶ 星耀 xingyao-test HTTP（基本面与 PIT 面板、指数成分、60m、实时行情）
  └──▶ baostock（备用/兜底：跨进程会话锁，官方禁止并发）
```

**股票池**：参数校验接受 7 个值（`schemas.py:VALID_UNIVERSES`）—— `small_scale`、`hs300`、`zz500`/`csi500`、`csi1000`、`csi2000`、`sz50`；
MCP 的 `list_universes` 只描述其中 5 个（small_scale/hs300/csi500/csi1000/csi2000）并给出基准配对口径。
成分按时点还原（星耀时点成分优先，`universe_date` 可显式指定），回看区间包含已退市样本。

**PIT 基本面面板**（`pit_fundamentals.py` / `pit_catalog.py`）：4 类共 32 个时点指标，目录另有 4 个日频派生估值
（`pe`/`pb`/`ps`/`dividend_yield`，由不复权收盘价派生）。口径：`ANN_DATE + 1 个交易日` 生效；缺失保留 NaN（不补 0、不均值）；
逐期覆盖率 <60% 的指标在目录里标 `usable=false`。

**每日同步编排**（`sync_orchestrator.py`，`QUANTGPT_SYNC_ENABLED` 开关，默认关闭）：18:00 编排三源同步、
写 `data/state/sync_status.json` 与运行日志，产出 `/api/v1/data-health/*` 的覆盖率与新鲜度结论。

**日期口径**（`quantgpt/schemas.py`）：`FACTOR_RESEARCH_MIN_DATE = "2014-01-01"` 为硬下限；未显式给日期时起点取该下限、
终点取 `meta.json` 中 `codes[*].last` 的最近交易日；超过 10 年不设上限，只给性能提示。

## 5. Evolution Engine

### Evolutionary Search (`iteration.py`, `mutation_engine.py`, `crossover_engine.py`)

三阶段因子迭代：
1. **Trajectory Analyzer**：评估因子质量轨迹（探索多样性、收敛速率、稳定性）
2. **Meta-Evolution Selector**：自适应策略选择（EXPLOIT / EXPLORE / RECOMBINE / SIMPLIFY）
3. **Execution**：8 种定向突变 + 高分因子交叉重组

编排层 `iteration_service.py`（T39）把「加载父任务 → 取数（PIT 口径 + 默认 2014-01-01→最新）→
基准解析 → generate_iteration_candidates → 轨迹摘要」抽成一份服务，HTTP `/tasks/{id}/iterate`
与 MCP `iterate_factor` 共用；任务 `params` 带 `parent_task_id/n_candidates/direction`、
`result.trajectory_summary` 可查。

T40 在同一层补了两件事：

- **口径一致**：`run_iteration` 从父任务 `params.eval_profile` 解析冻结 `EvalProfile`，一路传到
  `generate_iteration_candidates` → `_evaluate_candidate` → `compute_factor_score`；候选结果带
  `profile_version`，进化前后的分数落在同一把尺上（没有快照的旧任务仍是 `DEFAULT_PROFILE`）。
- **多轮状态接口**：`run_iteration_from_state(...)` 从「表达式 + 指标 + 分数 + 参数 + 行情」继续跑一轮
  （不读父任务、不重复取数）；`load_evolution_parent(...)` 把 `completed` 或 `iteration_completed`
  任务整形成可续跑的状态（后者读它的最优成功候选）。

`evolution_service.py`（T40）只做「继续还是停」：参数与预算校验、`decide_stop` 停止判定、
`BudgetLedger` 硬上限，以及 `reports/evolution/<evolution_id>/lineage.jsonl` 的逐行原子追加与读回。
它不取行情、不投进程池、不碰 LLM——每一轮由 MCP `evolve_factors` 注入。

### MCP Server (`mcp_server.py`)

**18 个 MCP 工具**（12 本地 + 6 WQ BRAIN），供 Claude Code / Claude Desktop / Codex CLI 直接调用：

- 元数据与校验：`list_operators` / `list_universes` / `validate_expression`
- 研究：`run_backtest` / `score_factor` / `run_batch` / `diagnose_factor` / `iterate_factor` / `evolve_factors` / `run_anti_overfit` / `run_rolling_validation` / `compute_factor_values`
- WQ BRAIN（可选）：`wq_brain_submit` / `wq_brain_batch_submit` / `wq_brain_submit_by_ids` / `wq_brain_list_alphas` / `wq_brain_check_alphas` / `wq_brain_finalize_submissions`

工具契约的要点（详见 [MCP_GUIDE.md](MCP_GUIDE.md)）：

- 入口：stdio（`python -m quantgpt`）、HTTP `/mcp`、`/mcp-sse`
- `run_batch` 是批量研究的集成面：逐条预检（非法项 `status="invalid"`，不提交）、逐条 `error_code`、瞬态错误自动重试 1 次、`ledger_path` 断点续跑、`async_report` 默认 `true`
- `score_factor` 只评分：返回 `score`/`grade`/`backtest_summary`/`metrics` 与 `score_only=true`、`report_status="skipped"`（`report_note` 说明原因）
- `evolve_factors`（T40）做多轮进化：`rounds` 1–3 × `candidates_per_round` 1–5、`max_backtests` 1–20 硬预算；
  停止原因只有 `target_reached` / `no_new_candidates` / `plateau` / `budget_exhausted` / `rounds_exhausted` / `error`；
  每轮一个 `task_type=iteration` 任务，谱系逐行写 `reports/evolution/<evolution_id>/lineage.jsonl`
- 错误统一走信封 `{error, error_code, retryable, stage, details}`，`error_code ∈ {validation, data_unavailable, memory, worker_crash, timeout, internal}`；只有后三类 `retryable=true`

### Evaluation Profile（`eval_profile.py`）

评分口径不是硬编码常量：`EvalProfile` 把评分权重与阈值、反过拟合阈值与压力窗口、报告展示指标与评级阈值、
基准配对口径（`benchmark_policy`）、因子库去重口径（`dedupe_policy`，默认 `correlation_threshold=0.85`）、
入库门槛（`library_gate`）打包成可版本化档案，指纹 = 规范化 JSON 的 sha256 前 12 位。
任务提交时把当时的有效档案冻结进 `params.eval_profile`，历史结果因此始终对应它当时的那把尺。

### WQ BRAIN Integration (`wq_brain_client.py`)

- 认证 → 模拟 → IS 检查 → 提交，全流程 API
- Alpha Tracker：已提交 alpha 记录 + 自相关预筛
- 批量参数扫描：region × delay × universe × neutralization 网格

### Research Memory & Cross-Review (workflow layer)

This layer is **not** part of the 18 MCP tools yet; it is the research workflow that turns isolated runs into cumulative work.

- **Canonical knowledge base**: `G:/ptrade/tools/QuantGPT/reports/knowledge/`
  (`INDEX.md`, `rules/`, `findings/`, `failures/`). It currently holds 15 entries (7 findings + 5 failures + 3 rules); the 12-07 14:53 run manually added 4, but its `00_environment.md` has no `knowledge_loaded` and its report has no `knowledge_written` block — write-back happened, but read/gate did not.
- **Current protocol**: Phase 0 reads the index and records `knowledge_loaded`; Phase 6 writes an entry (or a “no new finding” entry) and updates `INDEX.md`, recording `knowledge_written`. There is no `knowledge_search` / `knowledge_add` MCP tool in the 18-tool build, so these are manual file operations.
- **Planned tools**: `knowledge_search` and `knowledge_add`, taking the tool count from 18 to 20; with a report validator (`validate_run.py --strict`) that marks a run `incomplete` when either knowledge block is missing. Design: `G:/ptrade/reports/计划_研究记忆与双模型评审_v1.md`.
- **Cross-review**: `ask_deepseek` (`scripts/mcp_deepseek.py`) is a separate MCP server. It is not registered by default; without it, conclusions are `single_model` and must be backed by statistical falsification, never described as dual-LLM consensus.

## 6. Database

SQLAlchemy 2.0 async ORM，支持 SQLite（默认，`DATABASE_URL` 为空时用 `sqlite+aiosqlite:///./quantgpt.db`）和 PostgreSQL。
表结构真源 `quantgpt/models.py`（迁移在 `quantgpt/migrations/`）。

**核心表**（与 `models.py` 的 `__tablename__` 一一对应）：
- `users` / `verification_codes` / `sessions` / `api_keys` — 账户相关表；当前版本认证关闭，只有固定本地用户一行数据
- `tasks` — 回测/评分/迭代任务（状态机：pending → running → completed/failed，另有 `iteration_completed`、`cancelled`）
- `reports` / `saved_factor_reports` — HTML 报告文件记录
- `saved_factors` — 用户保存的因子
- `eval_profiles` — 评价口径档案（含指纹与 `is_default` 标记）
- `feedbacks` — 用户反馈（admin 可 resolve）
- `submitted_alphas` — WQ BRAIN 已提交 alpha 记录
- `daily_summaries` — 定时研究简报记录

## 7. Frontend

React 18 + TypeScript + Vite + Tailwind CSS 4。定位为监控面板：Agent 通过 MCP 工作，Web UI 用于查看结果与口径。
组件真源 `frontend/src/components/`（下为实际存在的主要组件，不是全部）。

```
App
├── ResearchDashboard     # 研究总览（统计/筛选/详情，含「仅评分」标识）
├── BacktestForm          # 因子输入 + 参数配置（+ AdvancedSettings）
├── ProgressTracker       # SSE 实时进度
├── ResultsDashboard      # 结果可视化（MetricCard / GroupReturnsTable / AttributionChart）
├── RobustnessCard        # 反过拟合与稳健性结论
├── CorrelationMatrix     # 因子相关性矩阵
├── FactorComparison      # 多因子对比
├── IterationPanel        # AI 迭代优化
├── FactorLibrary(+Page)  # 因子库管理（含 ProfileVersionLine 口径版本标识）
├── CompositeBuilder      # 多因子组合
├── EvalProfileEditor     # 评价口径档案编辑/预览
├── DataHealth / GuidePitPanel  # 数据健康与 PIT 面板
├── StockFactorPanel      # 单只股票的因子截面
├── TaskHistory           # 任务历史与报告入口（ReportViewer）
└── WQBrainCard           # WQ BRAIN 提交状态（可选）
```
