"""提交准入收口（T18c，计划_业务异常分档映射_v1.md §4.3）。

T18b 只有 ``/api/v1/auto_backtest`` 一处闸门：走 ``/composite-backtest``、``/compare-factors``、
迭代接口或 MCP 通道时，可用内存不足仍会把任务塞进进程池 —— 那正是 T18 的 P0 触发路径。

这个模块把「入口处的内存准入」收成一个函数，HTTP 与 MCP 共用同一条判定：

- HTTP：``require_admission()``（阈值 = ``QUANTGPT_MIN_FREE_MEM_MB``，默认 1500MB）
  不足时抛 :class:`~quantgpt.error_taxonomy.DataUnavailableError` → 全局处理器给 **503 + Retry-After: 30**；
- MCP：``require_admission(channel="mcp")``（阈值 = ``QUANTGPT_MCP_MIN_FREE_MEM_MB``，默认 **400MB**，
  单独放低避免误伤小批量）不足时抛同一个异常，由工具层 ``error_json`` 转成
  ``{"error_code": "data_unavailable", "retryable": true}``，不返回半成品。

**量不到内存就放行**（与 memory_guard 一致）：闸门不能在量不出内存的机器上把服务关死。
闸门只挡**新任务**，已经在跑的任务不受影响。
"""

from __future__ import annotations

import logging
import os

from .error_taxonomy import RETRY_AFTER_SECONDS, DataUnavailableError
from .memory_guard import memory_pressure_message

logger = logging.getLogger(__name__)

#: MCP 通道的独立阈值（决策点 3：小批量 worker ~450MB，400MB 比 1500MB 更宽松）
ENV_MCP_MIN_FREE_MEM_MB = "QUANTGPT_MCP_MIN_FREE_MEM_MB"
DEFAULT_MCP_MIN_FREE_MEM_MB = 400


def mcp_min_free_mem_mb() -> int:
    """MCP 准入阈值：``QUANTGPT_MCP_MIN_FREE_MEM_MB``，非法/负值回退默认 400，0=关闭闸门。"""
    raw = os.environ.get(ENV_MCP_MIN_FREE_MEM_MB, "")
    try:
        value = int(float(raw)) if raw else DEFAULT_MCP_MIN_FREE_MEM_MB
    except ValueError:
        logger.warning(
            "%s 不是数字（%r），按默认 %d MB 处理", ENV_MCP_MIN_FREE_MEM_MB, raw, DEFAULT_MCP_MIN_FREE_MEM_MB
        )
        return DEFAULT_MCP_MIN_FREE_MEM_MB
    if value < 0:
        return DEFAULT_MCP_MIN_FREE_MEM_MB
    return value  # 0 = 显式关闭


def admission_threshold_mb(channel: str = "http") -> int:
    """该通道的阈值（HTTP 读 memory_guard 的配置，MCP 读自己的）。"""
    if channel == "mcp":
        return mcp_min_free_mem_mb()
    from .memory_guard import min_free_mem_mb

    return min_free_mem_mb()


def require_admission(*, channel: str = "http", threshold_mb: int | None = None) -> None:
    """入口闸门：可用内存不足就抛 :class:`DataUnavailableError`（503 / 可重试 / Retry-After）。

    放在「接受即起 CPU 任务」的入口最前面（取数之前），失败时不建任务、不进队列。
    """
    from .memory_guard import ENV_MIN_FREE_MEM_MB, available_memory_mb, check_memory_admission

    threshold = admission_threshold_mb(channel) if threshold_mb is None else int(threshold_mb)
    allowed, available, effective_threshold = check_memory_admission(threshold)
    if allowed:
        return

    env_name = ENV_MCP_MIN_FREE_MEM_MB if channel == "mcp" else ENV_MIN_FREE_MEM_MB
    message = memory_pressure_message(available if available is not None else 0.0, effective_threshold, env_name=env_name)
    logger.warning(
        "[%s] 准入拒绝新任务：可用 %s MB < 阈值 %d MB（阈值变量 %s）",
        channel,
        "不可测" if available is None else f"{available:.0f}",
        effective_threshold,
        env_name,
    )
    raise DataUnavailableError(
        message,
        details={
            "channel": channel,
            "available_mem_mb": None if available is None else round(available, 1),
            "threshold_mb": effective_threshold,
            "threshold_env": env_name,
            "retry_after_seconds": RETRY_AFTER_SECONDS,
        },
    )
