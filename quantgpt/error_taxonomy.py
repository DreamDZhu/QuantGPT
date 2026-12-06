"""业务异常分档（T18c，计划_业务异常分档映射_v1.md §4.1）。

纯函数、无 IO、不改写原文：把 worker/引擎抛出的异常分成三档，让「用户可自行修正」与
「引擎真崩了」在接口上可区分：

| 档 | HTTP | code | 判据 |
|---|---|---|---|
| 参数/区间/池不足 | 422 | ``business.invalid_param`` / ``business.insufficient_data`` | 类型白名单 + 已知消息白名单 |
| 数据服务不可用 | 503 + ``Retry-After`` | ``business.data_unavailable`` | UniverseServiceError / BenchmarkServiceError / FundamentalsServiceError … |
| 未知 | 500（任务面走通用文案 + ``traceback_id``） | ``internal`` | 其余一律不在这里判定 |

**关键约束（计划的风险表第一条）**：`classify()` 只按 `isinstance` + 显式白名单短语判定，
绝不把任意 `ValueError` 判成 422 —— 真 bug 被标成「用户错误」比不可归因更糟。
未命中一律返回 ``None``，交回调用方（内存归因 / 通用文案 + traceback_id）。

内存类与 worker 崩溃类**不在这里判定**：T18b 的归因链（``task_executor.is_memory_error`` /
``describe_worker_crash``）保持原样，本模块只补业务档。
"""

from __future__ import annotations

import uuid
from typing import Any

#: 503 的重试提示（计划 §4.3：闸门与数据服务不可用一律带 Retry-After: 30）
RETRY_AFTER_SECONDS = 30

#: 与 T18b 一致：面向用户的文案一律截断
MAX_MESSAGE_CHARS = 500

#: 未知异常的日志/接口对照编号长度（8 位十六进制，用户在界面看到的编号与日志同一串）
TRACEBACK_ID_LENGTH = 8

# ---- error_code 词表（与 mcp_errors.ERROR_CODES 的映射见 runtime_error_code）----

CODE_INVALID_PARAM = "business.invalid_param"
CODE_INSUFFICIENT_DATA = "business.insufficient_data"
CODE_DATA_UNAVAILABLE = "business.data_unavailable"
CODE_INTERNAL = "internal"
CODE_MEMORY = "memory"
CODE_WORKER_CRASH = "worker_crash"


# ---------------------------------------------------------------------------
# 异常类型
# ---------------------------------------------------------------------------

class BusinessError(Exception):
    """业务类失败基类：自带 http_status / code / 中文文案 / 英文文案。

    ``str(exc)`` 就是给用户看的文案（中英双语、已截断），与 T15/T18b 的既有约定一致：
    文案本身即契约，调用方不需要再拼一遍。
    """

    http_status: int = 500
    code: str = CODE_INTERNAL
    retryable: bool = False
    retry_after_seconds: int | None = None

    default_zh: str = "请求未能完成，请检查参数后重试。"
    default_en: str = "The request could not be completed; check the parameters and retry."

    def __init__(
        self,
        zh: str | None = None,
        en: str | None = None,
        *,
        code: str | None = None,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
        cause: BaseException | None = None,
    ) -> None:
        self.zh = (zh or self.default_zh).strip()
        if en is not None:
            self.en = en.strip()
        elif "[EN]" in self.zh:
            # 原文已经是中英双语（T15 的字段不可用文案）：照原样传出去，不再套一层默认英文
            self.en = ""
        else:
            self.en = self.default_en.strip()
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        self.details = dict(details or {})
        self.cause = cause
        super().__init__(self.user_message())

    # ---- 对外文案 ----
    def user_message(self) -> str:
        """中英双语文案（与 T18b/T15 同形状：中文 + 换行 + ``[EN] …``）。

        ``self.en`` 为空表示「原文已经是双语」，此时原样返回，不再拼一层默认英文。
        """
        if not self.en:
            return self.zh[:MAX_MESSAGE_CHARS]
        return f"{self.zh}\n[EN] {self.en}"[:MAX_MESSAGE_CHARS]

    def to_dict(self) -> dict[str, Any]:
        """HTTP 响应体（``detail`` 保持字符串：前端靠它做 toast，不能改成对象）。"""
        payload: dict[str, Any] = {"detail": self.user_message(), "error_code": self.code}
        if self.details:
            payload["details"] = dict(self.details)
        return payload

    def response_headers(self) -> dict[str, str] | None:
        if self.http_status == 503:
            seconds = self.retry_after_seconds if self.retry_after_seconds is not None else RETRY_AFTER_SECONDS
            return {"Retry-After": str(seconds)}
        return None


