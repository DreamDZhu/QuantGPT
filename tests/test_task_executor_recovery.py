"""T18b P0：进程池 worker 崩溃（BrokenProcessPool）必须可自愈。

规则（计划_进程池稳定性修复_v1.md）：
1. 捕获 BrokenProcessPool（含 concurrent.futures.process.BrokenProcessPool）→ 重建进程池 → 同一任务重试 1 次；
2. 仍失败 → 抛出可归因的错误（内存耗尽 / worker 崩溃 + 原始异常类名），文案截断 500 字；
3. shutdown / rebuild 必须终止残留子进程（P1-1 的源头）。

不建真实子进程：pool 工厂整个换成 fake pool，只验证执行器的控制流与错误文案。
"""

from __future__ import annotations

from concurrent.futures import CancelledError
from concurrent.futures.process import BrokenProcessPool

import pytest

import quantgpt.task_executor as te


# ---------------------------------------------------------------- fake pool

class _FakeChild:
    def __init__(self, pid: int):
        self.pid = pid
        self._alive = True
        self.terminated = 0

    def is_alive(self) -> bool:
        return self._alive

    def terminate(self) -> None:
        self.terminated += 1
        self._alive = False


class _FakeFuture:
    """前 broken_times 次 result() 抛 BrokenProcessPool；池被 shutdown 后在飞的变成 CancelledError。"""

    def __init__(self, *, broken_times: int = 0, value="ok", pool=None):
        self.broken_times = broken_times
        self.value = value
        self.result_calls = 0
        self.cancelled = 0
        self._pool = pool
        self._cancel_raised = False

    def result(self, timeout=None):
        self.result_calls += 1
        if self._pool is not None and self._pool.cancelled_all and not self._cancel_raised:
            # 真实 concurrent.futures：重建时 shutdown(cancel_futures=True) 会取消排队中的项
            self._cancel_raised = True
            raise CancelledError("work item cancelled by pool shutdown")
        if self.broken_times > 0:
            self.broken_times -= 1
            raise BrokenProcessPool(
                "A process in the process pool was terminated abruptly while the future was running"
            )
        return self.value

    def cancel(self) -> bool:
        self.cancelled += 1
        return True

    def done(self) -> bool:
        return self.broken_times == 0


class _FakePool:
    """broken_at_submit>0：池已经是坏的（submit 直接抛）；broken_times>0：在飞的 future 抛。"""

    _seq = 0

    def __init__(self, *, broken_times: int = 0, broken_at_submit: int = 0, value="ok", children: int = 2):
        _FakePool._seq += 1
        self.broken_times = broken_times
        self.broken_at_submit = broken_at_submit
        self.value = value
        self.submitted: list[tuple] = []
        self.shutdown_calls: list[dict] = []
        self.cancelled_all = False
        base = _FakePool._seq * 100
        self.children = [_FakeChild(base + i) for i in range(children)]
        self._processes = {c.pid: c for c in self.children}

    def submit(self, fn, *args, **kwargs):
        if self.broken_at_submit > 0:
            self.broken_at_submit -= 1
            raise BrokenProcessPool("pool already broken")
        fut = _FakeFuture(broken_times=self.broken_times, value=self.value, pool=self)
        self.submitted.append((fn, args, kwargs, fut))
        return fut

    def shutdown(self, wait=True, cancel_futures=False):  # noqa: D102
        self.shutdown_calls.append({"wait": wait, "cancel_futures": cancel_futures})
        if cancel_futures:
            self.cancelled_all = True


def _def(n: int = 0) -> int:
    return n


def _make_executor(monkeypatch, pools: list[_FakePool]) -> te.ProcessPoolTaskExecutor:
    """不构造真实进程池：直接注入 fake pool，_new_pool 依次返回剩下的 fake。"""
    ex = te.ProcessPoolTaskExecutor.__new__(te.ProcessPoolTaskExecutor)
    ex._max_workers = 2
    ex._pool = pools[0]
    remaining = list(pools[1:])

    def _new_pool():
        return remaining.pop(0)

    monkeypatch.setattr(ex, "_new_pool", _new_pool)
    return ex


# ---------------------------------------------------------------- 1. 重建 + 重试

def test_broken_worker_rebuilds_pool_and_retries_the_same_task_once(monkeypatch) -> None:
    broken = _FakePool(broken_times=1)
    healthy = _FakePool()
    ex = _make_executor(monkeypatch, [broken, healthy])

    fut = ex.submit_cpu_work(_def, 42, keyword="v")
    assert fut.result(timeout=1) == "ok"

    # 同一任务（同 fn/args/kwargs）在新池上重跑了一次，且只重跑一次
    assert len(healthy.submitted) == 1
    fn, args, kwargs, retried = healthy.submitted[0]
    assert fn is _def and args == (42,) and kwargs == {"keyword": "v"}
    assert retried.result_calls == 1
    # 旧池被显式 terminate + cancel_futures 关闭
    assert all(c.terminated == 1 for c in broken.children)
    assert broken.shutdown_calls == [{"wait": False, "cancel_futures": True}]
    # 旧池上那个崩掉的 future 没有被重复等待
    assert broken.submitted[0][3].result_calls == 1


