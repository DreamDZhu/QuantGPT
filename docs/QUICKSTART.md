# Quick Start — 跑通第一个因子回测

## Prerequisites

- Python 3.11 / 3.12（3.10 能装但依赖较新，3.14 太新）
- Node.js 20+（可选，只为构建前端看板）
- 行情数据：研究热路径读本地 **stockdb 镜像**（`QUANTGPT_MIRROR_DIR`，默认 `G:/ptrade/data/mirror`）；
  没有镜像时回退旧网络源（baostock，低配额），或直接返回 `error_code="data_unavailable"`
- 表达式模式**不需要任何 API Key**。`LLM_API_KEY`（自然语言入口）与 `WQ_BRAIN_*`（可选外部平台）都是可选项

## 1. Clone & Setup

```bash
git clone https://github.com/Miasyster/QuantGPT.git
cd QuantGPT
make setup
```

This creates a virtual environment, installs all dependencies, and generates `.env` from the template.

Windows（没有 make）：

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -e .
```

## 2. Start the Server

```bash
bash restart.sh                            # 或：
python -m quantgpt --transport http --port 8003
```

服务在 `http://localhost:8003`，同时提供 REST API、前端看板、`/mcp`（streamable-http）与 `/mcp-sse`。验证：

```bash
curl http://localhost:8003/api/v1/health
# {"status":"ok","active_tasks":0,"total_tasks":N}   ← 数值以本机为准

curl http://localhost:8003/api/v1/data-health/summary   # 数据覆盖 + 默认日期口径
```

## 3. Agent 模式（推荐）：MCP 18 工具

`.mcp.json`（stdio 最稳；`command` 必须用绝对路径，`cwd` 是项目根）：

```json
{
  "mcpServers": {
    "quantgpt": {
      "type": "stdio",
      "command": "/absolute/path/to/QuantGPT/.venv/bin/python",
      "args": ["-m", "quantgpt"],
      "cwd": "/absolute/path/to/QuantGPT"
    }
  }
}
```

连上后 Agent 看到 18 个工具：`list_operators`、`list_universes`、`validate_expression`、`run_backtest`、
`score_factor`、`run_batch`、`diagnose_factor`、`iterate_factor`、`evolve_factors`（多轮进化）、`run_anti_overfit`、`run_rolling_validation`、
`compute_factor_values`、`wq_brain_submit`、`wq_brain_batch_submit`、`wq_brain_submit_by_ids`、
`wq_brain_list_alphas`、`wq_brain_check_alphas`、`wq_brain_finalize_submissions`。
参数与返回字段见 [MCP_GUIDE.md](MCP_GUIDE.md)。

**研究记忆前置检查（当前手工）**：在开跑前读
`G:/ptrade/tools/QuantGPT/reports/knowledge/INDEX.md`，把相关 rules/findings/failures 写进 `00_environment.md` 的 `knowledge_loaded`；结束写回条目并更新索引，报告写 `knowledge_written`。当前 18 个工具里没有 `knowledge_search` / `knowledge_add`，不要调用不存在的工具；工具化计划见 `G:/ptrade/reports/计划_研究记忆与双模型评审_v1.md`。

然后交给 Agent：

```text
在沪深300上做一轮因子研究：先读 knowledge/INDEX.md 并记录 knowledge_loaded；
先用 score_factor 初筛候选，再用 run_batch 跑候选批（保持 async_report 默认），
最后给我 A/B 评级因子、报告链接，以及本轮 knowledge_written。
```

## 4. Expression 模式（不需要 LLM）

`POST /api/v1/auto_backtest` 的**必填字段是 `prompt`** —— 直接写表达式即可（配了 `LLM_API_KEY` 才支持写自然语言）：

```bash
curl -X POST http://localhost:8003/api/v1/auto_backtest \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "rank(close / ts_mean(close, 20))",
    "universe": "hs300",
    "start_date": "2021-01-01",
    "end_date": "2023-12-31"
  }'
# 202: {"task_id":"a1b2c3d4e5f6","status":"pending"}   ← task_id 是随机 12 位（示意）

curl http://localhost:8003/api/v1/tasks/a1b2c3d4e5f6
```

日期口径：`start_date` 默认 `2014-01-01`（研究下限，早于它直接 422），`end_date` 默认**本地最新数据日**；
`benchmark` 默认 `auto`（随股票池配对），不用自己挑基准指数。
也可以直接在 `http://localhost:8003` 的输入框里贴表达式。

