# Factor Mining Methodology

AI-driven autonomous factor research loop: read notes → design factors → backtest → analyze → update knowledge base → iterate.

---

## Overview

QuantGPT includes a systematic factor mining framework that combines LLM-based factor design with rigorous statistical validation. The process is structured into 6 phases, with built-in research discipline and cross-review mechanisms.

> **实现状态（2026-12-07）**：本文描述目标流程。当前 18 个 MCP 工具中**没有** `knowledge_search` / `knowledge_add`，也**没有**评审工具；知识库与双模型评审目前是**流程约定**。工具上线前，Agent 必须手工读写 canonical 知识库并留证；`deepseek` MCP 未配置时，只能写“单模型 + 统计否证”，不得声称双模型。工具化设计见 `G:/ptrade/reports/计划_研究记忆与双模型评审_v1.md`。

**Batch research has one integrated surface: the MCP tool `run_batch`** (see [Tool Selection](#tool-selection工具选择) and [MCP_GUIDE.md](MCP_GUIDE.md)).
[`scripts/factor_miner.py`](../scripts/factor_miner.py) is a stateless helper library that drives the HTTP face instead (submit + poll + parse); it is useful for scripts and CI, but anything a research round needs — per-item preflight, ledger resume, async reports, error codes — `run_batch` already does.

---

## Tool Selection（工具选择）

Three MCP tools cover the backtest step. They share the same metric pipeline, but only two of them produce a report — using the wrong one is how a research batch ends up with "a score but nothing to read".

| Tool | Produces | Result marker | Use it for |
|------|----------|---------------|------------|
| `score_factor` | metrics + backtest_summary + score/grade, **no report** | `score_only=true`, `report_status="skipped"`, no `report_url` | screening only: triage a wide candidate list cheaply |
| `run_batch` | per-item metrics + score/grade + **async HTML report** (default) | `score_only=false`, `report_status="generating" → "ready"` | candidate batches and the final batch of a round |
| `run_backtest` | metrics + score/grade + **sync HTML report** | `score_only=false`, `report_status="ready"` | a single factor you are about to keep, review or share |
| `iterate_factor` | a batch of evolved candidates from a **completed parent task** (three-phase evolution), each candidate with metrics + score/grade + report | `score_only=false`, per-candidate `report_status="ready"` | deepening a direction you already validated: feed completed task ids back into the loop |
| `evolve_factors` | up to 3 rounds of evolution in **one** call: each round's best candidate becomes the next round's parent; returns `rounds_completed` / `stop_reason` / `final_best` / `lineage` | `score_only=false`, per-candidate `report_status="ready"` | deepening one factor automatically when a screening batch came back weak or a direction stopped improving — see [When To Call `evolve_factors`](#when-to-call-evolve_factors何时调用-evolve_factors) |

Hard rules:

1. **`score_factor` is screening only.** It never renders a report (`report_status` is always `"skipped"`, there is no `report_url`) and its task result is flagged `score_only=true`. The research dashboard shows a "仅评分 / score-only" badge on those tasks so a screening run is never mistaken for a finished backtest.
2. **Strategy/report/metrics use Top 组多头（long-only）**; `long_short_sharpe` is diagnostic only and must not be presented as the strategy return. The score's `strategy_sharpe` field is the Top-group Sharpe; old tasks without it fall back to `long_short_sharpe` for historical comparability.
3. **Candidate and final batches must produce reports**: run `run_batch(plan_json=...)` with `async_report=true` (the default — do not pass `async_report=false`), or `run_backtest` for a single factor. Phase 3 analysis, the report viewer and anything a human has to review all read `result.report_url`; a batch without it cannot be reviewed.
4. **Never set `async_report=false` for a batch that needs reports.** That is the only setting that turns a batch's reports off (`report_status="skipped"`) and it is a deliberate speed trade-off for throwaway runs — the metrics and scores are still complete, but there is nothing to read.
5. Report state is exactly three-valued for `run_batch`: `include_report=true` → synchronous (`ready` at delivery); `async_report=true` (default) → `generating` at delivery, then `ready` in the task record (or `failed`, which never changes the task status); `async_report=false` → `skipped`. Field semantics and the full return schema are in [MCP_GUIDE.md](./MCP_GUIDE.md).

### Backtest Semantics（回测口径）

- **Universe**: monthly point-in-time constituents (`INDATE`/`OUTDATE`); the union is fetched once and inactive rows carry `in_universe=False`. Factor history is kept, but inactive rows never enter grouping/IC/returns on that date. Explicit HTTP `universe_date` keeps the legacy fixed-at-date behavior.
- **Portfolio return**: equal-weight at the rebalance close; weights drift inside the holding window (buy-and-hold), no free daily rebalancing. Turnover cost is deducted on the first trading day after each rebalance.
- **Strategy vs diagnostic**: report/`metrics`/score use the **Top group long-only** series; `long_short_sharpe` is diagnostic only. A-share short constraints/borrow costs are not modeled.
- **Risk-free**: report, `metrics.sharpe` and scoring `strategy_sharpe` use the same `EvalProfile.report_metrics.risk_free` (default 0.03). Never compare a report Sharpe (rf=3%) with a raw `top_group_sharpe` (rf=0).

### When To Call `evolve_factors`（何时调用 `evolve_factors`）

`evolve_factors` is an **explicit** call. Nothing triggers it implicitly — `run_batch` never deepens a factor by itself,
because an implicit LLM round would spend model budget the agent did not ask for. Call it when one of these holds:

| Trigger | The observable condition | Call shape |
|---------|--------------------------|------------|
| Screening came back weak | the best score of a screening batch is **below 60**, or the batch produced **no B/A** factor | `evolve_factors(parent_task_id="<best task of the batch>", rounds=2, candidates_per_round=3, target_score=80)` |
| A direction stopped improving | **2 consecutive rounds** where the best score gained **less than 2 points** | call it on the current best task id; when it returns `stop_reason="plateau"`, stop deepening that direction and write the finding to `knowledge/failures/` |
| One factor deserves deeper work | you already keep a completed task and want variants of it | `evolve_factors(parent_task_id=..., direction="加入量价信息")` |
| Continuing a chain from an earlier session | you have a `final_best.task_id` from a previous run | `evolve_factors(parent_task_id="<that id>", rounds=1, candidates_per_round=1)` — `iteration_completed` is an accepted parent state (it reads that task's best successful candidate) |

Budget discipline — the tool enforces the ceilings, you choose them:

- Default budget **2 rounds × 3 candidates**, hard ceiling **12 backtests** (`max_backtests`, 1–20). It stops at the
  budget and says `stop_reason="budget_exhausted"`; it never retries past it.
- `target_score` (default 80) stops the run the moment the best candidate reaches it — set it to the bar you actually need.
- A round that produces no new candidate (all failed, or all duplicates of expressions already seen) stops immediately
  with `no_new_candidates`; running out of requested rounds reports `rounds_exhausted`.
- **Same ruler, same window**: one call resolves market data, date range, universe, benchmark and the frozen
  `EvalProfile` **once** and reuses them for every round — scores inside one call are comparable, scores across two
  calls or two profiles are not. Re-run in a single call instead of comparing across calls.
- Every candidate lands in `reports/evolution/<evolution_id>/lineage.jsonl` (`round`, `parent_task_id`,
  `iteration_task_id`, `candidate_index`, `expression`, `strategy_used`, `score`, `grade`, `report_url`, `stop_reason`).
  Phase 3 analysis and Phase 4 notes read that file and the per-round task records — not your memory of the tool output.

---

## Research Loop (6 Phases)

### Phase 0: Environment Check & Context Loading

1. Verify the backtest server is healthy: `GET /api/v1/health`, plus `GET /api/v1/data-health/summary` for data coverage and the current default date range (`min_start_date` / `default_start_date` / `default_end_date`)
2. Check which evaluation profile is active: `GET /api/v1/eval-profiles` (`active_fingerprint`). Scores are only comparable within the same fingerprint — a new profile is a new measuring stick
3. Load the target research notebook (e.g., `research_notes/archive/factor-mine-reversal.md`)
4. Review: current baseline (expression + metrics), key findings, completed experiments (avoid repeats), next directions
5. **Load the knowledge base** at the canonical path:
   `G:/ptrade/tools/QuantGPT/reports/knowledge/INDEX.md`
   Then read `rules/` (must follow), `findings/` (reference), `failures/` (do not repeat) entries relevant to this universe/window/direction. Write the loaded file list and one-line constraints into `00_environment.md` under `knowledge_loaded`. If nothing is relevant, write `knowledge_loaded: none (searched: ...)`.
   **Current limitation**: there is no `knowledge_search` MCP tool yet (18 tools); read the files directly until the planned 20-tool version lands.
6. Identify starting point: first uncompleted direction

### Phase 1: Factor Design

Design 1–3 factor expressions based on research context and knowledge base:

- **State hypothesis** (one sentence)
- **Check duplicates first**: search the canonical knowledge base and prior research for the same expression, same family, and same universe/window. Do not re-run a settled experiment; if you must re-test, record “why re-test + what differs”.
- **Use valid operators** — the parser dispatches **76 operator names** (46 computable locally + 30 WQ-only), plus 14 Alpha101-compatible aliases: see [Operator Reference](#operator-reference)
- **Method constraints** (research discipline, not parser limits): keep expressions short and shallow. The parser's hard limits are larger — window `N ≤ 500`, nesting depth ≤ 100, expression length ≤ 1000 — but a factor that needs those is already too complex to reason about.
- **Design principles**:
  - Ratio > multiplication > addition: `rank(A/(B+eps))` > `rank(A)*rank(B)`
  - Nonlinear compression: `sign_power`, `tanh`, `sigmoid` for extreme values
  - Conditional gating: `where()`, `trade_when()` for regime-dependent behavior
  - Simplicity: >4 nesting levels usually degrades performance
- **Check it first**: `validate_expression(expression, mode="local")` (or `mode="wq"` when the expression is meant for BRAIN)

### Phase 2: Batch Backtest Submission

Primary path — MCP `run_batch` (one call, whole batch, reports rendered in the background by default):

```text
run_batch(
  plan_json = '[{"expression": "rank(ts_delta(close, 5) / ts_shift(close, 5))", "tag": "rev-01"}, ...]',
  universe = "hs300", start_date = "2021-01-01", end_date = "2023-12-31",   # 显式窗口，别依赖函数默认
  ledger_path = "research_notes/ledger/rev-2026-12.jsonl",   # 断点续跑
  summary_path = "research_notes/ledger/rev-2026-12.csv",
  retry_transient = 1,
)   # async_report 保持默认 true：候选批与最终批必须带报告
```

- Illegal items are pre-checked and reported as `status="invalid"` (they are never submitted); a failing item never blocks the rest.
- Read `items[].error_code` to decide the next step: `validation` → fix the expression; `data_unavailable` → change universe / date window; only `memory` / `worker_crash` / `timeout` are worth re-submitting.
- Date range: start no earlier than `2014-01-01`; long ranges are allowed (a >10-year window only produces a performance hint). Start with a 2–3 year window to test direction, then run the full range.
- Benchmark: leave `benchmark` unset / `auto` — it pairs with the universe. Only pin `sh000001` when you deliberately want the Shanghai Composite as reference.

Alternative (HTTP face, for scripts / CI):

```python
from scripts.factor_miner import batch_evaluate

results = batch_evaluate(
    server="http://localhost:8003",
    expressions=[
        "rank(ts_delta(close, 5) / ts_shift(close, 5))",
        "rank(close / ts_mean(close, 10))",
        # ... 10-20 expressions per batch
    ],
    params={
        "universe": "hs300",
        "holding_period": 5,
        "n_groups": 5,
        "start_date": "2021-01-01",
        "end_date": "2023-12-31",
    },
    max_concurrent=10,
)
```

- Two-phase concurrency: submit all (with up to 3 retry waves), then poll all; results sorted by fitness descending.
- The "skip the csi500 pass when the hs300 pass is clearly dead" rule is an **agent-side compute-saving heuristic**, not something `factor_miner.py` implements.
- Tool choice for this step is fixed by **Tool Selection（工具选择）** above: a candidate or final
  batch must produce reports (`run_batch` with the default `async_report=true`, or `run_backtest`
  for a single factor); `score_factor` is screening only and never produces a report.

### Phase 3: Four-Step Analysis

**Every conclusion must record all four steps. Step 3 has an explicit “unavailable” state — it is never skipped silently.**

**Step 1 — Fact Collection**: Extract metrics, compare against baseline, no conclusions yet.

| Metric | Baseline | Current | Delta |
|--------|----------|---------|-------|
| Fitness | — | — | — |
| Sharpe | — | — | — |
| Returns | — | — | — |
| Turnover | — | — | — |
| IC | — | — | — |
| Rating | — | — | — |

**Step 2 — Independent Judgment**: Form conclusions based on facts. Was the hypothesis validated? If fitness is low, diagnose: is Sharpe insufficient, returns too low, or turnover too high?

**Step 3 — Cross-Review (only when configured)**: If the `deepseek` MCP is registered and callable, submit facts + judgment + metrics to DeepSeek Reasoner for independent assessment. Do this for conclusions containing actionable words: adopt, reject, recommend, next step, kill direction. Save the result to `<run_dir>/cross_review.json` with `reviewer`, `status`, `verdict`, `issues`, `conservative_conclusion`, `timestamp`.

If `deepseek` is not configured, times out, or errors: **do not claim a dual-LLM review**. Write `single_model=true` and `cross_review.status=unavailable`, and rely on statistical falsification (sub-windows, cross-universe, anti-overfit, rolling validation). A missing second model does not block the run, but it lowers the confidence label.

**Step 4 — Consensus**: If both agree → output consensus conclusion. If they disagree → present both positions with evidence, adopt the more conservative conclusion. If review is unavailable → present the single-model conclusion explicitly, with the statistical checks that support or weaken it.

### Phase 4: Update Research Notes

1. Append experiment record (expression, parameters, metrics, analysis, conclusion)
2. Update baseline if a new best is found
3. Update key findings if cross-experiment insights emerge
4. Mark completed directions (strikethrough)
5. **Write back to the canonical knowledge base**:
   `G:/ptrade/tools/QuantGPT/reports/knowledge/`
   - Stable rules → `rules/`
   - Empirical findings → `findings/`
   - Disproven paths → `failures/`
   - Update `INDEX.md` (file / status / one-line conclusion)
   - Entry must include: date, kind, universe, window, EvalProfile fingerprint, expressions, task IDs / report URLs, facts, conclusion, limitations, status (`active` / `superseded`)
   - No new conclusion is still a result: write one entry explaining “no new entry + reason”
   - Do not overwrite old conclusions; mark them `superseded` and keep the correction chain

   **Current limitation**: no `knowledge_add` MCP tool yet; write files manually and record `knowledge_written` in `报告.md`. The planned 20-tool version will make this a tool call with the same schema.

### Phase 5: Continue or Stop

Stop conditions (any one triggers stop):
1. Round limit reached
2. Time limit reached
3. Convergence: N consecutive rounds with no improvement (default: 5)
4. All directions exhausted + 2 rounds of auto-generated directions explored

For a single factor you are deepening, `evolve_factors` applies the same discipline inside one call and tells you which
one fired (`stop_reason`: `target_reached` / `plateau` / `no_new_candidates` / `budget_exhausted` / `rounds_exhausted`).
Write the returned `lineage_path` into the research note — the next round starts from `final_best.task_id`, not from
a task id you remember.

### Phase 6: Summary Report

Output all A/B-rated factors, key findings, new knowledge base entries, and suggested future directions.

The report must contain two explicit blocks:

- `knowledge_loaded`: files/IDs read in Phase 0 + the rules/failures that constrained the design;
- `knowledge_written`: new/updated files + `INDEX.md` status. If no entry was added, write “no new entry + reason”.

A run without both blocks is `incomplete` — it must not be reported as finished.

---

## Research Discipline

1. **Control variables**: change only one dimension per experiment
2. **No repeated experiments**: search the canonical knowledge base and prior notes first; record the search scope
3. **Label uncertainty**: mark analysis conclusions as "hypothesis, data-driven"
4. **Record failures**: failed experiments are equally valuable — document why
5. **Simplicity over complexity**: a clean expression beats 6-layer nesting
6. **Knowledge base is an asset**: every meaningful finding should be persisted; “no new finding” is also recorded
7. **Traceability**: every actionable conclusion needs a task ID or report URL; no memory-only claims
8. **Honest review status**: `single_model` unless a second model actually reviewed it; never fabricate consensus

---

## Operator Reference

真源 `quantgpt/expression_parser.py`：解析器分派 **76 个算子名**（本地分派 46 个 —— 45 个真正本地可算，`indneutralize` 只过语法 —— 加 30 个仅 WQ 远程），
另有 14 个 Alpha101 兼容别名、9 列行情数据、48 个可请求的基本面字段。逐项清单见 [API_DOC.md](API_DOC.md#因子表达式语法)。

### WQ BRAIN Compatible Operators

These operators produce expressions that can be submitted to WorldQuant BRAIN for independent validation (`validate_expression(..., mode="wq")` checks that).

| Category | Operators |
|----------|-----------|
| Cross-sectional | `rank(x)`, `zscore(x)`, `scale(x)`, `group_rank(x, group)`, `group_zscore(x, group)` |
| Unary math | `abs(x)`, `sign(x)`, `log(x)`, `sqrt(x)` |
| Power | `power(x, e)`, `sign_power(x, e)` |
| Time-series | `ts_mean`, `ts_std`, `ts_max`, `ts_min`, `ts_sum`, `ts_shift`, `ts_delta`, `ts_rank`, `ts_argmax`, `ts_argmin`, `ts_av_diff`, `ts_corr`, `ts_cov`, `decay_linear`, `product` |
| Conditional | `where(cond, t, f)`, `trade_when(cond, alpha, hold)` |
| Binary | `max(a, b)`, `min(a, b)` |
| Special | `adv{N}` (e.g. `adv20`), `returns`, `vwap`, `cap` |
| Variables (WQ side) | `open`, `high`, `low`, `close`, `volume`, `market_cap` + WQ 专有字段（`enterprise_value`、`debt`、`sales`、`est_eps`、`mdf_*` 等） |
| WQ-only operators (30) | `vector_neut`, `group_neutralize`, `group_mean`, `ts_regression`, `ts_decay_exp_window`, `ts_ir`, `ts_skewness`, `ts_kurtosis`, `ts_backfill`, `normalize`, `quantile`, `pasteurize`, `bucket`, `humpdecay`, `vec_*` …（本地解析会直接报「仅在 WQ 模式下可用」） |

> WQ BRAIN 是**可选**的外部通路：需要自备 BRAIN 账号（`WQ_BRAIN_EMAIL` / `WQ_BRAIN_PASSWORD`），它不改变本地口径，也不构成「提交必然通过审核」的承诺。

### Local-Only Operators

Available for local research but not accepted by BRAIN. Use the WQ substitution when preparing for BRAIN submission.

| Operator | WQ Substitute |
|----------|--------------|
| `tanh(x)` | `sign_power(x, 0.5)` |
| `sigmoid(x)` | `rank(x)` |
| `exp(x)` | `power(2.718, x)` |
| `clip(x, lo, hi)` | `max(lo, min(hi, x))` |
| `ts_zscore(x, N)` | `(x - ts_mean(x,N)) / ts_std(x,N)` |
| `ema/sma/wma` | `decay_linear(x,N)` / `ts_mean(x,N)` |
| `rsi/macd/obv/atr/boll_*` | Hand-write with base operators |
| `indneutralize(x, industry)` | 本地模式不支持（缺行业分类数据）；WQ 侧用 `group_neutralize` |
| 本地独有列 `amount`, `pct_change`, `turnover_rate`, `float_market_cap`, `shares`（`_LOCAL_ONLY_COLUMNS`） | `vwap`, `returns`, `volume / adv20`, `market_cap` |

### Fields & columns（本地）

| 类别 | 可请求项 |
|------|----------|
| 行情列（9，真源 `expression_parser._PRICE_COLUMNS`） | `open`, `high`, `low`, `close`, `volume`, `amount`, `pct_change`, `market_cap`, `shares` |
| 解析器标记的本地独有列（5，真源 `_LOCAL_ONLY_COLUMNS`） | `amount`, `pct_change`, `turnover_rate`, `float_market_cap`, `shares` —— WQ 侧要换成 `vwap` / `returns` / `volume / adv20` / `market_cap` |
| 特殊变量 | `vwap`, `returns`, `cap`, `day`, `weekday`, `month`, `adv{N}` |
| 基本面字段（48） | 既有基本面口径（`roe`、`np_margin`、`yoy_pni`、`debt_ratio`、`pe`、`pb`、`ps` …）∪ PIT 面板 32 指标，去重后 48 |
| PIT 面板（32 指标 / 4 类，目录共 36 项含 4 个日频派生） | `profitability` 9 · `growth` 4 · `quality` 16 · `valuation` 7（如 `roe_ttm`、`net_profit_yoy`、`accruals`、`ocf_to_netprofit`、`bps`）；日频派生 `pe` / `pb` / `ps` / `dividend_yield` |

PIT 目录用 `GET /api/v1/pit/catalog` 读（含每个指标的公式、来源表、单位与逐期覆盖率），面板状态用 `GET /api/v1/pit/status`。
基本面字段缺失就是 NaN —— 用 `where()` / `rank()` 时先假设它会缺失，不要指望 0 填充。

### Proven Expression Templates

These structures have been validated to produce high-fitness factors:

```
rank(ts_delta(close, 5) / ts_shift(close, 5))
rank(close / ts_mean(close, 10))
rank(ts_corr(rank(close), rank(volume), 10))
rank(decay_linear(ts_delta(close, 5) / ts_shift(close, 5), 10))
where(volume > ts_mean(volume, 20),
      rank(close / vwap),
      rank(ts_delta(close, 5) / ts_shift(close, 5)))
```

---

## Fitness Formula

```
Fitness = Sharpe × sqrt(|Returns| / max(Turnover, 0.125))
```

### WQ BRAIN A-Rating Thresholds (CN D1 Quintile)

| Metric | Threshold |
|--------|-----------|
| Sharpe | ≥ 1.625 |
| \|Returns\| | ≥ 6.3% |
| Fitness | ≥ 1.0 |
| Turnover | 1% – 70% |
| Sub-Universe Sharpe | Both halves ≥ 1.19 |

---

## File Structure

| Path | Purpose |
|------|---------|
| `scripts/factor_miner.py` | Submission/polling/parsing utility library |
| `research_notes/TEMPLATE.md` | Research notebook template |
| `G:/ptrade/tools/QuantGPT/reports/knowledge/` | Canonical cross-session knowledge base (`rules/`, `findings/`, `failures/`, `INDEX.md`) |
| `research_notes/archive/*.md` | Per-direction research notebooks |

---

## Batch Evaluation API

```python
from scripts.factor_miner import batch_evaluate, evaluate

# Single factor evaluation
result = evaluate(
    server="http://localhost:8003",
    expression="rank(ts_delta(close, 5) / ts_shift(close, 5))",
    params={"universe": "hs300", "holding_period": 5, "n_groups": 5},
)
# Returns: {"expression": "...", "fitness": 0.xxx, "sharpe": ..., "rating": "B", ...}

# Batch evaluation (10-20 expressions, concurrent)
results = batch_evaluate(
    server="http://localhost:8003",
    expressions=["rank(...)", "rank(...)", ...],
    params={...},
    max_concurrent=10,
)
# Returns: list of factor dicts, sorted by fitness descending
```
