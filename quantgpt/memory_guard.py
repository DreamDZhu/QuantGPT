"""提交前内存准入（T18b P0-1）。

T18 实测的因果链：系统可用内存被历史遗留 worker 吃穿 → worker 里 numpy/pandas 分配失败
→ worker 进程死亡 → ``BrokenProcessPool`` → 整个进程池不再接受任务，只能重启服务。

所以闸门放在**提交面**：可用物理内存低于 ``QUANTGPT_MIN_FREE_MEM_MB``（默认 1500MB）时
直接 503（中英双语），不进执行队列 —— 比"放进去等它崩"便宜，也不会把任务标成不可归因的失败。

探测顺序：psutil（若已安装）→ Windows ``GlobalMemoryStatusEx`` → Linux ``/proc/meminfo``。
**量不到就不阻塞**（返回 None → 放行）：闸门只在量得出内存的机器上生效，不把服务关死。
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import sys

logger = logging.getLogger(__name__)

#: 默认准入阈值（MB）。0 表示关闭闸门。
DEFAULT_MIN_FREE_MEM_MB = 1500
ENV_MIN_FREE_MEM_MB = "QUANTGPT_MIN_FREE_MEM_MB"

MAX_MESSAGE_CHARS = 500


def min_free_mem_mb() -> int:
    """准入阈值（MB）：``QUANTGPT_MIN_FREE_MEM_MB``，非法/空值回退默认 1500。"""
    raw = os.environ.get(ENV_MIN_FREE_MEM_MB, "")
    try:
        value = int(float(raw)) if raw else DEFAULT_MIN_FREE_MEM_MB
    except ValueError:
        logger.warning("%s 不是数字（%r），按默认 %d MB 处理", ENV_MIN_FREE_MEM_MB, raw, DEFAULT_MIN_FREE_MEM_MB)
        return DEFAULT_MIN_FREE_MEM_MB
    if value < 0:
        return DEFAULT_MIN_FREE_MEM_MB
    return value  # 0 = 显式关闭闸门


def available_memory_mb() -> float | None:
    """系统**可用物理内存**（MB）。量不到返回 None（调用方据此放行）。"""
    try:
        import psutil  # type: ignore

        return float(psutil.virtual_memory().available) / 1024.0 / 1024.0
    except ImportError:
        pass
    except Exception as exc:  # psutil 在受限环境里也可能抛
        logger.debug("psutil 探测可用内存失败: %s", exc)

    if sys.platform.startswith("win"):
        value = _available_mb_windows()
        if value is not None:
            return value
    if sys.platform.startswith("linux"):
        value = _available_mb_linux()
        if value is not None:
            return value
    logger.debug("无法探测系统可用内存（platform=%s）：内存准入不生效", sys.platform)
    return None


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _available_mb_windows() -> float | None:
    try:
        windll = ctypes.windll.kernel32  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None
    stat = _MemoryStatusEx()
    stat.dwLength = ctypes.sizeof(stat)
    try:
        if not windll.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return None
    except Exception as exc:
        logger.debug("GlobalMemoryStatusEx 失败: %s", exc)
        return None
    return float(stat.ullAvailPhys) / 1024.0 / 1024.0


def _available_mb_linux() -> float | None:
    try:
        text = open("/proc/meminfo", encoding="utf-8").read()
    except OSError:
        return None
    match = re.search(r"^MemAvailable:\s+(\d+)\s+kB", text, re.MULTILINE)
    if not match:
        return None
    return float(match.group(1)) / 1024.0


def memory_pressure_message(
    available_mb: float, threshold_mb: int, *, env_name: str = ENV_MIN_FREE_MEM_MB
) -> str:
    """503 的中英双语文案（含两个数字与阈值变量名，用户能自己调）。

    ``env_name``（T18c）：MCP 通道的阈值另有变量，文案必须写对是哪个变量，
    否则用户按 HTTP 的变量调半天也不会生效。
    """
    zh = (
        f"服务内存不足，已拒绝新任务：系统可用物理内存约 {available_mb:.0f}MB，"
        f"低于准入阈值 {threshold_mb}MB（可用 {env_name} 调整）。"
        "已有任务不受影响；请关闭占内存的进程或清理残留 worker 后重试。"
    )
    en = (
        f"Out of memory admission: only {available_mb:.0f}MB physical memory available, "
        f"below the {threshold_mb}MB admission threshold (set {env_name}). "
        "Running tasks are unaffected; free memory or clean up leftover workers and retry."
    )
    return f"{zh}\n[EN] {en}"[:MAX_MESSAGE_CHARS]


def check_memory_admission(threshold_mb: int | None = None) -> tuple[bool, float | None, int]:
    """提交准入。返回 ``(允许, 可用MB或None, 阈值MB)``。

    - ``threshold_mb=None`` ⇒ 用 ``QUANTGPT_MIN_FREE_MEM_MB``（HTTP 通道默认，向后兼容）；
      传数值则按该阈值判定（T18c：MCP 通道用自己的 400MB）；
    - 阈值为 0（显式关闭）或量不到内存 ⇒ 放行；
    - 可用内存 < 阈值 ⇒ 拒绝（调用方应返回 503）。
    """
    threshold = min_free_mem_mb() if threshold_mb is None else int(threshold_mb)
    available = available_memory_mb()
    if threshold <= 0 or available is None:
        return True, available, threshold
    if available >= threshold:
        return True, available, threshold
    logger.warning(
        "内存准入拒绝新任务：可用 %.0fMB < 阈值 %dMB", available, threshold
    )
    return False, available, threshold