def test_already_broken_pool_is_rebuilt_before_the_next_task(monkeypatch) -> None:
    """P0-1 的核心：池崩过之后新任务不能永远失败——第一次提交就把池换掉。"""
    broken = _FakePool(broken_at_submit=1)
    healthy = _FakePool()
    ex = _make_executor(monkeypatch, [broken, healthy])

    fut = ex.submit_cpu_work(_def, 1)
    assert fut.result(timeout=1) == "ok"
    assert len(healthy.submitted) == 1
    assert all(c.terminated == 1 for c in broken.children)


def test_simultaneous_crashes_rebuild_the_pool_only_once(monkeypatch) -> None:
    """8 个在飞任务会同时看到 BrokenProcessPool：只允许真的重建一次。

    否则一次内存耗尽会把池拆建 8 次，互相取消对方的任务（连锁失败）。
    真实场景里 8 个任务都已经提交在同一个池上，这里先显式提交再取结果。
    """
    broken = _FakePool(broken_times=2)  # 两个在飞 future 都会崩
    healthy = _FakePool()
    ex = _make_executor(monkeypatch, [broken, healthy])

    f1 = ex.submit_cpu_work(_def, 1)
    f2 = ex.submit_cpu_work(_def, 2)
    f1._submit()
    f2._submit()
    assert len(broken.submitted) == 2

    assert f1.result(timeout=1) == "ok"
    assert f2.result(timeout=1) == "ok"

    assert f1.rebuilds == 1
    assert f2.rebuilds == 1  # 各自仍只重试一次（一次是真的重建，一次是被取消后重投）
    # 新池只收到两次重投；再建第二个池会因为没有第三个 fake 而直接报错
    assert len(healthy.submitted) == 2
    assert ex._pool is healthy
    assert len(broken.shutdown_calls) == 1


def test_retry_happens_at_most_once(monkeypatch) -> None:
    """两次都崩 → 不无限重试，抛出 WorkerCrashError。"""
    p1 = _FakePool(broken_times=1)
    p2 = _FakePool(broken_times=1)
    p3 = _FakePool()  # 不应被用到
    ex = _make_executor(monkeypatch, [p1, p2, p3])

    fut = ex.submit_cpu_work(_def, 7)
    with pytest.raises(te.WorkerCrashError) as exc:
        fut.result(timeout=1)

    assert len(p2.submitted) == 1
    assert p3.submitted == []
    assert exc.value.rebuilds == 1


# ---------------------------------------------------------------- 2. 可归因的错误文案

def test_error_names_the_real_cause_and_is_truncated(monkeypatch) -> None:
    huge = ValueError(
        "numpy._core._exceptions._ArrayMemoryError: Unable to allocate 1.11 MiB " + "9" * 4000
    )
    p1 = _FakePool(broken_times=1)
    p2 = _FakePool(broken_times=1)
    ex = _make_executor(monkeypatch, [p1, p2])
    te.record_worker_failure(huge)  # worker 里先看到的真实异常（T18 日志里的 ArrayMemoryError）

    fut = ex.submit_cpu_work(_def, 7)
    with pytest.raises(te.WorkerCrashError) as exc:
        fut.result(timeout=1)

    message = str(exc.value)
    assert len(message) <= te.MAX_ERROR_DETAIL_CHARS
    assert "BrokenProcessPool" in message  # 真实异常类名
    assert "ArrayMemoryError" in message  # worker 里真正的分配失败原因
    assert "重建 1 次" in message


def test_error_reports_memory_exhaustion_with_numbers(monkeypatch) -> None:
    import quantgpt.memory_guard as mg

    monkeypatch.setattr(mg, "available_memory_mb", lambda: 320.0)
    monkeypatch.delenv("QUANTGPT_MIN_FREE_MEM_MB", raising=False)

    p1 = _FakePool(broken_times=1)
    p2 = _FakePool(broken_times=1)
    ex = _make_executor(monkeypatch, [p1, p2])

    fut = ex.submit_cpu_work(_def, 7)
    with pytest.raises(te.WorkerCrashError) as exc:
        fut.result(timeout=1)

    message = str(exc.value)
    assert "内存" in message
    assert "320" in message
    assert str(mg.DEFAULT_MIN_FREE_MEM_MB) in message


def test_worker_crash_message_is_bilingual(monkeypatch) -> None:
    p1 = _FakePool(broken_times=1)
    p2 = _FakePool(broken_times=1)
    ex = _make_executor(monkeypatch, [p1, p2])
    fut = ex.submit_cpu_work(_def, 7)
    with pytest.raises(te.WorkerCrashError) as exc:
        fut.result(timeout=1)
    assert "[EN]" in str(exc.value)


# ---------------------------------------------------------------- 2b. 内存类失败的归因

