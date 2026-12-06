"""Task execution backends: ProcessPool (default) or Celery (distributed).

Backtest orchestration threads call ``get_executor().submit_cpu_work(fn, ...)``
to offload CPU-bound pandas/numpy work to a separate process, bypassing the GIL.

Configuration via environment variables:
    QUANTGPT_TASK_BACKEND  = "process" | "celery" | "thread"  (default: process)
    QUANTGPT_WORKER_PROCESSES = int  (default: min(4, cpu_count))
    CELERY_BROKER_URL      = redis://...  (only for celery backend)
    CELERY_RESULT_BACKEND  = redis://...  (only for celery backend)

进程池的自愈规则（T18b P0-1，实测：内存耗尽 → worker 死 → BrokenProcessPool → 只能重启服务）：
    worker 崩溃 → 捕获 BrokenProcessPool → 重建池（先终止旧池残留子进程）→ **同一任务重试 1 次**；
    仍失败 → :class:`WorkerCrashError`，文案带真实原因（内存水位 + 原始异常类名，截断 500 字）。
关闭/重建一律 ``shutdown(wait=False, cancel_futures=True)`` 并显式 ``terminate`` 残留子进程
（P1-1：worker 会活过服务重启，45 个 / 7.9GB 就是这么攒出来的）。
"""

from __future__ import annotations

import atexit
import logging
import multiprocessing as mp
import os
import sys
import threading
import time
from abc import ABC, abstractmethod
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures import CancelledError as _FuturesCancelledError
from concurrent.futures.process import BrokenProcessPool
from contextlib import redirect_stdout

logger = logging.getLogger(__name__)

#: 任务错误文案的最大长度（计划要求截断 500 字）。
MAX_ERROR_DETAIL_CHARS = 500
#: 单段异常文本的最大长度：错误类名比长 message 更有归因价值。
_MAX_DETAIL_FRAGMENT = 80


# ---------------------------------------------------------------------------
# 崩溃归因（P0-1：原来的「回测过程中发生内部错误」不可归因）
# ---------------------------------------------------------------------------

_worker_failure_lock = threading.Lock()
_last_worker_failure: tuple[float, str, str] | None = None  # (时间, 异常类名, 文本)

_MEMORY_MARKERS = (
    "MemoryError",
    "ArrayMemoryError",
    "Unable to allocate",
    "Memory allocation still failed",
    "Cannot allocate memory",
    "out of memory",
    "OpenBLAS error",
)


def _exception_label(exc: BaseException | None) -> str:
    if exc is None:
        return ""
    module = getattr(type(exc), "__module__", "") or ""
    name = type(exc).__name__
    return f"{module}.{name}" if module and module != "builtins" else name


def _exception_text(exc: BaseException | None) -> str:
    if exc is None:
        return ""
    return " ".join(str(exc).split())[:_MAX_DETAIL_FRAGMENT]


def is_memory_error(exc: BaseException | None) -> bool:
    """worker 侧的失败是不是内存耗尽（T18 实测：numpy._ArrayMemoryError / OpenBLAS）。"""
    if exc is None:
        return False
    text = f"{_exception_label(exc)} {_exception_text(exc)}".lower()
    return any(marker.lower() in text for marker in _MEMORY_MARKERS)


def record_worker_failure(exc: BaseException) -> None:
    """记下 worker 侧最近一次真实异常，供随后的 BrokenProcessPool 归因引用。

    worker 被 OOM 杀掉时父进程只看得到 BrokenProcessPool；但 T18 日志证明真实异常
    （ArrayMemoryError）会先在一个在飞 future 上冒出来 —— 那就是归因线索。
    """
    global _last_worker_failure
    if exc is None:
        return
    with _worker_failure_lock:
        _last_worker_failure = (time.time(), _exception_label(exc), _exception_text(exc))


def get_last_worker_failure() -> tuple[float, str, str] | None:
    with _worker_failure_lock:
        return _last_worker_failure


def clear_worker_failure() -> None:
    global _last_worker_failure
    with _worker_failure_lock:
        _last_worker_failure = None


def _memory_pressure_note() -> tuple[str, str]:
    """(中文原因, 英文原因)：带真实数字，用户可以自己调阈值。"""
    from .memory_guard import available_memory_mb, min_free_mem_mb

    available = available_memory_mb()
    threshold = min_free_mem_mb()
    if available is None:
        return ("worker 进程被系统终止（系统内存水位不可测）",
                "worker process was terminated (memory level unavailable)")
    if threshold > 0 and available < threshold:
        return (
            f"系统可用物理内存 {available:.0f}MB 低于准入阈值 {threshold}MB（内存耗尽）",
            f"only {available:.0f}MB physical memory available, below the {threshold}MB admission threshold (out of memory)",
        )
    return (
        f"worker 进程被系统终止（当时可用内存 {available:.0f}MB，阈值 {threshold}MB）",
        f"worker process was terminated by the OS ({available:.0f}MB free, threshold {threshold}MB)",
    )


