"""FastMCP server for factor backtesting.

Provides tools for Agent-driven backtest workflow:
- list_operators: Show available factor expression operators
- list_universes: Show available stock universes
- validate_expression: Check expression syntax
- run_backtest: Execute full backtest pipeline
- score_factor: Compute composite factor quality score (metrics + backtest_summary,
  no HTML report, result 带 score_only=true，T29/T36)
- diagnose_factor: Diagnose factor issues and suggest mutations
- iterate_factor: 对已完成父任务跑一次三阶段进化迭代（T39，复用 iteration_service）
- evolve_factors: 一次调用跑完多轮进化（T40，最多 3 轮、预算硬上限、可解释的停止原因、跨轮谱系落盘）
- run_anti_overfit: Run anti-overfit detection
- run_rolling_validation: Walk-forward rolling validation
- run_batch: 串行跑一批表达式（预检 → 逐条回测 → 逐条错误 → 可选 ledger/summary，T29；
  报告默认**异步**生成 async_report=true，完成后任务里出现 report_url/report_status=ready，T35）

所有工具的错误返回统一走 :mod:`quantgpt.mcp_errors`：`{"error", "error_code", "retryable",
"stage", "details"}`（`error` 保持旧文案，老客户端不受影响）。
"""

import asyncio
import csv
import hashlib
import json
import logging
import math
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import pandas as pd
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from .admission import require_admission
from .benchmark_policy import AUTO, resolve_benchmark
from .auth import _DEV_USER_ID
from .eval_profile import DEFAULT_PROFILE
from .expression_parser import __doc__ as _expr_module_doc
from .expression_parser import parse_expression
from .fundamental_data import ALL_REQUESTABLE_FUNDAMENTAL_NAMES
from .market_data import BENCHMARK_CODES, UNIVERSES, MarketDataFetcher, fetch_benchmark_returns, fetch_universe_market_data, get_universe
from .mcp_errors import (
    McpToolError,
    error_json,
    error_payload,
    hard_error_json,
    hard_error_payload,
    is_transient,
)
from .mcp_task_helper import complete_mcp_task, start_mcp_task
from .report import compute_report_metrics, generate_report, render_report_html
from .report_i18n import normalize_lang, report_title
from .schemas import FACTOR_RESEARCH_MIN_DATE, VALID_UNIVERSES, date_range_error, default_end_date
from .task_executor import _run_backtest_in_process, get_executor
from .task_store import persist_task_to_db, persist_task_to_db_async, tasks, tasks_lock
from .wq_brain_service import (
    run_batch_simulation,
    run_check_alphas,
    run_list_alphas,
    run_single_simulation,
    run_submit_by_ids,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stderr)
logger = logging.getLogger(__name__)


def _resolve_mcp_date_range(
    start_date: str | None,
    end_date: str | None,
    *,
    default_start: str = FACTOR_RESEARCH_MIN_DATE,
) -> tuple[str, str]:
    """MCP 工具的统一日期缺省：起点=因子研究下限（2014-01-01），终点=本地最新数据日。

    工具签名保留 ``None``，避免把某一天写死进 schema；每次调用时解析，
    这样跨年/数据更新后自动跟随，且与 HTTP ``AutoBacktestRequest`` 的口径一致。
    """
    return start_date or default_start, end_date or default_end_date()

mcp = FastMCP(
    "quantgpt",
    instructions=(
        "QuantGPT — A 股因子回测服务。先用 list_operators 了解可用算子，再用 run_backtest 执行回测。"
        "可用 score_factor 评分、diagnose_factor 诊断、iterate_factor 对已完成任务做自适应迭代、"
        "evolve_factors 一次调用跑完多轮进化（预算与停止条件由参数控制，返回 stop_reason 与最终最优）、"
        "run_anti_overfit 检测过拟合、run_rolling_validation 滚动验证。"
        "批量研究用 run_batch（一次调用跑多条表达式，逐条错误、可选 ledger/summary）。"
        "任何工具失败都会返回 {error, error_code, retryable, stage, details}：只有 retryable=true 值得重试。"
    ),
    streamable_http_path="/",
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        allowed_hosts=["localhost", "localhost:8003", "127.0.0.1", "127.0.0.1:8003"],
    ),
)


def _enrich_with_fundamentals(expression: str, market_df, stock_codes: list, start_date: str, end_date: str):
    """Conditionally fetch and merge fundamental data if the expression uses fundamental vars."""
    from .fundamental_data import detect_fundamental_vars, enrich_market_data
    fund_vars = detect_fundamental_vars(expression)
    return enrich_market_data(market_df, fund_vars, stock_codes, start_date, end_date)


def _fetch_data_for_market(universe: str, start_date: str, end_date: str):
    """Fetch market data with a rolling (monthly point-in-time) universe.

    Inactive rows are kept for factor history but carry ``in_universe=False``;
    ``run_factor_backtest`` excludes them from groups/IC/returns on that date.
    """
    return fetch_universe_market_data(universe, start_date, end_date, rolling=True)


def _fetch_benchmark_for_market(benchmark: str, start_date: str, end_date: str):
    """Fetch benchmark returns."""
    return fetch_benchmark_returns(benchmark, start_date, end_date)


# Dummy DataFrame for expression validation (includes fundamental columns)
_VALIDATION_DUMMY = pd.DataFrame({
    "open": [1.0, 2.0, 3.0], "high": [1.1, 2.1, 3.1],
    "low": [0.9, 1.9, 2.9], "close": [1.0, 2.0, 3.0],
    "volume": [100, 200, 300], "amount": [100, 400, 900],
    "pct_change": [0, 100, 50],
    "trade_date": pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"]),
    **{name: [1.0, 1.1, 1.2] for name in ALL_REQUESTABLE_FUNDAMENTAL_NAMES},
})


# ---------------------------------------------------------------------------
# 单条回测核心（T29）：run_backtest / score_factor / run_batch 共用这一条路径
# ---------------------------------------------------------------------------

# 单条因子在进程池里的等待上限（原 run_backtest 里写死的 600）。
BACKTEST_TIMEOUT_SECONDS = 600


def _backtest_summary_from_result(result: dict) -> dict:
    """`backtest_summary` 的唯一构造处（字段名与旧 run_backtest 逐一对应）。

    `strategy_sharpe` 是**新口径**：Top 组多头（可投资策略）的 Sharpe；
    `long_short_sharpe` 保留为多空因子诊断，不再用于默认评分。
    """
    return {
        "long_short_sharpe": result.get("long_short_sharpe", 0),
        "long_short_annual": result.get("long_short_annual", 0),
        "top_group_sharpe": result.get("top_group_sharpe", 0),
        "strategy_sharpe": result.get("top_group_sharpe", 0),
        "monotonicity_score": result.get("monotonicity_score", 0),
        "spread": result.get("spread", 0),
        "group_returns": result.get("group_returns", {}),
        "ic_mean": result.get("ic_mean", 0),
        "rank_ic_mean": result.get("rank_ic_mean", 0),
        "ic_ir": result.get("ic_ir", 0),
        "ic_win_rate": result.get("ic_win_rate", 0),
        "turnover": result.get("turnover", 0),
        "cost_adjusted": result.get("cost_adjusted", False),
        "cost_rate": result.get("cost_rate", 0),
        "total_cost_drag": result.get("total_cost_drag", 0),
    }


async def _execute_backtest_core(
    expression: str,
    *,
    universe: str,
    start_date: str,
    end_date: str,
    n_groups: int,
    holding_period: int,
    benchmark_name: str,
    benchmark_source: str,
    neutralize_industry: bool = True,
    neutralize_cap: bool = True,
    include_report: bool = False,
    run_anti_overfit: bool = False,
    cost_rate: float | None = None,
    user_id: str | None = None,
) -> dict:
    """跑完整一条因子回测，返回结构化中间结果（**不**管任务生命周期，也**不**吞异常）。

    取数 → 基本面合并 → 进程池分组回测 →（可选）反过拟合 → 基准 → 指标 →
    （可选）QuantStats HTML 报告。`include_report=False` 时只算指标、不渲染 HTML：
    这是 score_factor / run_batch 与 run_backtest 唯一的区别，指标数值口径完全相同
    （`generate_report` 内部调的就是 `compute_report_metrics`）。

    返回值里的 `_report_inputs` 是**私有字段**（pandas 对象）：只给 `_schedule_mcp_report`
    后台渲染用，调用方在持久化 / JSON 之前必须用 :func:`_public_core` 去掉它。
    `user_id` 决定同步报告的落盘目录（`reports/<user_id>`，即 `/api/v1/reports/` 服务的目录）。

    失败一律抛异常，由调用方用 :func:`quantgpt.mcp_errors.error_json` 包装成统一错误形状。
    """
    logger.info(f"Getting universe: {universe}")
    market_df, stock_codes = await asyncio.to_thread(_fetch_data_for_market, universe, start_date, end_date)
    if market_df is None or len(market_df) == 0:
        raise McpToolError(
            "No market data available. Check date range and stock codes.",
            error_code="data_unavailable",
            stage="fetch_data",
            details={"universe": universe, "start_date": start_date, "end_date": end_date},
        )

    market_df = await asyncio.to_thread(_enrich_with_fundamentals, expression, market_df, stock_codes, start_date, end_date)

    logger.info(f"Running backtest: {expression}")
    # T18c：MCP 通道用同一个准入函数，阈值单独（QUANTGPT_MCP_MIN_FREE_MEM_MB，默认 400MB）。
    # 不足抛 DataUnavailableError → 调用方 error_json（data_unavailable / retryable=true），不投进程池。
    require_admission(channel="mcp")
    executor = get_executor()
    submit_kwargs: dict = {"neutralize_industry": neutralize_industry, "neutralize_cap": neutralize_cap}
    if cost_rate is not None:
        submit_kwargs["cost_rate"] = cost_rate
    future = executor.submit_cpu_work(
        _run_backtest_in_process, market_df, expression, n_groups, holding_period, **submit_kwargs
    )
    result = await asyncio.to_thread(future.result, BACKTEST_TIMEOUT_SECONDS)
    # 报告/指标主序列 = Top 组多头；测试桩或旧调用没有 strategy_returns 时回退多空序列。
    strategy_returns = result.get("strategy_returns")
    if strategy_returns is None:
        strategy_returns = result.get("ls_returns")

    anti_overfit_result = None
    if run_anti_overfit:
        factor_df = result.get("_factor_df")
        if factor_df is not None and len(factor_df) > 100:
            try:
                from .anti_overfit import run_anti_overfit as _run_ao
                anti_overfit_result = await asyncio.to_thread(_run_ao, factor_df, holding_period)
            except Exception as e:
                logger.warning(f"Anti-overfit analysis failed: {e}")

    bm_returns = None
    try:
        bm_returns = await asyncio.to_thread(_fetch_benchmark_for_market, benchmark_name, start_date, end_date)
    except Exception as e:
        logger.warning(f"Benchmark fetch failed: {e}")

    if include_report:
        report_result = await asyncio.to_thread(
            generate_report,
            strategy_returns,
            benchmark_returns=bm_returns,
            title=f"Factor: {expression}",
            ls_series=result.get("ls_series"),
            benchmark_nav=result.get("benchmark_nav"),
            output_dir=str(_mcp_report_dir(user_id)),
            risk_free=DEFAULT_PROFILE.report_metrics.risk_free,
        )
        metrics = report_result["metrics"]
        report_path = report_result["report_path"]
        report_status = "ready"
    else:
        metrics = await asyncio.to_thread(
            compute_report_metrics,
            strategy_returns,
            benchmark_returns=bm_returns,
            ls_series=result.get("ls_series"),
            benchmark_nav=result.get("benchmark_nav"),
            risk_free=DEFAULT_PROFILE.report_metrics.risk_free,
        )
        report_path = None
        report_status = "skipped"

    backtest_summary = _backtest_summary_from_result(result)
    backtest_summary["strategy_kind"] = MCP_REPORT_TITLE_KIND
    # 评分与报告必须用同一把 Sharpe 尺：报告 metrics 是按 profile.risk_free 算的，
    # strategy_sharpe 直接取它，不再使用无风险=0 的原始 top_group_sharpe。
    backtest_summary["strategy_sharpe"] = metrics.get(
        "sharpe", backtest_summary.get("strategy_sharpe", 0)
    )

    return {
        "expression": expression,
        "backtest": result,
        "backtest_summary": backtest_summary,
        "metrics": metrics,
        "report_path": report_path,
        "report_status": report_status,
        "anti_overfit": anti_overfit_result,
        # 私有字段（下划线开头）：只在进程内给报告渲染用，**不进任务 JSON、不落库**；
        # 调用方持久化/序列化前用 `_public_core` 去掉它，`_schedule_mcp_report` 是唯一的读取方。
        "_report_inputs": {
            # 报告/指标默认序列 = Top 组多头（与 HTTP、score_factor 同一口径）。
            # ls_returns 保留给旧客户端和诊断，不再作为报告主序列。
            "strategy_returns": strategy_returns,
            "ls_returns": result.get("ls_returns"),
            "benchmark_returns": bm_returns,
            "ls_series": result.get("ls_series"),
            "benchmark_nav": result.get("benchmark_nav"),
        },
        "params": {
            "expression": expression,
            "universe": universe,
            "start_date": start_date,
            "end_date": end_date,
            "n_groups": n_groups,
            "holding_period": holding_period,
            "benchmark": benchmark_name,
            "benchmark_source": benchmark_source,
            "neutralize_industry": neutralize_industry,
            "neutralize_cap": neutralize_cap,
            "stock_count": len(stock_codes),
        },
    }


