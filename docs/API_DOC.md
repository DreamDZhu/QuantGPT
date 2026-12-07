# QuantGPT API 完整文档

> 版本: v1 | 基础路径: `/api/v1` | 认证: 当前版本**不启用认证**（所有端点按本地固定用户处理，无需 Token）
>
> 本文件与运行中的服务对齐：OpenAPI 在 `GET /openapi.json`，共 74 条路由。下面列出研究面最常用的端点；未列出的端点（wq-brain/*、factor-library/*、daily-summaries、admin）以 OpenAPI 为准。
> 文中 JSON 里的 UUID、时间戳、数值都是**示意**（用来说明字段结构），字段名与类型以 OpenAPI 和代码为准。

---

## 目录

1. [启动与配置](#启动与配置)
2. [认证](#认证)
3. [会话管理](#会话管理)
4. [回测](#回测)
5. [实时推送 (SSE)](#实时推送-sse)
6. [迭代优化](#迭代优化)
7. [报告](#报告)
8. [反馈](#反馈)
9. [评价口径档案 (EvalProfile)](#评价口径档案-evalprofile)
10. [PIT 基本面面板](#pit-基本面面板)
11. [数据健康与每日同步](#数据健康与每日同步)
12. [管理后台](#管理后台)
13. [MCP Tools](#mcp-tools)
14. [健康检查](#健康检查)
15. [错误码与错误信封](#错误码与错误信封)
16. [股票池与基准](#股票池与基准)
17. [因子表达式语法](#因子表达式语法)

---

## 启动与配置

### 启动命令

```bash
# HTTP 服务 (含前端 + /mcp、/mcp-sse 两个 MCP 入口)，默认端口 8003
bash restart.sh
python -m quantgpt --transport http --port 8003

# MCP 服务 (stdio，不依赖 HTTP 服务)
python -m quantgpt

# MCP 服务 (standalone streamable-http，MCP 挂在 /)
python -m quantgpt --transport streamable-http --port 8003

# 数据预热
python -m quantgpt --prefetch hs300 csi500
```

### 环境变量

只有「可选」是字面默认；「—」表示没有默认值、不配置就禁用该能力。

| 变量 | 必填 | 默认值 | 说明 |
|------|------|--------|------|
| `DATABASE_URL` | 否 | 空 ⇒ `sqlite+aiosqlite:///./quantgpt.db` | 留空即零配置 SQLite；生产可换 PostgreSQL |
| `QUANTGPT_MIRROR_DIR` | 否 | `G:/ptrade/data/mirror` | stockdb 镜像根目录（默认结束日就读这里的 `meta.json`） |
| `XINGYAO_BASE_URL` | 否 | — | 星耀服务地址（基本面 / 成分 / 基准 / 60 分钟主源） |
| `QUANTGPT_OFFLINE` | 否 | — | 置真则不联网取数，只读本地镜像与缓存 |
| `LLM_API_KEY` | 否 | —（可回退 `DEEPSEEK_API_KEY`） | LLM API Key；不设时自然语言入口不可用 |
| `LLM_BASE_URL` | 否 | 可回退 `DEEPSEEK_BASE_URL` | LLM API 地址 |
| `LLM_MODEL` | 否 | 可回退 `DEEPSEEK_MODEL` | 模型名称 |
| `WQ_BRAIN_EMAIL` / `WQ_BRAIN_PASSWORD` | 否 | — | WorldQuant BRAIN 账号（可选能力） |
| `QUANTGPT_CORS_ORIGINS` | 否 | `*` | CORS 允许源，逗号分隔 |
| `QUANTGPT_MAX_ACTIVE_TASKS` | 否 | `100` | 最大并发任务数 |
| `QUANTGPT_MAX_PROMPT_LEN` | 否 | `500` | prompt 最大长度 |
| `QUANTGPT_RATE_LIMIT` | 否 | `10` | 每分钟请求限制 |
| `QUANTGPT_TASK_TTL` | 否 | `3600` | 内存任务 TTL（秒） |
| `QUANTGPT_TASK_BACKEND` | 否 | — | `process` / `thread`（Windows 常用 `thread`） |
| `QUANTGPT_REPORT_TIMEOUT` | 否 | `120` | 报告渲染超时（秒） |
| `QUANTGPT_SSE_TIMEOUT` | 否 | `300` | SSE 超时（秒） |
| `QUANTGPT_FEEDBACK_WEBHOOK` / `QUANTGPT_FEEDBACK_WEBHOOK_SECRET` | 否 | 空 | 反馈推送的 Webhook 与签名密钥 |
| `QUANTGPT_SYNC_ENABLED` | 否 | 关 | 打开才注册每天 18:00 的三源同步任务 |

没有 `JWT_SECRET`、`QUANTGPT_ADMIN_PASSWORD` 这类变量：认证已整体关闭（见下节）。

---

## 认证

**当前版本不启用认证。** `quantgpt/auth.py` 是一个 stub：所有端点都按同一个本地固定用户处理，
`Authorization` 头会被忽略，`require_admin` 恒为真。OpenAPI 里也**没有** `/api/v1/auth/*` 路由
（`send-code` / `verify-code` / `refresh` / `me` 都已下线），历史文档里的登录流程不再适用。

`POST /api/v1/admin/login` 仍然存在，但只返回固定串 `{"token": "local-admin"}`；
`/api/v1/admin/api-keys` 的创建接口返回 `{"detail": "API keys not available — auth is disabled"}`。
下文所有示例都可以直接去掉 `Authorization` 头。

## 会话管理

会话用于组织一系列相关的回测任务。

### POST /api/v1/sessions

创建新会话。

**请求体:**

```json
{
  "name": "动量因子研究"
}
```

**响应 201:**

```json
{
  "id": "uuid",
  "name": "动量因子研究",
  "created_at": "2026-01-01T00:00:00"
}
```

---

### GET /api/v1/sessions

列出当前用户的所有会话 (按更新时间倒序)。

**响应 200:**

```json
{
  "sessions": [
    {
      "id": "uuid",
      "name": "动量因子研究",
      "created_at": "2026-01-01T00:00:00",
      "updated_at": "2026-01-02T00:00:00"
    }
  ]
}
```

---

### PATCH /api/v1/sessions/{session_id}

重命名会话。

**请求体:**

```json
{
  "name": "新名称"
}
```

**响应 200:**

```json
{
  "id": "uuid",
  "name": "新名称"
}
```

---

### DELETE /api/v1/sessions/{session_id}

删除会话 (级联删除关联任务)。

**响应 204:** 无内容

---

## 回测

### POST /api/v1/auto_backtest

提交回测任务。`prompt` 可以是自然语言描述，也可以直接是一条因子表达式。异步执行，立即返回 `task_id`。

**请求体（`AutoBacktestRequest`，`prompt` 是唯一必填字段）:**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `prompt` | string | 是 | — | 自然语言描述**或**因子表达式（空串 / 超长直接 422） |
| `universe` | string | 否 | `hs300` | `small_scale` / `hs300` / `sz50` / `csi500` / `zz500` / `csi1000` / `csi2000` |
| `start_date` | string | 否 | `2014-01-01` | 起始日期 YYYY-MM-DD；早于研究下限 `2014-01-01` 直接 422 |
| `end_date` | string | 否 | 本地最新数据日 | 结束日期 YYYY-MM-DD；读 stockdb 镜像 `meta.json` 得到，取不到才回退今天 |
| `n_groups` | int | 否 | `5` | 分组数量 (2~20) |
| `holding_period` | int | 否 | `5` | 持仓周期 (1~60 交易日) |
| `benchmark` | string \| null | 否 | `auto`（不传 / `null` 等价） | 基准：默认随股票池配对；显式值 `hs300` / `zz500` / `csi1000` / `sz50` / `sh000001` |
| `universe_date` | string \| null | 否 | = `start_date` | 固定某个历史时点的成分，用于子区间验证 |
| `rebalance_anchor` | string \| null | 否 | 数据起始日 | 换仓网格锚定日，用于跨期对齐换仓时间 |
| `neutralize_industry` / `neutralize_cap` | bool | 否 | `true` | 行业 / 市值中性化 |
| `lang` | string | 否 | `zh` | 完整报告语言：`zh` / `en`（其它值 422） |
| `session_id` | string | 否 | null | 关联会话 ID |

日期口径只有一处真源（`quantgpt/schemas.py`）：**下限 `2014-01-01`，没有年数上限**；超过 10 年只返回性能提示，不阻止提交。想确认当前默认区间：`GET /api/v1/data-health/summary`。

**请求示例:**

```bash
curl -X POST http://localhost:8003/api/v1/auto_backtest \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "rank(close / ts_mean(close, 20))",
    "universe": "hs300",
    "start_date": "2021-01-01",
    "end_date": "2023-12-31"
  }'
```

（`prompt` 写成自然语言同样合法，前提是配置了 `LLM_API_KEY`；没有 LLM 时请直接写表达式。）

**响应 202:**

```json
{
  "task_id": "a1b2c3d4e5f6",
  "status": "pending"
}
```

**错误:** 429（频率限制）, 422（参数/日期/表达式非法——表达式看起来是因子但解析失败也在这里返回原文与原因）, 503（并发任务已满或内存准入不足，带 `Retry-After`）

---

### GET /api/v1/tasks

分页查询当前用户的任务列表。

**查询参数:**

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `page` | 1 | 页码 |
| `page_size` | 20 | 每页数量 (1~100) |
| `session_id` | — | 按会话过滤 |
| `task_type` | — | `backtest` / `iteration` / `composite` |
| `status` | — | `completed` / `failed` / `pending` |
| `grade`（旧名 `rating`） | — | 按评级过滤：`A` / `B` / `C` / `D` |
| `min_ls_sharpe` / `max_ls_sharpe` | — | 多空夏普区间 |
| `min_ls_annual` / `max_ls_annual` | — | 多空年化（小数，0.1 = 10%） |
| `min_ic` / `max_ic` / `min_ic_ir` / `max_ic_ir` | — | IC / ICIR 区间 |
| `max_turnover` / `max_drawdown` | — | 换手率 / 回撤幅度上限（小数，0.5 = 50%） |
| `min_score` | — | 综合评分下限（0-100） |

另有 `GET /api/v1/tasks/stats` 返回 `{total, completed, failed, running, success_rate, rating_distribution}`。

**响应 200:**

```json
{
  "tasks": [
    {
      "task_id": "a1b2c3d4e5f6",
      "status": "completed",
      "params": { "...": "..." },
      "expression": "rank(close/ts_mean(close, 20))",
      "result": { "...": "..." }
    }
  ],
  "page": 1,
  "page_size": 20
}
```

---

### GET /api/v1/tasks/{task_id}

查询单个任务状态和结果。

**任务状态流转:**

```
pending → generating_expression → validating → fetching_data → fetching_fundamentals
  → backtesting → analyzing → generating_report → completed / failed / cancelled
```

`generating_report` 之后报告可能仍在后台渲染：那时 `status=completed` 而 `result.report_status="generating"`，
最终状态读 `GET /api/v1/tasks/{task_id}`（会变成 `ready`，或渲染失败变 `failed`）。

迭代任务:

```
pending → iterating → iteration_completed / failed
```

**完成响应（`result` 的字段与 MCP 工具同源；下面是节选）:**

```json
{
  "task_id": "a1b2c3d4e5f6",
  "status": "completed",
  "expression": "rank(close/ts_mean(close, 20))",
  "result": {
    "report_url": "/api/v1/reports/backtest_report_20260321_a1b2c3d4e5f6.html",
    "report_status": "ready",
    "report_error": null,
    "metrics": {
      "total_return": 0.156,
      "cagr": 0.052,
      "sharpe": 0.48,
      "sortino": 0.63,
      "max_drawdown": -0.182,
      "volatility": 0.185,
      "win_rate": 0.524,
      "profit_factor": 1.12
    },
    "backtest_summary": {
      "long_short_sharpe": 0.35,
      "long_short_annual": 0.043,
      "top_group_sharpe": 0.48,
      "strategy_sharpe": 0.48,
      "monotonicity_score": 0.8,
      "spread": 0.00082,
      "ic_mean": 0.032,
      "rank_ic_mean": 0.038,
      "ic_ir": 0.45,
      "ic_win_rate": 0.56,
      "turnover": 0.42,
      "cost_adjusted": true,
      "cost_rate": 0.003,
      "total_cost_drag": 0.0156,
      "group_returns": {
        "0": { "group": "G1", "mean_return": 0.00021, "annual_return": 0.054, "sharpe": 0.35, "max_drawdown": -0.15 },
        "4": { "group": "G5", "mean_return": 0.00102, "annual_return": 0.293, "sharpe": 0.85, "max_drawdown": -0.12 }
      }
    },
    "anti_overfit": {
      "score": 75.0,
      "recommendation": "谨慎",
      "passed_count": 3,
      "total_count": 4,
      "tests": [
        { "name": "IC稳定性", "passed": true, "details": { "ic_mean": 0.032, "positive_rate": 0.58 } },
        { "name": "子样本压力", "passed": true, "details": { "consistency": 0.8 } },
        { "name": "安慰剂检验", "passed": true, "details": { "perm_pass": true, "decay_ok": true } },
        { "name": "半衰期估计", "passed": false, "details": { "half_life_days": 3.2 } }
      ]
    },
    "stock_factor_data": {
      "rebalance_date": "2025-12-15",
      "flipped": false,
      "total_stock_count": 300,
      "stocks": [
        { "stock_code": "sh.600519", "factor_value": 1.05, "factor_rank": 0.98, "group": 4, "group_label": "G5", "period_return": 0.12 }
      ]
    },
    "params": {
      "expression": "rank(close/ts_mean(close, 20))",
      "expression_original": "rank(close/ts_mean(close, 20))",
      "expression_rewritten": false,
      "universe": "hs300",
      "universe_date": "2021-01-01",
      "rebalance_anchor": null,
      "start_date": "2021-01-01",
      "end_date": "2023-12-31",
      "n_groups": 5,
      "holding_period": 5,
      "benchmark": "hs300",
      "benchmark_source": "paired",
      "lang": "zh",
      "stock_count": 300,
      "eval_profile": { "fingerprint": "<12 位口径指纹>", "payload": { "...": "提交时冻结的口径快照" } },
      "fundamentals_plan": { "...": "取源三分组：本地派生 / 本地 PIT / 仍需备用源" }
    },
    "llm": {
      "prompt": "rank(close/ts_mean(close, 20))",
      "generated_expression": "rank(close/ts_mean(close, 20))",
      "rewritten": false
    }
  }
}
```

**报告三态与 `score_only`：** 报告状态是三态语义 —— **同步**（`ready`，返回即落盘）、**异步**（先 `generating`，渲染完成后在任务详情里变 `ready`）、**明确跳过**（`skipped`，没有 `report_url`）；渲染失败只把 `report_status` 改成 `failed` 并写 `report_error`，任务仍是 `completed`、指标不丢。
HTTP 回测任务与 MCP `run_backtest`、`run_batch(include_report=true)` 走同步/异步；`run_batch(async_report=false)` 与 `score_factor` 恒 `skipped`。
`score_only` 只由 MCP `score_factor` 写成 `true`（研究总览据此打「仅评分」徽标），`run_backtest` / `run_batch` 写 `false`，HTTP 面不写这个字段。

**失败响应:**

```json
{
  "task_id": "a1b2c3d4e5f6",
  "status": "failed",
  "error": "因子表达式无效: Unknown column"
}
```

---

## 实时推送 (SSE)

### GET /api/v1/tasks/{task_id}/stream

Server-Sent Events 实时推送任务状态变化（状态、`candidates_done`、`report_status` 变化都会推）。

**认证:** 无。当前版本不校验 token，`?token=...` 传了也会被忽略（`POST /api/v1/tasks/{task_id}/sse-ticket` 保留在路由里，但只返回 `{"ticket": "noop"}`）。

**事件类型:**

| 事件 | 说明 |
|------|------|
| `update` | 任务状态变化,data 为完整任务 JSON |
| `done` | 任务终态 (completed/failed/iteration_completed) |
| `error` | 错误 (任务不存在/超时) |

**示例:**

```javascript
const es = new EventSource(`/api/v1/tasks/${taskId}/stream`);
es.addEventListener("update", (e) => {
  const task = JSON.parse(e.data);
  console.log(task.status, task.result?.report_status);
});
es.addEventListener("done", (e) => {
  es.close();
});
```

**超时:** 默认 300 秒,可通过 `QUANTGPT_SSE_TIMEOUT` 配置。并发 SSE 超限返回 503。
注意：SSE 只覆盖内存里的活跃任务；重启服务后请改用 `GET /api/v1/tasks/{task_id}`。

---

## 迭代优化

### POST /api/v1/tasks/{task_id}/iterate

基于已完成的回测任务,AI 自动生成多个改进候选因子。

**请求体:**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `n_candidates` | int | 否 | `5` | 候选数量 (1~10) |
| `run_rolling_validation` | bool | 否 | `false` | 是否运行滚动验证 |
| `direction` | string \| null | 否 | null | 迭代方向提示，如「加入量价信息」「增加低波暴露」 |

**响应 202:**

```json
{
  "task_id": "iter_b2c3d4e5f6",
  "status": "pending"
}
```

**迭代完成后查询 (GET /tasks/{iter_task_id}):**

```json
{
  "task_id": "iter_b2c3d4e5f6",
  "status": "iteration_completed",
  "task_type": "iteration",
  "parent_task_id": "a1b2c3d4e5f6",
  "candidates_done": 5,
  "candidates_total": 5,
  "candidates": [
    {
      "expression": "rank(ts_corr(close, volume, 20)) * rank(ts_delta(close, 10)/close)",
      "status": "success",
      "score": 62.3,
      "grade": "B",
      "component_scores": { "sharpe": 55.0, "monotonicity": 80.0, "..." : "..." },
      "backtest_summary": { "...": "..." },
      "anti_overfit": { "score": 50.0, "mode": "fast", "...": "..." },
      "report_metrics": { "...": "..." },
      "report_url": "/api/v1/reports/backtest_report_xxx.html"
    },
    {
      "expression": "bad_expression",
      "status": "failed",
      "error": "表达式验证失败: Unknown column"
    }
  ],
  "result": {
    "parent_task_id": "a1b2c3d4e5f6",
    "parent_expression": "rank(close/ts_mean(close, 20))",
    "parent_score": 35.9,
    "parent_grade": "D",
    "candidates": [ "..." ]
  }
}
```

**SSE 支持:** 通过 `/tasks/{iter_task_id}/stream` 实时获取迭代进度,`candidates_done` 字段逐步递增。

---

### POST /api/v1/tasks/{task_id}/select_candidate

选择一个迭代候选因子。

**请求体:**

```json
{
  "candidate_index": 0
}
```

**响应 200:**

```json
{
  "task_id": "iter_b2c3d4e5f6",
  "selected_index": 0,
  "expression": "rank(ts_corr(close, volume, 20)) * rank(ts_delta(close, 10)/close)",
  "score": 62.3,
  "grade": "B",
  "report_url": "/api/v1/reports/backtest_report_xxx.html",
  "report_metrics": { "...": "..." },
  "backtest_summary": { "...": "..." }
}
```

---

## 报告

### GET /api/v1/reports/{filename}

下载 HTML 报告 (QuantStats 格式)。文件名受 `backtest_report_\w+\.html` 约束；当前版本无认证，可直接取。

```bash
curl http://localhost:8003/api/v1/reports/backtest_report_20260321_a1b2c3d4e5f6.html -o report.html
```

**响应:** HTML 文件 (Content-Type: text/html)

报告落盘在 `QUANTGPT_REPORTS_DIR/<user_id>/`，`result.report_url` 就是由文件名映射出来的地址（MCP 返回的 `report_path` 与它是同一个文件）。

---

## 反馈

### POST /api/v1/feedback

提交问题反馈,支持截图。

**请求体:**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `description` | string | 是 | 问题描述 (1~2000字) |
| `screenshot` | string | 否 | 截图 base64 (data:image/png;base64,...) 最大 5MB |
| `task_id` | string | 否 | 关联任务 ID |
| `page_url` | string | 否 | 当前页面 URL |
| `user_agent` | string | 否 | 浏览器 UA |

**响应 201:**

```json
{
  "id": "abc123def456",
  "status": "received",
  "webhook_sent": true
}
```

---

### GET /api/v1/feedback-screenshots/{feedback_id}

获取反馈截图 (PNG)。ID 不可猜测,无需认证。

---

## 评价口径档案 (EvalProfile)

「评分怎么算」是一份可版本化的配置档案：权重、锚点、评级分带、反过拟合阈值、报告指标口径、回撤口径、基准配对、去重口径。真源 `quantgpt/eval_profile.py`，存储与接口在 `quantgpt/routes/eval_profiles.py`。

**指纹：** `fingerprint` = 规范化 JSON 的 **sha256 前 12 位** —— 同一份口径永远同一指纹，改任何一个数值就换指纹。任务在提交时冻结口径快照（写进 `params.eval_profile = {fingerprint, payload}`），**历史任务不追溯**。

| 端点 | 说明 |
|------|------|
| `GET /api/v1/eval-profiles` | 列表：`{profiles:[{id, name, payload, fingerprint, is_default, is_builtin_default, created_at, updated_at}], total, active_id, active_fingerprint, builtin_default_fingerprint}` |
| `POST /api/v1/eval-profiles` | 新建（201）。请求体 `{name, payload}`；payload 非法 → 422（中英双语错误） |
| `GET /api/v1/eval-profiles/{profile_id}` | 单条详情 |
| `PUT /api/v1/eval-profiles/{profile_id}` | 修改 `{name?, payload?}`（改 payload 会得到新指纹） |
| `DELETE /api/v1/eval-profiles/{profile_id}` | 删除（204） |
| `POST /api/v1/eval-profiles/{profile_id}/activate` | 设为默认口径（互斥：同时只有一份 `is_default`） |
| `POST /api/v1/eval-profiles/preview` | 用另一套口径重算某任务的评分（**不重跑回测**）：`{task_id, profile_id?}` |
| `POST /api/v1/eval-profiles/{profile_id}/preview` | 同一件事，profile 写在路径里 |

`payload` 的组成（数值以 `GET /api/v1/eval-profiles` 返回的内置默认档案为准，这里只给结构）：

```jsonc
{
  "scoring":        { "weights": {ic_mean, ic_ir, stability, anti_overfit, group_backtest},
                     "anchors": {ic_mean, ic_ir, ls_consistency, ls_group, ic_win_rate_excess},
                     "grade_bands": {A, B, C},
                     "negative_nav_cap": {enabled, cap_score, demote_to} },
  "anti_overfit":   { "ic_positive_rate_min": 0.55, "ic_abs_min": 0.02,
                     "forbid_yearly_reversal": true, "recommend_bands": [80, 60, 40] },
  "report_metrics": { "risk_free": 0.03, "periods_per_year": 252 },
  "drawdown_policy":{ "display": ["top_group_abs"], "gate": [],
                     "optional_gates": ["ls_max_drawdown", "excess_max_drawdown"] },
  "benchmark_policy":{"pairing": {"hs300":"hs300","zz500":"zz500","csi500":"zz500","csi1000":"csi1000","sz50":"sz50"},
                     "reference_only": ["sh000001"], "fallback_when_unpaired": "hs300"},
  "dedupe_policy":  { "correlation_threshold": 0.85, "keep": "long_direction_ls_positive" },
  "library_gate":   { "max_corr_with_library": null }
}
```

---

## PIT 基本面面板

时点（Point-in-Time）基本面面板：按 `ANN_DATE + 1 交易日` 生效，源表缺字段就是 **NaN**（不补 0、不补均值）。真源 `quantgpt/pit_catalog.py` / `quantgpt/pit_fundamentals.py`。

| 端点 | 说明 |
|------|------|
| `GET /api/v1/pit/status` | 面板状态：`{available, rows, codes, indicators: 32, window: [起始, 最新], last_ann_date, future_violations, schema_version, coverage_rule, build_mode, last_build_at, degradation_note, cache}` |
| `GET /api/v1/pit/catalog?category=` | 指标目录（见下），可按 `category` 过滤 |

**目录口径（`/pit/catalog` 的 `totals`）：** `categories = 4`、`indicators = 36`、其中 `pit = 32`、`daily_derived = 4`。

| 类别 | 名称 | PIT 指标数 |
|------|------|-----------|
| `profitability` | 盈利 | 9（`roe_ttm`, `dupont_roe`, `net_margin`, `gross_margin`, `operating_margin`, `eps_ttm`, `net_profit_ttm`, `revenue_ttm`, `roa_ttm`） |
| `growth` | 成长 | 4（`net_profit_yoy`, `revenue_yoy`, `yoy_asset`, `yoy_equity`） |
| `quality` | 质量 | 16（`accruals`, `current_ratio`, `quick_ratio`, `debt_ratio`, `equity_multiplier`, `dupont_asset_turn`, `asset_turnover_ttm`, `inventory_turnover_ttm`, `receivables_turnover_ttm`, `ocf_to_netprofit`, `dividend_payout`, `dps_ttm`, `non_recurring_ratio`, `rd_ratio`, `assets`, `equity`） |
| `valuation` | 估值 | 7（`bps`, `nav`, `total_share`, `pe`, `pb`, `ps`, `dividend_yield` 的 PIT 口径） |

另有 **4 个日频派生字段**（`valuation_daily.fields = pe / pb / ps / dividend_yield`）：由 `fundamental_data.py::derive_valuation_fields` 在合并层「只算不取数」，用镜像的**不复权**收盘价做分母 —— 它们不进 PIT 请求、不进 PIT missing，也没有逐期覆盖率。

**缺失与覆盖语义：** 源字段缺失 ⇒ NaN；某报告期覆盖率 < 60% ⇒ meta 标记 `usable=false`（lenient 模式仍保留 NaN，strict 模式剔期）；覆盖率分母排除金融行业（结构性缺失单列）。表达式里能请求的基本面字段共 **48 个**（既有 27 个 + PIT 32 个，去重后 48），校验真源 `fundamental_data.ALL_REQUESTABLE_FUNDAMENTAL_NAMES`。

---

## 数据健康与每日同步

| 端点 | 说明 |
|------|------|
| `GET /api/v1/data-health/summary` | 镜像覆盖概览 + **回测默认日期口径**：`{min_start_date: "2014-01-01", default_start_date: "2014-01-01", default_end_date: "<本地最新数据日>", files, total_rows, codes_in_snapshot, codes_in_mirror, missing_count, latest_date, ...}` |
| `GET /api/v1/data-health/sources` | 三源清单与明细（stockdb 镜像 / 星耀 / baostock 备用：行数、最新日、复权列、可用性） |
| `GET /api/v1/data-health/sync-status` | 每日 **18:00** 编排的执行状态：`{expected_schedule: "18:00", sync_status: {ran_at, started_at, duration_seconds, steps: {stockdb_updater, mirror, xingyao_daily, xingyao_60m, ...}}}` |
| `GET /api/v1/data-health/anomalies` | 真异常明细（停牌占位行单列，不计入真异常） |
| `GET /api/v1/data-health/compare` | 星耀日K vs stockdb 镜像抽样对账（旧 `/diff` 是它的别名） |
| `POST /api/v1/data-health/audit` | 重新运行全量审计 |
| `GET /api/v1/admin/scheduled-jobs` / `POST /api/v1/admin/scheduled-jobs/{job_id}/run` | 查看 / 手动触发排程任务（`data_sync`、`daily_summary`、`weekly_report`） |

---

## 管理后台

所有管理接口路径前缀: `/api/v1/admin`

### POST /api/v1/admin/login

管理员登录。

**请求体:**

```json
{
  "password": "admin_password"
}
```

**响应 200:**

```json
{
  "token": "admin_jwt_token"
}
```

---

### GET /api/v1/admin/overview

获取系统总览数据。

**响应 200:**

```json
{
  "total_users": 13,
  "total_tasks": 106,
  "success_rate": 0.81,
  "total_feedbacks": 5,
  "unresolved_feedbacks": 2,
  "status_distribution": { "completed": 72, "failed": 17, "iteration_completed": 17 },
  "daily_tasks_7d": [
    { "date": "2026-03-15", "count": 8 }
  ],
  "user_trend_30d": [
    { "date": "2026-03-01", "count": 2 }
  ]
}
```

---

### GET /api/v1/admin/users

用户列表 (分页)。

**查询参数:** `page`, `page_size`

---

### GET /api/v1/admin/tasks

任务列表 (分页,可按状态/用户过滤)。

**查询参数:** `page`, `page_size`, `status`, `user_id`

---

### GET /api/v1/admin/feedbacks

反馈列表 (分页)。

**查询参数:** `page`, `page_size`

---

### PATCH /api/v1/admin/feedbacks/{feedback_id}/resolve

标记反馈为已解决。

**响应 200:**

```json
{
  "id": "feedback_id",
  "resolved": true,
  "resolved_at": "2026-03-21T12:00:00"
}
```

---

## MCP Tools

QuantGPT 提供 MCP (Model Context Protocol) 服务，`quantgpt/mcp_server.py` 注册 **18 个工具**。完整参数、返回字段、错误语义、批次与多轮进化用法见 [MCP_GUIDE.md](MCP_GUIDE.md)。

> **研究记忆/评审当前不在 18 工具内**：`knowledge_search` / `knowledge_add` 是计划中的工具（目标 20 个），尚未实现；`ask_deepseek` 是独立 MCP 服务。当前知识库靠手工读写，研究报告必须写 `knowledge_loaded` / `knowledge_written`；未配置 DeepSeek 时只能标 `single_model`。设计与验收见 `G:/ptrade/reports/计划_研究记忆与双模型评审_v1.md`。

| 工具 | 说明 |
|------|------|
| `list_operators` | 返回全部因子表达式算子及用法 |
| `list_universes` | 返回可用股票池、基准与基准配对口径 |
| `validate_expression` | 验证表达式语法（`mode="local"` / `"wq"`），返回 OK 或错误 |
| `run_backtest` | 执行回测 + 同步渲染报告，返回指标 / 评分 / 反过拟合 / `report_url`（`score_only=false`） |
| `score_factor` | 初筛评分 (0-100, A/B/C/D) + `backtest_summary` / `metrics`，**不渲染报告**（`report_status="skipped"`、`score_only=true`） |
| `run_batch` | 批量研究入口：逐条预检、逐条错误、瞬态重试、默认 `async_report=true` |
| `diagnose_factor` | 诊断因子失败模式，返回突变策略与定向提示词 |
| `iterate_factor` | 对已完成任务跑一次自适应迭代（1–10 个候选，返回 `strategy_used`/评分/报告与 `trajectory_summary`） |
| `evolve_factors` | 一次调用跑完多轮进化：`rounds`（1–3）×`candidates_per_round`（1–5）、`max_backtests`（1–20）硬预算、`target_score` 达到即停；返回 `rounds_completed`/`stop_reason`/`final_best`/`lineage`（谱系文件 `reports/evolution/<evolution_id>/lineage.jsonl`） |
| `run_anti_overfit` | 独立反过拟合检测（4 项测试） |
| `run_rolling_validation` | Walk-Forward 滚动验证 |
| `compute_factor_values` | 计算因子截面值（窗口 ≤ 750 天） |
| `wq_brain_submit` | 提交因子到 WorldQuant BRAIN 模拟（可选） |
| `wq_brain_batch_submit` | 参数网格批量模拟（≤ 36 组合） |
| `wq_brain_submit_by_ids` | 按 alpha_id 提交（≤ 50） |
| `wq_brain_list_alphas` | 列出平台 alpha（可按 fitness / 状态过滤） |
| `wq_brain_check_alphas` | 批量查询 alpha 状态（≤ 50） |
| `wq_brain_finalize_submissions` | 查询已提交 alpha 的最终 SC 结果（≤ 100） |

MCP 入口：stdio（`python -m quantgpt`）、HTTP 服务上的 `/mcp`（streamable-http）与 `/mcp-sse`。

### 配置 (.mcp.json)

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

---

## 健康检查

### GET /api/v1/health

无需认证。

**响应 200:**

```json
{
  "status": "ok",
  "active_tasks": 2,
  "total_tasks": 106
}
```

---

## 错误码与错误信封

### HTTP 面

| HTTP 状态码 | 说明 |
|------------|------|
| 400 | 参数错误（如「任务已结束，无法取消」） |
| 403 | 无权操作该资源 |
| 404 | 资源不存在 |
| 422 | 请求体验证失败（Pydantic 校验：日期格式、`start < 2014-01-01`、`start ≥ end`、未知股票池/基准、非法 `lang`、表达式解析失败等） |
| 429 | 频率限制（默认每分钟 10 次） |
| 503 | 服务繁忙：并发任务已满、SSE 连接超限、内存准入不足（带 `Retry-After`） |

**HTTP 错误响应格式:**

```json
{ "detail": "因子研究最早 2014-01-01（开始日期 2013-01-01 早于该日，无可用数据）" }
```

422 的验证错误由 FastAPI 给出：`{"detail": [{"loc": [...], "msg": "...", "type": "value_error"}]}`。
带业务分档的错误（`error_taxonomy.BusinessError`）统一由处理器输出，500+ 档附带 `Retry-After`。

### MCP 面（统一错误信封）

所有 MCP 工具（除 `validate_expression` 的 `OK/ERROR` 文本协议）失败时返回同一组字段：

```json
{"error": "<原文案>", "error_code": "validation|data_unavailable|memory|worker_crash|timeout|internal",
 "retryable": false, "stage": "run_backtest", "details": {"exception_type": "ValueError"}}
```

只有 `memory` / `worker_crash` / `timeout` 是可重试的瞬态失败（`retryable=true`）；
`validation` 与 `data_unavailable` 是确定性失败 —— 改表达式、换股票池或换日期窗口才有用，重试只是白烧一次进程池。
`run_batch` 即使整批没开始也返回同一副批外壳（计数为 0、`items` 为空），调用方只需处理一种形状。真源 `quantgpt/mcp_errors.py`。

---

## 股票池与基准

### 股票池（`schemas.py:VALID_UNIVERSES`）

| 名称 | 说明 |
|------|------|
| `small_scale` | 5 只蓝筹（内置静态列表，快速测试） |
| `hs300` | 沪深300 成分股（星耀时点成分，可配 `universe_date`） |
| `sz50` | 上证50 成分股 |
| `csi500` / `zz500` | 中证500 成分股（两个合法别名） |
| `csi1000` | 中证1000（派生：全A − HS300 − CSI500，取前 1000） |
| `csi2000` | 中证2000（派生：全A − HS300 − CSI500 − CSI1000，取前 2000） |

回测默认使用**月度点时成分滚动**：每月取 `INDATE`/`OUTDATE` 有效成分，取并集后拉取行情；`in_universe=False` 的行只保留因子历史，不进入当日分组/IC/收益。显式传 `universe_date` 时保留旧的固定时点行为。

### 基准（`schemas.py:VALID_BENCHMARKS` + `auto`）

| 名称 | 说明 |
|------|------|
| `auto`（默认；不传 / `null` 等价） | 随股票池配对解析：`hs300→hs300`、`zz500→zz500`、`csi500→zz500`、`csi1000→csi1000`、`sz50→sz50`；未配对的池回退 `hs300` |
| `hs300` | 沪深300 指数 |
| `zz500` | 中证500 指数 |
| `csi1000` | 中证1000 指数 |
| `sz50` | 上证50 指数 |
| `sh000001` | 上证指数 —— **reference_only**，只有显式指定才生效 |

基准在任务提交时解析一次，解析结果与来源（`explicit` / `paired` / `fallback`）写进 `params.benchmark` / `params.benchmark_source`，落库、结果页与重跑看到的都是同一个基准。配对口径本身是 EvalProfile 的一部分（`benchmark_policy`）。

---

## 因子表达式语法

真源 `quantgpt/expression_parser.py`。规模（按解析器的分派表实测）：**76 个算子名 = 本地分派 46 个 + 仅 WQ 远程 30 个**。本地那 46 个里 45 个真正本地可算，`indneutralize` 只过语法、本地计算直接报错；`pow` 是 `power` 的别名，不单独计数。另有 **14 个 Alpha101 兼容别名**。

**截面函数:** `rank(expr)`, `zscore(expr)`, `scale(expr)`, `group_rank(expr, group)`, `group_zscore(expr, group)`

**一元数学:** `abs`, `sign`, `log`, `sqrt`, `tanh`, `sigmoid`, `exp`

**时序:** `ts_mean`, `ts_std`, `ts_max`, `ts_min`, `ts_sum`, `ts_shift`, `ts_delta`, `ts_rank`, `ts_argmax`, `ts_argmin`, `ts_av_diff`, `ts_zscore`, `decay_linear`, `product`

**双列时序:** `ts_corr(col1,col2,N)`, `ts_cov(col1,col2,N)`

**技术指标:** `ema`, `sma`, `wma`, `rsi`, `macd`, `obv`, `atr`, `boll_upper`, `boll_lower`, `boll_mid`

**二元 / 幂:** `power(base,exp)`（别名 `pow`）, `sign_power`, `max(a,b)`, `min(a,b)`

**条件:** `where(cond,true,false)`, `trade_when(cond,alpha,hold)`, `clip(expr,lo,hi)`

**中性化:** `indneutralize(expr, industry)` —— 仅在 `mode="wq"` 下可解析，本地模式抛错（需要行业分类数据）

**仅 WQ 模式（本地不可计算，30 个）:** `vector_neut`, `group_neutralize`, `group_mean`, `group_vector_neut`, `ts_regression`, `ts_decay_exp_window`, `ts_ir`, `ts_skewness`, `ts_kurtosis`, `ts_backfill`, `normalize`, `quantile`, `pasteurize`, `bucket`, `humpdecay`, `days_from_last_change`, `last_diff_value`, `vec_avg`, `vec_sum`, `vec_max`, `vec_min`, `vec_count`, `vec_range`, `vec_stddev`, `vec_skewness`, `vec_kurtosis`, `vec_ir`, `vec_norm`, `vec_percentage`, `vec_choose`

**算术:** `+`, `-`, `*`, `/`, `^`  **比较:** `>`, `<`, `>=`, `<=`, `==`, `!=`  **逻辑:** `and`, `or`, `&`, `|`  **三元:** `(cond ? a : b)`

**可用行情列（9 列）:** `open`, `high`, `low`, `close`, `volume`, `amount`, `pct_change`, `market_cap`, `shares`

**特殊变量:** `vwap`, `returns`, `cap`, `day`, `weekday`, `month`, `adv{N}`（如 `adv20`）

**基本面字段（48 个可请求）:** 既有基本面口径 27 个（`roe`、`np_margin`、`gp_margin`、`net_profit`、`eps_ttm`、`revenue`、`total_share`、`float_share`、`yoy_ni`、`yoy_pni`、`yoy_equity`、`yoy_asset`、`current_ratio`、`debt_ratio`、`equity_multiplier`、`asset_turnover`、`inv_turnover`、`dupont_roe`、`dupont_asset_turn`、`cfo_to_np`、`pe`、`pb`、`ps` 等）∪ PIT 面板 32 个（见 [PIT 基本面面板](#pit-基本面面板)），去重后 48。真源 `fundamental_data.ALL_REQUESTABLE_FUNDAMENTAL_NAMES`。

**别名（14 个）:** `delta`=ts_delta, `delay`=ts_shift, `ts_delay`=ts_shift, `correlation`=ts_corr, `covariance`=ts_cov, `ts_covariance`=ts_cov, `stddev`=ts_std, `ts_std_dev`=ts_std, `av_diff`=ts_av_diff, `ts_decay_linear`=decay_linear, `ts_product`=product, `ts_arg_max`=ts_argmax, `ts_arg_min`=ts_argmin, `IndNeutralize`=indneutralize

**解析器硬限制:** 窗口 `N ≤ 500`、递归深度 ≤ 100、表达式长度 ≤ 1000；`rank()` 按 `trade_date` 分组（截面），时序函数按 `stock_code` 分组（时序）。

### 示例

```
动量:     rank(close/ts_mean(close, 20))
反转:     rank(-1 * ts_delta(close, 5) / ts_shift(close, 5))
波动率:   rank(-1 * ts_std(returns, 20))
量价相关: rank(ts_corr(close, volume, 10))
复合:     sign_power(rank(volume/adv20), 2) * rank((close-vwap)/close)
基本面:   rank(roe_ttm) * rank(-1 * accruals)     # PIT 口径
```

---

## 典型调用流程

```
1. GET  /api/v1/data-health/summary        → 确认数据覆盖与默认日期口径
2. GET  /api/v1/eval-profiles              → 看当前生效的评价口径（fingerprint）
3. POST /api/v1/sessions                   → 创建会话（可选）
4. POST /api/v1/auto_backtest              → 提交回测（prompt 必填）
5. GET  /api/v1/tasks/{id}/stream          → SSE 监听进度
6. GET  /api/v1/tasks/{id}                 → 获取完整结果
7. GET  /api/v1/reports/{filename}         → 下载报告
8. POST /api/v1/tasks/{id}/iterate         → AI 迭代优化
9. POST /api/v1/tasks/{id}/select_candidate → 选择候选
```

批量研究请走 MCP `run_batch`（见 [MCP_GUIDE.md](MCP_GUIDE.md)），HTTP 面一次只提交一个任务。
