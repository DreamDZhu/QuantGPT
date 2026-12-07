# QuantGPT MCP 配置指南

QuantGPT 提供标准 MCP (Model Context Protocol) 接口，`quantgpt/mcp_server.py` 注册 **18 个工具**（12 个本地研究工具 + 6 个 WQ BRAIN 工具，后者是可选能力，需要自备 BRAIN 账号）。可通过 Claude Code、Claude Desktop、OpenAI Codex CLI 等 MCP 客户端直接调用。

> 工具名单、参数与默认值以运行中的服务为准：`mcp_server.py` 是唯一真源，本文件按 commit 时的签名逐项对齐。

## OpenAI Codex CLI（Windows，推荐 Streamable HTTP）

Codex 支持 stdio 和 Streamable HTTP。QuantGPT 的行情依赖（尤其 baostock）会输出普通文本，
因此 Codex 推荐连接 QuantGPT 服务自带的 `/mcp` 入口，将协议流与进程 stdout 完全隔离：

```powershell
# 在 QuantGPT 项目根目录运行；请替换为安装了本项目依赖的 Python 绝对路径
C:\path\to\python.exe -m quantgpt --transport http

# 另开 PowerShell 注册并检查服务
codex.cmd mcp add quantgpt --url http://127.0.0.1:8003/mcp
codex.cmd mcp list
codex.cmd mcp get quantgpt
```

长回测需要在 `%USERPROFILE%\.codex\config.toml`（或可信项目的 `.codex\config.toml`）中设置工具超时：

```toml
[mcp_servers.quantgpt]
url = "http://127.0.0.1:8003/mcp"
startup_timeout_sec = 30
tool_timeout_sec = 600
```

最小验证调用：

```powershell
C:\path\to\python.exe scripts\test_codex_mcp.py --transport http --timeout 600
```

或在 Codex 中发起同样的工具调用：

```text
调用 quantgpt 的 score_factor：
expression="rank(close / ts_shift(close, 20) - 1)",
universe="small_scale",
start_date="2022-01-01",
end_date="2024-12-31"
```

也可继续用 stdio。QuantGPT 的 stdio compatibility layer 会保留原始 stdout 给 JSON-RPC，
并把 baostock 的 `login success!` / `logout success!` 等普通输出转到 stderr：

```powershell
codex.cmd mcp add quantgpt `
  --env QUANTGPT_TASK_BACKEND=thread `
  -- C:\path\to\python.exe -m quantgpt
```

stdio 模式同样应在 `config.toml` 中设置 `tool_timeout_sec = 600`。Windows 推荐显式使用
`QUANTGPT_TASK_BACKEND=thread`；process backend 也已加入口保护与 worker stdout 隔离。

## 快速开始（推荐）

### Claude Code

在项目根目录添加 `.mcp.json`（stdio 模式，已验证可用）：

```json
{
  "mcpServers": {
    "quantgpt": {
      "type": "stdio",
      "command": "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3",
      "args": ["-m", "quantgpt"],
      "cwd": "/absolute/path/to/quantgpt"
    },
    "deepseek": {
      "type": "stdio",
      "command": "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3",
      "args": ["scripts/mcp_deepseek.py"],
      "cwd": "/absolute/path/to/quantgpt"
    }
  }
}
```

**关键要点：**

1. **必须用 stdio 模式** — Claude Code 对 `streamable-http` / `sse` 类型支持不稳定，stdio 最可靠
2. **command 必须用 Python 绝对路径** — 如 `/Library/Frameworks/Python.framework/Versions/3.12/bin/python3`，不要用 `python3`（Claude Code 的子进程环境可能找不到）
3. **cwd 必须用绝对路径** — 指向项目根目录，确保 `python3 -m quantgpt` 能找到包
4. **deepseek MCP 需要 `.env` 中配置 `DEEPSEEK_API_KEY`** — 脚本会自动从 `.env` 读取

配置完成后**重启 Claude Code**（退出后重新进入项目目录），验证连接：