def _score_core(core: dict) -> dict:
    """用默认评价口径给一次回测打分（score_factor 与 run_batch 共用）。"""
    from .iteration import compute_factor_score

    return compute_factor_score(
        backtest_summary=core["backtest_summary"],
        report_metrics=core["metrics"],
        profile=DEFAULT_PROFILE,
    )


def _rating_payload(scoring: dict) -> dict:
    """评级只有一处构造：`interpretation.rating = scoring.grade`。

    UI（ResearchDashboard）与列表过滤（task_filters）都读 `interpretation.rating`，
    MCP 路径以前只写 `scoring.grade`，评级列因此是空白（T35）。
    """
    grade = scoring.get("grade")
    payload = {"rating": grade}
    score = scoring.get("score")
    if score is not None:
        payload["rating_reason"] = f"综合评分 {score}/100"
    return payload


# ---------------------------------------------------------------------------
# MCP 侧的 HTML 报告（T35）：与 REST 的 _start_report_thread 同一语义，但不改 REST 那条路径
# ---------------------------------------------------------------------------

MCP_REPORT_TITLE_KIND = "top_group"          # MCP 报告渲染的是 Top 组多头（可投资策略）序列
DEFAULT_REPORT_TIMEOUT_SECONDS = 120.0        # 与 REST 同一默认值
PRIVATE_CORE_FIELDS = ("_report_inputs",)     # 私有字段：pandas 对象，不进任务 JSON
_MCP_USER_ID = str(_DEV_USER_ID)              # MCP 任务一律挂在本地 dev 用户下（mcp_task_helper）

# T36：报告三态之外的第四个标记 —— `score_only`。
# score_factor 是初筛工具：指标与评分齐全，但**永远不生成报告**（report_status 恒为 skipped、
# 没有 report_url），所以它的任务 result 带 `score_only=true`，研究总览据此打「仅评分」徽标。
# run_backtest / run_batch 的报告开关只有同步 / 异步 / 跳过三态，它们的结果一律 `score_only=false`。
SCORE_FACTOR_REPORT_NOTE = (
    "score_factor 只做快速评分；完整报告请用 run_backtest 或 run_batch(async_report=true)"
)


def _report_timeout_seconds() -> float:
    """报告渲染超时（秒）：`QUANTGPT_REPORT_TIMEOUT` 覆盖，非法值回退默认。"""
    raw = os.environ.get("QUANTGPT_REPORT_TIMEOUT", "")
    try:
        value = float(raw) if raw else DEFAULT_REPORT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_REPORT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_REPORT_TIMEOUT_SECONDS


def _mcp_report_dir(user_id: str | None) -> Path:
    """报告落盘目录 `reports/<user_id>`：`/api/v1/reports/<filename>` 只服务这个目录。

    以前 MCP 用 `generate_report` 的默认目录（仓库 `reports/` 根），文件在盘上但 URL 取不到，
    所以任务里只有 `report_path`、没有可用的 `report_url`。
    """
    return Path(__file__).resolve().parent.parent / "reports" / str(user_id or _MCP_USER_ID)


def _report_url_for(report_path: str | None) -> str | None:
    """把落盘路径映射成 HTTP 地址（只取文件名，目录由报告路由决定）。"""
    if not report_path:
        return None
    return f"/api/v1/reports/{Path(str(report_path)).name}"


def _stamp_report_path(report_path: str | None, task_id: str) -> str | None:
    """给已落盘的文件名补 task_id：报告文件名只精确到秒，同秒生成的两条会互相覆盖。

    改名后仍满足报告路由的 `SAFE_FILENAME_RE`（`backtest_report_\\w+\\.html`），路由不用改。
    源文件不在（测试桩、并发对手已挪走）就原样返回，不炸主流程。
    """
    if not report_path:
        return None
    produced = Path(str(report_path))
    if not produced.is_file():
        logger.warning("报告文件不存在，沿用原路径：%s", produced)
        return report_path  # 原样交回调用方给的字符串（不改写、不炸主流程）
    target = produced.with_name(f"{produced.stem}_{task_id}{produced.suffix}")
    if target != produced:
        os.replace(produced, target)
    return str(target)


def _move_report_to_user_dir(produced_path: str, user_id: str, task_id: str) -> str:
    """把「渲染在私有临时目录里」的报告搬到 `reports/<user_id>/`，文件名带上 task_id。

    异步渲染是并发的：两条任务在同秒渲染时会撞同一个文件名（task_id 后缀 + 各自临时目录
    让这个竞态不存在）。返回落盘后的最终路径。
    """
    produced = Path(str(produced_path))
    target_dir = _mcp_report_dir(user_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{produced.stem}_{task_id}{produced.suffix}"
    if produced.resolve() != target.resolve():
        shutil.move(str(produced), str(target))
    return str(target)


def _public_core(core: dict) -> dict:
    """去掉 core 里的私有字段（`_report_inputs` 等 pandas 对象不能被 JSON 序列化/持久化）。"""
    return {key: value for key, value in core.items() if key not in PRIVATE_CORE_FIELDS}


async def _schedule_mcp_report(task_id: str, core: dict, lang: str | None = None) -> threading.Thread | None:
    """为已经 completed 的 MCP 任务后台渲染 HTML 报告（异步报告，T35）。

    先把 `result.report_status="generating"`（`report_url=None`）写进内存任务并持久化，再起后台线程：
    渲染成功 → `report_url="/api/v1/reports/<文件名>"` + `report_status="ready"`，再次持久化（带文件名）；
    抛错或超过 `QUANTGPT_REPORT_TIMEOUT` → `report_status="failed"` + `report_error`。
    任何情况都只改 `report_status`：任务仍是 completed，指标与评分不丢。

    返回后台线程（测试 join 用）；任务已不在内存时返回 None。
    """
    task = tasks.get(task_id)
    if task is None:
        logger.warning(f"[{task_id}] 任务不在内存，跳过异步报告")
        return None

    user_id = str(task.get("user_id") or _MCP_USER_ID)
    report_inputs = dict((core.get("_report_inputs") or {}))
    # 报告主序列 = Top 组多头；旧调用没有 strategy_returns 时回退 ls_returns（兼容历史测试/旧任务）。
    strategy_returns = report_inputs.get("strategy_returns")
    if strategy_returns is None:
        strategy_returns = report_inputs.get("ls_returns")

    if strategy_returns is None:
        with tasks_lock:
            task.setdefault("result", {}).update(report_url=None, report_status="failed",
                                                report_error="报告渲染缺少输入（回测未返回策略收益序列）")
        try:
            await persist_task_to_db_async(task_id, user_id, task)
        except Exception as exc:  # noqa: BLE001 - 持久化失败不影响已完成的指标
            logger.error(f"[{task_id}] 报告状态持久化失败: {exc}")
        return None

    with tasks_lock:
        task.setdefault("result", {}).update(report_url=None, report_status="generating", report_error=None)
    try:
        await persist_task_to_db_async(task_id, user_id, task)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[{task_id}] 报告 generating 持久化失败: {exc}")

    report_lang = normalize_lang(lang)
    title_text = report_title(MCP_REPORT_TITLE_KIND, report_lang)
    benchmark_returns = report_inputs.get("benchmark_returns")
    # 渲染先写进这条任务私有的临时目录：并发渲染在同秒会撞同一个文件名（render 的命名只到秒），
    # 完成后才带 task_id 挪进 reports/<user_id>/，所以互不覆盖。
    render_dir = Path(tempfile.mkdtemp(prefix=f"quantgpt_report_{task_id}_"))

    def _bg_report():
        box: dict = {}

        def _render():
            try:
                box["path"] = render_report_html(
                    strategy_returns,
                    benchmark_returns=benchmark_returns,
                    title=title_text,
                    output_dir=str(render_dir),
                    periods_per_year=DEFAULT_PROFILE.report_metrics.periods_per_year,
                    lang=report_lang,
                    title_kind=MCP_REPORT_TITLE_KIND,
                    risk_free=DEFAULT_PROFILE.report_metrics.risk_free,
                )
            except BaseException as exc:  # 渲染线程里的任何异常只反映到 report_status
                box["error"] = exc

        worker = threading.Thread(target=_render, daemon=True)
        worker.start()
        timeout = _report_timeout_seconds()
        worker.join(timeout)

        report_filename = None
        try:
            report_update = {}
            if worker.is_alive():
                report_update["report_status"] = "failed"
                report_update["report_error"] = f"报告生成超时（>{timeout:.0f}s）"
                logger.warning(f"[{task_id}] 报告渲染超时 {timeout:.0f}s，指标结果不受影响")
            elif "error" in box:
                report_update["report_status"] = "failed"
                report_update["report_error"] = str(box["error"]) or type(box["error"]).__name__
                logger.warning(f"[{task_id}] 报告渲染失败: {box['error']}")
            else:
                final_path = _move_report_to_user_dir(box["path"], user_id, task_id)
                report_filename = Path(final_path).name
                report_update.update(report_url=_report_url_for(final_path), report_status="ready", report_error=None)
                logger.info(f"[{task_id}] 报告后台渲染完成: {report_filename}")
            with tasks_lock:
                task.setdefault("result", {}).update(report_update)
            persist_task_to_db(task_id, user_id, task, report_filename)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{task_id}] 报告后台线程异常: {exc}")
        finally:
            shutil.rmtree(render_dir, ignore_errors=True)

    thread = threading.Thread(target=_bg_report, daemon=True)
    thread.start()
    return thread


@mcp.tool()
def list_operators() -> str:
    """返回因子表达式支持的全部操作符及用法说明。Agent 据此生成因子表达式。"""
    return _expr_module_doc or _OPERATORS_DOC


