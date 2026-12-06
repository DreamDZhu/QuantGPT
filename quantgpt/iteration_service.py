"""T39：迭代任务编排服务（HTTP /iterate 与 MCP iterate_factor 共用）.

把原先写在 ``routes/iteration_routes.py`` 里的编排抽出来：
``load_parent``（内存→DB）→ ``prepare_market_data``（取行情 + 基本面增列 + 基准解析）→
``generate_iteration_candidates`` → 轨迹摘要。引擎（评分 / 算子 / 8 突变策略 /
crossover）原样调用，本模块只做编排与取数口径。

取数口径与 HTTP 回测、MCP 工具一致（T38）：

- 日期缺省 ``2014-01-01 → default_end_date()``；父任务 params 里有显式日期则沿用，不覆盖；
- 股票池按 ``start_date`` 时点取（``get_universe(date=start_date)``）；
- 基本面增列只走 :func:`quantgpt.fundamental_data.enrich_market_data`
  （``QUANTGPT_FUNDAMENTALS_SOURCE=pit`` 严格 PIT；``auto`` 本地 PIT 优先），
  本服务不直接调任何 baostock 取数函数；
- 基准沿用父任务 params 里的显式基准；没有则按父任务股票池 + 冻结口径配对解析。

谱系（T40 的输入）：任务 ``params`` 带 ``parent_task_id / n_candidates / direction``，
``result`` 带 ``parent_*`` 与 ``trajectory_summary``（best_expression / best_score /
strategy_counts），跨任务的父子与策略统计因此可查。
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any, Callable

import pandas as pd

from .benchmark_policy import resolve_benchmark
from .eval_profile import DEFAULT_PROFILE, EvalProfile, read_frozen_snapshot
from .iteration import compute_factor_score, generate_iteration_candidates
from .market_data import MarketDataFetcher, get_universe
from .schemas import FACTOR_RESEARCH_MIN_DATE, default_end_date
from .task_store import main_loop, tasks
from .trajectory_analyzer import analyze_trajectory

logger = logging.getLogger(__name__)

#: n_candidates 的合法区间（与 HTTP IterateRequest 的 ge/le 一致）
N_CANDIDATES_MIN = 1
N_CANDIDATES_MAX = 10


# ---- 错误（HTTP 沿用原文案；MCP 层按 reason 映射到错误信封） ----------------

class IterationServiceError(ValueError):
    """迭代编排层的可归因错误。message 保持旧 HTTP 文案，reason 给 MCP 映射用。"""

    reason = "validation"

    def __init__(self, message: str, *, reason: str | None = None, details: dict | None = None):
        super().__init__(message)
        if reason:
            self.reason = reason
        self.details = dict(details or {})


class ParentTaskNotFoundError(IterationServiceError):
    reason = "not_found"


class ParentTaskNotCompletedError(IterationServiceError):
    reason = "not_completed"


class ParentMissingExpressionError(IterationServiceError):
    reason = "missing_expression"


class InvalidCandidateCountError(IterationServiceError):
    reason = "invalid_n_candidates"


class NoMarketDataError(IterationServiceError):
    reason = "data_unavailable"


# ---- 参数校验 ---------------------------------------------------------------

def validate_n_candidates(n_candidates: Any) -> int:
    if isinstance(n_candidates, bool) or not isinstance(n_candidates, int):
        raise InvalidCandidateCountError(
            f"n_candidates 必须是 {N_CANDIDATES_MIN}–{N_CANDIDATES_MAX} 之间的整数（收到 {n_candidates!r}）",
            details={"n_candidates": n_candidates},
        )
    if n_candidates < N_CANDIDATES_MIN or n_candidates > N_CANDIDATES_MAX:
        raise InvalidCandidateCountError(
            f"n_candidates 必须在 {N_CANDIDATES_MIN}–{N_CANDIDATES_MAX} 之间（收到 {n_candidates}）",
            details={"n_candidates": n_candidates, "min": N_CANDIDATES_MIN, "max": N_CANDIDATES_MAX},
        )
    return n_candidates


# ---- 父任务加载（内存 → DB） -------------------------------------------------

def _parent_from_memory(task: dict) -> dict:
    return {
        "task_id": task.get("task_id"),
        "user_id": str(task.get("user_id")) if task.get("user_id") is not None else None,
        "status": task.get("status"),
        "expression": task.get("expression") or "",
        "result": task.get("result") or {},
        "params": dict(task.get("result", {}).get("params") or {}),
    }


def _load_parent_row(parent_task_id: str, user_id: str | None) -> dict | None:
    """从 DB 读父任务行（测试接缝：单测直接 monkeypatch 本函数）。

    从任意线程安全调用：主事件循环活着就走 ``run_coroutine_threadsafe``（与旧路由一致），
    否则自己开一个临时 loop。
    """
    from sqlalchemy import select

    from .db import _get_session_factory
    from .models import Task as TaskModel

    async def _fetch() -> dict | None:
        factory = _get_session_factory()
        async with factory() as session:
            stmt = select(TaskModel).where(TaskModel.id == parent_task_id)
            if user_id:
                stmt = stmt.where(TaskModel.user_id == user_id)
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                return None
            result = row.result or {}
            return {
                "task_id": row.id,
                "user_id": str(row.user_id),
                "status": row.status,
                "expression": row.expression or "",
                "result": result,
                "params": dict(result.get("params") or {}),
            }

    loop = main_loop
    if loop is not None and loop.is_running():
        future = asyncio.run_coroutine_threadsafe(_fetch(), loop)
        try:
            return future.result(timeout=10)
        except Exception as e:
            logger.error(f"[iteration_service] fetch parent {parent_task_id} from DB failed: {e}")
            return None
    return asyncio.run(_fetch())


def load_parent(parent_task_id: str, user_id: str | None = None) -> dict:
    """读父任务：先内存（服务重启前跑过的任务），后 DB；校验 completed。

    ``user_id`` 只用于 DB 查询的归属过滤；HTTP 面在路由入口已经校验过归属，
    后台线程与 MCP 都不需要再过滤（与旧 ``_run_iteration_task`` 行为一致）。
    """
    task = tasks.get(parent_task_id)
    if task is not None:
        parent = _parent_from_memory(task)
    else:
        parent = _load_parent_row(parent_task_id, user_id)
        if parent is None:
            raise ParentTaskNotFoundError(
                "父任务未完成或不存在",
                details={"parent_task_id": parent_task_id, "reason": "not_found"},
            )
    if parent.get("status") != "completed":
        raise ParentTaskNotCompletedError(
            "父任务未完成或不存在",
            details={"parent_task_id": parent_task_id, "status": parent.get("status"), "reason": "not_completed"},
        )
    return parent


# ---- 取数窗口与行情/基本面（PIT 口径） --------------------------------------

def resolve_iteration_window(parent_params: dict) -> tuple[str, str]:
    """迭代取数窗口：父任务显式日期优先；缺省 = 研究下限 → 本地最新数据日。"""
    params = parent_params or {}
    start_date = params.get("start_date") or FACTOR_RESEARCH_MIN_DATE
    end_date = params.get("end_date") or default_end_date()
    return start_date, end_date


def _profile_from_params(params: dict) -> EvalProfile:
    """与 routes.eval_profiles.profile_from_task 同逻辑（引擎层实现，避免 service→routes）。"""
    snapshot = read_frozen_snapshot({"params": params})
    if not snapshot:
        return DEFAULT_PROFILE
    try:
        return EvalProfile.from_payload(snapshot["payload"])
    except Exception as exc:  # pragma: no cover - 与路由侧同样只降级
        logger.warning("[iteration_service] 任务冻结口径无法解析，回退内置默认口径: %s", exc)
        return DEFAULT_PROFILE


def prepare_market_data(expression: str, parent_params: dict) -> tuple[pd.DataFrame | None, list[str], dict]:
    """取父任务口径的行情 + 基本面增列，返回 ``(market_df, stock_codes, effective_params)``。

    - 日期走 :func:`resolve_iteration_window`（2014-01-01→最新，显式日期不被覆盖）；
    - 股票池按 start_date 时点取；
    - 基本面只经 ``enrich_market_data``（PIT 优先；本函数不碰 baostock）；
    - effective_params 把解析后的日期与基准写回，供引擎与任务 params 复用。
    """
    start_date, end_date = resolve_iteration_window(parent_params)
    universe = (parent_params or {}).get("universe") or "hs300"

    stock_codes = get_universe(universe, date=start_date)
    fetcher = MarketDataFetcher()
    market_df = fetcher.fetch_stocks(stock_codes, start_date, end_date)

    from .fundamental_data import detect_fundamental_vars, enrich_market_data

    if market_df is not None and len(market_df) > 0:
        fund_vars = detect_fundamental_vars(expression)
        if fund_vars:
            logger.info(f"[iteration_service] enriching with fundamentals (PIT 口径): {fund_vars}")
            market_df = enrich_market_data(market_df, fund_vars, stock_codes, start_date, end_date)

    benchmark_name, benchmark_source = resolve_benchmark(
        universe, (parent_params or {}).get("benchmark"), _profile_from_params(parent_params or {})
    )
    effective_params = {
        **(parent_params or {}),
        "universe": universe,
        "start_date": start_date,
        "end_date": end_date,
        "benchmark": benchmark_name,
        "benchmark_source": benchmark_source,
    }
    return market_df, stock_codes, effective_params


# ---- 轨迹摘要（谱系可查，T40 的输入） ----------------------------------------

def summarize_trajectory(parent_meta: dict, candidates: list[dict]) -> dict:
    """把「父任务 + 本次候选」拼成一条轨迹，返回可入库的摘要。

    best_* 用引擎同款 :func:`analyze_trajectory` 计算；strategy_counts 只统计候选的
    strategy_used（父任务记为 parent，不计入策略分布）。
    """
    trajectory: list[dict] = [{
        "expression": parent_meta.get("parent_expression", ""),
        "score": parent_meta.get("parent_score", 0) or 0,
        "strategy": "parent",
    }]
    strategy_counts: Counter[str] = Counter()
    for c in candidates:
        strategy = c.get("strategy_used") or "unknown"
        strategy_counts[strategy] += 1
        trajectory.append({
            "expression": c.get("expression", ""),
            "score": c.get("score", 0) or 0,
            "metrics": c.get("metrics", {}),
            "strategy": strategy,
        })
    metrics = analyze_trajectory(trajectory)
    return {
        "best_expression": metrics.best_expression,
        "best_score": metrics.best_score,
        "strategy_counts": dict(strategy_counts),
        "num_candidates": len(candidates),
        "num_iterations": metrics.num_iterations,
    }


def _ensure_report_status(candidates: list[dict]) -> list[dict]:
    """候选的报告三态收口：成功且有报告文件 = ready，其余 = skipped（HTTP 契约不变）。"""
    for c in candidates:
        if c.get("status") == "success" and c.get("report_filename"):
            c.setdefault("report_status", "ready")
        else:
            c.setdefault("report_status", "skipped")
            if c.get("status") != "success":
                c.setdefault("report_url", None)
    return candidates


# ---- 编排主入口 --------------------------------------------------------------

def run_iteration(
    parent_task_id: str,
    user_id: str,
    n_candidates: int = 3,
    direction: str | None = None,
    task_id: str = "",
    on_progress: Callable[[int, dict], None] | None = None,
) -> dict:
    """对已完成父任务跑一次自适应迭代，返回 ``candidates + trajectory_summary + parent_meta``。

    引擎入口仍是 :func:`quantgpt.iteration.generate_iteration_candidates`（三阶段进化
    不变）；这里只负责父任务校验、取数（PIT/默认日期）与结果整形。
    """
    validate_n_candidates(n_candidates)
    parent = load_parent(parent_task_id)
    parent_expression = parent["expression"]
    if not parent_expression:
        raise ParentMissingExpressionError(
            "父任务缺少表达式", details={"parent_task_id": parent_task_id, "reason": "missing_expression"}
        )

    market_df, _stock_codes, effective_params = prepare_market_data(parent_expression, parent["params"])
    if market_df is None or len(market_df) == 0:
        raise NoMarketDataError(
            "无法获取行情数据",
            details={"parent_task_id": parent_task_id, "universe": effective_params.get("universe"),
                     "start_date": effective_params.get("start_date"), "end_date": effective_params.get("end_date")},
        )

    parent_result = parent["result"]
    parent_backtest_summary = parent_result.get("backtest_summary", {})
    parent_report_metrics = parent_result.get("metrics", {})
    parent_scoring = compute_factor_score(parent_backtest_summary, parent_report_metrics)

    candidates = generate_iteration_candidates(
        parent_expression=parent_expression,
        parent_metrics={
            "backtest_summary": parent_backtest_summary,
            "report_metrics": parent_report_metrics,
        },
        parent_score=parent_scoring["score"],
        parent_grade=parent_scoring["grade"],
        params=effective_params,
        market_df=market_df,
        user_id=user_id,
        n_candidates=n_candidates,
        max_concurrent=50,
        on_progress=on_progress,
        task_id=task_id,
        direction=direction,
    )
    candidates = _ensure_report_status(candidates)

    parent_meta = {
        "parent_task_id": parent_task_id,
        "parent_expression": parent_expression,
        "parent_score": parent_scoring["score"],
        "parent_grade": parent_scoring["grade"],
        "start_date": effective_params["start_date"],
        "end_date": effective_params["end_date"],
        "universe": effective_params["universe"],
        "benchmark": effective_params["benchmark"],
        "benchmark_source": effective_params["benchmark_source"],
        "n_candidates": n_candidates,
        "direction": direction,
    }
    trajectory_summary = summarize_trajectory(parent_meta, candidates)
    return {"candidates": candidates, "trajectory_summary": trajectory_summary, "parent_meta": parent_meta}