def describe_worker_crash(cause: BaseException | None, *, rebuilds: int) -> str:
    """进程池崩溃的可归因文案（中英双语，截断 500 字）。"""
    reason_zh, reason_en = _memory_pressure_note()
    zh = [f"回测 worker 进程崩溃：进程池已重建 {rebuilds} 次、同一任务重试 1 次仍失败",
          f"原因：{reason_zh}",
          f"原始错误 {_exception_label(cause)}: {_exception_text(cause)}"]
    prior = get_last_worker_failure()
    if prior:
        zh.append(f"worker 侧最近异常 {prior[1]}: {prior[2]}")
    en = (f"[EN] backtest worker died (pool rebuilt {rebuilds}x, same task retried once and failed): "
          f"{reason_en}; original error {_exception_label(cause)}")
    text = "；".join(zh) + "\n" + en
    return text[:MAX_ERROR_DETAIL_CHARS]


def describe_task_exception(exc: BaseException) -> str | None:
    """失败任务的可归因文案。

    T18c 的顺序（计划 §4.2）：**业务分档 → 内存归因 → None**（None 表示交回调用方的通用文案
    + traceback_id）。内存类的文案与 T18b 逐字不变，只是排在业务档之后。
    """
    from .error_taxonomy import describe_business_error

    business_text = describe_business_error(exc)
    if business_text is not None:
        return business_text
    if not is_memory_error(exc):
        return None
    reason_zh, reason_en = _memory_pressure_note()
    text = (
        f"回测内存不足：worker 分配内存失败（{_exception_label(exc)}: {_exception_text(exc)}）；{reason_zh}。"
        "请缩短时间区间或改用更小的股票池，或释放内存后重试。\n"
        f"[EN] backtest ran out of memory ({_exception_label(exc)}); {reason_en}. "
        "Shorten the date range / universe, or free memory and retry."
    )
    return text[:MAX_ERROR_DETAIL_CHARS]


class WorkerCrashError(RuntimeError):
    """worker 进程死亡、且「重建 + 重试 1 次」仍未成功（T18b P0-1）。

    ``str(exc)`` 就是给用户看的可归因文案（已截断 500 字）。
    """

    def __init__(self, message: str, *, cause: BaseException | None = None,
                 rebuilds: int = 0, available_mem_mb: float | None = None) -> None:
        super().__init__(message)
        self.cause = cause
        self.rebuilds = rebuilds
        self.available_mem_mb = available_mem_mb



# ---------------------------------------------------------------------------
# Top-level wrappers — must be picklable for ProcessPoolExecutor
# ---------------------------------------------------------------------------

def _run_backtest_in_process(market_df, expression, n_groups, holding_period, **kwargs):
    from quantgpt.backtest import disable_api_context, enable_api_context, run_factor_backtest
    enable_api_context()
    try:
        # A spawned worker inherits the MCP stdout pipe on Windows.  Prevent
        # third-party print() calls from corrupting the parent's JSON-RPC stream.
        with redirect_stdout(sys.stderr):
            return run_factor_backtest(market_df, expression, n_groups, holding_period, **kwargs)
    finally:
        disable_api_context()


def _run_backtest_from_file(df_path, expression, n_groups, holding_period,
                            factor_out_path, **kwargs):
    """P3: 通过 parquet 路径传递大 DataFrame，避免进程间 pickle 大头（~10s → <1s）。"""
    import pandas as pd
    from quantgpt.backtest import disable_api_context, enable_api_context, run_factor_backtest
    enable_api_context()
    try:
        market_df = pd.read_parquet(df_path)
        with redirect_stdout(sys.stderr):
            res = run_factor_backtest(market_df, expression, n_groups, holding_period, **kwargs)
        fdf = res.pop("_factor_df", None)
        if fdf is not None:
            fdf.to_parquet(factor_out_path, index=False)
            res["_factor_df_path"] = factor_out_path
        return res
    finally:
        disable_api_context()


def _run_backtest_precomputed_in_process(market_df, n_groups, holding_period, cost_rate, precomputed_factor):
    from quantgpt.backtest import disable_api_context, enable_api_context, run_factor_backtest
    enable_api_context()
    try:
        with redirect_stdout(sys.stderr):
            return run_factor_backtest(
                market_df, n_groups=n_groups, holding_period=holding_period,
                cost_rate=cost_rate, precomputed_factor=precomputed_factor,
            )
    finally:
        disable_api_context()


# ---------------------------------------------------------------------------
# Abstract executor interface
# ---------------------------------------------------------------------------