def test_memory_failure_gets_a_readable_attributable_text(monkeypatch) -> None:
    """T18 里 8 个任务的文案都是「回测过程中发生内部错误」——那种文案没法归因。"""
    import quantgpt.memory_guard as mg

    monkeypatch.setattr(mg, "available_memory_mb", lambda: 120.0)
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")
    exc = ValueError("numpy._core._exceptions._ArrayMemoryError: Unable to allocate 1.11 MiB for an array")
    text = te.describe_task_exception(exc)

    assert text is not None
    assert "内存" in text and "[EN]" in text
    assert "ArrayMemoryError" in text
    assert "120" in text and str(mg.DEFAULT_MIN_FREE_MEM_MB) in text
    assert len(text) <= te.MAX_ERROR_DETAIL_CHARS


def test_memory_detection_covers_the_t18_fingerprints() -> None:
    assert te.is_memory_error(ValueError("numpy._core._exceptions._ArrayMemoryError: Unable to allocate 1.11 MiB"))
    assert te.is_memory_error(RuntimeError("OpenBLAS error: Memory allocation still failed after 2 retries"))
    assert te.is_memory_error(MemoryError())
    assert te.is_memory_error(ValueError("cannot allocate memory")) is True
    assert te.is_memory_error(ValueError("Unknown function: ts_ret")) is False


def test_non_memory_error_keeps_the_generic_text() -> None:
    assert te.describe_task_exception(ValueError("some pandas bug")) is None


# ---------------------------------------------------------------- 3. 子进程清理

def test_shutdown_terminates_lingering_children(monkeypatch) -> None:
    pool = _FakePool(children=3)
    ex = _make_executor(monkeypatch, [pool])

    ex.shutdown()

    assert pool.shutdown_calls == [{"wait": False, "cancel_futures": True}]
    assert all(c.terminated == 1 for c in pool.children)


def test_terminate_children_survives_missing_private_attr() -> None:
    class Bare:
        pass

    ex = te.ProcessPoolTaskExecutor.__new__(te.ProcessPoolTaskExecutor)
    assert ex._terminate_children(Bare()) == 0  # 不抛异常


def test_shutdown_executor_is_idempotent(monkeypatch) -> None:
    calls: list[int] = []

    class FakeExec:
        def shutdown(self):
            calls.append(1)

    monkeypatch.setattr(te, "_executor", FakeExec())
    te.shutdown_executor()
    te.shutdown_executor()
    assert calls == [1]
    assert te._executor is None


# ---------------------------------------------------------------- 任务面的错误文案

def test_task_error_carries_the_real_reason_not_a_generic_one(monkeypatch, tmp_path) -> None:
    """P0-1：失败任务必须能看出是 worker 崩了，不是「回测过程中发生内部错误」。"""
    import pandas as pd

    import quantgpt.routes.backtest_tasks as bt
    from quantgpt.task_store import tasks

    crash = te.WorkerCrashError("回测 worker 崩溃：进程池已重建 1 次；系统可用内存 210MB < 阈值 1500MB")

    class _CrashFuture:
        def result(self, timeout=None):
            raise crash

    class _CrashExecutor:
        def submit_cpu_work(self, fn, *args, **kwargs):
            return _CrashFuture()

    class _Fetcher:
        def fetch_stocks(self, codes, start, end):
            idx = pd.bdate_range(start, end)
            return pd.DataFrame({"trade_date": idx, "code": [codes[0]] * len(idx),
                                 "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0,
                                 "volume": 1000, "amount": 1000.0})

    monkeypatch.setattr(bt, "get_executor", lambda: _CrashExecutor())
    monkeypatch.setattr(bt, "fetch_universe_market_data",
                        lambda universe, start, end, *, rolling: (
                            _Fetcher().fetch_stocks(["600000.SH"], start, end), ["600000.SH"]))
    monkeypatch.setattr(bt, "fetch_benchmark_returns", lambda *args, **kwargs: None)
    monkeypatch.setattr(bt, "persist_task_to_db", lambda *a, **k: None)
    monkeypatch.setattr(bt, "_user_report_dir", lambda user_id: tmp_path)

    task_id = "t18bcrash0"
    from pathlib import Path

    repo_tmp = Path(bt.__file__).resolve().parent.parent.parent / "data" / "tmp"
    tasks[task_id] = {"task_id": task_id, "user_id": "u1", "status": "pending",
                      "cancelled": False, "params": {}, "created_at": 0.0, "is_guest": True}
    req = bt.AutoBacktestRequest(prompt="rank(close/ts_mean(close,20))", universe="hs300",
                                 start_date="2024-01-01", end_date="2024-03-31")
    try:
        bt._run_backtest_task(task_id, req, "u1")
        task = dict(tasks[task_id])
    finally:
        tasks.pop(task_id, None)
        for litter in repo_tmp.glob(f"bt_{task_id}*"):
            litter.unlink(missing_ok=True)

    assert task["status"] == "failed"
    error = task["error"]
    assert "内部错误" not in error
    assert "worker" in error and "重建 1 次" in error
    assert "1500" in error
    assert len(error) <= te.MAX_ERROR_DETAIL_CHARS