@mcp.tool()
def list_universes() -> str:
    """返回可用股票池列表及说明。"""
    a_share_info = {
        "small_scale": f"5 只蓝筹股（快速测试）: {UNIVERSES['small_scale']}",
        "hs300": "沪深300成分股（动态获取）",
        "csi500": "中证500成分股（动态获取）",
        "csi1000": "中证1000成分股（派生: 全A - HS300 - CSI500, 取前1000）",
        "csi2000": "中证2000成分股（派生: 全A - HS300 - CSI500 - CSI1000, 取前2000）",
    }
    a_share_benchmarks = {k: v["name"] for k, v in BENCHMARK_CODES.items()}
    return json.dumps({
        "universes": a_share_info,
        "benchmarks": a_share_benchmarks,
        # T23(P3)：基准默认随股票池配对（benchmark="auto"）；sh000001 只是对照基准。
        "benchmark_policy": {
            "default": "auto（随股票池配对，显式指定的基准优先）",
            "pairing": dict(DEFAULT_PROFILE.benchmark_policy.pairing),
            "reference_only": list(DEFAULT_PROFILE.benchmark_policy.reference_only),
            "fallback_when_unpaired": DEFAULT_PROFILE.benchmark_policy.fallback_when_unpaired,
        },
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def validate_expression(expression: str, mode: str = "local") -> str:
    """验证因子表达式语法是否正确。返回 OK 或错误信息。

    Args:
        expression: 因子表达式
        mode: "local"（本地回测验证，默认）或 "wq"（WQ BRAIN 提交验证，放宽字段/算子限制）
    """

    depth = 0
    for i, ch in enumerate(expression):
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth < 0:
                return f"ERROR: 括号不平衡：位置 {i} 处多余的右括号 ')'"
    if depth > 0:
        return f"ERROR: 括号不平衡：缺少 {depth} 个右括号 ')'"

    try:
        func = parse_expression(expression, mode=mode)
        if mode == "wq":
            return "OK: expression is valid for WQ BRAIN submission"
        func(_VALIDATION_DUMMY)
        return "OK: expression is valid"
    except Exception as e:
        return f"ERROR: {e}"


@mcp.tool()
async def run_backtest(
    expression: str,
    universe: str = "hs300",
    start_date: str | None = None,
    end_date: str | None = None,
    n_groups: int = 5,
    holding_period: int = 5,
    benchmark: str = AUTO,
    neutralize_industry: bool = True,
    neutralize_cap: bool = True,
    research_instruction: str | None = None,
) -> str:
    """执行因子回测,生成 QuantStats HTML 报告。

    Args:
        expression: 因子表达式,如 "rank(close/ts_mean(close, 20))"
        universe: 股票池名称 (small_scale/hs300/csi500/csi1000/csi2000)
        start_date: 回测起始日期 YYYY-MM-DD（默认 2014-01-01）
        end_date: 回测结束日期 YYYY-MM-DD（默认=本地最新数据日）
        n_groups: 分组数量
        holding_period: 持仓周期(交易日)
        benchmark: 基准，默认 auto = 随股票池配对（hs300→hs300、csi500→zz500、csi1000→csi1000、
            sz50→sz50）；只有显式写 sh000001 才用上证指数作对照基准
        neutralize_industry: 行业中性化(默认开启)
        neutralize_cap: 市值中性化(默认开启)
        research_instruction: 可选的原始研究指令，仅用于任务留档。

    Returns:
        JSON string with report_path, report_url, report_status, metrics, scoring/interpretation.rating,
        backtest_summary, group_returns, anti_overfit, score_only=false.
        报告在这里是**同步**渲染的（run_backtest 的语义），所以 completed 时 report_status=ready、
        report_url 可直接取；要异步/批量请用 run_batch（async_report 默认 true）。
    """
    start_date, end_date = _resolve_mcp_date_range(start_date, end_date)
    benchmark_name, benchmark_source = resolve_benchmark(universe, benchmark)
    task_id = await start_mcp_task("backtest", expression, {
        "research_instruction": research_instruction,
        "universe": universe, "start_date": start_date, "end_date": end_date,
        "n_groups": n_groups, "holding_period": holding_period,
        "benchmark": benchmark_name, "benchmark_source": benchmark_source,
        "neutralize_industry": neutralize_industry, "neutralize_cap": neutralize_cap,
    })
    _error_msg = None
    _result = None
    try:
        core = await _execute_backtest_core(
            expression,
            universe=universe, start_date=start_date, end_date=end_date,
            n_groups=n_groups, holding_period=holding_period,
            benchmark_name=benchmark_name, benchmark_source=benchmark_source,
            neutralize_industry=neutralize_industry, neutralize_cap=neutralize_cap,
            include_report=True,
            run_anti_overfit=True,
            user_id=_MCP_USER_ID,
        )

        scoring = _score_core(core)
        report_path = _stamp_report_path(core.get("report_path"), task_id)
        core = {**_public_core(core), "report_path": report_path}
        report_url = _report_url_for(report_path)

        _result = {
            # T35：报告落盘在 reports/<user_id>/，所以 report_path 可以直接映射成可访问的 URL
            "report_path": report_path,
            "report_url": report_url,
            "report_status": "ready" if report_url else (core.get("report_status") or "skipped"),
            "report_error": None,
            # T36：run_backtest 生成报告，所以它不是「仅评分」（界面徽标只认 score_only=true）
            "score_only": False,
            "metrics": core["metrics"],
            "scoring": scoring,
            "interpretation": _rating_payload(scoring),
            "backtest_summary": core["backtest_summary"],
            "wq_brain": core["backtest"].get("wq_brain", {}),
            "anti_overfit": core["anti_overfit"],
            "params": core["params"],
        }
        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)

    except Exception as e:
        logger.error(f"Backtest failed: {traceback.format_exc()}")
        _error_msg = str(e)
        return error_json(e, "run_backtest")
    finally:
        await complete_mcp_task(task_id, _result, _error_msg, expression)


@mcp.tool()
async def score_factor(
    expression: str,
    universe: str = "hs300",
    start_date: str | None = None,
    end_date: str | None = None,
    n_groups: int = 5,
    holding_period: int = 5,
    benchmark: str = AUTO,
    neutralize_industry: bool = True,
    neutralize_cap: bool = True,
) -> str:
    """执行因子回测并返回综合评分(0-100)和等级(A/B/C/D)，同时返回完整指标与回测摘要。

    **初筛工具**：只做 metrics + backtest_summary + scoring，**不渲染 QuantStats HTML 报告**
    （T29/T36）——`report_status` 恒为 `skipped`、没有 `report_url`，结果里带 `score_only=true`。
    指标数值口径与 run_backtest 完全一致（同一份 compute_report_metrics），
    所以初筛阶段不需要为了拿 IC / 回撤 / 分组收益再跑一次 run_backtest。
    候选批次与最终批次请用 run_batch（async_report 默认 true）或 run_backtest（见 docs/FACTOR_MINING.md 的「工具选择」）。

    Args:
        expression: 因子表达式
        universe: 股票池 (small_scale/hs300/csi500/csi1000/csi2000)
        start_date: 起始日期 YYYY-MM-DD
        end_date: 结束日期 YYYY-MM-DD
        n_groups: 分组数量
        holding_period: 持仓周期(交易日)
        benchmark: 基准，默认 auto = 随股票池配对；sh000001 只在显式指定时生效
        neutralize_industry: 行业中性化(默认开启)
        neutralize_cap: 市值中性化(默认开启)

    Returns:
        JSON with score, grade, component_scores, key_metrics, backtest_summary, metrics,
        interpretation.rating, report_status="skipped", score_only=true, report_note, params.
        没有 report_url / report_path（这条路径不生成报告），私有 `_report_inputs` 也不进结果。
    """
    start_date, end_date = _resolve_mcp_date_range(start_date, end_date)
    benchmark_name, benchmark_source = resolve_benchmark(universe, benchmark)
    task_id = await start_mcp_task("score", expression, {
        "universe": universe, "start_date": start_date, "end_date": end_date,
        "n_groups": n_groups, "holding_period": holding_period,
        "benchmark": benchmark_name, "benchmark_source": benchmark_source,
    })
    _error_msg = None
    _result = None
    try:
        core = await _execute_backtest_core(
            expression,
            universe=universe, start_date=start_date, end_date=end_date,
            n_groups=n_groups, holding_period=holding_period,
            benchmark_name=benchmark_name, benchmark_source=benchmark_source,
            neutralize_industry=neutralize_industry, neutralize_cap=neutralize_cap,
            include_report=False,
        )

        scoring = _score_core(core)
        metrics = core["metrics"]

        _result = {
            "score": scoring["score"],
            "grade": scoring["grade"],
            "component_scores": scoring["component_scores"],
            "key_metrics": {
                "ic_mean": core["backtest_summary"]["ic_mean"],
                "ic_ir": core["backtest_summary"]["ic_ir"],
                "monotonicity": core["backtest_summary"]["monotonicity_score"],
                "top_group_sharpe": core["backtest_summary"]["top_group_sharpe"],
                "turnover": core["backtest_summary"]["turnover"],
                "sharpe": metrics.get("sharpe", 0),
                "max_drawdown": metrics.get("max_drawdown", 0),
            },
            # T36：评分之外把完整指标与回测摘要一并交回（字段名与 run_backtest 同源），
            # 初筛阶段因此不必为了 IC / 分组收益 / 回撤再跑一次 run_backtest。
            "backtest_summary": core["backtest_summary"],
            "metrics": metrics,
            # 任务列表/过滤读 result.scoring.score（T38）：评分任务也要出现在“评分”列并参与 min_score 过滤
            "scoring": scoring,
            "interpretation": {"rating": scoring["grade"]},
            "report_rendered": False,
            # 报告三态里 score_factor 恒为 skipped（不做异步渲染），所以没有 report_url/report_path；
            # `score_only` 是界面与台账用来区分「初筛评分」和「带报告的回测」的标记。
            "report_status": "skipped",
            "score_only": True,
            "report_note": SCORE_FACTOR_REPORT_NOTE,
            "params": core["params"],
        }
        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)

    except Exception as e:
        logger.error(f"Score failed: {traceback.format_exc()}")
        _error_msg = str(e)
        return error_json(e, "score_factor")
    finally:
        await complete_mcp_task(task_id, _result, _error_msg, expression)


@mcp.tool()
def diagnose_factor(
    expression: str,
    ic_mean: float = 0.0,
    ic_ir: float = 0.0,
    monotonicity_score: float = 0.0,
    score: float = 50.0,
) -> str:
    """诊断因子问题并推荐突变策略。

    根据因子的 IC/IR/单调性/评分,判断失败模式(IC为零、IC为负、嵌套过深等),
    返回推荐的改进策略和定向 LLM 提示词。

    Args:
        expression: 当前因子表达式
        ic_mean: IC 均值
        ic_ir: IC 信息比率
        monotonicity_score: 分组单调性 (0-1)
        score: 综合评分 (0-100)

    Returns:
        JSON with diagnosis strategy, reason, and suggested mutation prompt.
    """
    from .mutation_engine import MutationEngine

    try:
        engine = MutationEngine(
            expression=expression,
            metrics={
                "backtest_summary": {
                    "ic_mean": ic_mean,
                    "ic_ir": ic_ir,
                    "monotonicity_score": monotonicity_score,
                },
                "report_metrics": {},
            },
            score=score,
        )
        diagnosis = engine.diagnose_failure()
        sys_prompt, user_prompt = engine.build_mutation_prompt()

        output = {
            "strategy": diagnosis.strategy.value,
            "reason": diagnosis.reason,
            "details": diagnosis.details,
            "mutation_prompt": {
                "system": sys_prompt[:500] + "..." if len(sys_prompt) > 500 else sys_prompt,
                "user": user_prompt,
            },
        }
        return json.dumps(output, ensure_ascii=False, indent=2)

    except Exception as e:
        logger.error(f"Diagnose failed: {traceback.format_exc()}")
        return error_json(e, "diagnose_factor")


