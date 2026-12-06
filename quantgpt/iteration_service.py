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

T40 补的两件事：

- **口径一致**：父评分与候选评分都用父任务 ``params.eval_profile`` 里冻结的
  :class:`~quantgpt.eval_profile.EvalProfile`（无快照的旧任务仍是 ``DEFAULT_PROFILE``，
  行为不变），候选结果带 ``profile_version``，进化前后的分数因此可比；
- **多轮状态接口**：:func:`run_iteration_from_state` 从「表达式 + 指标 + 分数 + 参数 + 行情」
  继续跑一轮（不读父任务、不重复取数），:func:`load_evolution_parent` 把
  ``completed`` 或 ``iteration_completed`` 任务整形成可续跑的状态 —— ``evolve_factors``
  的多轮循环与跨会话续跑都建立在这两个接口上。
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


class NoUsableCandidateError(IterationServiceError):
    """T40：把「上一轮迭代任务」当父任务时，它没有任何可进化的成功候选。"""

    reason = "no_usable_candidate"


#: T40：evolve_factors 能接的父任务状态。``iteration_completed`` 是**显式列出**的合法父态
#: （它不是 completed，被这样接住时读的是它的最优候选），不是把两种状态混为一谈。
ITERATION_PARENT_STATUSES: tuple[str, ...] = ("completed", "iteration_completed")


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


async def _fetch_parent_row(parent_task_id: str, user_id: str | None) -> dict | None:
    """在当前事件循环里读父任务行（测试接缝：单测直接 monkeypatch 本函数）。"""
    from sqlalchemy import select

    from .db import _get_session_factory
    from .models import Task as TaskModel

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
            # T40：任务自身的 params（HTTP/MCP 迭代任务把窗口与口径写在这里）
            "task_params": dict(row.params or {}),
            "candidates": (result.get("candidates") or []),
        }


def _load_parent_row(parent_task_id: str, user_id: str | None) -> dict | None:
    """同步入口（HTTP 后台线程 / 脚本）：把 :func:`_fetch_parent_row` 投到主循环或临时 loop。

    MCP 工具请走 :func:`load_parent_async` / :func:`load_evolution_parent_async`：
    它们本来就在事件循环里，跨 loop 投协程会撞上「Future attached to a different loop」。
    """
    loop = main_loop
    if loop is not None and loop.is_running():
        future = asyncio.run_coroutine_threadsafe(_fetch_parent_row(parent_task_id, user_id), loop)
        try:
            return future.result(timeout=10)
        except Exception as e:
            logger.error(f"[iteration_service] fetch parent {parent_task_id} from DB failed: {e}")
            return None
    return asyncio.run(_fetch_parent_row(parent_task_id, user_id))



def _checked_parent(parent: dict | None, parent_task_id: str) -> dict:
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


def load_parent(parent_task_id: str, user_id: str | None = None) -> dict:
    """读父任务（同步入口）：先内存（服务重启前跑过的任务），后 DB；校验 completed。

    ``user_id`` 只用于 DB 查询的归属过滤；HTTP 面在路由入口已经校验过归属，
    后台线程与 MCP 都不需要再过滤（与旧 ``_run_iteration_task`` 行为一致）。
    """
    task = tasks.get(parent_task_id)
    if task is not None:
        return _checked_parent(_parent_from_memory(task), parent_task_id)
    return _checked_parent(_load_parent_row(parent_task_id, user_id), parent_task_id)


async def load_parent_async(parent_task_id: str, user_id: str | None = None) -> dict:
    """:func:`load_parent` 的 async 版（MCP 工具用）：在当前事件循环里读，不把协程投到别的 loop。"""
    task = tasks.get(parent_task_id)
    if task is not None:
        return _checked_parent(_parent_from_memory(task), parent_task_id)
    return _checked_parent(await _fetch_parent_row(parent_task_id, user_id), parent_task_id)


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


# ---- 口径与父状态整形（T40：多轮进化的输入） ---------------------------------

def resolve_profile(params: dict | None) -> EvalProfile:
    """公开入口：任务 params 里冻结的口径；没有快照就是 DEFAULT_PROFILE。"""
    return _profile_from_params(params or {})


