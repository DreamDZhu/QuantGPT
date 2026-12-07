"""T39：iteration_service 单测（全 mock，不联网、不连库）。

锁的行为：
- load_parent 三态：completed 可用 / 不存在 → not_found / 未完成 → not_completed（含 DB 回退路径）；
- n_candidates 越界（0 / 11 / 非 int）→ InvalidCandidateCountError，合法区间 1–10；
- 取数默认窗口 = 2014-01-01 → default_end_date()；父任务显式日期不被覆盖；
- 基本面只走 PIT（QUANTGPT_FUNDAMENTALS_SOURCE=pit 时 baostock fetch 调用 0 次）；
- run_iteration 透传 strategy_used、整形 report_status、产出 trajectory_summary（best/strategy_counts）
  与 parent_meta 谱系字段；
- 空行情 → NoMarketDataError（原文案「无法获取行情数据」）。
"""

from __future__ import annotations

import pandas as pd
import pytest

from quantgpt import fundamental_data, iteration_service, pit_fundamentals
from quantgpt.task_store import tasks


# ---- helpers ------------------------------------------------------------------

def _market_frame(rows: int = 40) -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-01", periods=rows)
    return pd.DataFrame({
        "stock_code": ["000001.SZ"] * rows,
        "trade_date": dates,
        "open": [10.0] * rows,
        "high": [10.5] * rows,
        "low": [9.5] * rows,
        "close": [10.0 + i * 0.01 for i in range(rows)],
        "volume": [1_000_000] * rows,
        "amount": [10_000_000] * rows,
    })


def _parent_backtest_summary(**overrides) -> dict:
    d = {
        "ic_mean": 0.03, "ic_ir": 0.5, "ic_win_rate": 0.6,
        "long_short_sharpe": 1.0, "monotonicity_score": 0.7, "spread": 0.05,
    }
    d.update(overrides)
    return d


@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


def _seed_parent(task_id: str, status: str = "completed", *, expression="rank(close)", params=None, result=None):
    import time

    tasks[task_id] = {
        "task_id": task_id, "user_id": "u-test", "status": status,
        "task_type": "backtest", "expression": expression,
        "params": params or {},
        "result": result if result is not None else {
            "params": params or {"universe": "hs300"},
            "backtest_summary": _parent_backtest_summary(),
            "metrics": {"cagr": 0.1, "sharpe": 1.0},
        },
        "created_at": time.time(),
    }
    return task_id


class _FakeFetcher:
    """记录 fetch_stocks 调用的 MarketDataFetcher 替身。"""

    calls: list[tuple] = []

    def __init__(self, frame: pd.DataFrame | None):
        self._frame = frame

    def fetch_stocks(self, codes, start_date, end_date):
        _FakeFetcher.calls.append((list(codes), start_date, end_date))
        return self._frame


@pytest.fixture
def fake_fetch(monkeypatch):
    """把 get_universe / MarketDataFetcher 换成记录器；返回 (调用记录, 行情帧)。"""
    _FakeFetcher.calls = []
    universe_calls: list[tuple] = []

    def fake_get_universe(name, date=None):
        universe_calls.append((name, date))
        return ["000001.SZ"]

    monkeypatch.setattr(iteration_service, "get_universe", fake_get_universe)
    frame = _market_frame()

    def factory():
        return _FakeFetcher(frame)

    monkeypatch.setattr(iteration_service, "MarketDataFetcher", factory)

    def fake_fetch_universe(name, start_date, end_date, rolling=True):
        universe_calls.append((name, start_date))
        _FakeFetcher.calls.append((["000001.SZ"], start_date, end_date))
        return frame, ["000001.SZ"]

    monkeypatch.setattr(iteration_service, "fetch_universe_market_data", fake_fetch_universe)
    return {"fetch": _FakeFetcher.calls, "universe": universe_calls, "frame": frame}


# ---- 1. load_parent 三态 -------------------------------------------------------

def test_load_parent_memory_completed():
    _seed_parent("parent-ok")
    parent = iteration_service.load_parent("parent-ok")
    assert parent["expression"] == "rank(close)"
    assert parent["status"] == "completed"
    assert parent["params"]["universe"] == "hs300"
    assert parent["result"]["backtest_summary"]["ic_ir"] == 0.5


def test_load_parent_not_completed_is_rejected():
    _seed_parent("parent-running", status="running")
    with pytest.raises(iteration_service.ParentTaskNotCompletedError) as exc:
        iteration_service.load_parent("parent-running")
    assert exc.value.reason == "not_completed"
    assert str(exc.value) == "父任务未完成或不存在"  # HTTP 旧文案不变


def test_load_parent_missing_is_not_found(monkeypatch):
    monkeypatch.setattr(iteration_service, "_load_parent_row", lambda tid, uid: None)
    with pytest.raises(iteration_service.ParentTaskNotFoundError) as exc:
        iteration_service.load_parent("missing-id")
    assert exc.value.reason == "not_found"
    assert str(exc.value) == "父任务未完成或不存在"