```bash
# 在 Claude Code 中输入
/mcp
# 应显示 quantgpt: connected, deepseek: connected
```

### Claude Desktop

编辑 `~/Library/Application Support/Claude/claude_desktop_config.json`（macOS）：

```json
{
  "mcpServers": {
    "quantgpt": {
      "command": "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3",
      "args": ["-m", "quantgpt"],
      "cwd": "/absolute/path/to/quantgpt"
    }
  }
}
```

### 从 GitHub 安装

```bash
# 克隆项目
git clone https://github.com/Miasyster/QuantGPT.git
cd QuantGPT

# 安装依赖
pip install -e .

# 配置（在 .env 中设置 DeepSeek API Key，米筐账号可选）
cp .env.example .env
# 编辑 .env

# .mcp.json 已包含在仓库中，重启 Claude Code 即自动连接
```

### 常见问题

**Q: MCP 连不上？**

1. 确认 `command` 是绝对路径，运行 `which python3` 获取
2. 确认 `cwd` 指向项目根目录（包含 `quantgpt/` 子目录的那层）
3. 确认 `pip install -e .` 已执行（quantgpt 包已安装）
4. 修改 `.mcp.json` 后必须重启 Claude Code

**Q: HTTP 模式（streamable-http）能用吗？**

MCP 同时挂载在 HTTP 服务上（`/mcp/` 和 `/mcp-sse/`），但需要先启动 HTTP 服务（`bash restart.sh`），且 `mcp_server.py` 的 `allowed_hosts` 必须包含带端口的 host（如 `localhost:8003`）。stdio 模式无此限制，推荐优先使用。

---

## 工具列表（18 个）

### 本地研究工具（12 个）

| 工具 | 说明 |
|------|------|
| `list_operators` | 返回全部因子表达式算子及用法（解析器模块文档原文） |
| `list_universes` | 返回可用股票池、基准指数与基准配对口径（`benchmark_policy`） |
| `validate_expression` | 验证表达式语法，`mode="local"`（默认）或 `mode="wq"`（放宽到 WQ 字段/算子） |
| `run_backtest` | 完整回测 + **同步**渲染 QuantStats HTML（**Top 组多头**策略序列；`report_status="ready"`、带 `report_url`，`score_only=false`） |
| `score_factor` | 初筛评分 (0-100, A/B/C/D) + 完整 `metrics` / `backtest_summary`（评分按 **Top 组多头 Sharpe**），**不渲染报告**（`report_status` 恒 `skipped`、结果带 `score_only=true`） |
| `run_batch` | 串行跑一批表达式：逐条预检、逐条错误、瞬态重试、**默认异步生成报告**（`async_report=true`）、可选 ledger / summary |
| `diagnose_factor` | 输入 IC/IR/单调性/评分 → 判定失败模式，返回突变策略与定向 mutation prompt |
| `iterate_factor` | 对已完成父任务跑一次三阶段进化迭代（Trajectory → Meta 选策略 → 突变/交叉）：`n_candidates`（1–10）个候选即时回测+评分+报告，返回 candidates（含 `strategy_used`/`report_status`）与 `trajectory_summary`（best/strategy_counts）；取数走 PIT，日期缺省 2014-01-01→最新；父任务不存在/未完成返回 `validation` + `details.reason=not_found/not_completed` |
| `evolve_factors` | 一次调用跑完「多轮进化 → 停止」：`rounds`（1–3）× `candidates_per_round`（1–5）、`max_backtests`（1–20，回测次数硬上限）、`target_score`（达到即停）。起点可以是 `completed` 任务，也可以是上一次返回的 `final_best.task_id`（`iteration_completed`）。返回 `evolution_id` / `rounds_completed` / `stop_reason` / `budget` / `final_best` / `lineage`，并把每条候选逐行写进 `reports/evolution/<evolution_id>/lineage.jsonl` |
| `run_anti_overfit` | 反过拟合检测（IC 稳定性 / 子样本压力 / 安慰剂 / 半衰期 4 项） |
| `run_rolling_validation` | Walk-Forward 滚动验证（默认 3 年训练 / 1 年验证 / 1 年测试，步长 3 个月） |
| `compute_factor_values` | 计算因子截面值（`{trading_days, data:[{date, values, count}]}`），窗口上限 750 天 |