def _metrics_from_result(result: dict | None) -> tuple[dict, dict]:
    result = result or {}
    return dict(result.get("backtest_summary") or {}), dict(result.get("metrics") or {})


def _report_fields(result: dict | None) -> tuple[str | None, str]:
    result = result or {}
    url = result.get("report_url") or (f"/api/v1/reports/{result['report_filename']}" if result.get("report_filename") else None)
    return url, ("ready" if url else "skipped")


def parent_state_from_task(parent: dict, profile: EvalProfile | None = None) -> dict:
    """completed 任务 → 可继续进化的状态（expression / metrics / score / grade / params）。

    评分照任务**冻结**的口径重算（与 ``run_iteration`` 旧行为一致：父评分来自父 params 里的
    快照，不是当前 active/默认口径）。
    """
    params = dict(parent.get("params") or {})
    prof = profile or _profile_from_params(params)
    backtest_summary, report_metrics = _metrics_from_result(parent.get("result"))
    scoring = compute_factor_score(backtest_summary, report_metrics, profile=prof)
    report_url, report_status = _report_fields(parent.get("result"))
    return {
        "task_id": parent.get("task_id"),
        "status": parent.get("status"),
        "origin": "task",
        "expression": parent.get("expression") or "",
        "metrics": {"backtest_summary": backtest_summary, "report_metrics": report_metrics},
        "score": scoring["score"],
        "grade": scoring["grade"],
        "profile_version": scoring["profile_version"],
        "params": params,
        "report_url": report_url,
        "report_status": report_status,
        "candidate_index": None,
    }


def _state_from_iteration_task(parent: dict, profile: EvalProfile | None = None) -> dict:
    """iteration_completed 任务 → 它的**最优成功候选**作为下一轮的父状态（T40 跨会话续跑）。

    候选自带的 score/grade 就是这一轮评分时用的口径，照原样沿用（重算会丢反过拟合分量，
    反而不可比）；候选缺失时才按冻结口径重算。params 用迭代任务自己的（含窗口与基准）。
    """
    candidates = parent.get("candidates") or (parent.get("result") or {}).get("candidates") or []
    usable = [c for c in candidates if isinstance(c, dict) and c.get("status") == "success" and c.get("expression")]
    if not usable:
        raise NoUsableCandidateError(
            "迭代任务里没有可进化的成功候选",
            details={"parent_task_id": parent.get("task_id"), "reason": "no_usable_candidate",
                     "candidates": len(candidates)},
        )
    best_index = max(range(len(usable)), key=lambda i: usable[i].get("score") or 0)
    best = usable[best_index]
    params = dict(parent.get("params") or {})
    prof = profile or _profile_from_params(params)
    metrics = dict(best.get("metrics") or {})
    backtest_summary = dict(metrics.get("backtest_summary") or best.get("backtest_summary") or {})
    report_metrics = dict(metrics.get("report_metrics") or best.get("report_metrics") or {})
    stored_score = best.get("score")
    if isinstance(stored_score, (int, float)) and not isinstance(stored_score, bool):
        score, grade = float(stored_score), best.get("grade") or prof.grade_for_score(float(stored_score))
        profile_version = best.get("profile_version") or prof.fingerprint()
    else:
        scoring = compute_factor_score(backtest_summary, report_metrics, profile=prof)
        score, grade, profile_version = scoring["score"], scoring["grade"], scoring["profile_version"]
    return {
        "task_id": parent.get("task_id"),
        "status": parent.get("status"),
        "origin": "iteration_candidate",
        "expression": best.get("expression") or "",
        "metrics": {"backtest_summary": backtest_summary, "report_metrics": report_metrics},
        "score": score,
        "grade": grade,
        "profile_version": profile_version,
        "params": params,
        "report_url": best.get("report_url"),
        "report_status": best.get("report_status") or ("ready" if best.get("report_url") else "skipped"),
        "candidate_index": best_index,
    }