@mcp.tool()
async def run_anti_overfit(
    expression: str,
    universe: str = "hs300",
    start_date: str | None = None,
    end_date: str | None = None,
    holding_period: int = 5,
    neutralize_industry: bool = True,
    neutralize_cap: bool = True,
) -> str:
    """对因子执行反过拟合检测(4项测试)。

    测试项: IC稳定性、子样本压力、安慰剂检验、半衰期估计。
    返回总分(0-100)和各测试通过情况。

    Args:
        expression: 因子表达式
        universe: 股票池 (small_scale/hs300/csi500/csi1000/csi2000)
        start_date: 起始日期 YYYY-MM-DD（默认 2014-01-01）
        end_date: 结束日期 YYYY-MM-DD（默认=本地最新数据日）
        holding_period: 持仓周期(交易日)
        neutralize_industry: 行业中性化(默认开启)
        neutralize_cap: 市值中性化(默认开启)

    Returns:
        JSON with score, recommendation, and per-test details.
    """
    start_date, end_date = _resolve_mcp_date_range(start_date, end_date)
    from .anti_overfit import run_anti_overfit as _run_ao

    task_id = await start_mcp_task("anti_overfit", expression, {
        "universe": universe, "start_date": start_date, "end_date": end_date,
        "holding_period": holding_period,
    })
    _error_msg = None
    _result = None
    try:
        market_df, stock_codes = await asyncio.to_thread(_fetch_data_for_market, universe, start_date, end_date)
        if market_df is None or len(market_df) == 0:
            return hard_error_json(
                "No market data available.", "data_unavailable", "run_anti_overfit",
                {"universe": universe, "start_date": start_date, "end_date": end_date},
            )

        market_df = await asyncio.to_thread(_enrich_with_fundamentals, expression, market_df, stock_codes, start_date, end_date)

        # T18c：投进程池前先过 MCP 闸门（阈值 QUANTGPT_MCP_MIN_FREE_MEM_MB，默认 400MB）；
        # 不足 → error_json(data_unavailable, retryable=true)，不投进程池也不返回半成品
        require_admission(channel="mcp")
        executor = get_executor()
        future = executor.submit_cpu_work(
            _run_backtest_in_process, market_df, expression, 5, holding_period,
            cost_rate=0,
            neutralize_industry=neutralize_industry, neutralize_cap=neutralize_cap,
        )
        result = await asyncio.to_thread(future.result, BACKTEST_TIMEOUT_SECONDS)
        factor_df = result.get("_factor_df")
        if factor_df is None or len(factor_df) < 100:
            return hard_error_json(
                "Insufficient factor data for anti-overfit analysis.", "data_unavailable", "run_anti_overfit",
                {"reason": "factor_rows_below_min", "min_rows": 100},
            )

        _result = await asyncio.to_thread(_run_ao, factor_df, holding_period)
        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)

    except Exception as e:
        logger.error(f"Anti-overfit failed: {traceback.format_exc()}")
        _error_msg = str(e)
        return error_json(e, "run_anti_overfit")
    finally:
        await complete_mcp_task(task_id, _result, _error_msg, expression)


@mcp.tool()
async def run_rolling_validation(
    expression: str,
    universe: str = "hs300",
    start_date: str | None = None,
    end_date: str | None = None,
    holding_period: int = 5,
    neutralize_industry: bool = True,
    neutralize_cap: bool = True,
) -> str:
    """对因子执行滚动验证(Walk-Forward)。

    将数据切分为多个 训练/验证/测试 窗口(默认 3年/1年/1年,步长3个月),
    计算每个窗口的 IC/IR,评估因子在样本外的衰减情况。

    Args:
        expression: 因子表达式
        universe: 股票池 (small_scale/hs300/csi500/csi1000/csi2000)
        start_date: 起始日期(默认 2014-01-01；建议≥5年数据)
        end_date: 结束日期（默认=本地最新数据日）
        holding_period: 持仓周期(交易日)
        neutralize_industry: 行业中性化(默认开启)
        neutralize_cap: 市值中性化(默认开启)

    Returns:
        JSON with composite score, per-window results, decay analysis.
    """
    start_date, end_date = _resolve_mcp_date_range(start_date, end_date)
    from .rolling_validator import run_rolling_validation as _run_rv

    task_id = await start_mcp_task("rolling_validation", expression, {
        "universe": universe, "start_date": start_date, "end_date": end_date,
        "holding_period": holding_period,
    })
    _error_msg = None
    _result = None
    try:
        market_df, stock_codes = await asyncio.to_thread(_fetch_data_for_market, universe, start_date, end_date)
        if market_df is None or len(market_df) == 0:
            return hard_error_json(
                "No market data available.", "data_unavailable", "run_rolling_validation",
                {"universe": universe, "start_date": start_date, "end_date": end_date},
            )

        market_df = await asyncio.to_thread(_enrich_with_fundamentals, expression, market_df, stock_codes, start_date, end_date)

        # T18c：投进程池前先过 MCP 闸门（阈值 QUANTGPT_MCP_MIN_FREE_MEM_MB，默认 400MB）；
        # 不足 → error_json(data_unavailable, retryable=true)，不投进程池也不返回半成品
        require_admission(channel="mcp")
        executor = get_executor()
        future = executor.submit_cpu_work(
            _run_backtest_in_process, market_df, expression, 5, holding_period,
            cost_rate=0,
            neutralize_industry=neutralize_industry, neutralize_cap=neutralize_cap,
        )
        result = await asyncio.to_thread(future.result, BACKTEST_TIMEOUT_SECONDS)
        factor_df = result.get("_factor_df")
        if factor_df is None or len(factor_df) < 100:
            return hard_error_json(
                "Insufficient factor data for rolling validation.", "data_unavailable", "run_rolling_validation",
                {"reason": "factor_rows_below_min", "min_rows": 100},
            )

        _result = await asyncio.to_thread(_run_rv, factor_df, holding_period)
        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)

    except Exception as e:
        logger.error(f"Rolling validation failed: {traceback.format_exc()}")
        _error_msg = str(e)
        return error_json(e, "run_rolling_validation")
    finally:
        await complete_mcp_task(task_id, _result, _error_msg, expression)


@mcp.tool()
async def wq_brain_submit(
    expression: str,
    tag: str,
    region: str = "USA",
    universe: str = "TOP3000",
    delay: int = 1,
    decay: int = 0,
    neutralization: str = "SUBINDUSTRY",
    truncation: float = 0.08,
    auto_submit: bool = False,
) -> str:
    """提交因子表达式到 WorldQuant BRAIN 平台进行真实模拟。

    与 run_backtest（本地 A 股回测）不同，此工具调用 WQ BRAIN 真实 API，
    在美股 TOP3000 等市场上评估因子。返回样本内/样本外指标和提交资格。

    需要在 .env 中配置 WQ_BRAIN_EMAIL 和 WQ_BRAIN_PASSWORD。

    Args:
        expression: FASTEXPR 表达式 (如 "rank(close/open)")
        tag: 提交者标识 (如 "agent-lowcorr-0506")，用于追踪哪个 agent 提交
        region: 市场区域 (当前仅 USA 可用)
        universe: WQ Universe (TOP3000, TOP500 等)
        delay: 信号延迟 (0 或 1)
        decay: Alpha 衰减 (0-20)
        neutralization: 中性化 (SUBINDUSTRY, INDUSTRY, SECTOR, MARKET, NONE)
        truncation: 权重截断 (0-0.5)
        auto_submit: 如果检查全部通过，自动提交到 WQ 审核

    Returns:
        JSON with IS/OOS metrics, alpha_id, checks, submittable status.
    """
    from .wq_brain_client import get_client
    from .wq_brain_client import is_configured as _wq_configured

    task_id = await start_mcp_task("wq_brain_submit", expression, {
        "expression": expression, "tag": tag, "region": region, "universe": universe,
        "delay": delay, "decay": decay, "neutralization": neutralization,
        "truncation": truncation, "auto_submit": auto_submit,
    })
    _error_msg = None
    _result = None
    try:
        if not _wq_configured():
            return hard_error_json(
                "WQ BRAIN 未配置 — 请设置 WQ_BRAIN_EMAIL 和 WQ_BRAIN_PASSWORD",
                "internal", "wq_brain_submit", {"reason": "wq_not_configured"},
            )

        client = get_client("primary")
        authenticated = await asyncio.to_thread(client.authenticate)
        if not authenticated:
            return hard_error_json(
                "WQ BRAIN 认证失败", "internal", "wq_brain_submit", {"reason": "wq_auth_failed"},
            )

        _result = await asyncio.to_thread(
            run_single_simulation, client,
            expression, region=region, universe=universe,
            delay=delay, decay=decay, neutralization=neutralization,
            truncation=truncation, auto_submit=auto_submit, tag=tag,
        )
        await asyncio.to_thread(client.close)

        if not _result.get("ok"):
            _error_msg = _result.get("error", "Simulation failed")
            return json.dumps(
                hard_error_payload(
                    _error_msg, "internal", "wq_brain_submit",
                    {"reason": "wq_simulation_failed", "wq_error": _result.get("error")},
                ),
                ensure_ascii=False,
            )

        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)

    except Exception as e:
        logger.error(f"WQ BRAIN submit failed: {traceback.format_exc()}")
        _error_msg = str(e)
        return error_json(e, "wq_brain_submit")
    finally:
        await complete_mcp_task(task_id, _result, _error_msg, expression)


@mcp.tool()
async def wq_brain_batch_submit(
    expression: str,
    tag: str,
    regions: list[str] | None = None,
    delays: list[int] | None = None,
    universes: list[str] | None = None,
    neutralizations: list[str] | None = None,
    decay: int = 0,
    truncation: float = 0.08,
    auto_submit: bool = False,
) -> str:
    """批量扫描因子表达式在多个参数组合下的 WQ BRAIN 表现。

    在 region × delay × universe × neutralization 的网格上逐一模拟，
    返回每个组合的 IS 指标和最优组合。适合找出同一表达式的最佳参数。

    Args:
        expression: FASTEXPR 表达式
        tag: 提交者标识 (如 "agent-lowcorr-0506")，用于追踪哪个 agent 提交
        regions: 市场区域列表 (默认 ["USA"])
        delays: 信号延迟列表 (默认 [1])
        universes: Universe 列表 (默认 ["TOP3000"])
        neutralizations: 中性化列表 (默认 ["SUBINDUSTRY"])
        decay: Alpha 衰减 (0-20, 共用)
        truncation: 权重截断 (0-0.5, 共用)
        auto_submit: 全部检查通过时自动提交

    Returns:
        JSON with per-combination results, best_fitness, submittable_count.
    """
    from .wq_brain_client import get_client
    from .wq_brain_client import is_configured as _wq_configured

    regions = regions or ["USA"]
    delays = delays or [1]
    universes = universes or ["TOP3000"]
    neutralizations = neutralizations or ["SUBINDUSTRY"]

    task_id = await start_mcp_task("wq_brain_batch", expression, {
        "expression": expression, "tag": tag,
        "regions": regions, "delays": delays, "universes": universes,
        "neutralizations": neutralizations, "decay": decay, "truncation": truncation,
        "auto_submit": auto_submit,
    })
    _error_msg = None
    _result = None
    try:
        if not _wq_configured():
            return hard_error_json(
                "WQ BRAIN 未配置 — 请设置 WQ_BRAIN_EMAIL 和 WQ_BRAIN_PASSWORD",
                "internal", "wq_brain_batch_submit", {"reason": "wq_not_configured"},
            )

        total = len(regions) * len(delays) * len(universes) * len(neutralizations)
        if total > 36:
            return hard_error_json(
                f"组合数 {total} 超过上限 36", "validation", "wq_brain_batch_submit",
                {"total": total, "max": 36},
            )

        client = get_client("primary")
        authenticated = await asyncio.to_thread(client.authenticate)
        if not authenticated:
            return hard_error_json(
                "WQ BRAIN 认证失败", "internal", "wq_brain_batch_submit", {"reason": "wq_auth_failed"},
            )

        _result = await asyncio.to_thread(
            run_batch_simulation, client, expression,
            regions=regions, delays=delays, universes=universes,
            neutralizations=neutralizations, decay=decay, truncation=truncation,
            auto_submit=auto_submit, tag=tag,
        )
        await asyncio.to_thread(client.close)

        if not _result.get("ok"):
            _error_msg = _result.get("error")
        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)

    except Exception as e:
        logger.error(f"WQ BRAIN batch failed: {traceback.format_exc()}")
        _error_msg = str(e)
        return error_json(e, "wq_brain_batch_submit")
    finally:
        await complete_mcp_task(task_id, _result, _error_msg, expression)