### WQ BRAIN 工具（6 个，可选：需 `.env` 里 `WQ_BRAIN_EMAIL` / `WQ_BRAIN_PASSWORD`）

| 工具 | 说明 |
|------|------|
| `wq_brain_submit` | 单因子提交到 BRAIN 模拟（`region`/`universe`/`delay`/`decay`/`neutralization`/`truncation`/`auto_submit`） |
| `wq_brain_batch_submit` | 在 region × delay × universe × neutralization 网格上批量模拟（组合数上限 36） |
| `wq_brain_submit_by_ids` | 按 `alpha_id` 直接提交已模拟的 alpha（最多 50 个，仅 `primary` 账号） |
| `wq_brain_list_alphas` | 列出平台上的 alpha（可按 `min_fitness` / `status_filter` 过滤，`limit` ≤ 100） |
| `wq_brain_check_alphas` | 批量查询 alpha 状态与 SC 检查（最多 50 个） |
| `wq_brain_finalize_submissions` | 查询已提交 alpha 的最终 SC 结果（最多 100 个，`ACTIVE` / `SC_FAIL` / `SC_PENDING` / `ERROR`） |

> WQ BRAIN 是一条**可选的外部平台通路**：它不改变本地回测口径，也没有「保证提交通过审核」这类承诺。未配置账号时这些工具返回 `error_code="internal"` + `details.reason="wq_not_configured"`。
> `ask_deepseek`（`scripts/mcp_deepseek.py`）是**另一个独立 MCP 服务**，用于第二模型交叉评审，不计入上面 18 个工具。

### 研究记忆与交叉评审（当前状态）

当前 18 个 MCP 工具**不包含** `knowledge_search` / `knowledge_add`，也**不包含**评审工具。这两项目前是**流程约定**，不是工具能力：

- **知识库**：canonical 路径为 `G:/ptrade/tools/QuantGPT/reports/knowledge/`；已有 15 条条目（7 findings + 5 failures + 3 rules）。工具上线前，Agent 直接读 `INDEX.md`，手工写条目并更新索引，在报告中写 `knowledge_loaded` / `knowledge_written`。
- **交叉评审**：需在 Hermes 注册 `deepseek` MCP 后调用 `ask_deepseek`；未注册时报告必须写 `single_model=true` / `cross_review.status=unavailable`，不得声称“双模型一致”。
- **计划中的工具**：`knowledge_search`、`knowledge_add`，上线后工具总数 18 → 20；设计与验收见 `G:/ptrade/reports/计划_研究记忆与双模型评审_v1.md`。在此之前，不要把这两个名字当成本版本可调用的工具。

### 批量研究：`run_batch`

批量研究**只有 MCP 这一条集成面**（没有另外的 CLI 批跑器）。一次调用串行跑完整批：

```jsonc
// plan_json 是 JSON 数组：元素可以是表达式字符串，也可以是带参数对象（对象参数优先于全局参数）
run_batch(
  plan_json = '["rank(pe)", {"expression": "rank(revenue)", "holding_period": 10}]',
  universe = "hs300", start_date = "2021-01-01", end_date = "2023-12-31",  // 显式给窗口，别依赖函数默认
  max_items = 50,            // 默认 50，硬上限 500；超限整批不跑
  include_report = false,    // true 时每条**同步**渲染 HTML（慢，等它跑完才返回）
  async_report = true,       // 默认 true：任务先 completed，报告后台渲染成 report_url。
                             // 需要报告的批次不要设 false —— false 是这三态里唯一「没有报告」的一档
  ledger_path = ".../ledger.jsonl",   // 断点：已 completed 的条目下次直接跳过
  summary_path = ".../summary.csv",   // 每条一行的汇总
  retry_transient = 1        // 瞬态错误重试次数；0 = 不重试
  lang = "zh"                // 报告语言 zh（默认）/ en，只在真的渲染报告时生效
)
```