class TaskExecutor(ABC):
    is_process_based: bool = False

    @abstractmethod
    def submit_cpu_work(self, fn, *args, **kwargs) -> Future:
        ...

    @abstractmethod
    def shutdown(self) -> None:
        ...


# ---------------------------------------------------------------------------
# ProcessPool executor (default)
# ---------------------------------------------------------------------------

class ResilientFuture(Future):
    """``submit_cpu_work`` 的返回值：worker 崩了就重建池、把同一任务再跑一次。

    最多重试 1 次；再失败抛 :class:`WorkerCrashError`（可归因文案）。
    ``result(timeout=...)`` 的语义与 ``concurrent.futures`` 一致：没跑完仍然抛 TimeoutError，
    调用方的取消轮询循环不受影响。
    """

    def __init__(self, owner: "ProcessPoolTaskExecutor", fn, args, kwargs, *, max_rebuilds: int = 1) -> None:
        super().__init__()
        self._owner = owner
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self._max_rebuilds = max_rebuilds
        self._rebuilds = 0
        self._pool = None
        self._future: Future | None = None

    @property
    def rebuilds(self) -> int:
        return self._rebuilds

    def _submit(self) -> Future:
        self._pool = self._owner._pool
        self._future = self._pool.submit(self._fn, *self._args, **self._kwargs)
        return self._future

    def result(self, timeout=None):
        while True:
            try:
                future = self._future if self._future is not None else self._submit()
                return future.result(timeout=timeout)
            except WorkerCrashError:
                raise
            except _FuturesCancelledError as exc:  # concurrent.futures.CancelledError（py3.9+ 即 builtins.CancelledError）
                # 我们自己重建时 shutdown(cancel_futures=True) 取消了排队中的项 —— 换到新池重投即可。
                if self._rebuilds < self._max_rebuilds and self._pool is not self._owner._pool:
                    logger.info("任务因进程池重建被取消，向新池重投一次")
                    self._rebuilds += 1
                    self._future = None
                    continue
                raise
            except BrokenProcessPool as exc:
                failed_pool = self._pool
                self._future = None
                if self._rebuilds >= self._max_rebuilds:
                    raise WorkerCrashError(
                        describe_worker_crash(exc, rebuilds=self._rebuilds),
                        cause=exc,
                        rebuilds=self._rebuilds,
                    ) from exc
                self._rebuilds += 1
                # 8 个在飞任务会同时看到 BrokenProcessPool：只允许第一个真的重建，
                # 其余的直接向「已经换好的新池」重投，避免池被反复拆建。
                self._owner.rebuild_pool(reason=exc, expected_pool=failed_pool)
                continue
            except BaseException as exc:  # worker 里的真实异常（内存分配失败等）：记下来再原样抛出
                if is_memory_error(exc):
                    record_worker_failure(exc)
                raise

    def cancel(self) -> bool:
        if self._future is None:
            return True
        return bool(self._future.cancel())

    def cancelled(self) -> bool:
        if self._future is None:
            return False
        return bool(self._future.cancelled())

    def done(self) -> bool:
        if self._future is None:
            return False
        return bool(self._future.done())

    def running(self) -> bool:
        if self._future is None:
            return False
        return bool(self._future.running())


class ProcessPoolTaskExecutor(TaskExecutor):
    is_process_based = True

    def __init__(self):
        cpu = os.cpu_count() or 4
        self._max_workers = int(os.environ.get("QUANTGPT_WORKER_PROCESSES", str(min(4, cpu))))
        self._rebuild_lock = threading.Lock()
        self._pool = self._new_pool()
        logger.info(f"ProcessPoolTaskExecutor initialized with {self._max_workers} workers")

    def _new_pool(self) -> ProcessPoolExecutor:
        ctx = mp.get_context("spawn")
        return ProcessPoolExecutor(max_workers=self._max_workers, mp_context=ctx)

    def _terminate_children(self, pool) -> int:
        """显式 terminate 池里还活着的子进程：只 ``shutdown()`` 不会杀干净（P1-1）。"""
        processes = getattr(pool, "_processes", None) or {}
        killed = 0
        for pid, proc in list(processes.items()):
            try:
                if proc.is_alive():
                    proc.terminate()
                    killed += 1
            except Exception as exc:  # 子进程可能已经自己退出了
                logger.debug(f"terminate worker {pid} 失败: {exc}")
        return killed

    def _close_pool(self, pool) -> int:
        killed = self._terminate_children(pool)
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:  # pragma: no cover - 老版本没有 cancel_futures 参数
            pool.shutdown(wait=False)
        except Exception as exc:
            logger.warning(f"关闭旧进程池时异常（已忽略）: {exc}")
        return killed

    def _rebuild_guard(self) -> "threading.Lock":
        """懒初始化重建锁：也兼容不经过 __init__ 构造的实例（测试替身）。"""
        lock = getattr(self, "_rebuild_lock", None)
        if lock is None:
            lock = threading.Lock()
            setattr(self, "_rebuild_lock", lock)
        return lock

    def rebuild_pool(self, reason: BaseException | str = "", *, expected_pool=None) -> bool:
        """换掉整个池：先关掉旧池并终止它的子进程，再按同样尺寸建一个新的。

        ``expected_pool``：调用方失败时用的那个池。若它已经被别人换掉了，就不再重复重建
        （8 个在飞任务同时崩时只建一次），返回 False 让调用方直接投向新池。
        """
        with self._rebuild_guard():
            if expected_pool is not None and expected_pool is not self._pool:
                logger.info("进程池已被其它任务重建，跳过重复重建")
                return False
            killed = self._close_pool(self._pool)
            self._pool = self._new_pool()
        text = " ".join(str(reason).split())[:200]
        logger.warning(
            f"ProcessPool 已重建（workers={self._max_workers}，终止残留子进程 {killed} 个，原因: {text or 'unspecified'}）"
        )
        return True

    def submit_cpu_work(self, fn, *args, **kwargs) -> "ResilientFuture":
        return ResilientFuture(self, fn, args, kwargs)

    def shutdown(self) -> None:
        killed = self._close_pool(self._pool)
        logger.info(f"ProcessPoolTaskExecutor shut down（终止残留 worker {killed} 个）")