class InvalidParameterError(BusinessError):
    """参数类业务失败（表达式/池/口径不合法）→ 422，改输入才有用，重试无意义。"""

    http_status = 422
    code = CODE_INVALID_PARAM
    retryable = False


class InsufficientDataError(BusinessError):
    """区间太短 / 池太小 / 字段在该池无有效值 → 422（用户拉长区间或换池即可修正）。"""

    http_status = 422
    code = CODE_INSUFFICIENT_DATA
    retryable = False

    default_zh = "区间或股票池内的有效数据不足，无法完成分组回测：请拉长区间或改用更大的股票池。"
    default_en = "Not enough valid data in the requested range/universe: widen the date range or use a larger universe."


class DataUnavailableError(BusinessError):
    """数据服务不可用 / 内存闸门拒绝新任务 → 503 + Retry-After（可重试）。"""

    http_status = 503
    code = CODE_DATA_UNAVAILABLE
    retryable = True
    retry_after_seconds = RETRY_AFTER_SECONDS

    default_zh = "数据服务当前不可用，请稍后重试。"
    default_en = "The data service is currently unavailable, please retry later."


# ---------------------------------------------------------------------------
# 白名单（逐条来自现有抛出点，实测确认，不猜）
# ---------------------------------------------------------------------------

#: isinstance 白名单：这些是「数据服务/取数层」的不可用信号，重试有意义 → 503。
#: 惰性导入（见 _service_types）：本模块被 task_executor 引用，不能反过来依赖重模块。
SERVICE_UNAVAILABLE_MODULES: tuple[tuple[str, str], ...] = (
    ("quantgpt.universe_service", "UniverseServiceError"),
    ("quantgpt.benchmark_service", "BenchmarkServiceError"),
    ("quantgpt.fundamentals_xingyao", "FundamentalsServiceError"),
    ("quantgpt.fundamental_history", "FundamentalHistoryError"),
)

#: isinstance 白名单：字段/口径不可用（确定性，重试无意义）→ 保持 T15 的 422 与原文案。
DETERMINISTIC_FIELD_TYPES: tuple[tuple[str, str], ...] = (
    ("quantgpt.pit_fundamentals", "FundamentalDataUnavailable"),
)

#: 消息白名单：**只有这些已知短语**才允许把异常判成业务档（计划 §4.1 的硬约束）。
#: 每项 = (短语, 目标类, 中文文案要点, 英文文案)。短语是源码里的原文，可 grep。
PHRASE_RULES: tuple[tuple[str, type[BusinessError], str, str], ...] = (
    (
        "Not enough rebalance dates",  # quantgpt/backtest.py:194
        InsufficientDataError,
        "区间内调仓日不足（少于 2 个），无法做分组回测：请拉长 start_date~end_date，或减小 holding_period / n_groups。",
        "Not enough rebalance dates (fewer than 2) for a grouped backtest: widen the date range, or lower holding_period / n_groups.",
    ),
    (
        "Could not form enough quantile groups",  # quantgpt/backtest.py:222
        InsufficientDataError,
        "分组数不足：池内该因子的有效标的太少（表达式在多数标的上取值相同或缺失）。请换更大的股票池、减小 n_groups，或检查表达式是否在该池恒为常数。",
        "Could not form enough quantile groups: too few distinct valid values in this universe. Use a larger universe, lower n_groups, or check whether the expression is constant here.",
    ),
    (
        "没有任何有效值",  # quantgpt/pit_fundamentals.py:577/682（no_valid_values 的实际文案）
        InsufficientDataError,
        "表达式所用字段在该池/该区间没有任何有效值，因子只能是 NaN：请换字段，或把区间移到该字段有数据的时段。",
        "The field used by the expression has no valid value in this universe/window, so the factor is all-NaN: pick another field, or move the window to a period where it has data.",
    ),
    (
        "未获取到行情数据",  # quantgpt/schemas.py:245（fetch_market_data）
        InsufficientDataError,
        "该股票池在该区间没有取到行情数据：请确认日期在数据覆盖范围内（因子研究最早 2014-01-01），或改用其它股票池。",
        "No market data was fetched for this universe/range: check that the dates are inside the covered range (factor research starts 2014-01-01), or use another universe.",
    ),
)


def _resolve_type(module_name: str, attr: str) -> type[BaseException] | None:
    """惰性取异常类型；模块不可用（裁剪部署/循环导入途中）就当没这条规则。"""
    try:
        import importlib

        mod = importlib.import_module(module_name)
    except Exception:  # pragma: no cover - 部署裁剪
        return None
    candidate = getattr(mod, attr, None)
    return candidate if isinstance(candidate, type) and issubclass(candidate, BaseException) else None