返回 `{ok, total, completed, failed, invalid, resumed, items[], ledger_path?, summary_path?, error?, error_code?, retryable?, stage?, details?}`：

- **先预检再提交**：`parse_expression`（local 模式）+ 池/日期/参数不合法的条目标 `status="invalid"`，**不会**提交；
- 逐条串行执行，一条失败不影响其余；`ok=true` 只在全计划完成时成立；
- 每条记录：`index / expression / status / task_id / ic / ls_sharpe / score / grade / report_status / report_url / error / error_code / retryable / attempts`；
- 每条任务都会落库（与 HTTP 任务面同一张表），`result` 带 `backtest_summary / metrics / scoring / interpretation.rating / report_status / report_url / score_only=false`；
- `items[].report_status` 只是交付那一刻的状态（默认是 `generating`）：最终状态读任务详情 `GET /api/v1/tasks/{task_id}`。

### 多轮进化：`evolve_factors`（一次调用跑完「进化 → 停止」）

`iterate_factor` 一次只走一轮；`evolve_factors` 把「第 1 轮 → 取最优候选 → 第 2 轮 …」拼成一次调用，
并在目标 / 预算 / 停滞时自己停下。引擎还是同一套三阶段进化，这里只多了轮次循环、预算账本与跨轮谱系。

```jsonc
evolve_factors(
  parent_task_id = "68ac0080954a",   // completed 任务，或上一次返回的 final_best.task_id
  rounds = 2,                        // 1–3
  candidates_per_round = 3,          // 1–5
  target_score = 80.0,               // 最优分达到就停
  direction = "加入量价信息",         // 可选，逐轮透传
  max_backtests = 12                 // 1–20：本次调用的回测次数硬上限
)
```

返回 `{evolution_id, rounds_completed, stop_reason, budget{max_backtests, used, remaining}, budget_used,
rounds[], lineage[], lineage_path, final_best{task_id, expression, score, grade, report_url, report_status},
profile_version, score_only=false}`：

| `stop_reason` | 什么时候报它（优先级从上到下） |
|---|---|
| `target_reached` | 最优分 ≥ `target_score`（达标优先于其它条件） |
| `no_new_candidates` | 本轮候选全部失败，或全部与已出现过的表达式重复 |
| `plateau` | 连续 2 轮提升 < 2 分（还在涨就不会报） |
| `budget_exhausted` | `max_backtests` 用尽（每轮实际候选数 = `min(candidates_per_round, 剩余额度)`） |
| `rounds_exhausted` | 跑满请求的 `rounds` |
| `error` | 某一轮抛异常：已完成轮次的谱系仍在盘上，工具返回错误信封 + `details.evolution_id / lineage_path` |

- **每轮一个 iteration 任务**：`task_type="iteration"`，`params` 带 `evolution_id / evolution_round / parent_task_id`
  与本轮窗口与口径，终态 `iteration_completed`；任务详情、`select_candidate`、报告链接对它们同样可用；
- **跨轮谱系**：`reports/evolution/<evolution_id>/lineage.jsonl` 每条候选一行（`round / parent_task_id /
  iteration_task_id / candidate_index / expression / strategy_used / score / grade / report_url / stop_reason`），
  逐行原子追加、坏行读回时跳过；工具返回的 `lineage[]` 与文件同源。拿 `final_best.task_id` 再调一次
  就能跨会话续跑（`evolve_factors` 显式接受 `iteration_completed` 作为父任务，读的是它的最优成功候选）；
- **可比性**：一次调用只取一次行情、只解析一次口径（父任务 `params.eval_profile` 里冻结的那把尺），
  后续每一轮复用同一个行情 / 参数 / EvalProfile，返回里的 `profile_version` 就是它的指纹；
  换了口径或窗口请重新起一次调用，不要拿旧分数比较；
