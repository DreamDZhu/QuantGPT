<div align="center">

# QuantGPT

**Agent-Driven Factor Research Engine — Autonomous Mining, Evaluation & Validation**

LLM Agent 自治因子挖矿 → 批量回测 → 多维评分 → 反过拟合验证 → Walk-forward 样本外验证 | 全程零人工干预

[![CI](https://github.com/Miasyster/quantgpt/actions/workflows/ci.yml/badge.svg)](https://github.com/Miasyster/quantgpt/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React_18-TypeScript-61DAFB?logo=react&logoColor=white)](https://react.dev)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[Quick Start](docs/QUICKSTART.md) ·
[Architecture](docs/ARCHITECTURE.md) ·
[API Docs](docs/API_DOC.md) ·
[MCP Guide](docs/MCP_GUIDE.md) ·
[Factor Mining](docs/FACTOR_MINING.md) ·
[Roadmap](ROADMAP.md) ·
[Contributing](CONTRIBUTING.md)

**WeChat / 微信交流群**: Add `quantgpt_ai` on WeChat to join the community

<a href="https://star-history.com/#Miasyster/QuantGPT&Date">
  <img src="docs/images/star-history.png" width="600" alt="Star History Chart" />
</a>

</div>

---

## What Is QuantGPT

QuantGPT is an **agent-driven factor research engine** — not a backtest library, not a chatbot wrapper. It gives an LLM Agent (Claude, via MCP) a complete toolkit to autonomously discover, evaluate, iterate, and validate alpha factors, with zero human intervention per research cycle.

The core architecture:

```
LLM Agent (Claude Code / Claude Desktop / Codex CLI)
    │
    ├── MCP Tools (18 个)          ← Agent 的工具箱（quantgpt/mcp_server.py）
    │   ├── list_operators / list_universes / validate_expression
    │   ├── run_backtest           ← 完整回测 + 同步报告
    │   ├── score_factor           ← 初筛评分（0-100，A/B/C/D，不出报告）
    │   ├── run_batch              ← 批量研究：逐条预检 / 断点续跑 / 默认异步报告
    │   ├── diagnose_factor        ← 失败模式诊断
    │   ├── iterate_factor         ← 已完成任务的自适应迭代（三阶段进化）
    │   ├── evolve_factors         ← 多轮自动进化：轮数/预算/停止条件/跨轮谱系
    │   ├── run_anti_overfit       ← 4 项反过拟合检验
    │   ├── run_rolling_validation ← Walk-forward 样本外验证
    │   ├── compute_factor_values  ← 因子截面值
    │   └── wq_brain_submit / wq_brain_batch_submit / wq_brain_submit_by_ids /
    │       wq_brain_list_alphas / wq_brain_check_alphas / wq_brain_finalize_submissions
    │       （WorldQuant BRAIN，可选：需要自备账号）
    │
    ├── Evolution Engine           ← 因子进化引擎
    │   ├── MutationEngine (8 方向突变)
    │   ├── CrossoverEngine (高分因子交叉)
    │   ├── MetaEvolutionSelector (自适应策略)
    │   └── TrajectoryAnalyzer (轨迹分析)
    │
    ├── Research Integrity Layer   ← 让「同一把尺」可追溯
    │   ├── EvalProfile (评价口径档案 + sha256 指纹，任务提交时冻结快照)
    │   ├── PIT 基本面面板 (32 个时点指标，ANN_DATE+1 生效，缺失=NaN)
    │   ├── 三源数据 (stockdb 镜像 / 星耀 / baostock 备用) + 每日 18:00 同步编排
    │   └── 统一错误语义 (error_code + retryable) 与报告三态
    │
    └── Knowledge Base             ← 跨会话知识资产（canonical: reports/knowledge/）
        ├── rules/    (已验证规则)
        ├── findings/ (经验发现)
        └── failures/ (已证伪路径)
```

### How It Differs from "AI Backtest Tools"

传统工具（包括 ChatGPT + 回测库）的模式是：**人类想因子 → 工具跑回测 → 人类看结果**。Agent 是执行者，人类是决策者。

QuantGPT 的模式是：**人类定义目标 → Agent 自治研究 → 人类审阅产出**。Agent 是研究者，人类是审阅者。

这不是接口层的区别（自然语言 vs. 代码），而是**决策权**的区别。Agent 自主决定：探索哪个方向、生成什么表达式、评估哪些指标、何时迭代、何时放弃、何时提交。

### What The Engine Actually Provides

| 能力 | 现状 |
|:-----|:-----|
| MCP 工具 | **18 个**（12 本地研究 + 6 WQ BRAIN 可选） |
| 表达式算子 | **76 个算子名**（本地分派 46 个：45 个真正本地可算 + `indneutralize` 仅语法通过；仅 WQ 远程 30 个），14 个 Alpha101 别名，9 列行情，48 个基本面字段 |
| 批量研究 | MCP `run_batch`：逐条预检、逐条错误、瞬态重试、断点续跑、默认异步报告 |
| 数据 | 三源（stockdb 镜像为权威源、星耀取基本面/成分、baostock 备用）；每日 18:00 同步编排 + 数据健康端点 |
| 评价口径 | EvalProfile 档案（sha256 指纹）；任务提交时冻结快照，评分可追溯到同一把尺 |
| 评分/报告口径 | **Top 组多头（long-only）**为主；`strategy_sharpe` 用于评分，多空 `long_short_sharpe` 仅作诊断；成本按多空两腿分别扣除，不把空头成本加回 |
| 时点基本面 | PIT 面板 32 个指标（4 类，目录 36 项含 4 个日频派生），`ANN_DATE+1` 生效，缺失保留 NaN；目录见 `GET /api/v1/pit/catalog` |
| 验证 | 5 维评分 + 4 项反过拟合检验 + Walk-Forward 滚动验证 + 三维回撤口径 |
| WQ BRAIN | **可选**外部通路（需要自备账号）；本仓库的历史运行截图见 `example_factor/` |

---

## Validated Results（历史运行记录）

> 下面 3 个因子来自早前接入 WorldQuant BRAIN 的会话（需要 BRAIN 账号才能复现，本项目不因此获得任何平台资格）。
> 它们说明的是「这条链路能跑通到哪一步」，不构成当前账号状态或未来绩效承诺；本地评分与 WQ 指标也不是同一把尺。

QuantGPT 产出的因子先经过本地多维评分 + 反过拟合验证，高质量因子还**可选**提交至 WQ BRAIN。以下 3 个因子当时通过了 BRAIN 的 IS 检测并提交：

| Factor | Expression | WQ Sharpe | WQ Fitness | WQ Returns | IS Tests | Status |
|:-------|:-----------|:---------:|:----------:|:----------:|:--------:|:------:|
| **Debt-Momentum Composite** | `-1 * rank(ts_av_diff(close, 10)) + rank(debt / enterprise_value)` | **1.77** | **1.26** | **20.18%** | **ALL PASS** | **Submitted** |
| **VWAP Decay Reversal** | `-1 * rank(ts_decay_linear(close / vwap, 10))` | **1.69** | **1.07** | **18.63%** | **ALL PASS** | **Submitted** |
| **Returns-Volume Momentum** | `-1 * rank(ts_decay_linear(returns * volume / adv20, 5))` | **1.60** | **1.03** | **24.15%** | **ALL PASS** | **Submitted** |

> 3 个因子代表不同的 alpha 来源：**Debt-Momentum** 结合动量反转与基本面（债务/企业价值），行业中性化；**VWAP Decay Reversal** 捕捉价格偏离 VWAP 的衰减回归，市场中性化；**Returns-Volume Momentum** 捕捉收益率与相对成交量的衰减动量，市场中性化。全程 Agent 自治完成。

<p align="center">
  <img src="example_factor/1-1.png" width="49%" alt="WQ BRAIN PnL — Debt-Momentum Composite (Submitted)" />
  <img src="example_factor/1-2.png" width="49%" alt="WQ BRAIN IS Summary — Debt-Momentum Composite (Submitted)" />
</p>
<p align="center">
  <sub>Debt-Momentum Composite — 已正式提交：Sharpe 1.77, Fitness 1.26, Returns 20.18%, IS 全部 PASS</sub>
</p>

<p align="center">
  <img src="example_factor/2-1.png" width="49%" alt="WQ BRAIN PnL — VWAP Decay Reversal (Submitted)" />
  <img src="example_factor/2-2.png" width="49%" alt="WQ BRAIN IS Summary — VWAP Decay Reversal (Submitted)" />
</p>
<p align="center">
  <sub>VWAP Decay Reversal — 已正式提交：Sharpe 1.69, Fitness 1.07, Returns 18.63%, IS 全部 PASS</sub>
</p>

<p align="center">
  <img src="example_factor/3-1.png" width="49%" alt="WQ BRAIN PnL — Returns-Volume Momentum (Submitted)" />
  <img src="example_factor/3-2.png" width="49%" alt="WQ BRAIN IS Summary — Returns-Volume Momentum (Submitted)" />
</p>
<p align="center">
  <sub>Returns-Volume Momentum — 已正式提交：Sharpe 1.60, Fitness 1.03, Returns 24.15%, IS 全部 PASS</sub>
</p>

---

## Autonomous Factor Mining — The Core Loop

> **This is QuantGPT's defining capability.**
>
> Agent 读知识库（当前手工，工具待实现）、设计假设、批量实验、分析结果、积累知识、自我迭代。
> 可执行结论在配置 DeepSeek 后做交叉评审；**未配置时是单模型 + 统计否证，必须明确标注，不得声称“双模型一致”**。
>
> 边界说明：**这一层是 Agent 的研究方法论，不是产品代码强制执行的流程。** 产品提供工具、校验与可复现口径（评分、评价口径档案、错误语义）；研究纪律、交叉评审、知识沉淀由 Agent 按 [FACTOR_MINING.md](docs/FACTOR_MINING.md) 的 6 阶段循环执行（双模型评审需要另外配置第二个模型）。当前知识库已有 15 条条目（7 findings + 5 failures + 3 rules），但尚无 `knowledge_search` / `knowledge_add` MCP 工具，写入靠手工并需在报告中留证。

### Research Cycle

```
                    ┌─────────────────────────────┐
                    │  Research Notes & Knowledge  │
                    │  (Rules / Findings / Fails)  │
                    └──────────┬──────────────────┘
                               │ read
                               ▼
┌──────────┐    ┌──────────────────────────┐    ┌──────────────────┐
│  Phase 0 │───▶│  Phase 1: Factor Design  │───▶│  Phase 2: Batch  │
│  Context │    │  Hypothesis → Expression │    │  Backtest (10-20 │
│  Loading │    │  1-3 candidates per idea │    │  concurrent)     │
└──────────┘    └──────────────────────────┘    └────────┬─────────┘
                                                         │
                               ┌─────────────────────────┘
                               ▼
                ┌──────────────────────────────────────────┐
                │  Phase 3: Four-Step Analysis             │
                │                                          │
                │  ① Fact Collection (metrics vs baseline) │
                │  ② Independent Judgment (Agent)          │
                │  ③ Cross-Review (DeepSeek Reasoner)      │
                │  ④ Consensus or Divergence Resolution    │
                └──────────────────┬───────────────────────┘
                                   │
                    ┌──────────────┴──────────────┐
                    ▼                             ▼
          ┌─────────────────┐          ┌──────────────────┐
          │  Phase 4: Update │          │  Phase 5: Stop?  │
          │  Notes + Knowledge│         │  Converged /     │
          │  Base             │◀────────│  Time / Rounds   │
          └─────────────────┘          └──────────────────┘
                    │                         │ no
                    │                         └──▶ back to Phase 1
                    ▼
          ┌──────────────────┐
          │  Phase 6: Report │
          │  A/B factors +   │
          │  new knowledge   │
          └──────────────────┘
```

### Key Mechanisms

<table>
<tr>
<td width="50%">

**Dual-LLM Cross-Review（设计机制，需先配置）**

目标：每个可执行结论（采用/不采用/关闭方向）由第二个 LLM 独立评审。把事实数据、指标和第一个模型的推理链一起发给 DeepSeek Reasoner，要求评估推理是否合理、是否有遗漏角度；分歧时采用更保守结论。

前提：Hermes 必须注册 `deepseek` MCP（`scripts/mcp_deepseek.py`）。**当前默认未注册**，因此实际运行是单模型；报告必须写 `single_model=true` / `cross_review.status=unavailable`，不得声称“双模型一致”。

</td>
<td width="50%">

**Persistent Knowledge Base（目录已存在，工具待实现）**

```
G:/ptrade/tools/QuantGPT/reports/knowledge/
├── rules/       ← 已验证的稳定规则（必须遵守）
├── findings/    ← 经验发现（参考）
└── failures/    ← 已证伪路径（禁止重复）
```

目标：跨会话积累，下一次研究直接复用已有发现、规则和失败路径。

现状：目录已有 **15 条条目**（7 findings + 5 failures + 3 rules），但当前 18 个 MCP 工具**没有** `knowledge_search` / `knowledge_add`；Agent 必须手工读 `INDEX.md`、写条目并更新索引，在报告中留下 `knowledge_loaded` / `knowledge_written`。工具化计划见 [研究记忆与双模型评审计划](../../reports/计划_研究记忆与双模型评审_v1.md)。

</td>
</tr>
<tr>
<td>

**Batch Concurrent Evaluation**

一次调用提交 10–20 个候选：`run_batch` 逐条预检表达式、逐条返回 `error_code`、瞬态失败自动重试一次、
可用 `ledger_path` 断点续跑、默认 `async_report=true` 让报告在后台渲染。「hs300 明显不行就不跑 csi500」这类算力节约是 Agent 侧的决策，不是工具内置规则。

```text
run_batch(plan_json='[{"expression":"…","tag":"rev-01"}, …]', universe="hs300",
          start_date="2021-01-01", end_date="2023-12-31",
          ledger_path="research_notes/ledger/rev.jsonl")
```

HTTP 面等价脚本：`scripts/factor_miner.py::batch_evaluate(server, expressions, params, max_concurrent=10)`（两阶段并发 + 三波重试 + 按 fitness 降序）。

</td>
<td>

**Research Discipline (Enforced)**

不是建议，是硬性规则：
- 每次实验只改一个变量
- 提交前检查是否已做过（笔记 + 知识库）
- 分析结论标注"仅为假设"
- 失败实验同样记录原因
- 表达式 > 4 层嵌套需额外论证
- 简单清晰 > 复杂精巧
- 每轮结束写回知识库；无新增也要记录原因

</td>
</tr>
</table>

> **实现状态（2026-12-07）**：18 个 MCP 工具可用；`knowledge_search` / `knowledge_add` 与报告闸门尚未实现；
> `deepseek` MCP 未注册。当前“知识库/双模型”是**流程约定**，不是系统自动能力；不要把它描述成已自动执行。
> 完整设计与验收见 [计划文档](../../reports/计划_研究记忆与双模型评审_v1.md)。

> **上面 Validated Results 中的因子就是这个流程的产出。** 多轮迭代产出。完整方法论见 [Factor Mining Guide](docs/FACTOR_MINING.md)。

---

## Architecture

```
┌────────────────────────────────────────────────────────────────────┐
│                     QuantGPT Research Engine                       │
├─────────────┬──────────────────────────────┬───────────────────────┤
│             │         Core Engine          │                       │
│  Agent      │  ┌──────────────────────┐   │   Data Layer          │
│  Interface  │  │  Expression Parser   │   │  ┌─────────────────┐  │
│             │  │  76 operators        │   │  │ stockdb mirror   │  │
│ MCP 18 tools│  │  local + wq modes    │   │  │ xingyao HTTP     │  │
│ REST API    │  └──────────┬───────────┘   │  │ baostock (bak)   │  │
│ Web UI      │  ┌──────────▼───────────┐   │  │ read-only mirror │  │
│ (monitor)   │  │  Backtest Engine     │   │  └─────────────────┘  │
│             │  │  Rank-based grouping │   │                       │
│             │  │  IC / group returns  │   │   AI Layer            │
│             │  └──────────┬───────────┘   │  ┌─────────────────┐  │
│             │  ┌──────────▼───────────┐   │  │ DeepSeek LLM    │  │
│             │  │  Validation Suite    │   │  │ Factor design   │  │
│             │  │  Anti-overfit (4x)   │   │  │ Cross-review    │  │
│             │  │  Walk-forward        │   │  │ Mutation engine │  │
│             │  │                      │   │  └─────────────────┘  │
│             │  │  EvalProfile+PIT     │   │  │ 18:00 data sync │  │
│             │  │  WQ BRAIN (optional) │   │                       │
│             │  └──────────────────────┘   │   Storage             │
│             │                             │  ┌─────────────────┐  │
│             │  Evolution Engine           │  │ SQLite (default)│  │
│             │  Trajectory → Meta-Evo →    │  │ PostgreSQL (opt)│  │
│             │  Mutation / Crossover       │  └─────────────────┘  │
├─────────────┴──────────────────────────────┴───────────────────────┤
│  Agent Orchestrator: Claude Code skill loop / Claude Desktop MCP   │
└────────────────────────────────────────────────────────────────────┘
```

### Tech Stack

| Layer | Technology |
|:------|:-----------|
| Agent | Claude Code (skill loop) / Claude Desktop (MCP) / Codex CLI |
| Backend | Python 3.11+, FastAPI, uvicorn, SQLAlchemy 2.0 async |
| Database | SQLite (default, zero-config) / PostgreSQL (optional) |
| AI/LLM (optional) | Any OpenAI-compatible endpoint（常用 DeepSeek；密钥不写在仓库里） |
| Market Data | stockdb 本地 parquet 镜像（权威源）+ 星耀 xingyao-test HTTP + baostock 备用 → 每日 18:00 同步编排 |
| Frontend | React 18 + TypeScript + Tailwind CSS 4 (monitoring dashboard) |
| MCP | FastMCP (stdio / SSE / streamable-http) — 18 tools |
| Report | QuantStats HTML（同步 / 后台生成 / 明确跳过三态） |

---

## Key Engineering Decisions

### 1. Expression Parser — The Core Differentiator

自研的表达式解析器（`quantgpt/expression_parser.py`，真源）是整个系统的核心：

- **76 个算子名**：本地分派 46 个（45 个真正本地可算 —— 截面 `rank`/`zscore`、时序 `ts_corr`/`decay_linear`、非线性 `sign_power`/`tanh`、条件 `where`/`trade_when`、技术指标 `rsi`/`macd`/`atr`/`boll_*`；`indneutralize` 只过语法，本地计算直接报错；`pow` 是 `power` 别名不单独计数）+ 仅 WQ BRAIN 远程 30 个；另有 14 个 Alpha101 兼容别名
- **双模式**：`mode="local"` 只允许本地可计算算子（WQ-only 直接报错），`mode="wq"` 允许全部 76 个（用于 BRAIN 提交前校验，并对 `tanh`/`sigmoid`/`ema` 等给出替换写法）
- **语义正确的截面/时序分离**：`rank()` 按 `trade_date` 分组（截面，pct 排名），`ts_mean()` 按 `stock_code` 分组（时序）；`scale(x)` 是 min-max 归一到 [0,1]，与 BRAIN 的「除以绝对值最大」不同
- **硬校验**：窗口 `N ≤ 500`、嵌套深度 ≤ 100、长度 ≤ 1000、非法窗口表达式（`ts_mean(close, 10+2)`）报错；`indneutralize` 本地不可用；「常数与价格相减」这类量纲错误会被拦截

### 2. Three-Layer Anti-Overfit System

| Layer | Module | Method |
|:------|:-------|:-------|
| Statistical Tests | `anti_overfit.py` | IC 稳定性 + 子样本压力测试（牛/熊/震荡）+ 安慰剂检验 + 半衰期估计 |
| Walk-Forward | `rolling_validator.py` | 滚动 train/valid/test 窗口，评估样本外 IC 衰减 |
| WQ Simulation | `wq_simulate.py` | Dollar-neutral 多空模拟，Sharpe/Turnover/Fitness 计算 |
| WQ BRAIN API (optional) | `wq_brain_client.py` | 直连 BRAIN 平台 — 真实模拟 + 一键正式提交 |

### 3. Evolutionary Factor Iteration

受 QuantaAlpha 启发的三阶段自动搜索：

```
TrajectoryAnalyzer → MetaEvolutionSelector → Strategy Execution
 (质量指标评估)       (EXPLOIT/EXPLORE/        (MutationEngine ×8 方向
                      RECOMBINE/SIMPLIFY)       / CrossoverEngine)
```

8 种定向突变：时间窗口变异、算子替换、复杂度调整、截面变换叠加等。5 维评分驱动迭代方向。

### 4. Agent-First Access Model

| Mode | Role | Use Case |
|:-----|:-----|:---------|
| **MCP (primary)** | Agent toolkit | Claude Code / Claude Desktop 通过 MCP 调用所有研究工具，驱动自治研究循环 |
| **REST API** | Programmatic access | 批量回测、外部系统集成、CI/CD 因子验证 |
| **Web UI** | Monitoring dashboard | 任务监控、报告查看、因子库管理 |

<details>
<summary><b>MCP Tools（18 个 = 12 本地 + 6 WQ BRAIN 可选）</b></summary>

| Tool | Description |
|:-----|:------------|
| `list_operators` | 76 个算子文档 + 别名 + WQ 替换写法 |
| `list_universes` | 股票池、基准清单与基准自动配对口径（参数校验接受 `VALID_UNIVERSES` 的 7 个值） |
| `validate_expression` | 语法校验（`mode="local"` / `mode="wq"`） |
| `run_backtest` | 完整分组回测 + 同步 QuantStats 报告 |
| `score_factor` | 评分（0–100, A/B/C/D）；返回 `backtest_summary`/`metrics`，`score_only=true`、`report_status="skipped"` |
| `run_batch` | 批量研究：逐条预检、逐条错误、瞬态重试、断点续跑、默认异步报告 |
| `diagnose_factor` | 失败模式诊断 + 定向突变建议 |
| `iterate_factor` | 对已完成任务跑一次三阶段进化迭代，返回候选（含 strategy_used/评分/报告）与轨迹摘要 |
| `evolve_factors` | 一次调用跑完多轮进化（1–3 轮 × 1–5 候选、回测次数硬上限、达到 target 即停），返回 `stop_reason` / `final_best` / 跨轮 `lineage` |
| `run_anti_overfit` | 4 项反过拟合检验 |
| `run_rolling_validation` | Walk-forward 滚动验证 |
| `compute_factor_values` | 因子截面值（供下游组合构建 / 外部分析） |
| `wq_brain_submit` / `wq_brain_batch_submit` / `wq_brain_submit_by_ids` | 提交 BRAIN 模拟与正式提交（≤10 / ≤36 / ≤50） |
| `wq_brain_list_alphas` / `wq_brain_check_alphas` / `wq_brain_finalize_submissions` | 查询 alpha 状态与 SC 结果（≤50 / ≤100 / ≤100） |

工具名、参数与默认值的真源是 `quantgpt/mcp_server.py`；调用形态与错误语义见 [MCP Guide](docs/MCP_GUIDE.md)。
所有工具（除 `validate_expression`）失败时返回同一份错误信封：`{error, error_code, retryable, stage, details}`。

</details>

---

## Competitive Landscape

| Capability | JoinQuant | Backtrader | ChatGPT + Backtest | **QuantGPT** |
|:-----------|:------:|:------:|:------:|:------:|
| Research mode | Human writes code | Human writes code | Human prompts, tool executes | **Agent autonomously researches** |
| Factor discovery | Manual | Manual | One-shot LLM | **Multi-round evolution + knowledge base** |
| Anti-bias | Researcher judgment | None | None | **交叉评审（Agent 侧方法论；需配 DeepSeek，未配则单模型 + 统计否证）+ 研究纪律** |
| Knowledge accumulation | Personal notes | None | Lost between sessions | **Structured KB（15 条条目；当前手工读写，工具待实现）** |
| Anti-overfit | -- | -- | -- | **4 statistical tests + walk-forward** |
| Reproducible grading | -- | -- | -- | **EvalProfile 档案 + sha256 指纹（任务提交时冻结）** |
| WQ BRAIN (optional) | -- | -- | -- | Operator-aligned + direct submission（自备账号） |
| MCP / AI Agent | -- | -- | -- | **18 tools, skill-loop orchestration** |
| Live trading | Yes | Limited | -- | -- |
| Intraday data | Yes | Yes | -- | Daily only |

---

## Quick Start

### Option 1: Agent Mode (Recommended)

```bash
git clone https://github.com/Miasyster/QuantGPT.git && cd QuantGPT
make setup   # creates venv, installs deps, generates .env
make run     # starts server at http://localhost:8003
```

Add MCP configuration to Claude Code (`.mcp.json`, 仓库根) or Claude Desktop (`claude_desktop_config.json`)。**command 用绝对路径**，相对路径在 Claude Desktop 里解析不到：

```json
{
  "mcpServers": {
    "quantgpt": {
      "command": "/absolute/path/to/QuantGPT/.venv/bin/python",
      "args": ["-m", "quantgpt"]
    }
  }
}
```

Windows 写法：`"command": "G:\\path\\to\\QuantGPT\\.venv\\Scripts\\python.exe"`。
表达式模式不需要任何 API Key；只有想用 LLM 生成因子（`auto_backtest` 的自然语言入口）或提交 BRAIN 时才需要配置 `DEEPSEEK_API_KEY` / `WQ_BRAIN_*`。

Then let the Agent work: *"在沪深300上挖掘高质量因子，先初筛再批量精评"*

### Option 2: Expression Mode (No LLM Required)

```bash
# 直接表达式回测：接口字段是 prompt（可写表达式，也可写自然语言）
curl -s -X POST http://localhost:8003/api/v1/auto_backtest \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "rank(close / ts_mean(close, 20))",
    "universe": "hs300",
    "start_date": "2021-01-01",
    "end_date": "2023-12-31"
  }'
# → 202 {"task_id":"…","status":"pending",…}（当前版本无认证，不传 Authorization）
curl -s "http://localhost:8003/api/v1/tasks/<task_id>"   # 轮询到 completed
```

不写日期时：起始取下限 `2014-01-01`，结束取本地数据的最新交易日。

### Windows Quick Start

Windows 用户不需要 `make` 和 `restart.sh`，手动执行即可：

```powershell
# 1. 克隆项目
git clone https://github.com/Miasyster/QuantGPT.git
cd QuantGPT

# 2. 创建虚拟环境并安装依赖
python -m venv .venv
.venv\Scripts\activate
pip install -e .
# 可选：装 PostgreSQL 支持
# pip install -e ".[postgresql]"

# 3. 构建前端（需要 Node.js，从 nodejs.org 下载 LTS 版本）
cd frontend && npm install && npm run build && cd ..

# 4. 启动服务
python -m quantgpt --transport http
# 浏览器打开 http://localhost:8003
```

> **注意：**
> - 推荐 Python 3.11 或 3.12（3.14 太新，部分依赖可能不兼容）
> - 如果端口被占用：`netstat -ano | findstr :8003` 查进程，`taskkill /PID <pid> /F` 杀掉
> - 也可以使用 WSL2（`wsl --install`），体验与 macOS/Linux 完全一致

**默认零配置**：数据库用 SQLite，行情读本地 stockdb parquet 镜像（`QUANTGPT_MIRROR_DIR`，默认 `G:/ptrade/data/mirror`），镜像缺数据时 baostock 兜底；表达式回测不需要任何 API Key。
启动后先自检：`curl http://localhost:8003/api/v1/health` 与 `curl http://localhost:8003/api/v1/data-health/summary`（后者会给出默认起止日与数据覆盖）。
See [full Quick Start guide](docs/QUICKSTART.md) for details.

<details>
<summary><b>Optional: DeepSeek API (for factor generation & cross-review)</b></summary>

```bash
# Edit .env, add your DeepSeek API key (~$0.001 per query)
DEEPSEEK_API_KEY=sk-your-key-here
```

</details>

<details>
<summary><b>Optional: PostgreSQL (for production)</b></summary>

```bash
pip install "quantgpt[postgresql]"
# Edit .env:
DATABASE_URL=postgresql+asyncpg://quantgpt:password@localhost:5432/quantgpt
alembic upgrade head
```

</details>

<details>
<summary><b>Expression Examples</b></summary>

**Local backtest** — 读本地 stockdb 镜像（缺失时 baostock 兜底），无需 API Key：

```python
# 20-day momentum
rank(close / ts_mean(close, 20))

# Low volatility
rank(-1 * ts_std(close/ts_shift(close,1)-1, 20))

# Decay-weighted correlation
decay_linear(rank(ts_corr(vwap, volume, 10)), 5)

# Momentum + profitability composite
-1 * rank(ts_av_diff(close, 10)) + rank(roe)
```

**WQ BRAIN remote (optional)** — 这些表达式用到 BRAIN 才有的字段，本地跑会报未知列；括号里的 Fitness/Sharpe 是当时的 BRAIN 运行记录，不是当前账号状态：

```python
# Debt-momentum composite — BRAIN submitted, Fitness 1.26, Sharpe 1.77
-1 * rank(ts_av_diff(close, 10)) + rank(debt / enterprise_value)

# VWAP decay reversal — BRAIN submitted, Fitness 1.07, Sharpe 1.69
-1 * rank(ts_decay_linear(close / vwap, 10))

# Returns-volume momentum — BRAIN submitted, Fitness 1.03, Sharpe 1.60
-1 * rank(ts_decay_linear(returns * volume / adv20, 5))
```

</details>

---

## Project Structure

```
quantgpt/
├── quantgpt/                    # Backend (Python)
│   ├── expression_parser.py     # 76 个算子名（46 本地 + 30 WQ-only）、14 别名、9 列 + 48 基本面字段
│   ├── backtest.py              # Rank-based group backtest engine（含 0.3% 换手成本扣减）
│   ├── market_data.py           # stockdb 镜像 / 星耀 / baostock 三源取数与成分
│   ├── mirror_placeholder_clean.py + placeholder_rows.py  # 镜像占位行清洗与标记补齐
│   ├── sync_orchestrator.py     # 每日 18:00 三源同步编排（data_health / 日志 / 排程）
│   ├── pit_fundamentals.py / pit_catalog.py / pit_incremental.py / pit_maintenance.py  # PIT 面板（32 指标）
│   ├── fundamental_data.py / fundamentals_xingyao.py / fundamental_history.py  # 基本面口径与缓存
│   ├── eval_profile.py          # 评价口径档案（评分/反过拟合/报告指标/基准配对）+ sha256 指纹
│   ├── api_server.py            # FastAPI REST API + SSE + 排程
│   ├── mcp_server.py            # FastMCP server（18 tools — Agent 工具箱真源）
│   ├── mcp_errors.py            # 统一错误信封（error_code / retryable / stage）
│   ├── iteration.py             # 3-phase evolutionary iteration
│   ├── mutation_engine.py       # 8 directed mutation strategies
│   ├── crossover_engine.py      # High-score factor crossover
│   ├── meta_evolution.py        # Adaptive strategy selector
│   ├── trajectory_analyzer.py   # Trajectory quality metrics
│   ├── anti_overfit.py          # 4 statistical anti-overfit tests
│   ├── rolling_validator.py     # Walk-forward validation
│   ├── wq_simulate.py           # Dollar-neutral simulator
│   ├── wq_brain_client.py       # WQ BRAIN API (optional)
│   ├── neutralize.py            # Industry & cap neutralization
│   ├── daily_summary.py / weekly_report.py  # 定时研究简报（15:30 / 周一 09:03）
│   └── routes/                  # API route modules（含 pit.py / eval_profiles.py / data_health.py）
├── frontend/                    # React 18 + TypeScript + Tailwind CSS 4
│   └── src/components/          # Monitoring dashboard
├── scripts/
│   ├── factor_miner.py          # HTTP 面的批跑工具库（含 batch_evaluate）
│   └── ops/                     # 运维脚本（如 rebuild_pit_panel.py）
├── tests/                       # 100 个测试文件（解析器 / 回测 / API / MCP / PIT / 口径）
├── example_factor/              # BRAIN validation screenshots（历史运行记录）
└── docs/                        # Architecture, API, MCP, Mining guides
```

---

## Limitations

- **Daily frequency only** — 因子口径是日频（分钟级数据可取，但不参与回测）
- **A-share market only** — 中国大陆股票；池内成分按时点还原，退市样本已包含
- **Group-level backtest, not execution** — 分组等权、持有期内权重漂移、按月点时股票池；换手成本（默认 0.3%）是近似，不含涨跌停/停牌撮合、融券费/冲击成本
- **Risk-free policy** — 报告、`metrics.sharpe` 与评分 `strategy_sharpe` 统一使用 `EvalProfile.report_metrics.risk_free`（默认 3%）；旧任务无 `strategy_sharpe` 时按历史口径保留
- **Agent quality depends on LLM** — better models produce better factors
- **WQ BRAIN 是外部可选服务** — 需要自备账号；本仓库不因此获得 consultant 资格或任何平台承诺

---

## License

[MIT](LICENSE) — Copyright (c) 2026 Miasyster

This repository is the **original source** of the QuantGPT factor research engine.
Derivative works should retain the copyright notice and comply with the MIT License terms.
See [NOTICE](NOTICE) for details.

<sub>*Past factor performance does not guarantee future returns. This project does not constitute investment advice.*</sub>