# ---------------------------------------------------------------------------
# Thread executor (fallback / testing)
# ---------------------------------------------------------------------------

class ThreadTaskExecutor(TaskExecutor):
    is_process_based = False

    def __init__(self):
        self._pool = ThreadPoolExecutor(max_workers=int(os.environ.get("QUANTGPT_WORKER_PROCESSES", "4")))
        logger.info("ThreadTaskExecutor initialized")

    def submit_cpu_work(self, fn, *args, **kwargs) -> Future:
        return self._pool.submit(fn, *args, **kwargs)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False)


# ---------------------------------------------------------------------------
# Celery executor (distributed)
# ---------------------------------------------------------------------------

class CeleryTaskExecutor(TaskExecutor):
    is_process_based = True

    _FN_PATHS = {
        _run_backtest_in_process: "quantgpt.task_executor._run_backtest_in_process",
        _run_backtest_precomputed_in_process: "quantgpt.task_executor._run_backtest_precomputed_in_process",
    }

    def __init__(self):
        from .celery_app import celery_app
        self._app = celery_app
        logger.info("CeleryTaskExecutor initialized")

    def submit_cpu_work(self, fn, *args, **kwargs) -> Future:
        fn_path = self._FN_PATHS.get(fn)
        if fn_path is None:
            raise ValueError(f"Function not registered for Celery dispatch: {fn.__name__}")
        from .celery_app import run_cpu_work, to_json_transport
        ser_args = to_json_transport(list(args))
        ser_kwargs = to_json_transport(kwargs)
        async_result = run_cpu_work.apply_async(args=(fn_path, ser_args, ser_kwargs))
        return _CeleryFutureAdapter(async_result)

    def shutdown(self) -> None:
        pass


class _CeleryFutureAdapter:
    """Adapt Celery AsyncResult to concurrent.futures.Future interface."""

    def __init__(self, async_result):
        self._ar = async_result

    def result(self, timeout=None):
        from .celery_app import from_json_transport
        raw = self._ar.get(timeout=timeout)
        return from_json_transport(raw)

    def cancel(self):
        self._ar.revoke(terminate=True)
        return True

    def done(self):
        return self._ar.ready()


# ---------------------------------------------------------------------------
# Singleton factory
# ---------------------------------------------------------------------------

_executor: TaskExecutor | None = None


def get_executor() -> TaskExecutor:
    global _executor
    if _executor is not None:
        return _executor

    backend = os.environ.get("QUANTGPT_TASK_BACKEND", "process").lower()
    if backend == "celery":
        _executor = CeleryTaskExecutor()
    elif backend == "thread":
        _executor = ThreadTaskExecutor()
    else:
        _executor = ProcessPoolTaskExecutor()
    return _executor


def shutdown_executor() -> None:
    """关闭执行器（幂等）。lifespan / SIGTERM / atexit 都走这里 —— P1-1 的进程侧兜底。"""
    global _executor
    executor = _executor
    if executor is None:
        return
    _executor = None
    try:
        executor.shutdown()
    except Exception as exc:
        logger.warning(f"shutdown_executor 异常: {exc}")


# Stop-Process -Force 之类的硬杀没有机会跑 lifespan；atexit 至少覆盖正常退出。
atexit.register(shutdown_executor)