- 取数口径与 `iterate_factor` 完全一致（基本面走本地 PIT、缺省 2014-01-01→最新、显式日期不被覆盖）。

### 快速评分：`score_factor`（仅评分，只用于初筛）

`score_factor` 与 `run_backtest` / `run_batch` 共用同一条回测与指标路径（数值口径完全一致），
但**不渲染 HTML 报告**：它的定位是「一批候选里先筛一遍」，所以永远不起同步或异步渲染。

返回字段（旧字段一个都没删，新增项标 ★）：

| 字段 | 说明 |
|------|------|
| `score` / `grade` / `component_scores` | 综合评分、评级（A/B/C/D）、五分量分数 |
| `key_metrics` | IC / ICIR / 单调性 / Top 组夏普 / 换手 / Sharpe / 最大回撤的摘要视图 |
| `backtest_summary` ★ | 完整回测摘要（字段名与 `run_backtest` 同源：`ic_mean`、`rank_ic_mean`、`ic_ir`、`strategy_sharpe`、`long_short_sharpe`、`monotonicity_score`、`group_returns`、`turnover` …）。`strategy_sharpe` = Top 组多头 Sharpe，是评分与报告的主口径；`long_short_sharpe` 仅作多空诊断 |
| `metrics` ★ | QuantStats 指标（`compute_report_metrics` 的原始输出，与 `run_backtest` 同一份） |
| `scoring` ★ | 完整评分对象（`score` / `grade` / `component_scores`），任务列表的「评分」列与 `min_score` 过滤读它 |
| `interpretation.rating` | 评级（界面与列表过滤读的就是这个字段） |
| `report_rendered` | 恒 `false` |
| `report_status` ★ | 恒 `"skipped"` —— 这条路径不生成报告 |
| `score_only` ★ | 恒 `true` —— 「仅评分」标记；`run_backtest` / `run_batch` 写 `false` |
| `report_note` ★ | 固定提示：`score_factor 只做快速评分；完整报告请用 run_backtest 或 run_batch(async_report=true)` |
| `params` | 本次回测参数（含 `benchmark_source`、`stock_count`） |

- **没有** `report_url` / `report_path`（不生成报告），私有 `_report_inputs` 也不会进结果；
- `strategy_sharpe` 与 `metrics.sharpe` 使用同一个 `EvalProfile.report_metrics.risk_free`（默认 3%）；`top_group_sharpe` 是无风险=0 的原始值，只作诊断，不要拿来和报告 Sharpe 比；
- 研究总览对 `result.score_only=true` 的任务打「仅评分 / score-only」徽标（列表评级列与详情卡片都有），
  这样初筛任务不会被误读成「跑完了但报告坏了」；评分列与 `min_score` 过滤读 `result.scoring.score`，不再显示「—」；
- 评分口径不变：`score_factor` 仍不注入实测反过拟合分（该分量取中性 50），与 HTTP 面的差异见 README / 评价口径文档。

### 报告三态（`run_backtest` / `run_batch` / `score_factor`）

| 入口与参数 | `report_status` | `report_url` | 说明 |
|------------|-----------------|--------------|------|
| `run_backtest` | `ready`（completed 时） | 有 | 同步渲染，返回即已落盘 |
| `run_batch(include_report=true)` | `ready` | 有 | 同步渲染（慢） |
| `run_batch()`（默认 `async_report=true`） | `generating` → `ready`（或 `failed`） | 生成完成后才有 | 任务先 completed，HTML 在后台渲染；渲染失败只改 `report_status`，任务仍是 completed |
| `run_batch(async_report=false)` | `skipped` | 无 | 明确只要指标不要报告（一次性的探索批可以，需要报告的批次禁止） |
| `score_factor` | `skipped` | 无 | 恒不渲染，另带 `score_only=true` |

> 工作流约束（初筛用 `score_factor`、候选与最终批次必须带报告）见 [FACTOR_MINING.md](./FACTOR_MINING.md) 的「工具选择」。

