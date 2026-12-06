"""统一 MCP 工具错误语义（T29，计划 v1 §4）。

所有 MCP 工具的错误输出共用同一组字段：

    {"error": <原文案>, "error_code": <六选一>, "retryable": bool, "stage": <阶段>, "details": {...}}

- `error` 与旧版逐字一致（就是 ``str(exc)``），老客户端只读这个字段，形状不能变；
- `error_code` 只有六个取值（:data:`ERROR_CODES`）；
- 只有 :data:`TRANSIENT_ERROR_CODES`（memory / worker_crash / timeout）是可重试的瞬态失败，
  validation 与 data_unavailable 是确定性失败——重试只是白烧一次进程池；
- `stage` 说明失败发生在哪一步（工具名或批内阶段），`details` 放可归因的结构化线索。

调用侧用法：

    from .mcp_errors import error_json, classify_exception, is_transient, McpToolError

    except Exception as exc:
        return error_json(exc, "run_backtest")        # 工具层
    payload = classify_exception(exc, "backtest")      # 批内：要不要重试
"""

from __future__ import annotations

import json
from concurrent.futures.process import BrokenProcessPool
from typing import Any

# ---- 词表（唯一真源；工具与批跑器都从这里取）----

ERROR_CODES: tuple[str, ...] = (
    "validation",        # 表达式/参数不合法：改输入才有用，重试无意义
    "data_unavailable",  # 数据源试过了就是没有：重试无意义
    "memory",            # 内存分配失败：释放内存或缩小池/窗口后可重试
    "worker_crash",      # worker 进程死亡 / 进程池断掉：重建池可重试
    "timeout",           # 超时：可重试
    "internal",          # 其它未归类异常：默认不重试
)

TRANSIENT_ERROR_CODES: frozenset[str] = frozenset({"memory", "worker_crash", "timeout"})

_VALIDATION_TYPES: tuple[type[BaseException], ...] = (ValueError, SyntaxError)


class McpToolError(RuntimeError):
    """工具内部主动抛出的可归因错误（没有底层异常时，硬错误也走同一条分类路）。

    自带 ``error_code`` / ``stage`` / ``details`` 时，:func:`classify_exception` 直接沿用，
    不再猜——这样「没有行情数据」这类硬错误与真实异常在批跑器里得到同一套字段。
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "internal",
        stage: str | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.stage = stage
        self.details = dict(details or {})
        self.retryable_override = retryable


def retryable_for_code(error_code: str) -> bool:
    return error_code in TRANSIENT_ERROR_CODES


def _memory_error(exc: BaseException) -> bool:
    """worker 侧的内存耗尽（与 task_executor.is_memory_error 同一判据的兜底版）。"""
    try:
        from .task_executor import is_memory_error

        return is_memory_error(exc)
    except Exception:  # pragma: no cover - 兜底：导入失败也不影响主分类
        text = f"{type(exc).__name__} {exc}".lower()
        return "memoryerror" in text or "cannot allocate" in text or "out of memory" in text


def _exception_label(exc: BaseException) -> str:
    """details.exception_type 用裸类名（给 Agent 看的是可 grep 的短标记，不是导入路径）。"""
    return type(exc).__name__


def _is_business_error(exc: BaseException):
    """T18c：`error_taxonomy.BusinessError`（业务分档）——命中就照它的档位，不猜。"""
    try:
        from .error_taxonomy import BusinessError
    except Exception:  # pragma: no cover
        return None
    return exc if isinstance(exc, BusinessError) else None


def classify_exception(exc: BaseException, stage: str) -> dict[str, Any]:
    """把一个异常归到六个错误码之一，返回统一错误字典（``error`` 字段保持原文案）。"""
    details: dict[str, Any] = {"exception_type": _exception_label(exc)}
    error_code: str | None = None
    retryable: bool | None = None
    declared_stage: str | None = None

    if isinstance(exc, McpToolError):
        declared_stage = exc.stage
        details.update(exc.details)
        retryable = exc.retryable_override
        candidate = exc.error_code
        if candidate in ERROR_CODES:
            error_code = candidate
        else:
            error_code = "internal"
            details["declared_error_code"] = candidate
    elif (business := _is_business_error(exc)) is not None:
        # T18c：业务档 → MCP 词表的映射（503=可重试的数据不可用，422=确定性 validation）
        error_code = "data_unavailable" if business.http_status >= 500 else "validation"
        retryable = bool(business.retryable)
        details["business_error_code"] = business.code
        if business.details:
            details["business_details"] = dict(business.details)
    elif isinstance(exc, MemoryError) or _memory_error(exc):
        error_code = "memory"
    elif isinstance(exc, BrokenProcessPool):
        error_code = "worker_crash"
    elif _is_worker_crash(exc):
        # WorkerCrashError 自带 cause：内存杀掉的 worker 归 memory，其余归 worker_crash
        cause = getattr(exc, "cause", None)
        error_code = "memory" if cause is not None and _memory_error(cause) else "worker_crash"
        for attr in ("rebuilds", "available_mem_mb"):
            value = getattr(exc, attr, None)
            if value is not None:
                details[attr] = value
        if cause is not None:
            details["cause_exception_type"] = _exception_label(cause)
    elif isinstance(exc, TimeoutError):
        error_code = "timeout"
    elif isinstance(exc, _VALIDATION_TYPES):
        error_code = "validation"
    elif _is_data_unavailable(exc):
        error_code = "data_unavailable"
    else:
        error_code = "internal"

    if retryable is None:
        retryable = retryable_for_code(error_code)

    return {
        "error": str(exc),
        "error_code": error_code,
        "retryable": bool(retryable),
        "stage": declared_stage or stage,
        "details": details,
    }


def _is_data_unavailable(exc: BaseException) -> bool:
    try:
        from .pit_fundamentals import FundamentalDataUnavailable
    except Exception:  # pragma: no cover
        return False
    return isinstance(exc, FundamentalDataUnavailable)


def _is_worker_crash(exc: BaseException) -> bool:
    try:
        from .task_executor import WorkerCrashError
    except Exception:  # pragma: no cover
        return False
    return isinstance(exc, WorkerCrashError)


def error_payload(exc: BaseException, stage: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    """统一错误字典（可用于返回，也可用于决定要不要重试）。"""
    payload = classify_exception(exc, stage)
    if details:
        payload["details"] = {**payload["details"], **details}
    return payload


def error_json(exc: BaseException, stage: str, details: dict[str, Any] | None = None) -> str:
    """工具层的统一错误返回：JSON 字符串，字段见模块 docstring。"""
    return json.dumps(error_payload(exc, stage, details), ensure_ascii=False)


def hard_error_json(
    message: str, error_code: str, stage: str, details: dict[str, Any] | None = None
) -> str:
    """没有底层异常的硬错误（参数越界、数据为空）也发同一套字段。"""
    return json.dumps(hard_error_payload(message, error_code, stage, details), ensure_ascii=False)


def hard_error_payload(
    message: str, error_code: str, stage: str, details: dict[str, Any] | None = None
) -> dict[str, Any]:
    code = error_code if error_code in ERROR_CODES else "internal"
    return {
        "error": message,
        "error_code": code,
        "retryable": retryable_for_code(code),
        "stage": stage,
        "details": dict(details or {}),
    }


def is_transient(payload: dict[str, Any]) -> bool:
    """批跑器的重试判据：只有瞬态错误才值得再投一次。"""
    return payload.get("error_code") in TRANSIENT_ERROR_CODES and bool(payload.get("retryable"))
