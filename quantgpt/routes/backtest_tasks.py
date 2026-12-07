"""Backtest submission, task CRUD, and SSE streaming routes."""

import asyncio
import json
import logging
import os
import re
import threading
import time
import traceback
import uuid
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime
from pathlib import Path
from typing import Literal

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..admission import require_admission
from ..auth import GUEST_USER_ID, get_current_user, get_optional_user
from ..benchmark_policy import SOURCE_EXPLICIT, resolve_benchmark
from ..db import get_db
from ..error_taxonomy import (
    CODE_INSUFFICIENT_DATA,
    CODE_WORKER_CRASH,
    classify,
    internal_error_text,
    new_traceback_id,
    runtime_error_code,
)
from ..eval_profile import frozen_snapshot
from ..expression_parser import parse_expression
from ..fundamental_data import (
    FundamentalDataUnavailable,
    fundamental_plan_task_meta,
    preflight_fundamental_fields,
)
from ..iteration import compute_factor_score
from ..llm_service import (
    call_deepseek as _call_deepseek,
)
from ..llm_service import (
    call_fix_expression as _call_fix_expression,
)
from ..llm_service import get_llm_api_key
from ..llm_service import (
    looks_like_expression as _looks_like_expression,
)
from ..llm_service import (
    validate_parentheses as _validate_parentheses,
)
from ..market_data import MarketDataFetcher, fetch_benchmark_returns, fetch_universe_market_data, get_universe
from ..models import Task as TaskModel
from ..models import User
from ..report import compute_report_metrics, render_report_html
from ..report_i18n import normalize_lang, report_title
from ..schemas import FACTOR_RESEARCH_MIN_DATE
from ..schemas import date_range_error as _date_range_error
from ..schemas import default_end_date
from ..schemas import date_range_hint as _date_range_hint
from ..schemas import validate_benchmark_value as _validate_bench_fn
from ..schemas import validate_date_format as _validate_date_fn
from ..schemas import validate_factor_research_start as _validate_min_start_fn
from ..schemas import validate_lang
from ..schemas import validate_universe_value as _validate_univ_fn
from ..task_analysis import prepare_task_analysis, start_task_analysis
from ..task_executor import WorkerCrashError, _run_backtest_in_process, _run_backtest_from_file, describe_task_exception, describe_worker_crash, get_executor
from ..task_filters import (
    apply_report_filters,
    attach_report_summary,
    extract_report_summary,
    parse_report_filters,
)
from ..task_store import (
    MAX_ACTIVE_TASKS,
    MAX_PROMPT_LENGTH,
    MAX_SSE_CONNECTIONS,
    SSE_TIMEOUT_SECONDS,
    CancelledException,
    active_task_count,
    check_cancelled,
    check_rate_limit,
    cleanup_reports,
    cleanup_tasks,
    ensure_utc as _ensure_utc,
    persist_task_to_db,
    sanitize_task_response,
    tasks,
    tasks_lock,
)
# T22(P2)：提交任务读被 activate 的口径（无 active 回退内置默认）；运行侧读任务里冻结的那一份。
from .eval_profiles import profile_from_task, resolve_active_profile

logger = logging.getLogger(__name__)


router = APIRouter()


class AutoBacktestRequest(BaseModel):
    # T18b P2-2：未知字段不再被静默丢掉（实测 unknown_field_xyz → 202，用户以为参数生效了）
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(..., description="自然语言描述", examples=["帮我测试一个20日动量因子"])
    universe: str = Field("hs300", description="股票池（默认沪深300）")
    # T10：默认区间 = 因子研究下限 → 本地最新数据日（结束日由镜像元数据推导，不写死）
    start_date: str = Field(FACTOR_RESEARCH_MIN_DATE, description=f"起始日期 YYYY-MM-DD（不早于 {FACTOR_RESEARCH_MIN_DATE}）")
    end_date: str = Field(default_factory=default_end_date, description="结束日期 YYYY-MM-DD（默认=本地最新数据日）")
    n_groups: int = Field(5, description="分组数量", ge=2, le=20)
    holding_period: int = Field(5, description="持仓周期(交易日)", ge=1, le=60)
    # T23(P3)/决策 1：请求层不再有默认基准。不传 / null / "auto" 都=「随股票池配对」
    # （hs300→hs300、zz500→zz500、csi1000→csi1000、sz50→sz50）；sh000001 只有显式传才生效。
    benchmark: str | None = Field(None, description="基准指数：默认随股票池（auto/null），或显式指定")
    session_id: str | None = Field(None, description="关联会话 ID")
    neutralize_industry: bool = Field(True, description="行业中性化")
    neutralize_cap: bool = Field(True, description="市值中性化")
    universe_date: str | None = Field(None, description="股票池基准日期，用于子区间验证时固定股票池。为空时使用 start_date")
    rebalance_anchor: str | None = Field(None, description="换仓网格锚定日期，用于跨期比较时对齐换仓时间。为空时从数据起始日开始")
    # T13：完整报告语言（缺省 zh = 界面默认语言）。历史任务 params 里没有这个字段 → 按 zh 渲染。
    lang: str = Field("zh", description="完整报告语言: zh(默认) / en")

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("prompt 不能为空")
        if len(v) > MAX_PROMPT_LENGTH:
            raise ValueError(f"prompt 长度不能超过 {MAX_PROMPT_LENGTH} 字符")
        return v

    _validate_universe = field_validator("universe")(_validate_univ_fn)
    _validate_benchmark = field_validator("benchmark")(_validate_bench_fn)
    _validate_dates = field_validator("start_date", "end_date", "universe_date", "rebalance_anchor")(_validate_date_fn)
    # 格式校验之后再做下限校验：start < 2014-01-01 直接 422
    _validate_min_start = field_validator("start_date")(_validate_min_start_fn)
    # mode="before"：显式传 null 也算「没指定」→ zh，其它非法值仍然 422
    _validate_lang = field_validator("lang", mode="before")(validate_lang)

    @model_validator(mode="after")
    def validate_date_order(self) -> "AutoBacktestRequest":
        """T18b P2-1：``end < start`` 在请求层就 422。

        原来只在执行路径里查（202 → 跑完一个任务 → failed「开始日期必须早于结束日期」），
        用户要等一次回测才知道日期写反了。日期口径仍然只在 quantgpt/schemas.py。
        """
        message = _date_range_error(self.start_date, self.end_date)
        if message:
            raise ValueError(message)
        return self