### 统一错误语义

所有工具（除 `validate_expression` 的 `OK/ERROR` 文本协议外）失败时返回同一组字段：

```json
{"error": "<原文案>", "error_code": "validation|data_unavailable|memory|worker_crash|timeout|internal",
 "retryable": true, "stage": "run_backtest", "details": {"exception_type": "WorkerCrashError"}}
```

`error` 与旧版逐字相同（老客户端只读这个字段也不受影响）。只有 `memory / worker_crash / timeout` 是瞬态（`retryable=true`）；
`validation` 与 `data_unavailable` 是确定性失败，重试只是白烧一次进程池——改输入或换数据窗口才有用。

### 通用参数

以下参数在 `run_backtest`、`score_factor`、`run_anti_overfit`、`run_rolling_validation` 与 `run_batch` 中通用：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `expression` | str | 必填 | 因子表达式 |
| `universe` | str | `hs300` | 股票池：`small_scale` / `hs300` / `sz50` / `csi500` / `zz500` / `csi1000` / `csi2000`；回测默认按月点时成分滚动，`in_universe=False` 仅提供因子历史 |
| `start_date` / `end_date` | str | 见下方「日期口径」 | `YYYY-MM-DD` |
| `n_groups` | int | `5` | 分组数量 |
| `holding_period` | int | `5` | 持仓周期（交易日） |
| `benchmark` | str | `auto` | 基准：默认随股票池配对（`resolve_benchmark`），显式基准名优先；合法值 `auto` / `hs300` / `zz500` / `csi1000` / `sz50` / `sh000001` |
| `neutralize_industry` | bool | `true` | 行业中性化 |
| `neutralize_cap` | bool | `true` | 市值中性化 |

### 日期口径（真源 `quantgpt/schemas.py`）

- **研究下限 `2014-01-01`**（`FACTOR_RESEARCH_MIN_DATE`）：早于它的 `start_date` 一定被拒 —— HTTP 是 422，MCP 是 `error_code="validation"`。区间**没有年数上限**，超过 10 年只给性能提示、不阻止提交。
- **HTTP `POST /api/v1/auto_backtest` 的默认区间 = `2014-01-01` → 本地最新数据日**：结束日从 stockdb 镜像 `meta.json` 的 `codes[*].last` 读出，读不到才回退到今天 —— 没有任何写死的历史日期。
- **MCP 工具日期缺省已与 HTTP 面统一**：`run_backtest` / `score_factor` / `run_anti_overfit` / `run_rolling_validation` / `run_batch` 不传日期时一律 **`2014-01-01` → 本地最新数据日**；签名里不再写死历史日期。跨工具比较时仍建议显式传 `start_date` / `end_date`，避免数据更新后窗口漂移。
- 取当前的默认区间：`GET /api/v1/data-health/summary` 返回 `min_start_date` / `default_start_date` / `default_end_date`。

### 基准配对口径（`benchmark="auto"`）

`auto`（等价于不传 / `null`）按当前评价口径的 `benchmark_policy.pairing` 解析：`hs300→hs300`、`zz500→zz500`、`csi500→zz500`、`csi1000→csi1000`、`sz50→sz50`；未配对的池回退 `hs300`。`sh000001`（上证指数）是 **reference_only** —— 只有显式指定才生效。完整口径见 `GET /api/v1/eval-profiles` 与 `list_universes` 返回的 `benchmark_policy`。

---

## 使用示例

### Agent 工作流