def _raw_from_memory(task: dict, parent_task_id: str) -> dict:
    result = task.get("result") or {}
    return {
        "task_id": parent_task_id,
        "user_id": str(task.get("user_id")) if task.get("user_id") is not None else None,
        "status": task.get("status"),
        "expression": task.get("expression") or "",
        "result": result,
        "params": {**dict(task.get("params") or {}), **dict(result.get("params") or {})},
        "candidates": task.get("candidates") or result.get("candidates") or [],
    }


def _raw_from_row(row: dict) -> dict:
    result = row.get("result") or {}
    return {
        **row,
        "params": {**dict(row.get("task_params") or {}), **dict(result.get("params") or {})},
        "candidates": row.get("candidates") or result.get("candidates") or [],
    }


def _not_found(parent_task_id: str) -> ParentTaskNotFoundError:
    return ParentTaskNotFoundError(
        "父任务未完成或不存在", details={"parent_task_id": parent_task_id, "reason": "not_found"},
    )


def _raw_task_for_evolution(parent_task_id: str, user_id: str | None = None) -> dict:
    """读原始任务行（内存 → DB），params 取「任务自身 + result.params」的合并视图。"""
    task = tasks.get(parent_task_id)
    if task is not None:
        return _raw_from_memory(task, parent_task_id)
    row = _load_parent_row(parent_task_id, user_id)
    if row is None:
        raise _not_found(parent_task_id)
    return _raw_from_row(row)


async def _raw_task_for_evolution_async(parent_task_id: str, user_id: str | None = None) -> dict:
    """:func:`_raw_task_for_evolution` 的 async 版：在当前事件循环里读 DB，不把协程投到别的 loop。"""
    task = tasks.get(parent_task_id)
    if task is not None:
        return _raw_from_memory(task, parent_task_id)
    row = await _fetch_parent_row(parent_task_id, user_id)
    if row is None:
        raise _not_found(parent_task_id)
    return _raw_from_row(row)


def _finish_evolution_parent(raw: dict, parent_task_id: str) -> dict:
    status = raw.get("status")
    if status not in ITERATION_PARENT_STATUSES:
        raise ParentTaskNotCompletedError(
            "父任务未完成或不存在",
            details={"parent_task_id": parent_task_id, "status": status, "reason": "not_completed",
                     "allowed_statuses": list(ITERATION_PARENT_STATUSES)},
        )
    state = _state_from_iteration_task(raw) if status == "iteration_completed" else parent_state_from_task(raw)
    if not state["expression"]:
        raise ParentMissingExpressionError(
            "父任务缺少表达式", details={"parent_task_id": parent_task_id, "reason": "missing_expression"},
        )
    return state


def load_evolution_parent(parent_task_id: str, user_id: str | None = None) -> dict:
    """``evolve_factors`` 的父状态解析（T40，同步入口）。

    可接的状态只有 :data:`ITERATION_PARENT_STATUSES`：

    - ``completed``：读任务自身的表达式 / backtest_summary / metrics；
    - ``iteration_completed``：读它**最优成功候选**的表达式 / metrics / score（跨会话续跑用
      ``final_best.task_id`` 就是这个 id）；没有可用候选 → ``no_usable_candidate``。

    其它状态（running / pending / failed）照旧报 ``not_completed`` —— 不把
    ``iteration_completed`` 当成 ``completed`` 蒙混过关，它走的是另一条读取路径。
    """
    return _finish_evolution_parent(_raw_task_for_evolution(parent_task_id, user_id), parent_task_id)


async def load_evolution_parent_async(parent_task_id: str, user_id: str | None = None) -> dict:
    """:func:`load_evolution_parent` 的 async 版（MCP ``evolve_factors`` 用它）。"""
    return _finish_evolution_parent(
        await _raw_task_for_evolution_async(parent_task_id, user_id), parent_task_id
    )


# ---- 编排主入口 --------------------------------------------------------------