# T13：报告标题/文案语言只有一处口径 —— quantgpt.report_i18n（这里不再写死英文标题）
REPORT_TITLE_KIND = "top_group"
DEFAULT_REPORT_TIMEOUT_SECONDS = 120.0


def _report_timeout_seconds() -> float:
    """报告渲染超时（秒），可用 QUANTGPT_REPORT_TIMEOUT 覆盖；非法值回退默认。"""
    raw = os.environ.get("QUANTGPT_REPORT_TIMEOUT", "")
    try:
        value = float(raw) if raw else DEFAULT_REPORT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_REPORT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_REPORT_TIMEOUT_SECONDS


def _user_report_dir(user_id: str) -> Path:
    return Path(__file__).resolve().parent.parent.parent / "reports" / str(user_id)


def _start_report_thread(
    task_id: str,
    user_id: str,
    task: dict,
    ls_returns,
    benchmark_returns,
    report_dir: str,
    report_state: dict | None = None,
    risk_free: float = 0.03,
) -> threading.Thread:
    """后台线程渲染 HTML 报告，不阻塞任务 completed（与 P3 的 AI 解读同一套路）。

    渲染成功 → result.report_url + report_status="ready"，并再次持久化（带 report_filename）；
    渲染抛错或超过 QUANTGPT_REPORT_TIMEOUT → report_status="failed" + report_error。
    任何异常只影响 report_status：任务仍是 completed，指标不丢，也不会吞掉主流程异常。
    """

    # T13：报告语言跟任务参数走；历史任务 params 里没有 lang → normalize_lang(None) = zh
    report_lang = normalize_lang((task.get("params") or {}).get("lang"))
    report_title_text = report_title(REPORT_TITLE_KIND, report_lang)

    def _bg_report():
        box: dict = {}

        def _render():
            try:
                box["path"] = render_report_html(
                    ls_returns,
                    benchmark_returns=benchmark_returns,
                    title=report_title_text,
                    output_dir=report_dir,
                    periods_per_year=252,
                    lang=report_lang,
                    title_kind=REPORT_TITLE_KIND,
                    risk_free=risk_free,
                )
            except BaseException as e:  # 渲染线程内的任何异常只反映到 report_status
                box["error"] = e

        worker = threading.Thread(target=_render, daemon=True)
        worker.start()
        timeout = _report_timeout_seconds()
        worker.join(timeout)

        report_filename = None
        try:
            cur = task.get("result") or {}
            if worker.is_alive():
                cur["report_status"] = "failed"
                cur["report_error"] = f"报告生成超时（>{timeout:.0f}s）"
                logger.warning(f"[{task_id}] 报告渲染超时 {timeout:.0f}s，指标结果不受影响")
            elif "error" in box:
                cur["report_status"] = "failed"
                cur["report_error"] = str(box["error"]) or type(box["error"]).__name__
                logger.warning(f"[{task_id}] 报告渲染失败: {box['error']}")
            else:
                report_filename = Path(box["path"]).name
                cur["report_url"] = f"/api/v1/reports/{report_filename}"
                cur["report_status"] = "ready"
                cur["report_error"] = None
                if report_state is not None:
                    report_state["filename"] = report_filename
                logger.info(f"[{task_id}] 报告后台渲染完成: {report_filename}")
            task["result"] = cur
            if not task.get("is_guest"):
                try:
                    persist_task_to_db(task_id, user_id, task, report_filename)
                except Exception as e:
                    logger.error(f"[{task_id}] 报告持久化失败: {e}")
        except Exception as e:
            logger.error(f"[{task_id}] 报告后台线程异常: {e}")

    thread = threading.Thread(target=_bg_report, daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------- 表达式输入判定（T18b P1-2）
#
# 规则：输入「看起来是表达式」（函数调用 / 已知字段）但解析或求值失败 → 422，且**不进 LLM 改写**。
# 自然语言仍然走 LLM，但任务里必须留下 expression_original / expression_generated：
# T18 实测 ts_ret(close,20) 被静默改成 ts_delta(close,20)/ts_shift(close,20) 还 completed，
# 用户会把结论挂到一个自己没写过的因子定义上。

_FUNCTION_CALL_SHAPE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\s*\(")
_CODE_SAFE_CHARS_RE = re.compile(r"[A-Za-z0-9_+\-*/().,\[\]<>=:&%|! ]+")
_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*")
_MAX_ECHO_CHARS = 200


def _known_expression_names() -> set[str]:
    """解析器认识的函数与字段名（只读解析器的白名单，不另写一份）。"""
    from .. import expression_parser as _ep
    from ..fundamental_data import ALL_REQUESTABLE_FUNDAMENTAL_NAMES as _FUND_NAMES

    names: set[str] = set()
    for attr in ("_WQ_OPERATORS", "_LOCAL_ONLY_OPERATORS", "_WQ_COLUMNS", "_LOCAL_ONLY_COLUMNS"):
        names |= set(getattr(_ep, attr, None) or set())
    names |= set(_FUND_NAMES)
    names |= {"returns", "vwap", "trade_date", "stock_code", "code"}
    return names


def _looks_like_factor_expression(text: str) -> bool:
    """比 llm_service.looks_like_expression 更严：白名单外的函数调用也算表达式。

    ``ts_ret(close, 20)`` 在旧启发式里既没有已知算子、也不是全已知字段 ⇒ 被判自然语言，
    于是被 LLM 静默改写 —— 这正是 P1-2 的成因。
    """
    if not text or not text.strip():
        return False
    if _looks_like_expression(text):
        return True
    stripped = text.strip()
    if _FUNCTION_CALL_SHAPE_RE.search(stripped):
        return True
    if ("(" in stripped or ")" in stripped) and _CODE_SAFE_CHARS_RE.fullmatch(stripped):
        tokens = _IDENTIFIER_RE.findall(stripped)
        if tokens and all(t in _known_expression_names() for t in tokens):
            return True
    return False


def _expression_validation_frame() -> pd.DataFrame:
    """解析/求值用的 3 行 dummy（含全部可申请基本面字段，T16 口径）。"""
    from ..fundamental_data import ALL_REQUESTABLE_FUNDAMENTAL_NAMES as _FUND_NAMES

    return pd.DataFrame({
        "open": [1.0, 2.0, 3.0], "high": [1.1, 2.1, 3.1],
        "low": [0.9, 1.9, 2.9], "close": [1.0, 2.0, 3.0],
        "volume": [100, 200, 300], "amount": [100, 400, 900],
        "pct_change": [0, 100, 50],
        "trade_date": pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"]),
        **{name: [1.0, 1.1, 1.2] for name in _FUND_NAMES},
    })


def _evaluate_expression(expression: str) -> None:
    """解析并在 dummy 上求值；失败按异常抛出（原因交给调用方拼文案）。"""
    parse_expression(expression)(_expression_validation_frame())


def expression_input_error(text: str) -> str | None:
    """表达式型输入的 422 文案（含原文与原因）；不是表达式 / 能通过 ⇒ None。"""
    if not _looks_like_factor_expression(text):
        return None
    try:
        _evaluate_expression(text)
    except Exception as exc:
        reason = " ".join(str(exc).split())[:300]
        original = " ".join(str(text).split())[:_MAX_ECHO_CHARS]
        return (
            f"表达式无效，已拒绝提交：{original}\n"
            f"原因：{type(exc).__name__}: {reason}\n"
            "输入看起来是因子表达式：系统不会替你把它改成别的因子定义，请修正后重试。\n"
            "[EN] Invalid factor expression, request rejected (not rewritten by the LLM): "
            f"{original} — {type(exc).__name__}: {reason}"
        )
    return None


def _record_expression_provenance(task: dict, original: str, generated: str, direct: bool) -> None:
    """把「用户写了什么 / 实际跑了什么」留在任务参数里（前端据此提示「已改写」）。"""
    rewritten = (not direct) and generated.strip() != original.strip()
    task["expression_original"] = original
    task["expression_generated"] = generated
    task["expression_rewritten"] = rewritten
    params = task.setdefault("params", {})
    params["expression_original"] = original
    params["expression_generated"] = generated
    params["expression_rewritten"] = rewritten


def _resolve_benchmark_for_task(task: dict, req: AutoBacktestRequest, profile) -> tuple[str, str]:
    """这条任务真正用的基准（T23/P3，唯一入口=benchmark_policy.resolve_benchmark）。

    - 提交路由已经把解析结果写进 ``params.benchmark`` / ``params.benchmark_source`` —— 那份是权威，
      运行侧不再重算（同一口径重算也只会得到同样的答案，但历史任务的 params 原值必须照用）。
    - params 里没有基准（测试直接种任务、或极旧的任务）⇒ 按这条任务冻结的口径现场解析并回填。
    """
    params = task.setdefault("params", {})
    stored = params.get("benchmark")
    if isinstance(stored, str) and stored.strip() and stored.strip() != "auto":
        name = stored.strip()
        source = params.get("benchmark_source") or SOURCE_EXPLICIT
        params["benchmark"], params["benchmark_source"] = name, source
        return name, source

    name, source = resolve_benchmark(req.universe, req.benchmark, profile)
    params["benchmark"], params["benchmark_source"] = name, source
    logger.info("task %s 基准解析 = %s（来源=%s，股票池=%s，请求值=%s）",
                task.get("task_id"), name, source, req.universe, req.benchmark)
    return name, source


def _run_backtest_task(task_id: str, req: AutoBacktestRequest, user_id: str):
    task = tasks.get(task_id)
    if not task:
        return

    # T22(P2)：这条任务用的评价口径 = 提交时冻结在 params 里的那一份（不是当前 active，
    # 也不是当前默认）。T21 之前的旧任务没有快照 ⇒ 内置默认口径（不报错）。
    profile = profile_from_task(task)

    report_filename = None
    report_state: dict = {"filename": None}
    # (strategy_returns, benchmark_returns, report_dir)：回测核心成功后才填充
    report_inputs: tuple | None = None
    try:
        date_error = _date_range_error(req.start_date, req.end_date)
        if date_error:
            task["status"] = "failed"
            task["error"] = date_error
            return
        # T10：年数上限已取消，长区间只留性能提示（不阻止提交）
        date_hint = _date_range_hint(req.start_date, req.end_date)
        if date_hint:
            logger.info(f"[{task_id}] {date_hint}")

        task["status"] = "generating_expression"
        expression = None
        user_text = req.prompt.strip()
        direct_expression = False
        if _looks_like_factor_expression(user_text):
            # 表达式直连：解析/求值失败就是用户写错了 → 直接失败，不叫 LLM 改写（P1-2）
            input_error = expression_input_error(user_text)
            if input_error:
                task["status"] = "failed"
                task["error"] = input_error
                return
            expression = user_text
            direct_expression = True
            logger.info(f"[{task_id}] user input is a valid expression, using directly: {expression}")

        if expression is None:
            if not get_llm_api_key():
                task["status"] = "failed"
                task["error"] = (
                    "未配置 LLM API Key，无法解析自然语言。"
                    "请直接输入因子表达式（如 rank(close/ts_mean(close,20))），"
                    "或设置 LLM_API_KEY 环境变量启用自然语言输入。"
                )
                return
            expression = _call_deepseek(req.prompt)
        task["expression"] = expression
        _record_expression_provenance(task, user_text, expression, direct_expression)
        logger.info(f"[{task_id}] expression: {expression}")

        task["status"] = "validating"
        dummy = _expression_validation_frame()

        paren_err = _validate_parentheses(expression)
        if paren_err:
            if not direct_expression and get_llm_api_key():
                logger.warning(f"[{task_id}] parentheses error, attempting fix: {paren_err}")
                expression = _call_fix_expression(expression, paren_err, req.prompt)
                task["expression"] = expression
                _record_expression_provenance(task, user_text, expression, direct_expression)
            else:
                task["status"] = "failed"
                task["error"] = f"表达式语法错误: {paren_err}"
                return

        try:
            func_ = parse_expression(expression)
            func_(dummy)
        except Exception as e:
            if not direct_expression and get_llm_api_key():
                logger.warning(f"[{task_id}] validation failed, attempting fix: {e}")
                try:
                    fixed = _call_fix_expression(expression, str(e), req.prompt)
                    func_ = parse_expression(fixed)
                    func_(dummy)
                    expression = fixed
                    task["expression"] = expression
                    _record_expression_provenance(task, user_text, expression, direct_expression)
                    logger.info(f"[{task_id}] expression fixed: {expression}")
                except Exception as e2:
                    task["status"] = "failed"
                    task["error"] = f"因子表达式无效: {e2}"
                    return
            else:
                task["status"] = "failed"
                task["error"] = f"因子表达式无效: {e}"
                return

        check_cancelled(task_id)
        task["status"] = "fetching_data"
        # Rolling monthly point-in-time universe by default; an explicit
        # universe_date keeps the legacy fixed-at-date behavior.
        universe_resolve_date = req.universe_date or req.start_date
        if req.universe_date:
            stock_codes = get_universe(req.universe, date=req.universe_date)
            fetcher = MarketDataFetcher()
            market_df = fetcher.fetch_stocks(stock_codes, req.start_date, req.end_date)
        else:
            market_df, stock_codes = fetch_universe_market_data(
                req.universe, req.start_date, req.end_date, rolling=True
            )
        if market_df is None or len(market_df) == 0:
            task["status"] = "failed"
            task["error"] = "未获取到行情数据，请检查日期范围"
            task["error_code"] = CODE_INSUFFICIENT_DATA  # T18c：区间/池问题，不是内部错误
            return

        from ..fundamental_data import detect_fundamental_vars, enrich_market_data
        fund_vars = detect_fundamental_vars(expression)
        if fund_vars:
            check_cancelled(task_id)
            task["status"] = "fetching_fundamentals"
            logger.info(f"[{task_id}] fetching fundamentals for vars: {fund_vars}")
            market_df = enrich_market_data(market_df, fund_vars, stock_codes, req.start_date, req.end_date)

        check_cancelled(task_id)
        # T23(P3)：基准先解析再取数（解析结果进 params），并把基准净值交给回测内核附到结果上，
        # 报告层用它算超额回撤/IR/TE。取数失败不改变任务结局：基准缺席时超额类指标为 null。
        benchmark_name, benchmark_source = _resolve_benchmark_for_task(task, req, profile)
        bm_returns = None
        try:
            bm_returns = fetch_benchmark_returns(benchmark_name, req.start_date, req.end_date)
        except Exception:
            logger.warning(f"[{task_id}] benchmark {benchmark_name} fetch failed")

        task["status"] = "backtesting"
        executor = get_executor()
        # P3: 大 DataFrame 走 parquet 路径传递（进程池 pickle 大对象约 10s 开销）
        tmp_dir = Path(__file__).resolve().parent.parent.parent / "data" / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        df_in = tmp_dir / f"bt_{task_id}_in.parquet"
        fx_out = tmp_dir / f"bt_{task_id}_fx.parquet"
        market_df.to_parquet(df_in, index=False)
        future = executor.submit_cpu_work(
            _run_backtest_from_file,
            str(df_in), expression, req.n_groups, req.holding_period, str(fx_out),
            neutralize_industry=req.neutralize_industry,
            neutralize_cap=req.neutralize_cap,
            trading_days_per_year=252,
            rebalance_anchor=req.rebalance_anchor,
            benchmark_returns=bm_returns,
        )
        while True:
            try:
                result = future.result(timeout=2)
                break
            except TimeoutError:
                check_cancelled(task_id)

        if "_factor_df_path" in result:
            try:
                result["_factor_df"] = pd.read_parquet(result.pop("_factor_df_path"))
            except Exception as e:
                logger.warning(f"[{task_id}] factor_df 回读失败: {e}")
        for _p in (df_in, fx_out):
            try:
                _p.unlink(missing_ok=True)
            except Exception:
                pass

        check_cancelled(task_id)
        anti_overfit_result = None
        factor_df = result.get("_factor_df")
        if factor_df is not None and len(factor_df) > 100:
            task["status"] = "analyzing"
            try:
                from ..anti_overfit import run_anti_overfit
                anti_overfit_result = run_anti_overfit(
                    factor_df, req.holding_period, profile=profile)
            except Exception as e:
                logger.warning(f"[{task_id}] anti-overfit analysis failed: {e}")

        adversarial_result = None
        if factor_df is not None and len(factor_df) > 100:
            try:
                from ..adversarial_validator import run_adversarial_validation
                adversarial_result = run_adversarial_validation(factor_df, req.holding_period)
            except Exception as e:
                logger.warning(f"[{task_id}] adversarial validation failed: {e}")

        check_cancelled(task_id)
        task["status"] = "generating_report"

        user_report_dir = _user_report_dir(user_id)

        # Q3: 指标提取是纯计算（约几毫秒），留在同步路径，保证 completed 时
        # 指标/评分齐备；HTML 渲染（约 2-4s）改由后台线程做（见 _start_report_thread）。
        # T23(P3)：多空序列与基准净值一并交给指标层 ⇒ ls/excess 回撤 + IR/TE（只展示，不进评分）。
        report_metrics = compute_report_metrics(
            result["strategy_returns"],
            benchmark_returns=bm_returns,
            periods_per_year=profile.report_metrics.periods_per_year,
            ls_series=result.get("ls_series"),
            benchmark_nav=result.get("benchmark_nav"),
            risk_free=profile.report_metrics.risk_free,
        )
        report_inputs = (result["strategy_returns"], bm_returns, str(user_report_dir))

        interpretation = {}
        # P3: AI 解读不再同步阻塞（远程 LLM 约 6s），改为任务完成后的后台线程补写

        ao_score_val = anti_overfit_result.get("score") if anti_overfit_result else None
        scoring = compute_factor_score(
            backtest_summary={
                "long_short_sharpe": result["long_short_sharpe"],
                "top_group_sharpe": result.get("top_group_sharpe", 0),
                "strategy_sharpe": report_metrics.get("sharpe", result.get("top_group_sharpe", 0)),
                "monotonicity_score": result["monotonicity_score"],
                "spread": result["spread"],
                "ic_mean": result.get("ic_mean", 0),
                "rank_ic_mean": result.get("rank_ic_mean", 0),
                "ic_ir": result.get("ic_ir", 0),
                "ic_win_rate": result.get("ic_win_rate", 0),
                "turnover": result.get("turnover", 0),
            },
            report_metrics=report_metrics,
            anti_overfit_score=ao_score_val,
            profile=profile,
        )
        interpretation["rating"] = scoring["grade"]
        interpretation["rating_reason"] = f"综合评分 {scoring['score']}/100"

        # T22：status=completed 必须晚于 result 落位（见下方）——先翻状态再填结果会让
        # 「completed 但没有 result」成为可观察到的状态（T21 的冻结用例因此在批量跑里偶发红）。

        nav_series = []
        try:
            strat_ret = result["strategy_returns"]
            if hasattr(strat_ret, "index") and len(strat_ret) > 0:
                cum = (1 + strat_ret).cumprod()
                step = max(1, len(cum) // 50)
                sampled = cum.iloc[::step]
                if sampled.index[-1] != cum.index[-1]:
                    sampled = pd.concat([sampled, cum.iloc[[-1]]])
                nav_series = [
                    {"date": d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d), "value": round(float(v), 4)}
                    for d, v in sampled.items()
                ]
        except Exception:
            pass

        task["result"] = {
            # Q3: 报告 HTML 由后台线程补渲染，先给出指标/评分
            "report_url": None,
            "report_status": "generating",
            "report_error": None,
            "metrics": report_metrics,
            "backtest_summary": {
                "strategy_kind": REPORT_TITLE_KIND,
                "long_short_sharpe": result["long_short_sharpe"],
                "long_short_annual": result.get("long_short_annual", 0),
                "top_group_sharpe": result.get("top_group_sharpe", 0),
                "strategy_sharpe": report_metrics.get("sharpe", result.get("top_group_sharpe", 0)),
                "monotonicity_score": result["monotonicity_score"],
                "spread": result["spread"],
                "group_returns": result["group_returns"],
                "ic_mean": result.get("ic_mean", 0),
                "rank_ic_mean": result.get("rank_ic_mean", 0),
                "ic_ir": result.get("ic_ir", 0),
                "ic_win_rate": result.get("ic_win_rate", 0),
                "turnover": result.get("turnover", 0),
                "wq_fitness": result.get("wq_fitness", 0),
                "cost_adjusted": result.get("cost_adjusted", False),
                "cost_rate": result.get("cost_rate", 0),
                "total_cost_drag": result.get("total_cost_drag", 0),
            },
            "wq_brain": result.get("wq_brain", {}),
            "anti_overfit": anti_overfit_result,
            "adversarial": adversarial_result,
            "scoring": scoring,
            "interpretation": interpretation,
            "stock_factor_data": result.get("_stock_factor_data"),
            "nav_series": nav_series,
            "params": {
                "expression": expression,
                # T18b P1-2：用户写了什么 / 实际跑了什么，必须分开留痕
                "expression_original": user_text,
                "expression_generated": expression,
                "expression_rewritten": expression.strip() != user_text.strip(),
                "universe": req.universe,
                "universe_date": universe_resolve_date,
                "rebalance_anchor": req.rebalance_anchor,
                "start_date": req.start_date,
                "end_date": req.end_date,
                "n_groups": req.n_groups,
                "holding_period": req.holding_period,
                # T23(P3)：落库的是**解析后真正生效的基准** + 它的来源（explicit/paired/fallback），
                # 用户传没传 benchmark 都能从结果里读出口径。历史任务的原值不追溯。
                "benchmark": benchmark_name,
                "benchmark_source": benchmark_source,
                "stock_count": len(stock_codes),
                # 迭代任务从父任务继承报告语言
                "lang": normalize_lang(req.lang),
            },
            "llm": {
                "prompt": req.prompt,
                "generated_expression": expression,
                "rewritten": expression.strip() != user_text.strip(),
            },
        }
        # result 落位之后才宣布 completed：任何时刻 status=completed 都意味着 result 已可读
        task["status"] = "completed"
        logger.info(f"[{task_id}] completed")
        cleanup_reports(user_id)

    except CancelledException:
        logger.info(f"[{task_id}] cancelled by user")
        task["status"] = "cancelled"
    except FundamentalDataUnavailable as e:
        # T15：基本面数据不可用是「数据源/口径问题」，文案必须能给用户看懂，不是内部错误
        logger.error(f"[{task_id}] fundamentals unavailable: {e}")
        task["status"] = "failed"
        task["error"] = str(e)
        task["error_code"] = runtime_error_code(e)  # T18c：确定性字段缺口 → business.invalid_param
    except WorkerCrashError as e:
        # T18b P0-1：worker 崩溃 + 重建重试仍失败 → 说清楚是内存还是 worker 被杀
        logger.error(f"[{task_id}] worker 崩溃（已重建进程池并重试 1 次）: {e}")
        task["status"] = "failed"
        task["error"] = str(e)[:500]
        task["error_code"] = runtime_error_code(e)  # T18c：memory / worker_crash（与 MCP 同一词表）
    except BrokenProcessPool as e:
        logger.error(f"[{task_id}] 进程池不可用: {traceback.format_exc()}")
        task["status"] = "failed"
        task["error"] = describe_worker_crash(e, rebuilds=0)
        task["error_code"] = CODE_WORKER_CRASH
    except Exception as exc:
        # T18c（计划 §4.2）：业务类失败先分档（422 语义、可自查正），
        # 内存类仍走 T18b 的归因文案，两者都不是才落通用文案 + traceback_id。
        task["status"] = "failed"
        business = classify(exc)
        traceback_id = new_traceback_id()
        task["error_code"] = business.code if business is not None else runtime_error_code(exc)
        task["traceback_id"] = traceback_id
        if business is not None:
            logger.info(
                "[%s] 业务失败 error_code=%s traceback_id=%s: %s",
                task_id, business.code, traceback_id, business.zh,
            )
            task["error"] = business.user_message()
        else:
            # 内存类失败给可归因文案（原来一律「回测过程中发生内部错误」，用户无从下手）
            task["error"] = describe_task_exception(exc) or internal_error_text(traceback_id)
            logger.error(
                f"[{task_id}] failed error_code={task['error_code']} traceback_id={traceback_id}: "
                f"{traceback.format_exc()}"
            )
    finally:
        if "completed_at" not in task:
            task["completed_at"] = time.time()
        prepare_task_analysis(task)
        if not task.get("is_guest"):
            try:
                persist_task_to_db(task_id, user_id, task, report_filename)
            except Exception as e:
                logger.error(f"[{task_id}] DB persist error: {e}")
        # Q3: HTML 报告渲染移到后台线程 —— completed 不再等待报告，
        # 渲染完成后再更新 result.report_url/report_status 并二次持久化。
        if task.get("status") == "completed" and report_inputs is not None:
            _start_report_thread(
                task_id, user_id, task,
                report_inputs[0], report_inputs[1], report_inputs[2],
                report_state=report_state,
                risk_free=profile.report_metrics.risk_free,
            )
        start_task_analysis(task)

@router.get("/api/v1/health", summary="健康检查")
def health():
    """检查服务状态，返回当前活跃任务数和总任务数。不需要认证。"""
    return {
        "status": "ok",
        "active_tasks": active_task_count(),
        "total_tasks": len(tasks),
    }


@router.post("/api/v1/tasks/{task_id}/cancel", summary="取消回测任务")
async def cancel_task(
    task_id: str,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = str(user.id) if user else GUEST_USER_ID

    task = tasks.get(task_id)
    if task:
        if task.get("user_id") != user_id:
            raise HTTPException(status_code=403, detail="无权操作此任务")
        if task["status"] in ("completed", "failed", "cancelled", "iteration_completed"):
            raise HTTPException(status_code=400, detail="任务已结束，无法取消")
        with tasks_lock:
            task["cancelled"] = True
            task["status"] = "cancelled"
        logger.info(f"[{task_id}] cancel requested by user")
        return {"task_id": task_id, "status": "cancelled"}

    result = await db.execute(
        select(TaskModel).where(TaskModel.id == task_id, TaskModel.user_id == user.id)
    )
    db_task = result.scalar_one_or_none()
    if not db_task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if db_task.status in ("completed", "failed", "cancelled", "iteration_completed"):
        raise HTTPException(status_code=400, detail="任务已结束，无法取消")
    db_task.status = "cancelled"
    db_task.error = "用户手动取消"
    await db.commit()
    logger.info(f"[{task_id}] db task cancelled by user")
    return {"task_id": task_id, "status": "cancelled"}


@router.post("/api/v1/auto_backtest", status_code=202, summary="提交因子回测任务")
async def auto_backtest(
    req: AutoBacktestRequest,
    request: Request,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """提交异步回测任务。支持自然语言 prompt 或直接因子表达式。返回 task_id，用 GET /api/v1/tasks/{task_id} 轮询结果。"""
    client_ip = request.client.host if request.client else "unknown"

    if not check_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")

    # T18b P1-2：看起来是表达式但解析/求值失败 → 422（含原文与原因），不进 LLM 改写
    expression_error = expression_input_error(req.prompt)
    if expression_error:
        raise HTTPException(status_code=422, detail=expression_error)

    if active_task_count() >= MAX_ACTIVE_TASKS:
        raise HTTPException(status_code=503, detail="当前回测任务已满，请稍后再试")

    # T18b P0-1 / T18c：内存准入 —— 可用物理内存不足时不让任务进去等 worker 崩。
    # 判定与阈值不变（QUANTGPT_MIN_FREE_MEM_MB），503 + Retry-After 由 BusinessError 处理器统一给出。
    require_admission()

    cleanup_tasks()

    is_guest = user is None
    task_id = uuid.uuid4().hex[:12]
    user_id = str(user.id) if user else GUEST_USER_ID
    session_id = req.session_id

    if is_guest:
        req.universe = "small_scale"
        session_id = None

    # T22(P2)：提交时冻结评价口径快照（计划 v2 §5）——读当前被 activate 的档案；
    # 没有 active（或那一行坏掉）回退内置 DEFAULT_PROFILE。历史任务不追溯。
    eval_profile, profile_source = await resolve_active_profile(db, user)
    logger.info("task %s 冻结评价口径 %s（来源=%s）", task_id, eval_profile.fingerprint(), profile_source)

    # T23(P3)/决策 1：基准在提交时就解析一次（显式 > 池配对 > 未配对回退），
    # 解析结果连同来源写进 params —— 落库、结果页、重跑看到的都是同一个基准。
    benchmark_name, benchmark_source = resolve_benchmark(req.universe, req.benchmark, eval_profile)
    if benchmark_name not in (req.benchmark, None):
        logger.info("task %s 基准 %s → %s（来源=%s）", task_id, req.benchmark, benchmark_name, benchmark_source)
    req.benchmark = benchmark_name

    # T28 阶段 A：取源预检（计划_PIT字段补齐_v1 §1）——提交前就算清楚哪些字段本地可派生、
    # 哪些走本地 PIT、哪些还要备用源 baostock；三分组写进日志与任务 params。
    # 严格模式（QUANTGPT_FUNDAMENTALS_SOURCE=pit）有缺口 → 422（中英双语、点名字段），
    # 不进 50 分钟慢跑。自然语言 prompt 会被 LLM 改写，不能拿原话判定缺口，所以只记录不拒绝。
    fundamentals_plan = preflight_fundamental_fields(
        req.prompt, task_id=task_id, strict=_looks_like_factor_expression(req.prompt),
    )

    with tasks_lock:
        tasks[task_id] = {
            "task_id": task_id,
            "user_id": user_id,
            "session_id": session_id,
            "status": "pending",
            "cancelled": False,
            # 快照形状与 T21 一致：{fingerprint, payload}，追加在请求参数之后
            "params": {**req.model_dump(exclude={"session_id"}),
                       "source": "web_api",
                       "input_kind": "expression" if _looks_like_factor_expression(req.prompt.strip()) else "instruction",
                       "analysis_enabled": True,
                       "benchmark": benchmark_name,
                       "benchmark_source": benchmark_source,
                       "eval_profile": frozen_snapshot(eval_profile),
                       # T28 阶段 A：取源三分组（本地派生 / 本地 PIT / 仍需备用源）留痕
                       "fundamentals_plan": fundamental_plan_task_meta(fundamentals_plan)},
            "created_at": time.time(),
            "is_guest": is_guest,
        }
    logger.info(f"task {task_id} created for {'guest' if is_guest else user.email}")

    thread = threading.Thread(
        target=_run_backtest_task, args=(task_id, req, user_id), daemon=True
    )
    thread.start()

    return {"task_id": task_id, "status": "pending"}


@router.get("/api/v1/tasks/stats", summary="任务统计")
async def task_stats(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = user.id

    db_total = (await db.execute(select(func.count()).select_from(TaskModel).where(TaskModel.user_id == user_id))).scalar() or 0
    completed = (await db.execute(select(func.count()).select_from(TaskModel).where(TaskModel.user_id == user_id, TaskModel.status == "completed"))).scalar() or 0
    failed = (await db.execute(select(func.count()).select_from(TaskModel).where(TaskModel.user_id == user_id, TaskModel.status == "failed"))).scalar() or 0

    uid_str = str(user_id)
    with tasks_lock:
        memory_ids = {t["task_id"] for t in tasks.values() if t.get("user_id") == uid_str}
    running = len(memory_ids)
    if memory_ids:
        db_overlap = (await db.execute(
            select(func.count()).select_from(TaskModel).where(TaskModel.id.in_(memory_ids))
        )).scalar() or 0
    else:
        db_overlap = 0
    total = db_total + running - db_overlap

    rating_dist: dict[str, int] = {}
    rows = (await db.execute(
        select(TaskModel.result).where(TaskModel.user_id == user_id, TaskModel.status == "completed")
    )).scalars().all()
    for r in rows:
        if isinstance(r, dict):
            rating = r.get("interpretation", {}).get("rating") or r.get("backtest_summary", {}).get("wq_rating", "")
            if rating:
                rating_dist[rating] = rating_dist.get(rating, 0) + 1

    return {
        "total": total,
        "completed": completed,
        "failed": failed,
        "running": running - db_overlap,
        "success_rate": round(completed / total * 100, 1) if total else 0,
        "rating_distribution": rating_dist,
    }


@router.get("/api/v1/tasks", summary="查询任务列表")
async def list_tasks(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort_by: Literal["task_id", "instruction", "expression", "tag", "grade", "ls_sharpe", "ls_annual", "ic_mean",
                     "ic_ir", "turnover", "max_drawdown", "score", "status", "duration", "created_at"] = "created_at",
    sort_dir: Literal["asc", "desc"] = "desc",
    session_id: str | None = Query(None, description="按会话 ID 过滤"),
    task_type: str | None = Query(None, description="按任务类型过滤: backtest / iteration / composite"),
    status: str | None = Query(None, description="按状态过滤: completed / failed / pending"),
    rating: str | None = Query(None, description="按评级过滤（旧参数，等价于 grade）: A / B / C / D"),
    # T12：报告摘要与服务端过滤。数值口径与存储一致：
    #   夏普/IC/ICIR 无量纲；年化、换手率、回撤幅度是小数（0.12 = 12%，0.5 = 50%）；评分 0-100。
    # 空值 = 不限制；指标缺失的任务在启用该条件时被排除（不会当成 0）。非法参数 422。
    grade: str | None = Query(None, description="按评级过滤: A / B / C / D"),
    min_ls_sharpe: float | None = Query(None, description="多空夏普下限"),
    max_ls_sharpe: float | None = Query(None, description="多空夏普上限"),
    min_ls_annual: float | None = Query(None, description="多空年化下限（小数，0.1 = 10%）"),
    max_ls_annual: float | None = Query(None, description="多空年化上限（小数）"),
    min_ic: float | None = Query(None, description="IC 均值下限"),
    max_ic: float | None = Query(None, description="IC 均值上限"),
    min_ic_ir: float | None = Query(None, description="ICIR 下限"),
    max_ic_ir: float | None = Query(None, description="ICIR 上限"),
    max_turnover: float | None = Query(None, description="换手率上限（小数，0.5 = 50%）"),
    max_drawdown: float | None = Query(None, description="最大回撤幅度上限（小数，0.2 = 20%）"),
    min_score: float | None = Query(None, description="综合评分下限（0-100）"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    user_id = str(user.id)
    offset = (page - 1) * page_size

    try:
        report_filters = parse_report_filters({
            "grade": grade if grade not in (None, "") else (rating or ""),
            "min_ls_sharpe": min_ls_sharpe,
            "max_ls_sharpe": max_ls_sharpe,
            "min_ls_annual": min_ls_annual,
            "max_ls_annual": max_ls_annual,
            "min_ic": min_ic,
            "max_ic": max_ic,
            "min_ic_ir": min_ic_ir,
            "max_ic_ir": max_ic_ir,
            "max_turnover": max_turnover,
            "max_drawdown": max_drawdown,
            "min_score": min_score,
        })
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    memory_tasks = []
    with tasks_lock:
        for t in tasks.values():
            if t.get("user_id") == user_id:
                if session_id is not None and t.get("session_id") != session_id:
                    continue
                if task_type is not None and t.get("task_type") != task_type:
                    continue
                if status is not None:
                    t_status = t.get("status", "")
                    if status == "running":
                        if t_status in ("completed", "failed"):
                            continue
                    elif t_status != status:
                        continue
                safe = {k: v for k, v in t.items() if k not in ("user_id",)}
                memory_tasks.append(safe)

    query = select(TaskModel).where(TaskModel.user_id == user.id)
    if session_id is not None:
        import uuid as _uuid
        try:
            query = query.where(TaskModel.session_id == _uuid.UUID(session_id))
        except ValueError:
            pass
    if task_type is not None:
        query = query.where(TaskModel.task_type == task_type)
    if status is not None:
        query = query.where(TaskModel.status == status)
    query = query.order_by(desc(TaskModel.created_at))
    result = await db.execute(query)
    db_tasks = result.scalars().all()

    memory_ids = {t["task_id"] for t in memory_tasks}
    merged = list(memory_tasks)
    for dt in db_tasks:
        if dt.id not in memory_ids:
            dur = None
            if dt.status in ("completed", "failed", "cancelled", "iteration_completed") and dt.created_at and dt.updated_at:
                dur = round((dt.updated_at - dt.created_at).total_seconds(), 1)
            task_dict = {
                "task_id": dt.id,
                "status": dt.status,
                "task_type": dt.task_type,
                "session_id": str(dt.session_id) if dt.session_id else None,
                "params": dt.params,
                "expression": dt.expression,
                "result": dt.result,
                "error": dt.error,
                "created_at": _ensure_utc(dt.created_at).isoformat() if dt.created_at else None,
                "completed_at": _ensure_utc(dt.updated_at).isoformat() if dt.status in ("completed", "failed", "cancelled", "iteration_completed") and dt.updated_at else None,
                "duration_seconds": dur,
            }
            merged.append(task_dict)

    def sort_value(task: dict):
        params = task.get("params") or {}
        result = task.get("result") or {}
        if sort_by == "instruction":
            value = params.get("research_instruction")
            if not value and params.get("input_kind") != "expression":
                value = params.get("prompt") or (result.get("llm") or {}).get("prompt")
        elif sort_by == "tag":
            value = params.get("tag")
        elif sort_by == "task_id":
            value = task["task_id"]
        elif sort_by == "duration":
            value = task.get("duration_seconds")
            if value is None and isinstance(task.get("completed_at"), (int, float)) and isinstance(task.get("created_at"), (int, float)):
                value = task["completed_at"] - task["created_at"]
        else:
            value = extract_report_summary(task).get(sort_by)
        if sort_by == "created_at" and isinstance(value, str):
            try:
                return _ensure_utc(datetime.fromisoformat(value)).timestamp()
            except ValueError:
                return None
        if sort_by == "grade":
            return {"A": 4, "B": 3, "C": 2, "D": 1}.get(value)
        if isinstance(value, str):
            return value.strip().casefold() or None
        return value

    merged = apply_report_filters(merged, report_filters)
    ordered = sorted(((sort_value(t), t) for t in merged), key=lambda x: x[1]["task_id"])
    present = sorted((pair for pair in ordered if pair[0] is not None), key=lambda x: x[0], reverse=sort_dir == "desc")
    merged = [task for _, task in present] + [task for value, task in ordered if value is None]
    total = len(merged)
    merged = merged[offset:offset + page_size]
    listed = [attach_report_summary(sanitize_task_response(t)) for t in merged]
    return {"tasks": listed, "page": page, "page_size": page_size, "total": total}


@router.get("/api/v1/tasks/{task_id}", summary="查询任务状态和结果")
async def get_task(
    task_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """返回任务当前状态。status=completed 时 result 字段包含回测指标（Sharpe、IC、Fitness 等）。回测是异步的，提交后需轮询此端点直到 status 变为 completed 或 failed。"""
    user_id = str(user.id)

    task = tasks.get(task_id)
    if task:
        if task.get("user_id") != user_id:
            raise HTTPException(status_code=404, detail="Task not found")
        safe = {k: v for k, v in task.items() if k not in ("created_at", "user_id")}
        return sanitize_task_response(safe)

    result = await db.execute(
        select(TaskModel).where(TaskModel.id == task_id, TaskModel.user_id == user.id)
    )
    db_task = result.scalar_one_or_none()
    if not db_task:
        raise HTTPException(status_code=404, detail="Task not found")

    resp = {
        "task_id": db_task.id,
        "status": db_task.status,
        "task_type": db_task.task_type,
        "params": db_task.params,
        "expression": db_task.expression,
        "result": db_task.result,
        "error": db_task.error,
    }
    if db_task.status == "iteration_completed" and isinstance(db_task.result, dict):
        resp["candidates"] = db_task.result.get("candidates", [])
        resp["candidates_done"] = len(resp["candidates"])
        resp["candidates_total"] = len(resp["candidates"])
        resp["task_type"] = "iteration"
        resp["parent_task_id"] = db_task.result.get("parent_task_id")
    return sanitize_task_response(resp)


@router.post("/api/v1/tasks/{task_id}/analysis/retry", status_code=202)
async def retry_task_analysis(
    task_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    task = tasks.get(task_id)
    if task is None:
        row = (await db.execute(
            select(TaskModel).where(TaskModel.id == task_id, TaskModel.user_id == user.id)
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Task not found")
        if (row.result or {}).get("analysis_status") not in ("failed", "unavailable"):
            raise HTTPException(status_code=409, detail="Analysis is not eligible for retry")
        candidate = {
            "task_id": row.id, "user_id": str(row.user_id), "status": row.status,
            "task_type": row.task_type, "session_id": row.session_id, "expression": row.expression,
            "params": row.params, "result": row.result, "error": row.error,
            "created_at": _ensure_utc(row.created_at).timestamp(), "completed_at": _ensure_utc(row.updated_at).timestamp(),
        }
        with tasks_lock:
            task = tasks.setdefault(task_id, candidate)
    if task.get("user_id") != str(user.id):
        raise HTTPException(status_code=404, detail="Task not found")
    if not start_task_analysis(task, retry=True):
        raise HTTPException(status_code=409, detail="Analysis is not eligible for retry or model is not configured")
    return {"status": "running"}


@router.post("/api/v1/tasks/{task_id}/sse-ticket")
async def create_ticket(task_id: str):
    task = tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"ticket": "noop"}


@router.get("/api/v1/tasks/{task_id}/stream")
async def stream_task(task_id: str, request: Request):
    import quantgpt.task_store as _ts

    task = tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    with _ts.sse_lock:
        if _ts.active_sse_count >= MAX_SSE_CONNECTIONS:
            raise HTTPException(status_code=503, detail="SSE 连接数已满")
        _ts.active_sse_count += 1

    async def event_generator():
        try:
            last_status = None
            last_candidates_done = -1
            last_report_status = None
            deadline = time.monotonic() + SSE_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                task = tasks.get(task_id)
                if not task:
                    yield f"event: error\ndata: {json.dumps({'error': 'Task not found'})}\n\n"
                    return

                current_status = task.get("status")
                current_candidates_done = task.get("candidates_done", -1)
                # Q3: 报告在后台线程渲染，report_status 变化也要推送给前端
                current_report_status = (task.get("result") or {}).get("report_status")
                if (current_status != last_status
                        or current_candidates_done != last_candidates_done
                        or current_report_status != last_report_status):
                    last_status = current_status
                    last_candidates_done = current_candidates_done
                    last_report_status = current_report_status
                    safe = {k: v for k, v in task.items() if k not in ("created_at", "user_id")}
                    safe = sanitize_task_response(safe)
                    payload = json.dumps(safe, ensure_ascii=False, default=str)
                    yield f"event: update\ndata: {payload}\n\n"

                    if current_status in ("completed", "failed", "iteration_completed"):
                        # Q3: 任务已 completed 但报告还在生成 → 继续推送，等 report_status
                        # 落定（ready/failed）或流超时才结束，前端才能拿到 report_url。
                        if current_status == "completed" and current_report_status == "generating":
                            pass
                        else:
                            yield f"event: done\ndata: {json.dumps({'status': current_status})}\n\n"
                            return

                await asyncio.sleep(0.5)

            yield f"event: error\ndata: {json.dumps({'error': 'Stream timeout'})}\n\n"
        finally:
            with _ts.sse_lock:
                _ts.active_sse_count = max(0, _ts.active_sse_count - 1)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