```
1. list_operators         → 了解可用算子
2. 构造因子表达式
3. validate_expression    → 确认语法正确
4. score_factor           → 快速评分（初筛专用：只有指标与评分，没有报告，score_only=true）
5. run_backtest           → 完整回测 + HTML 报告（准备保留/评审的单条因子）
6. diagnose_factor        → 诊断改进方向
7. run_anti_overfit       → 检查过拟合风险
8. run_rolling_validation → 样本外验证

批量研究（推荐）：
1. list_operators / validate_expression → 生成并预检候选
2. score_factor（可选，只对大批候选做初筛）→ 淘汰明显不成立的表达式
3. run_batch(plan_json=..., ledger_path=..., summary_path=...) → 一次跑完整候选批
   （保持 async_report 默认 true：候选批与最终批必须带报告，别设 async_report=false）
4. 读 items[] 的 error_code 决定下一步（validation 改表达式，data_unavailable 换窗口/池，
   retryable=true 才重投）；report_status=generating 的条目读任务详情取最终 report_url
```

### 常用因子表达式

```python
# 20日动量
rank(close / ts_mean(close, 20))

# 成交量异动
rank(volume / ts_mean(volume, 10))

# 波动率因子
ts_std(close / ts_shift(close, 1) - 1, 20)

# 反转因子
rank(-1 * ts_delta(close, 5) / ts_shift(close, 5))

# 量价背离
rank(ts_corr(close, volume, 10))

# ROE 动量（基本面）
rank(ts_delta(roe, 60))
```

---

## 股票池

`list_universes` 返回的即当前可选项（校验真源 `quantgpt/schemas.py:VALID_UNIVERSES`）：

| 名称 | 说明 | 成分来源 |
|------|------|----------|
| `small_scale` | 5 只蓝筹（快速测试，静态列表） | 内置 |
| `hs300` | 沪深300 | 星耀时点成分（按 `INDATE`/`OUTDATE` 取任意历史时点），失败回退 baostock |
| `sz50` | 上证50 | 同上 |
| `csi500` / `zz500` | 中证500（同一指数，两个合法别名） | 同上 |
| `csi1000` | 中证1000（派生：全A − HS300 − CSI500，取前 1000） | 派生 |
| `csi2000` | 中证2000（派生：全A − HS300 − CSI500 − CSI1000，取前 2000） | 派生 |

可用 `universe_date`（HTTP 面）固定某个历史时点的成分，用于子区间验证。

---

## 数据源（三源）

| 源 | 角色 | 说明 |
|----|------|------|
| **stockdb 镜像** | 本地权威源 | 日K 全历史 + 复权表（`raw` 不复权 + `q_*` 前复权，引擎默认读 `q_*`）；研究热路径只读 parquet，不联网 |
| **星耀（HTTP 服务）** | 基本面 / 成分 / 基准 + 60 分钟主源 | 基本面与 PIT 面板、指数成分、基准指数都由它取；60 分钟线只用于数据校验与新鲜度，**回测口径仍是日线**；日K 只用于与镜像对账 |
| **baostock** | 备用源 | 低配额，必须经 `baostock_guard` 限流；只在星耀/镜像不可用时兜底成分与行情 |

每日 **18:00（Asia/Shanghai）** 的 `data_sync` 编排依次跑：stockdb 上游（可选）→ 镜像增量 → 星耀 daily 收盘校验 → 星耀 60m 当日增量 → 对账快照 → PIT 基本面增量；状态写 `data/state/sync_status.json`，用 `GET /api/v1/data-health/sync-status` 读（`expected_schedule="18:00"`）。
`akshare` 属于已废弃的旧刷新链路（默认关闭），不是当前三源之一。

---

## HTTP 服务模式（可选）

启动 HTTP 服务后，MCP 自动挂载到两个端点：

```bash
bash restart.sh   # 启动 HTTP 服务（端口 8003）
```

| 端点 | 协议 | 说明 |
|------|------|------|
| `/mcp/` | streamable-http | 推荐（需 `Accept: application/json, text/event-stream`） |
| `/mcp-sse/` | SSE | 兼容旧客户端 |

`mcp_server.py` 中的 `allowed_hosts` 需包含带端口的 host：

```python
allowed_hosts=["localhost", "localhost:8003", "127.0.0.1", "127.0.0.1:8003"]
```

> stdio 模式（`.mcp.json` 配置）不依赖 HTTP 服务运行，是 Claude Code 的推荐方式。