def _service_unavailable_types() -> tuple[type[BaseException], ...]:
    return tuple(
        t for t in (_resolve_type(m, a) for m, a in SERVICE_UNAVAILABLE_MODULES) if t is not None
    )


def _deterministic_field_types() -> tuple[type[BaseException], ...]:
    return tuple(
        t for t in (_resolve_type(m, a) for m, a in DETERMINISTIC_FIELD_TYPES) if t is not None
    )


def known_phrases() -> tuple[str, ...]:
    """消息白名单（只读，给测试与文档用）：任何新增短语都必须先进这张表。"""
    return tuple(phrase for phrase, _cls, _zh, _en in PHRASE_RULES)


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------

def classify(exc: BaseException) -> BusinessError | None:
    """把异常归到业务档；**不属于业务档就返回 None**（不改写、不猜）。

    顺序：已是 BusinessError（原样返回）→ 类型白名单 → 消息白名单 → None。
    内存类 / worker 崩溃类刻意不在此判定（T18b 归因链不动）。
    """
    if isinstance(exc, BusinessError):
        return exc

    text = str(exc)

    for candidate in _deterministic_field_types():
        if isinstance(exc, candidate):
            # 保持 T15 的语义：字段/口径不可用是确定性失败，文案就是异常原文，不重写。
            return InvalidParameterError(
                text, code=CODE_INVALID_PARAM, details={"exception_type": type(exc).__name__}, cause=exc
            )

    for candidate in _service_unavailable_types():
        if isinstance(exc, candidate):
            return DataUnavailableError(
                f"成分/基准/基本面数据服务不可用，请稍后重试：{text}",
                code=CODE_DATA_UNAVAILABLE,
                details={"exception_type": type(exc).__name__, "retry_after_seconds": RETRY_AFTER_SECONDS},
                cause=exc,
            )

    for phrase, cls, zh, en in PHRASE_RULES:
        if phrase in text:
            return cls(
                f"{zh}（原始错误：{text[:200]}）",
                en=f"{en} (original error: {text[:200]})",
                details={"exception_type": type(exc).__name__, "matched_phrase": phrase},
                cause=exc,
            )

    return None


def describe_business_error(exc: BaseException) -> str | None:
    """归因文案（命中业务档时返回中英双语文案，否则 None）。"""
    business = classify(exc)
    return business.user_message() if business is not None else None


# ---------------------------------------------------------------------------
# 未知异常：通用文案 + traceback_id（同一串写日志，用户能给维护者）
# ---------------------------------------------------------------------------

def new_traceback_id() -> str:
    """8 位十六进制对照编号（同一异常在任务对象与日志里是同一个 id）。"""
    return uuid.uuid4().hex[:TRACEBACK_ID_LENGTH]


def internal_error_text(traceback_id: str) -> str:
    """未归因失败的用户文案：保留原通用语义，附可核对的编号。"""
    return (
        f"回测过程中发生内部错误，请稍后重试（排查编号 {traceback_id}，把它给维护者即可定位日志）。"
        f"\n[EN] Internal error while running the backtest (traceback id {traceback_id}); "
        "retry later or quote this id to the maintainer."
    )[:MAX_MESSAGE_CHARS]


# ---------------------------------------------------------------------------
# 任务面 / MCP 面的 error_code（同一份判定，两处复用）
# ---------------------------------------------------------------------------

def runtime_error_code(exc: BaseException) -> str:
    """失败任务的 ``task["error_code"]``：业务档用它自己的 code，其余沿用既有词表。"""
    business = classify(exc)
    if business is not None:
        return business.code

    name = type(exc).__name__
    try:
        from .task_executor import WorkerCrashError, is_memory_error
    except Exception:  # pragma: no cover - 兜底：import 失败不影响主分类
        is_memory_error = None  # type: ignore[assignment]
        WorkerCrashError = None  # type: ignore[assignment]
    else:
        if is_memory_error(exc):
            return CODE_MEMORY
        if isinstance(exc, WorkerCrashError):
            cause = getattr(exc, "cause", None)
            return CODE_MEMORY if cause is not None and is_memory_error(cause) else CODE_WORKER_CRASH

    if isinstance(exc, MemoryError) or "MemoryError" in name or "BrokenProcessPool" in name:
        return CODE_MEMORY if isinstance(exc, MemoryError) else CODE_WORKER_CRASH
    return CODE_INTERNAL