@mcp.tool()
async def wq_brain_submit_by_ids(
    alpha_ids: list[str],
    account: str = "primary",
) -> str:
    """批量提交已模拟的 alpha（通过 alpha_id 直接提交，无需重新模拟）。

    用于提交之前模拟过但未正式提交的 A 级 alpha。逐个处理，
    每个 alpha 等待 SC 检查结果（最长 120s）。

    Args:
        alpha_ids: 要提交的 alpha_id 列表（最多 50 个）
        account: WQ 账号（提交只能用 'primary'）

    Returns:
        JSON with per-alpha result (ACTIVE/SC_FAIL/TIMEOUT) and summary.
    """
    from .wq_brain_client import get_client
    from .wq_brain_client import is_configured as _wq_configured

    if account != "primary":
        return hard_error_json(
            "Alpha 提交仅允许 primary 账号", "validation", "wq_brain_submit_by_ids", {"account": account},
        )
    if not _wq_configured(account):
        return hard_error_json(
            "WQ BRAIN 未配置", "internal", "wq_brain_submit_by_ids", {"reason": "wq_not_configured"},
        )
    if len(alpha_ids) > 50:
        return hard_error_json(
            f"alpha_ids 数量 {len(alpha_ids)} 超过上限 50", "validation", "wq_brain_submit_by_ids",
            {"count": len(alpha_ids), "max": 50},
        )

    task_id = await start_mcp_task(
        "wq_brain_submit_by_ids",
        None,
        {"alpha_ids": alpha_ids, "account": account},
    )
    _result = None
    _error_msg = None

    try:
        client = get_client(account)
        authenticated = await asyncio.to_thread(client.authenticate)
        if not authenticated:
            _error_msg = "WQ BRAIN 认证失败"
            return hard_error_json(
                _error_msg, "internal", "wq_brain_submit_by_ids", {"reason": "wq_auth_failed"},
            )

        _result = await asyncio.to_thread(run_submit_by_ids, client, alpha_ids)
        await asyncio.to_thread(client.close)

        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        _error_msg = str(e)
        return error_json(e, "wq_brain_submit_by_ids")
    finally:
        await complete_mcp_task(task_id, _result, _error_msg)


@mcp.tool()
async def wq_brain_list_alphas(
    account: str = "primary",
    limit: int = 100,
    offset: int = 0,
    min_fitness: float | None = None,
    status_filter: str | None = None,
) -> str:
    """列出 WQ BRAIN 平台上的所有 alpha（包括已模拟未提交的）。

    可按 fitness 下限和状态过滤。返回 alpha_id、表达式、指标。

    Args:
        account: WQ 账号 ('primary' 或 'alt')
        limit: 返回数量上限（最大 100）
        offset: 分页偏移
        min_fitness: 最低 fitness 过滤（如 1.0 只看 A 级）
        status_filter: 状态过滤（如 'UNSUBMITTED' 或 'ACTIVE'）

    Returns:
        JSON with alpha list, each containing alpha_id, expression, metrics.
    """
    from .wq_brain_client import get_client
    from .wq_brain_client import is_configured as _wq_configured

    stage = "wq_brain_list_alphas"
    try:
        if not _wq_configured(account):
            return hard_error_json(
                f"WQ BRAIN 未配置 (account={account})", "internal", stage, {"reason": "wq_not_configured"},
            )

        client = get_client(account)
        authenticated = await asyncio.to_thread(client.authenticate)
        if not authenticated:
            return hard_error_json("WQ BRAIN 认证失败", "internal", stage, {"reason": "wq_auth_failed"})

        result = await asyncio.to_thread(
            run_list_alphas, client,
            limit=limit, offset=offset,
            min_fitness=min_fitness, status_filter=status_filter,
        )
        await asyncio.to_thread(client.close)

        if not result.get("ok"):
            message = result.get("error", "unknown")
            return json.dumps(
                hard_error_payload(message, "internal", stage, {"reason": "wq_query_failed", "wq_error": message}),
                ensure_ascii=False,
            )

        return json.dumps(result, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        logger.error(f"WQ BRAIN list failed: {traceback.format_exc()}")
        return error_json(e, stage)


@mcp.tool()
async def wq_brain_check_alphas(
    alpha_ids: list[str],
    account: str = "primary",
) -> str:
    """批量查询 alpha 在 WQ BRAIN 平台上的状态。

    返回每个 alpha 的状态（ACTIVE/UNSUBMITTED）、SC 检查结果、指标。

    Args:
        alpha_ids: 要查询的 alpha_id 列表（最多 50 个）
        account: WQ 账号 ('primary' 或 'alt')

    Returns:
        JSON with summary and per-alpha status.
    """
    from .wq_brain_client import get_client
    from .wq_brain_client import is_configured as _wq_configured

    stage = "wq_brain_check_alphas"
    try:
        if not _wq_configured(account):
            return hard_error_json(
                f"WQ BRAIN 未配置 (account={account})", "internal", stage, {"reason": "wq_not_configured"},
            )
        if len(alpha_ids) > 50:
            return hard_error_json(
                f"alpha_ids 数量 {len(alpha_ids)} 超过上限 50", "validation", stage,
                {"count": len(alpha_ids), "max": 50},
            )

        client = get_client(account)
        authenticated = await asyncio.to_thread(client.authenticate)
        if not authenticated:
            return hard_error_json("WQ BRAIN 认证失败", "internal", stage, {"reason": "wq_auth_failed"})

        result = await asyncio.to_thread(run_check_alphas, client, alpha_ids)
        await asyncio.to_thread(client.close)

        return json.dumps(result, ensure_ascii=False, indent=2, default=str)
    except Exception as e:
        logger.error(f"WQ BRAIN check failed: {traceback.format_exc()}")
        return error_json(e, stage)


@mcp.tool()
async def wq_brain_finalize_submissions(
    alpha_ids: list[str],
    account: str = "primary",
) -> str:
    """查询已提交 alpha 的最终 SC 检查结果。

    提交 alpha 后 SC 检查可能需要数小时。初次提交 SC 超时的 alpha 用此工具查询最终结果。
    会自动更新 DB 中已解决 alpha 的状态（ACTIVE / SC_FAIL）。

    Args:
        alpha_ids: 要查询最终状态的 alpha_id 列表（最多 100 个）
        account: WQ 账号 ('primary' 或 'alt')

    Returns:
        JSON: per-alpha final_status (ACTIVE/SC_FAIL/SC_PENDING/ERROR) + summary
    """
    task_id = await start_mcp_task("wq_brain_finalize", None, {
        "alpha_ids": alpha_ids[:10], "account": account, "total": len(alpha_ids),
    })
    _error_msg = None
    _result = None
    try:
        from .routes.wq_brain_batch import _finalize_alpha_statuses
        from .wq_brain_client import get_client
        from .wq_brain_client import is_configured as _wq_configured

        if not _wq_configured(account):
            return hard_error_json(
                f"WQ BRAIN 未配置 (account={account})", "internal", "wq_brain_finalize",
                {"reason": "wq_not_configured"},
            )
        if len(alpha_ids) > 100:
            return hard_error_json(
                f"alpha_ids 数量 {len(alpha_ids)} 超过上限 100", "validation", "wq_brain_finalize",
                {"count": len(alpha_ids), "max": 100},
            )

        client = get_client(account)
        authenticated = await asyncio.to_thread(client.authenticate)
        if not authenticated:
            return hard_error_json(
                "WQ BRAIN 认证失败", "internal", "wq_brain_finalize", {"reason": "wq_auth_failed"},
            )

        _result = await asyncio.to_thread(
            _finalize_alpha_statuses, client, alpha_ids, None,
        )

        await asyncio.to_thread(client.close)

        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)

    except Exception as e:
        _error_msg = str(e)
        logger.error(f"MCP wq_brain_finalize error: {traceback.format_exc()}")
        return error_json(e, "wq_brain_finalize")
    finally:
        await complete_mcp_task(task_id, _result, _error_msg)