def test_load_parent_falls_back_to_db_when_not_in_memory(monkeypatch):
    row = {
        "task_id": "db-parent", "user_id": "u-db", "status": "completed",
        "expression": "rank(volume)", "result": {"params": {"universe": "csi500"}},
        "params": {"universe": "csi500"},
    }
    seen: dict = {}

    def fake_row(tid, uid):
        seen["tid"] = tid
        seen["uid"] = uid
        return row

    monkeypatch.setattr(iteration_service, "_load_parent_row", fake_row)
    parent = iteration_service.load_parent("db-parent", user_id="u-db")
    assert seen == {"tid": "db-parent", "uid": "u-db"}
    assert parent["expression"] == "rank(volume)"

    def fake_row_not_completed(tid, uid):
        return {**row, "status": "running"}

    monkeypatch.setattr(iteration_service, "_load_parent_row", fake_row_not_completed)
    with pytest.raises(iteration_service.ParentTaskNotCompletedError):
        iteration_service.load_parent("db-parent")


# ---- 2. n_candidates 越界 ------------------------------------------------------

@pytest.mark.parametrize("value", [0, 11, 100, -1, True, "3", 2.5, None])
def test_n_candidates_out_of_range_rejected(value):
    with pytest.raises(iteration_service.InvalidCandidateCountError) as exc:
        iteration_service.validate_n_candidates(value)
    assert exc.value.reason == "invalid_n_candidates"


@pytest.mark.parametrize("value", [1, 3, 10])
def test_n_candidates_valid_range_accepted(value):
    assert iteration_service.validate_n_candidates(value) == value


def test_run_iteration_rejects_bad_n_candidates_before_touching_parent(monkeypatch):
    loaded: list = []
    monkeypatch.setattr(iteration_service, "load_parent", lambda *a, **k: loaded.append(a))
    with pytest.raises(iteration_service.InvalidCandidateCountError):
        iteration_service.run_iteration("parent-x", "u1", n_candidates=0)
    assert loaded == []  # 参数错在取数与父任务之前就被挡掉


# ---- 3. 默认日期 / 显式日期 ----------------------------------------------------

def test_default_window_is_research_floor_to_latest(monkeypatch, fake_fetch):
    monkeypatch.setattr(iteration_service, "default_end_date", lambda: "2026-12-04")
    market_df, _codes, effective = iteration_service.prepare_market_data("rank(close)", {})
    assert effective["start_date"] == "2014-01-01"
    assert effective["end_date"] == "2026-12-04"
    # 股票池按 start_date 时点取；行情窗口 = 同一对日期（旧 2023-01-01/2025-12-31 不再出现）
    assert fake_fetch["universe"] == [("hs300", "2014-01-01")]
    assert fake_fetch["fetch"] == [(["000001.SZ"], "2014-01-01", "2026-12-04")]
    assert len(market_df) > 0


def test_explicit_parent_dates_are_not_overridden(monkeypatch, fake_fetch):
    monkeypatch.setattr(iteration_service, "default_end_date", lambda: "2026-12-04")
    params = {"start_date": "2020-01-01", "end_date": "2021-06-30", "universe": "csi500"}
    _df, _codes, effective = iteration_service.prepare_market_data("rank(close)", params)
    assert (effective["start_date"], effective["end_date"]) == ("2020-01-01", "2021-06-30")
    assert fake_fetch["universe"] == [("csi500", "2020-01-01")]
    assert fake_fetch["fetch"] == [(["000001.SZ"], "2020-01-01", "2021-06-30")]


def test_empty_market_raises_no_market_data_error(monkeypatch):
    _seed_parent("parent-empty")
    monkeypatch.setattr(
        iteration_service, "prepare_market_data",
        lambda expr, params: (None, ["000001.SZ"], {
            "universe": "hs300", "start_date": "2014-01-01", "end_date": "2026-12-04",
            "benchmark": "hs300", "benchmark_source": "paired",
        }),
    )
    with pytest.raises(iteration_service.NoMarketDataError) as exc:
        iteration_service.run_iteration("parent-empty", "u1", n_candidates=1)
    assert str(exc.value) == "无法获取行情数据"
    assert exc.value.reason == "data_unavailable"


# ---- 4. PIT：基本面只走 PIT，baostock 0 次 -------------------------------------

def test_fundamentals_go_through_pit_only_baostock_zero_calls(monkeypatch, fake_fetch):
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "pit")
    frame = fake_fetch["frame"]

    pit_calls: list = []
    baostock_calls: list = []

    def fake_pit_enrich(df, fields, codes, start, end):
        pit_calls.append((sorted(fields), start, end))
        out = df.copy()
        for f in fields:
            out[f] = 0.1
        return out, []

    def boom(*args, **kwargs):  # 任何 baostock/rq 慢链路都不许被调
        baostock_calls.append(args)
        raise AssertionError("PIT 模式下不允许触发 baostock/rq 慢链路")

    monkeypatch.setattr(pit_fundamentals, "enrich_market_data_pit", fake_pit_enrich)
    monkeypatch.setattr(fundamental_data, "enrich_with_fundamentals_rq", boom)
    monkeypatch.setattr(fundamental_data.FundamentalDataFetcher, "fetch_fundamentals", boom)
    monkeypatch.setattr(fundamental_data.FundamentalDataFetcher, "fetch_dividend_data", boom)

    out_df, _codes, _effective = iteration_service.prepare_market_data("rank(roe_ttm)", {})
    assert pit_calls == [(["roe_ttm"], "2014-01-01", iteration_service.default_end_date())]
    assert baostock_calls == []  # baostock fetch 0 次
    assert "roe_ttm" in out_df.columns