## 5. 批量研究：`run_batch`（MCP）

批量研究的**集成入口是 MCP 的 `run_batch`**（逐条预检、逐条错误码、断点续跑、默认异步报告都在这里）。
`scripts/factor_miner.py` 是走 HTTP 面的等价工具库（`batch_evaluate(max_concurrent=10)`，两阶段并发 + 三波重试），适合脚本与 CI；它不是另一套口径，跑的仍是同一批接口。

```jsonc
// 第一步（可选）：大批候选先初筛，只要指标和评分，不出报告
score_factor(expression = "rank(ts_delta(close, 5) / ts_shift(close, 5))",
             universe = "hs300", start_date = "2021-01-01", end_date = "2023-12-31")
// → score / grade / backtest_summary / metrics，report_status="skipped"、score_only=true

// 第二步：候选批（保持 async_report 默认 true —— 报告在后台渲染成 report_url）
run_batch(
  plan_json = "[\"rank(pe)\", {\"expression\": \"rank(revenue)\", \"holding_period\": 10}]",
  universe = "hs300", start_date = "2021-01-01", end_date = "2023-12-31",
  ledger_path = "/abs/path/ledger.jsonl",   // 断点续跑：已 completed 的条目下次直接跳过
  summary_path = "/abs/path/summary.csv"
)
// → {ok, total, completed, failed, invalid, resumed,
//    items:[{status, score, grade, report_status, report_url, error, error_code, retryable}],
//    report_mode, ...}
```

只想要一条带报告的完整回测就用 `run_backtest`（同步渲染）。报告三态与错误码见 [MCP_GUIDE.md](MCP_GUIDE.md)。

## 6. Try More Expressions

本地可直接跑（行情列 + 基本面 + PIT 口径）：

```text
rank(close / ts_mean(close, 20))                        # 20 日动量
rank(volume / ts_mean(volume, 10))                      # 成交量异动
rank(-1 * ts_std(close / ts_shift(close, 1) - 1, 20))   # 低波动
rank(ts_corr(close, volume, 10))                        # 量价背离
rank(-1 * pe)                                           # 估值（需要基本面数据）
rank(roe_ttm) * rank(-1 * accruals)                     # 质量 × 盈利（PIT 口径）
```

只有走 WQ BRAIN 才能算的表达式（用了 `debt`、`enterprise_value` 等 WQ 专有字段，本地会报未知列）：

```text
-1 * rank(ts_av_diff(close, 10)) + rank(debt / enterprise_value)
-1 * rank(ts_decay_linear(returns * volume / adv20, 5))
```

跑之前先 `validate_expression`（`mode="local"` 校验本地可算性，`mode="wq"` 校验能否提交到 BRAIN）。

## 7. Optional: DeepSeek / WQ BRAIN

```bash
# 第二模型交叉评审（scripts/mcp_deepseek.py 读这里）
DEEPSEEK_API_KEY=«redacted:sk-…»

# WorldQuant BRAIN：一条可选的外部平台通路，不是本项目的必需件
WQ_BRAIN_EMAIL=«redacted:...»
WQ_BRAIN_PASSWORD=«redacted:...»
```

DeepSeek 只是**第二模型评审**的凭据，不会自动让 QuantGPT 变成双模型：还需要在 Hermes 注册 `deepseek` MCP（`scripts/mcp_deepseek.py`）。未注册时研究照常跑，但报告必须写 `single_model=true` / `cross_review.status=unavailable`，不得声称“双模型一致”。WQ BRAIN 未配置时相关工具返回错误信封（`details.reason="wq_not_configured"`），不影响本地研究。改完 `.env` 重启服务。

## What's Next

- [MCP_GUIDE.md](MCP_GUIDE.md) — 18 工具参数、`run_batch`、报告三态、错误码
- [API_DOC.md](API_DOC.md) — REST 面、PIT 目录、评价口径、数据健康与每日同步
- [FACTOR_MINING.md](FACTOR_MINING.md) — 六阶段自治研究循环与工具选择约束
- [ARCHITECTURE.md](ARCHITECTURE.md) — 系统结构
- `example_factor/` — 历史 WQ BRAIN 运行截图（历史结果，不构成当前账号资格或绩效承诺）