@mcp.tool()
async def compute_factor_values(
    expression: str,
    universe: str = "csi500",
    start_date: str = "",
    end_date: str = "",
) -> str:
    """计算因子截面值 — 返回每个交易日所有股票的因子得分。

    用于下游组合构建、因子库上传或外部分析。
    输出格式: {trading_days, data: [{date, values: {symbol: score}, count}]}

    Args:
        expression: 因子表达式（如 rank(ts_mean(close/open, 10))）
        universe: 股票池（hs300 / csi500 / csi1000 / csi2000）
        start_date: 起始日期 YYYY-MM-DD（默认 end_date 前 365 天）
        end_date: 截止日期 YYYY-MM-DD（默认今天）
    """
    import numpy as np

    from .backtest import api_context
    from .expression_parser import parse_expression
    from .market_data import MarketDataFetcher, get_universe

    stage = "compute_factor_values"

    try:
        factor_fn = parse_expression(expression)
    except Exception as e:
        return error_json(e, stage)

    def _compute():
        from datetime import date, timedelta

        # T18c：这条工具路径不投进程池，但整池取数 + 全样本求值同样吃内存，
        # 与其余三个 MCP 入口用同一个闸门（不足 → error_json(data_unavailable, retryable=true)）
        require_admission(channel="mcp")
        with api_context():
            fetcher = MarketDataFetcher()
            stocks = get_universe(universe)
            if not stocks:
                raise McpToolError(
                    f"Empty universe: {universe}", error_code="data_unavailable", stage=stage,
                    details={"universe": universe},
                )

            end_dt = end_date or date.today().isoformat()
            if not start_date:
                start_dt = (date.fromisoformat(end_dt) - timedelta(days=365)).isoformat()
            else:
                start_dt = start_date

            d_start = date.fromisoformat(start_dt)
            d_end = date.fromisoformat(end_dt)
            if (d_end - d_start).days > 750:
                raise McpToolError(
                    "Date range too large (max 750 days)", error_code="validation", stage=stage,
                    details={"days": (d_end - d_start).days, "max_days": 750},
                )

            extra_days = 260
            fetch_start = (d_start - timedelta(days=extra_days)).isoformat()

            df = fetcher.fetch_stocks(stocks, fetch_start, end_dt)
            if df is None or df.empty:
                raise McpToolError(
                    "No market data available for this universe/date range",
                    error_code="data_unavailable", stage=stage,
                    details={"universe": universe, "start_date": start_dt, "end_date": end_dt},
                )

            try:
                factor_values = factor_fn(df)
            except Exception as e:
                raise McpToolError(
                    f"Expression evaluation failed: {e}", error_code="validation", stage=stage,
                ) from e

            df["factor_value"] = factor_values
            result_df = df[df["trade_date"] >= start_dt][["trade_date", "stock_code", "factor_value"]].copy()
            result_df = result_df.dropna(subset=["factor_value"])

            dates_data = []
            for trade_date, group in result_df.groupby("trade_date"):
                values = {}
                for _, row in group.iterrows():
                    val = row["factor_value"]
                    if np.isfinite(val):
                        values[row["stock_code"]] = round(float(val), 6)
                if values:
                    dates_data.append({
                        "date": str(trade_date),
                        "values": values,
                        "count": len(values),
                    })

            return {
                "expression": expression,
                "universe": universe,
                "start_date": start_dt,
                "end_date": end_dt,
                "trading_days": len(dates_data),
                "data": dates_data,
            }

    try:
        result = await asyncio.to_thread(_compute)
    except Exception as e:
        logger.error(f"compute_factor_values failed: {traceback.format_exc()}")
        return error_json(e, stage)

    return json.dumps(result, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# 批量研究（T29）：MCP `run_batch` 是批跑的唯一集成面（不新增 CLI / UI）
# ---------------------------------------------------------------------------

# 批次参数的缺省值：与 run_backtest 的默认口径一致（基准仍走 auto 配对解析）。
BATCH_DEFAULTS: dict = {
    "universe": "hs300",
    "benchmark": AUTO,
    "start_date": FACTOR_RESEARCH_MIN_DATE,
    "end_date": None,
    "n_groups": 5,
    "holding_period": 5,
}
BATCH_MAX_ITEMS = 50            # run_batch 的默认上限
BATCH_MAX_ITEMS_LIMIT = 500     # 单次调用允许显式抬到的上限
BATCH_PARAM_FIELDS = ("universe", "benchmark", "start_date", "end_date", "n_groups", "holding_period", "tag", "research_instruction")
BATCH_KEY_FIELDS = ("expression", "universe", "benchmark", "start_date", "end_date", "n_groups", "holding_period")
BATCH_RETRY_BACKOFF_SECONDS = 1.0
BATCH_TRANSIENT_ORDER = ("worker_crash", "memory", "timeout")


def _batch_envelope_error(payload: dict) -> str:
    """批次**没能开始**（plan 非法 / 超过 max_items）时也返回同一副批外壳：计数为 0、items 为空。

    调用方因此只需要处理一种返回形状。
    """
    envelope = {"ok": False, "total": 0, "completed": 0, "failed": 0, "invalid": 0, "resumed": 0, "items": []}
    envelope.update(payload)
    return json.dumps(envelope, ensure_ascii=False, default=str)


def _coerce_plan_entries(raw) -> list[dict]:
    """把 plan 归一成 [{expression, ...}]：数组元素可以是字符串或对象。"""
    if isinstance(raw, dict):
        for key in ("items", "plan", "expressions", "factors"):
            value = raw.get(key)
            if isinstance(value, list):
                raw = value
                break
        else:
            raise ValueError('plan_json 必须是 JSON 数组，或含 "items"/"plan" 数组的对象')
    if not isinstance(raw, list):
        raise ValueError("plan_json 必须是 JSON 数组（元素为表达式字符串或对象）")

    entries: list[dict] = []
    for position, element in enumerate(raw):
        if isinstance(element, str):
            entry = {"expression": element}
        elif isinstance(element, dict):
            entry = dict(element)
        else:
            raise ValueError(f"第 {position} 条既不是表达式字符串也不是对象：{type(element).__name__}")
        expression = str(entry.get("expression") or "").strip()
        if not expression:
            raise ValueError(f"第 {position} 条缺少 expression")
        entry["expression"] = expression
        entries.append(entry)

    if not entries:
        raise ValueError("plan 为空（至少需要一条表达式）")
    return entries


def batch_item_key(item: dict) -> str:
    """断点续跑用的条目指纹：表达式 + 全部会改变结果的参数。"""
    canonical = json.dumps(
        {field: item.get(field) for field in BATCH_KEY_FIELDS}, sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:16]


def normalize_batch_plan(plan_json, defaults: dict | None = None) -> list[dict]:
    """解析 + 参数合并（全局参数 ← 逐条参数优先），并给每条算好 key。

    抛 ValueError ⇒ 整批不跑（调用方返回 validation 错误）。
    """
    merged = {**BATCH_DEFAULTS, **{k: v for k, v in (defaults or {}).items() if v is not None}}
    merged["start_date"], merged["end_date"] = _resolve_mcp_date_range(
        merged.get("start_date"), merged.get("end_date")
    )
    raw = json.loads(plan_json) if isinstance(plan_json, str) else plan_json
    entries = _coerce_plan_entries(raw)

    normalized: list[dict] = []
    for position, entry in enumerate(entries):
        item = dict(merged)
        item.update({k: v for k, v in entry.items() if k in BATCH_PARAM_FIELDS and v is not None})
        item["expression"] = entry["expression"]
        item["index"] = position
        item["key"] = batch_item_key(item)
        normalized.append(item)
    return normalized


def _preflight_batch_item(item: dict) -> None:
    """提交前的确定性检查：任何一项不过就**不提交**（省一次进程池，也省一次取数）。

    非法项记 status="invalid"（error_code=validation），与「提交了但跑挂」的 status="failed" 分开。
    """
    if item["universe"] not in VALID_UNIVERSES:
        raise ValueError(f"universe 必须是 {sorted(VALID_UNIVERSES)} 之一，收到 {item['universe']!r}")

    range_error = date_range_error(item["start_date"], item["end_date"])
    if range_error:
        raise ValueError(range_error)

    try:
        n_groups = int(item["n_groups"])
        holding_period = int(item["holding_period"])
    except (TypeError, ValueError):
        raise ValueError("n_groups / holding_period 必须是整数")
    if not 2 <= n_groups <= 20:
        raise ValueError(f"n_groups 必须在 2-20 之间，收到 {n_groups}")
    if not 1 <= holding_period <= 250:
        raise ValueError(f"holding_period 必须在 1-250 之间，收到 {holding_period}")
    item["n_groups"], item["holding_period"] = n_groups, holding_period

    func = parse_expression(item["expression"], mode="local")
    func(_VALIDATION_DUMMY)  # 与 validate_expression 同一判据：解析 + 在样例帧上真跑一次


def _jsonable(value):
    """把 numpy / pandas 标量转成 JSON 干净的值（非有限数 ⇒ None，不写 NaN）。"""
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    item_getter = getattr(value, "item", None)
    if callable(item_getter):
        try:
            return _jsonable(item_getter())
        except Exception:
            pass
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return str(value)


def read_batch_ledger(ledger_path: str) -> dict[str, dict]:
    """读 ledger JSONL（断点文件可能被中断写过半行，坏行跳过不炸）。"""
    from pathlib import Path

    rows: dict[str, dict] = {}
    path = Path(ledger_path)
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            logger.warning("ledger 跳过坏行：%s", line[:120])
            continue
        if isinstance(row, dict) and row.get("key"):
            rows[row["key"]] = row
    return rows


def _append_batch_ledger_row(ledger_path: str, row: dict) -> None:
    """逐条追加（不批量写）：中途被杀最多丢最后一条，已完成的不会丢。"""
    from pathlib import Path

    path = Path(ledger_path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def _write_batch_summary(summary_path: str, items: list[dict]) -> None:
    from pathlib import Path

    columns = [
        "index", "expression", "status", "task_id", "attempts", "ic", "ic_ir", "ls_sharpe",
        "monotonicity", "sharpe", "max_drawdown", "score", "grade", "report_path",
        "report_status", "report_url", "error_code", "retryable", "error",
    ]
    path = Path(summary_path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for item in items:
            writer.writerow({column: item.get(column, "") for column in columns})


def _batch_item_base(entry: dict) -> dict:
    """每条记录的基础形状：字段先全部列出来，后续只填值（缺字段比多字段更难处理）。"""
    return {
        "index": entry["index"],
        "expression": entry["expression"],
        "tag": entry.get("tag"),
        "key": entry["key"],
        "status": "pending",
        "task_id": None,
        "attempts": 0,
        "universe": entry["universe"],
        "start_date": entry["start_date"],
        "end_date": entry["end_date"],
        "n_groups": entry["n_groups"],
        "holding_period": entry["holding_period"],
        "benchmark": entry["benchmark"],
        "ic": None,
        "ic_mean": None,
        "rank_ic_mean": None,
        "ic_ir": None,
        "ls_sharpe": None,
        "monotonicity": None,
        "sharpe": None,
        "max_drawdown": None,
        "score": None,
        "grade": None,
        "report_path": None,
        # T35：逐条也带报告状态（generating 期间 report_url 仍是 null，之后任务里会变 ready）
        "report_status": None,
        "report_url": None,
        "error": None,
        "error_code": None,
        "retryable": False,
    }


@mcp.tool()
async def iterate_factor(
    parent_task_id: str,
    n_candidates: int = 3,
    direction: str | None = None,
) -> str:
    """对已完成父任务跑一次自适应迭代（三阶段进化）。

    TrajectoryAnalyzer → MetaEvolutionSelector → Mutation（8 策略）/ Crossover：生成
    n_candidates 个新因子表达式，每个候选即时回测、评分并生成 HTML 报告。同步执行：
    调用返回时直接给出候选结果，不需要轮询任务。
    取数口径与 HTTP 迭代一致：基本面走本地 PIT，日期缺省 2014-01-01→本地最新数据日
    （父任务显式日期沿用），股票池按起始日时点取，基准按父任务股票池配对解析。

    Args:
        parent_task_id: 已完成（status=completed）任务的 id（run_backtest / score_factor / run_batch 产生）
        n_candidates: 候选数量，1–10（默认 3）
        direction: 迭代方向提示，如「加入量价信息」「增加低波暴露」（可选）

    Returns:
        JSON：parent_task_id / parent_expression / parent_score / parent_grade、task_id、
        candidates[]（expression / strategy_used / status / score / grade / report_url /
        report_status）、trajectory_summary（best_expression / best_score / strategy_counts）、
        score_only=false。失败返回统一错误信封；父任务缺失/未完成为 validation +
        details.reason=not_found/not_completed，行情不可用为 data_unavailable。
    """
    from . import iteration_service

    stage = "iterate_factor"

    # 参数校验在最前：越界不建任务、不取数、不投进程池
    try:
        n_candidates = iteration_service.validate_n_candidates(n_candidates)
    except iteration_service.IterationServiceError as e:
        return error_json(
            McpToolError(str(e), error_code="validation", stage=stage, details={**e.details, "reason": e.reason}),
            stage,
        )

    # 父任务必须是 completed：不存在/未完成都返回 validation，不抛裸异常、不建子任务
    try:
        parent = await iteration_service.load_parent_async(parent_task_id)
    except iteration_service.IterationServiceError as e:
        return error_json(
            McpToolError(str(e), error_code="validation", stage=stage, details={**e.details, "reason": e.reason}),
            stage,
        )
    parent_expression = parent["expression"]
    if not parent_expression:
        return hard_error_json(
            "父任务缺少表达式", "validation", stage,
            {"parent_task_id": parent_task_id, "reason": "missing_expression"},
        )

    # T18c：迭代连续投 N 个候选回测，闸门在建任务之前（不足 → data_unavailable, retryable=true）
    try:
        require_admission(channel="mcp")
    except Exception as e:
        return error_json(e, stage)

    # T39 谱系：params 写 parent_task_id / n_candidates / direction，result 带 trajectory_summary
    task_id = await start_mcp_task("iteration", parent_expression, {
        "parent_task_id": parent_task_id,
        "n_candidates": n_candidates,
        "direction": direction,
    })
    task = tasks[task_id]  # start_mcp_task 刚写入，必然在内存里
    task["status"] = "iterating"
    task["candidates"] = []
    task["candidates_total"] = n_candidates
    task["candidates_done"] = 0

    _error_msg = None
    _result = None

    def on_progress(done_count, candidate_result):
        task["candidates_done"] = done_count

    try:
        outcome = await asyncio.to_thread(
            iteration_service.run_iteration,
            parent_task_id, _MCP_USER_ID, n_candidates, direction, task_id, on_progress,
        )
        parent_meta = outcome["parent_meta"]
        _result = {
            "task_id": task_id,
            "parent_task_id": parent_task_id,
            "parent_expression": parent_meta["parent_expression"],
            "parent_score": parent_meta["parent_score"],
            "parent_grade": parent_meta["parent_grade"],
            "candidates": outcome["candidates"],
            "trajectory_summary": outcome["trajectory_summary"],
            "iteration_window": {
                "start_date": parent_meta["start_date"],
                "end_date": parent_meta["end_date"],
                "universe": parent_meta["universe"],
                "benchmark": parent_meta["benchmark"],
                "benchmark_source": parent_meta["benchmark_source"],
            },
            # 迭代候选带完整回测与报告：不是「仅评分」（score_only 徽标只认 true）
            "score_only": False,
        }
        return json.dumps(_result, ensure_ascii=False, indent=2, default=str)
    except iteration_service.NoMarketDataError as e:
        logger.error(f"Iterate factor data unavailable: {e}")
        _error_msg = str(e)
        return error_json(
            McpToolError(str(e), error_code="data_unavailable", stage=stage, details={**e.details, "reason": e.reason}),
            stage,
        )
    except iteration_service.IterationServiceError as e:
        logger.error(f"Iterate factor validation failed: {e}")
        _error_msg = str(e)
        return error_json(
            McpToolError(str(e), error_code="validation", stage=stage, details={**e.details, "reason": e.reason}),
            stage,
        )
    except Exception as e:
        logger.error(f"Iterate factor failed: {traceback.format_exc()}")
        _error_msg = str(e)
        return error_json(e, stage)
    finally:
        await complete_mcp_task(task_id, _result, _error_msg, parent_expression)
        if _result is not None:
            # 与 HTTP 迭代同一终态（task_type=iteration → iteration_completed），
            # select_candidate / 前端候选面板因此对 MCP 建的任务同样可用。
            current = tasks.get(task_id)
            if current is not None:
                current["status"] = "iteration_completed"
                current["candidates"] = _result["candidates"]
                current["candidates_done"] = len(_result["candidates"])
                try:
                    await persist_task_to_db_async(task_id, _MCP_USER_ID, current)
                except Exception as e:
                    logger.error(f"[{task_id}] persist iteration terminal status error: {e}")


@mcp.tool()
async def evolve_factors(
    parent_task_id: str,
    rounds: int = 2,
    candidates_per_round: int = 3,
    target_score: float = 80.0,
    direction: str | None = None,
    max_backtests: int = 12,
) -> str:
    """一次调用跑完「多轮进化 → 停止」闭环（T40，第 18 个工具）。

    对同一个因子最多跑 ``rounds`` 轮自适应迭代：第 1 轮从 ``parent_task_id`` 出发，之后每轮从
    上一轮**最优候选**的表达式/指标/评分继续。行情、日期、股票池、基准与 EvalProfile 只在
    本次调用里解析一次并复用到每一轮，所以进化前后的分数可比。任一停止条件成立就停：
    达到 ``target_score``；本轮没有新候选（全部失败或重复）；连续 2 轮提升 < 2 分（停滞）；
    ``max_backtests`` 用尽；否则跑满请求轮数。每轮建一个 MCP iteration 任务（与
    ``iterate_factor`` 同一形态），每条候选追加一行到 ``reports/evolution/<evolution_id>/lineage.jsonl``。

    Args:
        parent_task_id: 起点任务 id。可接两种状态：``completed``（读任务自身结果），或
            ``iteration_completed``（读它的最优成功候选——用于拿上一次的 ``final_best.task_id`` 续跑）
        rounds: 进化轮数，1–3（默认 2）
        candidates_per_round: 每轮候选数，1–5（默认 3）
        target_score: 达到该分数立即停（默认 80）
        direction: 迭代方向提示，如「加入量价信息」（可选，逐轮透传）
        max_backtests: 本次调用的回测次数硬上限，1–20（默认 12；每轮实际候选数 = min(candidates_per_round, 余量)）

    Returns:
        JSON：evolution_id / rounds_completed / stop_reason / budget{max_backtests,used,remaining} /
        budget_used / rounds[]（每轮 iteration_task_id、gain、strategy_counts、profile_version）/
        lineage[]（与 lineage.jsonl 同源）/ final_best{task_id,expression,score,grade,report_url,
        report_status} / profile_version / score_only=false。失败返回统一错误信封：参数越界与父任务
        不可用为 validation（details.reason 说明哪一种），行情不可用为 data_unavailable；异常时
        已完成轮次的 lineage 仍在盘上，details 里给 evolution_id 与 lineage_path。
    """
    from . import evolution_service, iteration_service

    stage = "evolve_factors"

    # 1) 参数校验在最前：越界不建任务、不取数、不投进程池
    try:
        evolve_params = evolution_service.validate_evolve_params(
            parent_task_id, rounds, candidates_per_round, target_score, direction, max_backtests,
        )
    except evolution_service.EvolutionValidationError as e:
        return error_json(
            McpToolError(str(e), error_code="validation", stage=stage, details={**e.details, "reason": e.reason}),
            stage,
        )

    # 2) 多轮会连投 candidates × rounds 次回测：闸门在取数之前（与 iterate_factor 同一道）
    try:
        require_admission(channel="mcp")
    except Exception as e:
        return error_json(e, stage)

    # 3) 起点状态 + 一次性取数 + 一次性口径解析（T40：多轮分数可比的唯一保证）
    try:
        initial_state = await iteration_service.load_evolution_parent_async(evolve_params.parent_task_id)
        market_df, _stock_codes, effective_params = await asyncio.to_thread(
            iteration_service.prepare_market_data, initial_state["expression"], initial_state["params"],
        )
        profile = iteration_service.resolve_profile(effective_params)
        initial_state = {**initial_state, "profile_version": profile.fingerprint()}
    except iteration_service.IterationServiceError as e:
        logger.error(f"Evolve factors parent rejected: {e}")
        return error_json(
            McpToolError(str(e), error_code="validation", stage=stage, details={**e.details, "reason": e.reason}),
            stage,
        )
    except Exception as e:
        logger.error(f"Evolve factors preparation failed: {traceback.format_exc()}")
        return error_json(e, stage)

    if market_df is None or len(market_df) == 0:
        return hard_error_json("无法获取行情数据", "data_unavailable", stage, {
            "parent_task_id": evolve_params.parent_task_id, "reason": "data_unavailable",
            "universe": effective_params.get("universe"), "start_date": effective_params.get("start_date"),
            "end_date": effective_params.get("end_date"),
        })

    frozen_snapshot = effective_params.get("eval_profile")
    round_payloads: list[dict] = []

    async def run_round(ctx: dict) -> dict:
        """一轮：建 MCP iteration 任务 → 从当前状态跑引擎 → 完成任务（与 iterate_factor 同形态）。"""
        state = ctx["state"]
        n_candidates = ctx["n_candidates"]
        parent_task_id_of_round = state.get("task_id")

        task_params = {
            "parent_task_id": parent_task_id_of_round,
            "evolution_id": ctx["evolution_id"],
            "evolution_round": ctx["round"],
            "n_candidates": n_candidates,
            "direction": evolve_params.direction,
            "target_score": evolve_params.target_score,
            "max_backtests": evolve_params.max_backtests,
            # 本轮实际用的窗口/基准写进 params：跨会话用 final_best.task_id 续跑时照它取数
            "universe": effective_params.get("universe"),
            "start_date": effective_params.get("start_date"),
            "end_date": effective_params.get("end_date"),
            "benchmark": effective_params.get("benchmark"),
            "benchmark_source": effective_params.get("benchmark_source"),
        }
        if isinstance(frozen_snapshot, dict):
            task_params["eval_profile"] = frozen_snapshot

        task_id = await start_mcp_task("iteration", state.get("expression"), task_params)
        task = tasks[task_id]
        task["status"] = "iterating"
        task["candidates"] = []
        task["candidates_total"] = n_candidates
        task["candidates_done"] = 0

        _result: dict | None = None
        _error_msg: str | None = None

        def on_progress(done_count, candidate_result):
            task["candidates_done"] = done_count

        try:
            outcome = await asyncio.to_thread(
                iteration_service.run_iteration_from_state,
                parent_expression=state.get("expression") or "",
                parent_metrics=state.get("metrics") or {},
                parent_score=float(state.get("score") or 0),
                parent_grade=state.get("grade") or "",
                params=effective_params,
                market_df=market_df,
                user_id=_MCP_USER_ID,
                n_candidates=n_candidates,
                direction=evolve_params.direction,
                task_id=task_id,
                on_progress=on_progress,
                parent_task_id=parent_task_id_of_round,
                profile=profile,
            )
            parent_meta = outcome["parent_meta"]
            _result = {
                "task_id": task_id,
                "evolution_id": ctx["evolution_id"],
                "evolution_round": ctx["round"],
                "parent_task_id": parent_task_id_of_round,
                "parent_expression": parent_meta["parent_expression"],
                "parent_score": parent_meta["parent_score"],
                "parent_grade": parent_meta["parent_grade"],
                "candidates": outcome["candidates"],
                "trajectory_summary": outcome["trajectory_summary"],
                "iteration_window": {
                    "start_date": parent_meta["start_date"],
                    "end_date": parent_meta["end_date"],
                    "universe": parent_meta["universe"],
                    "benchmark": parent_meta["benchmark"],
                    "benchmark_source": parent_meta["benchmark_source"],
                },
                "profile_version": parent_meta["profile_version"],
                # 迭代候选带完整回测与报告：不是「仅评分」
                "score_only": False,
            }
            round_payloads.append(_result)
            return {
                "iteration_task_id": task_id,
                "candidates": outcome["candidates"],
                "candidates_evaluated": len(outcome["candidates"]),
                "trajectory_summary": outcome["trajectory_summary"],
                "parent_meta": parent_meta,
                "payload": _result,
            }
        except Exception as e:
            _error_msg = str(e)
            raise
        finally:
            await complete_mcp_task(task_id, _result, _error_msg, state.get("expression"))
            if _result is not None:
                current = tasks.get(task_id)
                if current is not None:
                    current["status"] = "iteration_completed"
                    current["candidates"] = _result["candidates"]
                    current["candidates_done"] = len(_result["candidates"])
                    try:
                        await persist_task_to_db_async(task_id, _MCP_USER_ID, current)
                    except Exception as e:
                        logger.error(f"[{task_id}] persist evolution round error: {e}")

    try:
        result = await evolution_service.run_evolution_loop(
            params=evolve_params, initial_state=initial_state, run_round=run_round,
        )
    except evolution_service.EvolutionInterruptedError as e:
        cause = e.cause or e
        reason = getattr(cause, "reason", None)
        error_code = "data_unavailable" if isinstance(cause, iteration_service.NoMarketDataError) else (
            "validation" if isinstance(cause, iteration_service.IterationServiceError) else None
        )
        details = {
            "reason": reason or "evolution_interrupted",
            "evolution_id": e.partial.get("evolution_id"),
            "rounds_completed": e.partial.get("rounds_completed"),
            "budget_used": e.partial.get("budget_used"),
            "budget": e.partial.get("budget"),
            "lineage_path": e.partial.get("lineage_path"),
            "final_best": e.partial.get("final_best"),
        }
        logger.error(f"Evolve factors interrupted: {traceback.format_exc()}")
        if error_code is None:
            return error_json(cause, stage, details)
        return error_json(McpToolError(str(cause), error_code=error_code, stage=stage, details=details), stage)

    result["profile_version"] = profile.fingerprint()
    result["iteration_window"] = {
        "start_date": effective_params.get("start_date"),
        "end_date": effective_params.get("end_date"),
        "universe": effective_params.get("universe"),
        "benchmark": effective_params.get("benchmark"),
        "benchmark_source": effective_params.get("benchmark_source"),
    }
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)


async def _run_single_batch_item(
    entry: dict,
    *,
    include_report: bool,
    retry_transient: int,
    async_report: bool = True,
    lang: str = "zh",
) -> dict:
    """跑批里的**一条**：直连抽出的回测核心 `_execute_backtest_core`（不递归调 run_backtest 工具）。

    每条一个任务记录（与 HTTP 面同一张任务表）；瞬态错误按 `retry_transient` 重试，
    validation / data_unavailable 立刻返回（重试只是白烧一次进程池）。

    报告三态（T35）：`include_report=true` 同步渲染并写 `report_url`；否则 `async_report=true`
    走后台渲染（任务先 completed、`report_status="generating"`），`async_report=false` 才是 skipped。
    """
    from .benchmark_policy import resolve_benchmark

    item = _batch_item_base(entry)
    benchmark_name, benchmark_source = resolve_benchmark(entry["universe"], entry["benchmark"])
    task_id = await start_mcp_task("backtest", entry["expression"], {
        "universe": entry["universe"], "start_date": entry["start_date"], "end_date": entry["end_date"],
        "n_groups": entry["n_groups"], "holding_period": entry["holding_period"],
        "benchmark": benchmark_name, "benchmark_source": benchmark_source,
        "batch": True, "batch_key": entry["key"], "lang": normalize_lang(lang),
        "research_instruction": entry.get("research_instruction"),
    })
    item["task_id"] = task_id

    attempts_allowed = 1 + max(0, int(retry_transient))
    while True:
        item["attempts"] += 1
        try:
            core = await _execute_backtest_core(
                entry["expression"],
                universe=entry["universe"], start_date=entry["start_date"], end_date=entry["end_date"],
                n_groups=entry["n_groups"], holding_period=entry["holding_period"],
                benchmark_name=benchmark_name, benchmark_source=benchmark_source,
                include_report=include_report,
                user_id=_MCP_USER_ID,
            )
            scoring = _score_core(core)
            summary = core["backtest_summary"]
            metrics = core["metrics"]
            report_path = _stamp_report_path(core.get("report_path"), task_id)
            report_url = _report_url_for(report_path)
            if report_url:
                report_status = "ready"
            elif async_report:
                report_status = "generating"
            else:
                report_status = core.get("report_status") or "skipped"

            item.update({
                "status": "completed",
                "ic_mean": _jsonable(summary.get("ic_mean")),
                "rank_ic_mean": _jsonable(summary.get("rank_ic_mean")),
                "ic_ir": _jsonable(summary.get("ic_ir")),
                "ic": _jsonable(summary.get("ic_mean")) or _jsonable(summary.get("rank_ic_mean")),
                "ls_sharpe": _jsonable(summary.get("long_short_sharpe")),
                "monotonicity": _jsonable(summary.get("monotonicity_score")),
                "sharpe": _jsonable(metrics.get("sharpe")),
                "max_drawdown": _jsonable(metrics.get("max_drawdown")),
                "score": _jsonable(scoring.get("score")),
                "grade": scoring.get("grade"),
                "report_path": report_path,
                "report_status": report_status,
                "report_url": report_url,
                "benchmark": benchmark_name,
                "benchmark_source": benchmark_source,
            })
            await complete_mcp_task(task_id, {
                "backtest_summary": summary,
                "metrics": metrics,
                "wq_brain": (core.get("backtest") or {}).get("wq_brain"),
                "scoring": scoring,
                # T35：评级只有这一处来源，UI 与列表过滤读的都是 interpretation.rating
                "interpretation": _rating_payload(scoring),
                "report_url": report_url,
                "report_status": report_status,
                "report_error": None,
                # T36：批跑任务不是「仅评分」——报告要么已生成、要么在生成，要么是显式 skipped
                "score_only": False,
                "params": core["params"],
            }, None, entry["expression"])
            if report_status == "generating":
                await _schedule_mcp_report(task_id, core, lang)
            return item

        except Exception as exc:
            payload = error_payload(exc, "batch_item", {"index": entry["index"], "expression": entry["expression"]})
            item.update(payload)
            item["status"] = "failed"
            if is_transient(payload) and item["attempts"] < attempts_allowed:
                logger.warning(
                    "run_batch[%s] %s 第 %d 次失败（%s，可重试）→ 重试",
                    entry["index"], entry["expression"], item["attempts"], payload["error_code"],
                )
                await asyncio.sleep(BATCH_RETRY_BACKOFF_SECONDS)
                continue
            await complete_mcp_task(task_id, None, payload["error"], entry["expression"])
            return item


@mcp.tool()
async def run_batch(
    plan_json: str,
    universe: str | None = None,
    benchmark: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    n_groups: int | None = None,
    holding_period: int | None = None,
    max_items: int = BATCH_MAX_ITEMS,
    include_report: bool = False,
    async_report: bool = True,
    lang: str = "zh",
    ledger_path: str | None = None,
    summary_path: str | None = None,
    retry_transient: int = 1,
    research_instruction: str | None = None,
) -> str:
    """串行跑一批因子表达式（批量研究的唯一入口）。

    流程：解析 plan → **逐条预检**（parse_expression local 模式 + 池/日期/参数）→ 只提交合法项 →
    逐条串行回测（只算 metrics + scoring，默认不渲染 HTML）→ 逐条记录错误。
    一条失败不影响其余；瞬态错误（worker_crash / memory / timeout）按 `retry_transient` 重试，
    validation / data_unavailable 不重试。

    Args:
        plan_json: JSON 数组，元素是表达式字符串或对象
            （{"expression","universe","benchmark","start_date","end_date","n_groups","holding_period","tag"}；
            对象里的参数**优先于**下面的全局参数）
        universe/benchmark/start_date/end_date/n_groups/holding_period: 全局参数（不传 = 默认口径，
            benchmark 默认 auto = 随股票池配对）
        max_items: 单次最多几条（默认 50，硬上限 500）；超限整批不跑
        include_report: true 时每条**同步**渲染 QuantStats HTML（慢，任务 completed 前完成）
        async_report: include_report=false 时是否**后台**渲染报告（默认 true：任务先 completed、
            result.report_status="generating"，渲染完成后变 "ready" 并写 result.report_url）。
            false 才是完全跳过（report_status="skipped"），只要指标不要报告时用这条。
        lang: 报告语言 zh（默认）/ en
        ledger_path: 可选 JSONL 台账；已存在的 completed 条目下次调用直接跳过（断点续跑）
        summary_path: 可选 CSV 汇总（每条一行）
        retry_transient: 每条瞬态错误的重试次数（默认 1；0 = 不重试）

    Returns:
        JSON: {ok, total, completed, failed, invalid, resumed, items:[{index, expression, status, task_id,
        ic, ls_sharpe, score, grade, report_status, report_url, error, error_code, retryable, attempts}],
        ledger_path?, summary_path?, error?, error_code?, retryable?, stage?, details?}
        ok=true 只在整个计划全部完成时成立；有条目失败时 ok=false，但这一批已经跑完。
        每条的 report_status 在异步渲染期间可能仍是 "generating"：最终状态读任务详情
        （GET /api/v1/tasks/{task_id}），那里会在渲染完成时变成 ready。
    """
    overrides = {
        "universe": universe, "benchmark": benchmark, "start_date": start_date, "end_date": end_date,
        "n_groups": n_groups, "holding_period": holding_period,
        "research_instruction": research_instruction,
    }

    try:
        report_lang = normalize_lang(lang)
    except ValueError as exc:
        return _batch_envelope_error(error_payload(exc, "validate_args"))

    try:
        limit = int(max_items)
    except (TypeError, ValueError):
        return _batch_envelope_error(error_payload(
            ValueError(f"max_items 必须是整数，收到 {max_items!r}"), "normalize_plan"))
    if not 1 <= limit <= BATCH_MAX_ITEMS_LIMIT:
        return _batch_envelope_error(hard_error_payload(
            f"max_items 必须在 1-{BATCH_MAX_ITEMS_LIMIT} 之间，收到 {limit}", "validation", "normalize_plan",
            {"max_items": limit},
        ))

    try:
        entries = normalize_batch_plan(plan_json, overrides)
    except Exception as exc:
        logger.warning(f"run_batch plan 解析失败: {exc}")
        return _batch_envelope_error(error_payload(exc, "normalize_plan"))

    if len(entries) > limit:
        return _batch_envelope_error(hard_error_payload(
            f"批量条目数 {len(entries)} 超过 max_items={limit}"
            f"（分批提交，或显式提高 max_items，上限 {BATCH_MAX_ITEMS_LIMIT}）",
            "validation", "normalize_plan", {"count": len(entries), "max_items": limit},
        ))

    batch_task_id = await start_mcp_task("batch", None, {
        "count": len(entries), "research_instruction": research_instruction, "universe": universe, "start_date": start_date, "end_date": end_date,
        "benchmark": benchmark, "n_groups": n_groups, "holding_period": holding_period,
        "max_items": limit, "include_report": include_report,
        "async_report": async_report, "lang": report_lang,
        "ledger_path": ledger_path, "summary_path": summary_path, "retry_transient": retry_transient,
    })

    done_rows = read_batch_ledger(ledger_path) if ledger_path else {}

    items: list[dict] = []
    completed = failed = invalid = resumed = 0
    failure_codes: dict[str, int] = {}

    def _count_failure(payload: dict) -> None:
        code = payload.get("error_code") or "internal"
        failure_codes[code] = failure_codes.get(code, 0) + 1

    try:
        for entry in entries:
            previous = done_rows.get(entry["key"])
            if previous is not None and previous.get("status") == "completed":
                item = _batch_item_base(entry)
                item.update({
                    "status": "skipped_existing",
                    "task_id": previous.get("task_id"),
                    "ic": _jsonable(previous.get("ic")),
                    "ls_sharpe": _jsonable(previous.get("ls_sharpe")),
                    "score": _jsonable(previous.get("score")),
                    "grade": previous.get("grade"),
                    "report_status": previous.get("report_status"),
                    "report_url": previous.get("report_url"),
                })
                items.append(item)
                completed += 1
                resumed += 1
                continue

            try:
                _preflight_batch_item(entry)
            except Exception as exc:
                item = _batch_item_base(entry)
                item.update(error_payload(exc, "preflight"))
                item["status"] = "invalid"
                items.append(item)
                invalid += 1
                _count_failure(item)
                # 非法项不写 ledger：它没有“跑到一半”的状态可恢复，重跑一次预检是零成本的，
                # 写进去只会让每次续跑都多出一行同样的记录（summary CSV 已经留了完整记录）。
                continue

            item = await _run_single_batch_item(
                entry,
                include_report=include_report,
                retry_transient=retry_transient,
                async_report=async_report,
                lang=report_lang,
            )
            items.append(item)
            if item["status"] == "completed":
                completed += 1
            else:
                failed += 1
                _count_failure(item)
            if ledger_path:
                _append_batch_ledger_row(ledger_path, {**item, "finished_at": time.time()})

        if summary_path:
            _write_batch_summary(summary_path, items)

        ok = failed == 0 and invalid == 0 and completed == len(entries)
        result: dict = {
            "ok": ok,
            "total": len(entries),
            "completed": completed,
            "failed": failed,
            "invalid": invalid,
            "resumed": resumed,
            "items": items,
            # 本次批次的报告策略：items[].report_status 只是投递交付那一刻的状态，
            # async 模式下最终状态要读任务详情（GET /api/v1/tasks/{task_id}）
            "report_mode": "sync" if include_report else ("async" if async_report else "skipped"),
            "report_lang": report_lang,
        }
        if failure_codes:
            result["failure_codes"] = failure_codes
        if ledger_path:
            result["ledger_path"] = ledger_path
        if summary_path:
            result["summary_path"] = summary_path
        if not ok:
            # 批次层面的 error_code：先看有没有瞬态（那才是“可以再投一次”的信号），
            # 否则取出现最多的那个码（通常就是 validation —— 改表达式才有用）。
            transient_hit = next((code for code in BATCH_TRANSIENT_ORDER if code in failure_codes), None)
            dominant = max(failure_codes.items(), key=lambda kv: kv[1])[0] if failure_codes else "internal"
            result["error"] = (
                f"批次 {len(entries)} 条：完成 {completed}，失败 {failed}，非法 {invalid}，"
                f"跳过已完成 {resumed}（逐条原因见 items）"
            )
            result["error_code"] = transient_hit or dominant
            result["retryable"] = transient_hit is not None
            result["stage"] = "run_batch"
            result["details"] = {"failure_codes": failure_codes}

        await complete_mcp_task(batch_task_id, result, None if ok else result.get("error"), None)
        return json.dumps(result, ensure_ascii=False, indent=2, default=str)

    except Exception as exc:
        logger.error(f"run_batch failed: {traceback.format_exc()}")
        payload = error_payload(exc, "run_batch", {"completed": completed, "failed": failed, "invalid": invalid})
        await complete_mcp_task(batch_task_id, {"items": items, **payload}, payload["error"], None)
        envelope = {
            "ok": False,
            "total": len(entries),
            "completed": completed,
            "failed": failed,
            "invalid": invalid,
            "resumed": resumed,
            "items": items,
        }
        if ledger_path:
            envelope["ledger_path"] = ledger_path
        envelope.update(payload)
        return json.dumps(envelope, ensure_ascii=False, default=str)


# Operator documentation fallback
_OPERATORS_DOC = """
因子表达式操作符:

一元函数: rank, zscore, sign, log, abs, scale, tanh, sigmoid, exp, sqrt
时序函数: ts_mean, ts_std, ts_max, ts_min, ts_sum, ts_shift, ts_delta, ts_rank, ts_argmax, ts_argmin, decay_linear, product
  用法: ts_mean(close, 20) — 20日均值
双列时序: ts_corr(col1, col2, N), ts_cov(col1, col2, N)
二元函数: power, max, min
条件函数: clip(expr, lo, hi), where(cond, true_val, false_val)
算术运算: +, -, *, /, ^
比较运算: >, <, >=, <=, ==, !=
特殊变量: vwap, returns, adv{N} (如 adv20)
可用列名: open, high, low, close, volume, amount, pct_change
别名: delta=ts_delta, delay=ts_shift, correlation=ts_corr, covariance=ts_cov
"""