# ---- 5. run_iteration：候选透传 / 谱系字段 / 轨迹摘要 --------------------------

@pytest.fixture
def mocked_engine(monkeypatch, fake_fetch):
    """把 prepare_market_data 与 generate_iteration_candidates 换成可断言的替身。"""
    captured: dict = {}
    candidates = [
        {"expression": "rank(ts_corr(close, volume, 20))", "status": "success", "score": 81.0,
         "grade": "A", "strategy_used": "exploit", "report_filename": "cand1.html",
         "report_url": "/api/v1/reports/cand1.html", "metrics": {"backtest_summary": {}, "report_metrics": {}}},
        {"expression": "rank(-1 * ts_delta(close, 5))", "status": "success", "score": 30.0,
         "grade": "C", "strategy_used": "explore", "report_filename": "cand2.html",
         "report_url": "/api/v1/reports/cand2.html", "metrics": {"backtest_summary": {}, "report_metrics": {}}},
        {"expression": "broken(", "status": "failed", "error": "表达式验证失败", "score": 0},
    ]

    def fake_generate(**kwargs):
        captured.update(kwargs)
        progress = kwargs.get("on_progress")
        for i, c in enumerate(candidates, start=1):
            if progress:
                progress(i, c)
        return [dict(c) for c in candidates]

    def fake_prepare(expression, params):
        captured["prepare_expression"] = expression
        captured["prepare_params"] = params
        return fake_fetch["frame"], ["000001.SZ"], {
            "universe": "hs300", "start_date": "2014-01-01", "end_date": "2026-12-04",
            "benchmark": "hs300", "benchmark_source": "paired",
        }

    monkeypatch.setattr(iteration_service, "prepare_market_data", fake_prepare)
    monkeypatch.setattr(iteration_service, "generate_iteration_candidates", fake_generate)
    return captured


def test_run_iteration_returns_candidates_summary_and_parent_meta(mocked_engine):
    _seed_parent("parent-iter")
    progress_seen: list = []

    outcome = iteration_service.run_iteration(
        "parent-iter", "u1", n_candidates=3, direction="加入量价信息",
        task_id="task-1", on_progress=lambda done, c: progress_seen.append(done),
    )

    candidates = outcome["candidates"]
    # 引擎收到的编排参数：父表达式 / 方向 / 有效 params（含解析后的窗口与基准）
    assert mocked_engine["prepare_expression"] == "rank(close)"
    assert mocked_engine["direction"] == "加入量价信息"
    assert mocked_engine["task_id"] == "task-1"
    eff = mocked_engine["params"]
    assert (eff["start_date"], eff["end_date"], eff["benchmark"]) == ("2014-01-01", "2026-12-04", "hs300")

    # 候选带着 strategy_used 与报告状态；失败的候选 report_status=skipped
    assert [c["strategy_used"] for c in candidates if c["status"] == "success"] == ["exploit", "explore"]
    assert candidates[0]["report_status"] == "ready"
    assert candidates[2]["report_status"] == "skipped" and candidates[2]["report_url"] is None
    assert progress_seen == [1, 2, 3]

    meta = outcome["parent_meta"]
    assert meta["parent_task_id"] == "parent-iter"
    assert meta["parent_expression"] == "rank(close)"
    assert meta["parent_score"] > 0 and meta["parent_grade"] in {"A", "B", "C", "D"}
    assert meta["n_candidates"] == 3 and meta["direction"] == "加入量价信息"

    summary = outcome["trajectory_summary"]
    assert summary["best_expression"] == "rank(ts_corr(close, volume, 20))"
    assert summary["best_score"] == 81.0
    assert summary["strategy_counts"] == {"exploit": 1, "explore": 1, "unknown": 1}
    assert summary["num_candidates"] == 3


def test_summarize_trajectory_excludes_parent_from_strategy_counts():
    parent_meta = {"parent_expression": "rank(close)", "parent_score": 50.0}
    candidates = [
        {"expression": "better", "score": 80.0, "strategy_used": "exploit"},
        {"expression": "worse", "score": 30.0, "strategy_used": "explore"},
    ]
    summary = iteration_service.summarize_trajectory(parent_meta, candidates)
    assert summary["best_expression"] == "better"
    assert summary["best_score"] == 80.0
    assert summary["strategy_counts"] == {"exploit": 1, "explore": 1}
    # 父任务分数低于最优候选时，best 取候选；高于候选时 best 仍是父表达式（谱系完整）
    parent_meta_hi = {"parent_expression": "rank(close)", "parent_score": 95.0}
    summary_hi = iteration_service.summarize_trajectory(parent_meta_hi, candidates)
    assert summary_hi["best_expression"] == "rank(close)" and summary_hi["best_score"] == 95.0
