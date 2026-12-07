"""Q3: 单因子回测的 HTML 报告异步生成（report_status 状态机）。

约束：
  - 任务先 completed 并返回全部指标/评分，result.report_status="generating"、report_url=None
  - 后台线程渲染 HTML → result.report_url + report_status="ready"，并再次持久化（带 report_filename）
  - 渲染失败/超时只把 report_status 置 failed，任务本身仍是 completed，指标不丢
  - 并发多任务互不干扰
外部依赖（渲染、持久化、取数、进程池）全部 mock：不触网、不写真实数据目录。
"""

import json
import threading
import time
import uuid
from pathlib import Path

import pandas as pd
import pytest
from fastapi import Request

import quantgpt.routes.backtest_tasks as bt
from quantgpt.task_store import tasks

# ---- helpers ---------------------------------------------------------------

FAKE_METRICS = {
    "total_return": 0.12,
    "cagr": 0.05,
    "sharpe": 1.11,
    "sortino": 1.9,
    "max_drawdown": -0.08,
    "volatility": 0.12,
    "win_rate": 0.55,
    "profit_factor": 1.4,
}


def _wait_for(predicate, timeout=10.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


def _fake_backtest_result() -> dict:
    idx = pd.bdate_range("2024-01-01", periods=120)
    returns = pd.Series([0.001] * len(idx), index=idx)
    return {
        "strategy_returns": returns,
        "long_short_sharpe": 1.2,
        "long_short_annual": 0.11,
        "top_group_sharpe": 1.4,
        "monotonicity_score": 0.9,
        "spread": 0.05,
        "group_returns": {
            "0": {"annual_return": 0.10, "sharpe": 1.1, "total_return": 0.10},
            "1": {"annual_return": 0.02, "sharpe": 0.3, "total_return": 0.02},
        },
        "ic_mean": 0.04,
        "rank_ic_mean": 0.045,
        "ic_ir": 0.6,
        "ic_win_rate": 0.7,
        "turnover": 0.2,
    }


class _FakeFuture:
    def __init__(self, result):
        self._result = result

    def result(self, timeout=None):
        return self._result


class _FakeExecutor:
    def __init__(self, result):
        self._result = result

    def submit_cpu_work(self, fn, *args, **kwargs):
        return _FakeFuture(self._result)


class _FakeFetcher:
    def fetch_stocks(self, codes, start, end):
        idx = pd.bdate_range(start, end)
        return pd.DataFrame(
            {
                "trade_date": idx,
                "code": [codes[0]] * len(idx),
                "open": 1.0,
                "high": 1.1,
                "low": 0.9,
                "close": 1.0,
                "volume": 1000,
                "amount": 1000.0,
            }
        )


def _install_pipeline_mocks(monkeypatch, tmp_path, render=None, *, metrics=None, persist_calls=None):
    """把 _run_backtest_task 的重依赖全部换成 mock。返回 (persist_calls, render_state)。"""
    calls = persist_calls if persist_calls is not None else []
    render_state = {"started": 0.0, "finished": 0.0, "calls": []}

    def _default_render(returns, benchmark_returns=None, title="t", output_dir=None, periods_per_year=252, **_lang_kw):
        render_state["started"] = time.time()
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        path = Path(output_dir) / "backtest_report_fast_ok.html"
        path.write_text("<html></html>", encoding="utf-8")
        render_state["calls"].append(str(path))
        render_state["finished"] = time.time()
        return str(path)

    monkeypatch.setenv("QUANTGPT_LLM_INTERPRET", "off")
    monkeypatch.setattr(bt, "_looks_like_expression", lambda s: True)
    monkeypatch.setattr(bt, "parse_expression", lambda expr: (lambda df: df["close"] / df["close"]))
    monkeypatch.setattr(bt, "get_llm_api_key", lambda: None)
    monkeypatch.setattr(bt, "fetch_universe_market_data",
                        lambda universe, start, end, *, rolling: (
                            _FakeFetcher().fetch_stocks(["600000.SH"], start, end), ["600000.SH"]))
    monkeypatch.setattr(bt, "get_executor", lambda: _FakeExecutor(_fake_backtest_result()))
    def _benchmark(benchmark, start, end):
        idx = pd.bdate_range(start, end)
        return pd.Series([0.0005] * len(idx), index=idx)

    monkeypatch.setattr(bt, "fetch_benchmark_returns", _benchmark)
    monkeypatch.setattr(bt, "cleanup_reports", lambda user_id=None: None)
    monkeypatch.setattr(bt, "_user_report_dir", lambda user_id: tmp_path / "reports" / str(user_id))
    monkeypatch.setattr(
        bt, "compute_report_metrics",
        # T23(P3)：路由现在还会传 ls_series / benchmark_nav ⇒ 用 **_ 兼容新参数（断言本身不变）
        lambda returns, benchmark_returns=None, periods_per_year=252, **_: dict(metrics or FAKE_METRICS),
    )
    monkeypatch.setattr(bt, "render_report_html", render or _default_render)

    def _persist(task_id, user_id, task_data, report_filename=None):
        result = task_data.get("result") or {}
        calls.append({
            "task_id": task_id,
            "user_id": user_id,
            "status": task_data.get("status"),
            "report_status": result.get("report_status"),
            "report_url": result.get("report_url"),
            "report_filename": report_filename,
        })

    monkeypatch.setattr(bt, "persist_task_to_db", _persist)
    return calls, render_state


def _new_task(task_id: str, user_id: str, is_guest: bool = False) -> dict:
    tasks[task_id] = {
        "task_id": task_id,
        "user_id": user_id,
        "status": "pending",
        "cancelled": False,
        "params": {"prompt": "rank(close)"},
        "created_at": time.time(),
        "is_guest": is_guest,
    }
    return tasks[task_id]


def _request() -> bt.AutoBacktestRequest:
    return bt.AutoBacktestRequest(
        prompt="rank(close/ts_mean(close,20))",
        universe="hs300",
        start_date="2024-01-01",
        end_date="2024-06-30",
        n_groups=5,
        holding_period=5,
        benchmark="hs300",
        session_id=None,
        neutralize_industry=False,
        neutralize_cap=False,
        universe_date=None,
        rebalance_anchor=None,
    )


def _run_task_in_thread(task_id: str, user_id: str):
    t = threading.Thread(target=bt._run_backtest_task, args=(task_id, _request(), user_id), daemon=True)
    t.start()
    return t


# ---- 1. 状态机：completed 先于报告，report_status generating → ready ----


class TestReportStateMachine:
    def test_task_completes_before_report_render_finishes(self, monkeypatch, tmp_path):
        render_state: dict = {"started": 0.0, "finished": 0.0, "calls": []}

        def _slow_render(returns, benchmark_returns=None, title="t", output_dir=None, periods_per_year=252, **_lang_kw):
            render_state["started"] = time.time()
            time.sleep(0.8)
            Path(output_dir).mkdir(parents=True, exist_ok=True)
            path = Path(output_dir) / "backtest_report_slow_ok.html"
            path.write_text("<html></html>", encoding="utf-8")
            render_state["calls"].append(str(path))
            render_state["finished"] = time.time()
            return str(path)

        calls, _ = _install_pipeline_mocks(monkeypatch, tmp_path, render=_slow_render)
        uid = str(uuid.uuid4())
        tid = "tq3slow"
        _new_task(tid, uid)

        t = _run_task_in_thread(tid, uid)
        assert _wait_for(lambda: tasks[tid].get("status") == "completed", timeout=20), tasks[tid].get("status")
        completed_seen_at = time.time()

        task = tasks[tid]
        # 1) 完成时指标/评分齐备，而报告此刻还没渲染完
        assert task["result"]["report_status"] == "generating"
        assert task["result"]["report_url"] is None
        assert task["result"]["report_error"] is None
        assert task["result"]["metrics"] == FAKE_METRICS
        assert task["result"]["backtest_summary"]["long_short_sharpe"] == 1.2
        assert task["result"]["scoring"]["score"] > 0
        assert render_state["finished"] == 0.0, "HTML 渲染不应阻塞任务 completed"
        assert completed_seen_at <= render_state["started"] + 1.0

        # 2) 后台渲染完成后转 ready，并再次持久化（带 report_filename）
        assert _wait_for(lambda: tasks[tid]["result"]["report_status"] == "ready")
        res = tasks[tid]["result"]
        assert res["report_url"] == "/api/v1/reports/backtest_report_slow_ok.html"
        assert res["report_error"] is None
        assert tasks[tid]["status"] == "completed"

        assert len(calls) >= 2
        assert calls[0]["status"] == "completed"
        assert calls[0]["report_status"] == "generating"
        assert calls[0]["report_filename"] is None
        assert calls[-1]["report_status"] == "ready"
        assert calls[-1]["report_filename"] == "backtest_report_slow_ok.html"
        t.join(timeout=15)

    def test_fast_render_reaches_ready(self, monkeypatch, tmp_path):
        calls, _ = _install_pipeline_mocks(monkeypatch, tmp_path)
        uid = str(uuid.uuid4())
        tid = "tq3fast"
        _new_task(tid, uid)
        bt._run_backtest_task(tid, _request(), uid)

        assert tasks[tid]["status"] == "completed"
        assert _wait_for(lambda: tasks[tid]["result"]["report_status"] == "ready")
        assert tasks[tid]["result"]["report_url"] == "/api/v1/reports/backtest_report_fast_ok.html"
        assert calls[-1]["report_filename"] == "backtest_report_fast_ok.html"


# ---- 2. 失败/超时只影响 report_status，不改任务状态 ---------------------


class TestReportFailureModes:
    def test_render_exception_keeps_task_completed(self, monkeypatch, tmp_path):
        def _boom(returns, benchmark_returns=None, title="t", output_dir=None, periods_per_year=252, **_lang_kw):
            raise RuntimeError("quantstats 渲染炸了")

        calls, _ = _install_pipeline_mocks(monkeypatch, tmp_path, render=_boom)
        uid = str(uuid.uuid4())
        tid = "tq3boom"
        _new_task(tid, uid)
        bt._run_backtest_task(tid, _request(), uid)

        assert _wait_for(lambda: tasks[tid]["result"]["report_status"] == "failed")
        task = tasks[tid]
        assert task["status"] == "completed"
        assert not task.get("error")
        assert task["result"]["report_url"] is None
        assert "quantstats" in task["result"]["report_error"]
        assert task["result"]["metrics"] == FAKE_METRICS  # 指标仍在
        assert task["result"]["scoring"]["score"] > 0
        assert calls[-1]["report_status"] == "failed"
        assert calls[-1]["report_filename"] is None

    def test_render_timeout_marks_failed(self, monkeypatch, tmp_path):
        def _hang(returns, benchmark_returns=None, title="t", output_dir=None, periods_per_year=252, **_lang_kw):
            time.sleep(4)
            return str(tmp_path / "backtest_report_late.html")

        monkeypatch.setenv("QUANTGPT_REPORT_TIMEOUT", "0.5")
        calls, _ = _install_pipeline_mocks(monkeypatch, tmp_path, render=_hang)
        uid = str(uuid.uuid4())
        task = _new_task("tq3timeout", uid)
        task["status"] = "completed"
        task["result"] = {"report_status": "generating", "report_url": None, "metrics": dict(FAKE_METRICS)}

        thread = bt._start_report_thread(
            "tq3timeout", uid, task, _fake_backtest_result()["strategy_returns"], None, str(tmp_path)
        )
        thread.join(timeout=8)
        assert not thread.is_alive(), "报告线程应在超时后自行退出"

        assert task["status"] == "completed"
        assert task["result"]["report_status"] == "failed"
        assert "超时" in task["result"]["report_error"]
        assert task["result"]["report_url"] is None
        assert task["result"]["metrics"] == FAKE_METRICS
        assert calls[-1]["report_status"] == "failed"

    def test_guest_task_skips_db_persist(self, monkeypatch, tmp_path):
        calls, _ = _install_pipeline_mocks(monkeypatch, tmp_path)
        uid = str(uuid.uuid4())
        tid = "tq3guest"
        _new_task(tid, uid, is_guest=True)
        bt._run_backtest_task(tid, _request(), uid)

        assert _wait_for(lambda: tasks[tid]["result"]["report_status"] == "ready")
        assert calls == []


# ---- 3. 并发多任务互不干扰 ----------------------------------------------


class TestConcurrentTasks:
    def test_parallel_tasks_do_not_interfere(self, monkeypatch, tmp_path):
        calls: list[dict] = []
        lock = threading.Lock()
        # 每个任务用自己的 user_id 作为报告目录名，mock 渲染按目录名区分行为
        behaviour: dict[str, str] = {}

        def _persist(task_id, user_id, task_data, report_filename=None):
            with lock:
                calls.append({
                    "task_id": task_id,
                    "report_filename": report_filename,
                    "report_status": (task_data.get("result") or {}).get("report_status"),
                })

        def _render(returns, benchmark_returns=None, title="t", output_dir=None, periods_per_year=252, **_lang_kw):
            marker = behaviour[Path(output_dir).name]
            if marker == "bad":
                raise ValueError("render exploded for bad task")
            if marker == "slow":
                time.sleep(1.0)
            Path(output_dir).mkdir(parents=True, exist_ok=True)
            path = Path(output_dir) / ("backtest_report_%s.html" % marker)
            path.write_text("<html></html>", encoding="utf-8")
            return str(path)

        monkeypatch.setenv("QUANTGPT_REPORT_TIMEOUT", "8")
        _install_pipeline_mocks(monkeypatch, tmp_path, render=_render, persist_calls=calls)
        monkeypatch.setattr(bt, "_user_report_dir", lambda user_id: tmp_path / str(user_id))
        monkeypatch.setattr(bt, "persist_task_to_db", _persist)

        specs = [("tq3c-fast", "fast"), ("tq3c-slow", "slow"), ("tq3c-bad", "bad")]
        threads = []
        for tid, marker in specs:
            uid = str(uuid.uuid4())
            behaviour[uid] = marker
            _new_task(tid, uid)
            threads.append(_run_task_in_thread(tid, uid))
            time.sleep(0.05)

        for t in threads:
            t.join(timeout=20)

        assert _wait_for(
            lambda: all(tasks[tid]["result"]["report_status"] in ("ready", "failed") for tid, _ in specs),
            timeout=15,
        )

        fast, slow, bad = (tasks[tid] for tid, _ in specs)
        assert fast["status"] == "completed" and fast["result"]["report_status"] == "ready"
        assert fast["result"]["report_url"] == "/api/v1/reports/backtest_report_fast.html"
        assert slow["status"] == "completed" and slow["result"]["report_status"] == "ready"
        assert slow["result"]["report_url"] == "/api/v1/reports/backtest_report_slow.html"
        assert bad["status"] == "completed" and bad["result"]["report_status"] == "failed"
        assert bad["result"]["report_url"] is None
        assert bad["result"]["metrics"] == FAKE_METRICS

        per_task: dict[str, set] = {}
        for c in calls:
            if c["report_filename"]:
                per_task.setdefault(c["task_id"], set()).add(c["report_filename"])
        assert per_task.get("tq3c-fast") == {"backtest_report_fast.html"}
        assert per_task.get("tq3c-slow") == {"backtest_report_slow.html"}
        assert "tq3c-bad" not in per_task


# ---- 4. SSE 流在报告生成期间保持推送，ready 之后才 done ----------------


class TestStreamWaitsForReport:
    @pytest.mark.asyncio
    async def test_stream_emits_ready_before_done(self):
        import asyncio

        uid = str(uuid.uuid4())
        tid = "tq3sse"
        _new_task(tid, uid)
        tasks[tid]["status"] = "completed"
        tasks[tid]["completed_at"] = time.time()
        tasks[tid]["result"] = {"report_status": "generating", "report_url": None, "metrics": {}}

        def _flip():
            time.sleep(0.8)
            tasks[tid]["result"]["report_url"] = "/api/v1/reports/backtest_report_sse.html"
            tasks[tid]["result"]["report_status"] = "ready"

        threading.Thread(target=_flip, daemon=True).start()

        scope = {
            "type": "http", "http_version": "1.1", "method": "GET", "path": "/",
            "headers": [], "query_string": b"", "scheme": "http",
            "server": ("test", 80), "client": ("test", 1234),
        }

        async def _collect():
            resp = await bt.stream_task(task_id=tid, request=Request(scope))
            events: list[tuple[str, dict]] = []
            current = "update"
            async for chunk in resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                for line in text.splitlines():
                    if line.startswith("event: "):
                        current = line[len("event: "):].strip()
                    elif line.startswith("data: "):
                        events.append((current, json.loads(line[len("data: "):])))
                if any(ev == "done" for ev, _ in events):
                    break
            return events

        events = await asyncio.wait_for(_collect(), timeout=20)
        updates = [p for ev, p in events if ev == "update"]
        dones = [p for ev, p in events if ev == "done"]

        assert dones, "流最终应结束"
        ready_idx = [i for i, u in enumerate(updates) if (u.get("result") or {}).get("report_status") == "ready"]
        assert ready_idx, "done 之前必须有 report_status=ready 的更新"
        assert all((u.get("result") or {}).get("report_status") == "generating" for u in updates[:ready_idx[0]])
        assert dones[0]["status"] == "completed"


# ---- 5. report.py 拆分后 generate_report 的数值口径不变 ----------------


class TestReportSplitEquivalence:
    def test_generate_report_and_split_helpers_agree(self, tmp_path):
        from quantgpt.report import compute_report_metrics, generate_report, render_report_html

        idx = pd.bdate_range("2024-01-01", periods=90)
        rets = pd.Series([0.002, -0.001] * 45, index=idx)
        bench = pd.Series([0.001, 0.0] * 45, index=idx)

        combined = generate_report(
            rets, benchmark_returns=bench, title="t", output_dir=str(tmp_path / "a"), periods_per_year=252
        )
        split_metrics = compute_report_metrics(rets, benchmark_returns=bench, periods_per_year=252)
        split_path = render_report_html(
            rets, benchmark_returns=bench, title="t", output_dir=str(tmp_path / "b"), periods_per_year=252
        )

        assert combined["metrics"] == split_metrics
        assert Path(combined["report_path"]).exists() and Path(split_path).exists()
        assert list((tmp_path / "b").glob("backtest_report_*.html"))