def run_iteration_from_state(
    parent_expression: str,
    parent_metrics: dict,
    parent_score: float,
    parent_grade: str,
    params: dict,
    market_df: pd.DataFrame | None,
    user_id: str,
    n_candidates: int = 3,
    direction: str | None = None,
    task_id: str = "",
    on_progress: Callable[[int, dict], None] | None = None,
    parent_task_id: str | None = None,
    profile: EvalProfile | None = None,
) -> dict:
    """从**已有状态**跑一轮迭代：不读父任务、不取数，只跑引擎（T40 多轮状态接口）。

    与 :func:`run_iteration` 共用同一套整形（候选报告三态 / parent_meta 谱系 /
    trajectory_summary），因此第 2 轮起的候选与第 1 轮同口径、同窗口、同行情 —— 分数可比。
    ``parent_task_id`` 只用于谱系字段（可空），不触发任何 DB / 内存读取。
    """
    validate_n_candidates(n_candidates)
    if not parent_expression:
        raise ParentMissingExpressionError(
            "父任务缺少表达式", details={"parent_task_id": parent_task_id, "reason": "missing_expression"},
        )
    if market_df is None or len(market_df) == 0:
        raise NoMarketDataError(
            "无法获取行情数据",
            details={"parent_task_id": parent_task_id, "universe": (params or {}).get("universe"),
                     "start_date": (params or {}).get("start_date"), "end_date": (params or {}).get("end_date")},
        )

    prof = profile or _profile_from_params(params or {})
    candidates = generate_iteration_candidates(
        parent_expression=parent_expression,
        parent_metrics=parent_metrics or {},
        parent_score=parent_score,
        parent_grade=parent_grade,
        params=params,
        market_df=market_df,
        user_id=user_id,
        n_candidates=n_candidates,
        max_concurrent=50,
        on_progress=on_progress,
        task_id=task_id,
        direction=direction,
        profile=prof,
    )
    candidates = _ensure_report_status(candidates)

    parent_meta = {
        "parent_task_id": parent_task_id,
        "parent_expression": parent_expression,
        "parent_score": parent_score,
        "parent_grade": parent_grade,
        "start_date": (params or {}).get("start_date"),
        "end_date": (params or {}).get("end_date"),
        "universe": (params or {}).get("universe"),
        "benchmark": (params or {}).get("benchmark"),
        "benchmark_source": (params or {}).get("benchmark_source"),
        "n_candidates": n_candidates,
        "direction": direction,
        "profile_version": prof.fingerprint(),
    }
    trajectory_summary = summarize_trajectory(parent_meta, candidates)
    return {"candidates": candidates, "trajectory_summary": trajectory_summary, "parent_meta": parent_meta}


def run_iteration(
    parent_task_id: str,
    user_id: str,
    n_candidates: int = 3,
    direction: str | None = None,
    task_id: str = "",
    on_progress: Callable[[int, dict], None] | None = None,
    profile: EvalProfile | None = None,
) -> dict:
    """对已完成父任务跑一次自适应迭代，返回 ``candidates + trajectory_summary + parent_meta``。

    引擎入口仍是 :func:`quantgpt.iteration.generate_iteration_candidates`（三阶段进化
    不变）；这里只负责父任务校验、取数（PIT/默认日期）与结果整形。

    T40 口径：父评分与候选评分都用父任务 ``params.eval_profile`` 里**冻结**的口径
    （没有快照的旧任务仍是 DEFAULT_PROFILE，行为逐字不变）；显式传 ``profile`` 可覆盖。
    """
    validate_n_candidates(n_candidates)
    parent = load_parent(parent_task_id)
    parent_expression = parent["expression"]
    if not parent_expression:
        raise ParentMissingExpressionError(
            "父任务缺少表达式", details={"parent_task_id": parent_task_id, "reason": "missing_expression"}
        )

    market_df, _stock_codes, effective_params = prepare_market_data(parent_expression, parent["params"])
    state = parent_state_from_task(parent, profile=profile)

    return run_iteration_from_state(
        parent_expression=state["expression"],
        parent_metrics=state["metrics"],
        parent_score=state["score"],
        parent_grade=state["grade"],
        params=effective_params,
        market_df=market_df,
        user_id=user_id,
        n_candidates=n_candidates,
        direction=direction,
        task_id=task_id,
        on_progress=on_progress,
        parent_task_id=parent_task_id,
        profile=profile,
    )

