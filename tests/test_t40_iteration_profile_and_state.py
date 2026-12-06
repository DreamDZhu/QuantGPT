"""T40-1/T40-2：迭代口径一致性 + 多轮状态接口（全 mock，不联网、不连库、不投进程池）。

锁的行为：
- ``run_iteration`` 的父评分与传给引擎的 profile 都来自父任务 ``params.eval_profile`` 的
  **冻结快照**；自定义口径下 parent_meta.profile_version == 快照指纹，且父分数确实按该口径算；
- 没有快照的旧任务仍走 DEFAULT_PROFILE，数值与 T39 一致（旧行为不变）；
- 显式传 ``profile=`` 可以覆盖；
- ``_evaluate_candidate`` / ``generate_iteration_candidates`` 把同一个 profile 传到每个候选，
  候选结果带与父一致的 ``profile_version``；
- ``run_iteration_from_state`` 跳过 load_parent / 取数，只做一轮引擎调用，谱系字段
  ``parent_task_id`` 照写；参数与空行情在引擎之前被挡掉；
- ``load_evolution_parent``：completed 读任务自身；``iteration_completed`` 读它的最优
  **成功候选**（沿用候选的 score/grade，不重算）；running/不存在/无可用候选各自报错。
"""

from __future__ import annotations

import json
import time

import pandas as pd
import pytest

from quantgpt import iteration, iteration_service, market_data
from quantgpt.eval_profile import DEFAULT_PROFILE, EvalProfile, frozen_snapshot
from quantgpt.iteration import compute_factor_score
from quantgpt.task_store import tasks

CUSTOM_FINGERPRINT_CACHE: dict = {}


def _custom_profile() -> EvalProfile:
    """只改锚点的自定义口径（权重不动，保证与默认口径可区分）。"""
    payload = json.loads(json.dumps(DEFAULT_PROFILE.payload()))
    payload["scoring"]["anchors"]["ic_mean"] = 0.02      # 默认 0.05 → ic_mean 分量翻倍
    payload["scoring"]["anchors"]["ic_ir"] = 0.5         # 默认 1.0
    return EvalProfile.from_payload(payload)


def _parent_backtest_summary() -> dict:
    return {
        "ic_mean": 0.03, "ic_ir": 0.5, "ic_win_rate": 0.6,
        "long_short_sharpe": 1.0, "monotonicity_score": 0.7, "spread": 0.05,
    }


def _market_frame(rows: int = 40) -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-01", periods=rows)
    return pd.DataFrame({
        "stock_code": ["000001.SZ"] * rows,
        "trade_date": dates,
        "open": [10.0] * rows, "high": [10.5] * rows, "low": [9.5] * rows,
        "close": [10.0 + i * 0.01 for i in range(rows)],
        "volume": [1_000_000] * rows, "amount": [10_000_000] * rows,
    })


@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


def _seed_parent(task_id: str, status: str = "completed", *, expression="rank(close)", profile: EvalProfile | None = None):
    params = {"universe": "hs300", "benchmark": "hs300"}
    if profile is not None:
        params["eval_profile"] = frozen_snapshot(profile)
    tasks[task_id] = {
        "task_id": task_id, "user_id": "u-test", "status": status, "task_type": "backtest",
        "expression": expression, "params": params,
        "result": {
            "params": dict(params),
            "backtest_summary": _parent_backtest_summary(),
            "metrics": {"cagr": 0.1, "sharpe": 1.0},
            "report_filename": "parent.html",
        },
        "created_at": time.time(),
    }
    return task_id


@pytest.fixture
def fake_engine(monkeypatch):
    """把取数与引擎换成记录器：captured 里能看到编排真正传下去了什么。"""
    captured: dict[str, object] = {}
    frame = _market_frame()
    candidates = [
        {"expression": "rank(ts_corr(close, volume, 20))", "status": "success", "score": 81.0, "grade": "A",
         "strategy_used": "exploit", "report_filename": "c1.html", "report_url": "/api/v1/reports/c1.html"},
        {"expression": "rank(-1 * ts_delta(close, 5))", "status": "success", "score": 30.0, "grade": "C",
         "strategy_used": "explore", "report_filename": "c2.html", "report_url": "/api/v1/reports/c2.html"},
    ]

    def fake_generate(**kwargs):
        captured.update(kwargs)
        return [dict(c) for c in candidates]

    def fake_prepare(expression, params):
        captured["prepare_expression"] = expression
        captured["prepare_params"] = params
        return frame, ["000001.SZ"], {
            "universe": "hs300", "start_date": "2014-01-01", "end_date": "2026-12-04",
            "benchmark": "hs300", "benchmark_source": "paired",
            **({"eval_profile": params["eval_profile"]} if params.get("eval_profile") else {}),
        }

    monkeypatch.setattr(iteration_service, "prepare_market_data", fake_prepare)
    monkeypatch.setattr(iteration_service, "generate_iteration_candidates", fake_generate)
    captured["frame"] = frame
    return captured


# ---- 1. 冻结口径：父与候选同一个 profile -------------------------------------

def test_run_iteration_uses_parents_frozen_profile(fake_engine):
    custom = _custom_profile()
    _seed_parent("p-custom", profile=custom)

    outcome = iteration_service.run_iteration("p-custom", "u1", n_candidates=2, task_id="t1")

    # 引擎收到的 profile 就是父任务冻结的那一份，不是当前默认口径
    passed = fake_engine["profile"]
    assert isinstance(passed, EvalProfile)
    assert passed.fingerprint() == custom.fingerprint() != DEFAULT_PROFILE.fingerprint()

    # 父评分也按同一口径算，parent_meta 带出口径版本
    expected = compute_factor_score(_parent_backtest_summary(), {"cagr": 0.1, "sharpe": 1.0}, profile=custom)
    meta = outcome["parent_meta"]
    assert meta["profile_version"] == custom.fingerprint()
    assert meta["parent_score"] == expected["score"]
    assert meta["parent_grade"] == expected["grade"]
    # 与默认口径的分数确实不同 —— 否则这个测试没有区分力
    default = compute_factor_score(_parent_backtest_summary(), {"cagr": 0.1, "sharpe": 1.0})
    assert expected["score"] != default["score"]


def test_run_iteration_without_snapshot_keeps_default_profile(fake_engine):
    _seed_parent("p-legacy")
    outcome = iteration_service.run_iteration("p-legacy", "u1", n_candidates=1)

    assert fake_engine["profile"].fingerprint() == DEFAULT_PROFILE.fingerprint()
    default = compute_factor_score(_parent_backtest_summary(), {"cagr": 0.1, "sharpe": 1.0})
    meta = outcome["parent_meta"]
    assert meta["profile_version"] == DEFAULT_PROFILE.fingerprint()
    assert (meta["parent_score"], meta["parent_grade"]) == (default["score"], default["grade"])


def test_run_iteration_accepts_explicit_profile_override(fake_engine):
    custom = _custom_profile()
    _seed_parent("p-default")  # 任务本身没有快照
    iteration_service.run_iteration("p-default", "u1", n_candidates=1, profile=custom)
    assert fake_engine["profile"].fingerprint() == custom.fingerprint()


def test_resolve_profile_is_the_public_entry_for_frozen_snapshot():
    custom = _custom_profile()
    params = {"eval_profile": frozen_snapshot(custom)}
    assert iteration_service.resolve_profile(params).fingerprint() == custom.fingerprint()
    assert iteration_service.resolve_profile({}).fingerprint() == DEFAULT_PROFILE.fingerprint()
    assert iteration_service.resolve_profile(None).fingerprint() == DEFAULT_PROFILE.fingerprint()


# ---- 2. 候选侧：同一个 profile 落到每个候选的评分 -----------------------------

def test_evaluate_candidate_scores_with_the_passed_profile_and_reports_version(monkeypatch, tmp_path):
    custom = _custom_profile()

    canned = {
        "strategy_returns": [0.001] * 30, "ls_series": None, "_factor_df": None,
        "long_short_sharpe": 1.0, "monotonicity_score": 0.7, "spread": 0.05,
        "group_returns": [0.01, 0.02, 0.03, 0.04, 0.05],
        "ic_mean": 0.03, "rank_ic_mean": 0.03, "ic_ir": 0.5, "ic_win_rate": 0.6,
        "long_short_annual": 0.1, "top_group_sharpe": 1.0, "turnover": 0.2, "wq_fitness": 0.0,
        "wq_brain": {},
    }

    class _FakeFuture:
        def result(self, timeout=None):
            return canned

    class _FakeExecutor:
        def submit_cpu_work(self, *args, **kwargs):
            return _FakeFuture()

    monkeypatch.setattr(iteration, "get_executor", lambda: _FakeExecutor())
    monkeypatch.setattr(iteration, "generate_report", lambda *a, **k: {
        "report_path": str(tmp_path / "cand.html"), "metrics": {"cagr": 0.1, "sharpe": 1.0},
    })

    def boom(*args, **kwargs):
        raise RuntimeError("测试里不取基准")

    monkeypatch.setattr(market_data, "fetch_benchmark_returns", boom)

    params = {"universe": "hs300", "benchmark": "hs300", "start_date": "2014-01-01", "end_date": "2025-12-31"}
    result = iteration._evaluate_candidate("rank(close)", params, _market_frame(), "u1", profile=custom)

    assert result["status"] == "success"
    assert result["profile_version"] == custom.fingerprint()
    expected = compute_factor_score(result["backtest_summary"], {"cagr": 0.1, "sharpe": 1.0}, profile=custom)
    assert (result["score"], result["grade"]) == (expected["score"], expected["grade"])

    # 不传 profile 时仍是默认口径（旧调用形状不变）
    legacy = iteration._evaluate_candidate("rank(close)", params, _market_frame(), "u1")
    assert legacy["profile_version"] == DEFAULT_PROFILE.fingerprint()


def test_generate_iteration_candidates_accepts_profile_kwarg(monkeypatch):
    """引擎入口的 profile 参数存在且默认 DEFAULT_PROFILE（旧调用不受影响）。"""
    import inspect

    sig = inspect.signature(iteration.generate_iteration_candidates)
    assert "profile" in sig.parameters
    assert sig.parameters["profile"].default is DEFAULT_PROFILE
    eval_sig = inspect.signature(iteration._evaluate_candidate)
    assert eval_sig.parameters["profile"].default is DEFAULT_PROFILE


# ---- 3. 多轮状态接口 ---------------------------------------------------------

def test_run_iteration_from_state_skips_load_parent_but_keeps_lineage(monkeypatch, fake_engine):
    def boom(*a, **k):  # noqa: ANN002
        raise AssertionError("run_iteration_from_state 不应该再读父任务")

    monkeypatch.setattr(iteration_service, "load_parent", boom)
    monkeypatch.setattr(iteration_service, "prepare_market_data", boom)

    outcome = iteration_service.run_iteration_from_state(
        parent_expression="rank(ts_corr(close, volume, 20))",
        parent_metrics={"backtest_summary": _parent_backtest_summary(), "report_metrics": {"cagr": 0.1}},
        parent_score=77.0, parent_grade="B",
        params={"universe": "hs300", "start_date": "2014-01-01", "end_date": "2026-12-04",
                "benchmark": "hs300", "benchmark_source": "paired"},
        market_df=fake_engine["frame"],
        user_id="u1", n_candidates=2, task_id="round-2", parent_task_id="iter-task-1",
        profile=_custom_profile(),
    )

    # 引擎拿到的就是传入的状态本身（第 2 轮从上一轮最优候选继续）
    assert fake_engine["parent_expression"] == "rank(ts_corr(close, volume, 20))"
    assert fake_engine["parent_score"] == 77.0 and fake_engine["parent_grade"] == "B"
    assert fake_engine["parent_metrics"]["backtest_summary"]["ic_ir"] == 0.5
    assert fake_engine["market_df"] is fake_engine["frame"]
    assert fake_engine["profile"].fingerprint() == _custom_profile().fingerprint()

    # 谱系字段照写，不伪造 candidate task id
    meta = outcome["parent_meta"]
    assert meta["parent_task_id"] == "iter-task-1"
    assert meta["parent_score"] == 77.0
    summary = outcome["trajectory_summary"]
    assert summary["best_expression"] == "rank(ts_corr(close, volume, 20))"  # 父分数高于候选时保留父
    assert summary["strategy_counts"] == {"exploit": 1, "explore": 1}


def test_run_iteration_from_state_validates_before_touching_engine(monkeypatch, fake_engine):
    with pytest.raises(iteration_service.InvalidCandidateCountError):
        iteration_service.run_iteration_from_state(
            parent_expression="rank(close)", parent_metrics={}, parent_score=1.0, parent_grade="C",
            params={}, market_df=fake_engine["frame"], user_id="u1", n_candidates=0,
        )
    assert "parent_expression" not in fake_engine  # 参数错在引擎之前

    with pytest.raises(iteration_service.ParentMissingExpressionError) as exc:
        iteration_service.run_iteration_from_state(
            parent_expression="", parent_metrics={}, parent_score=1.0, parent_grade="C",
            params={}, market_df=fake_engine["frame"], user_id="u1", n_candidates=1,
        )
    assert exc.value.reason == "missing_expression"

    with pytest.raises(iteration_service.NoMarketDataError) as exc:
        iteration_service.run_iteration_from_state(
            parent_expression="rank(close)", parent_metrics={}, parent_score=1.0, parent_grade="C",
            params={"universe": "hs300"}, market_df=None, user_id="u1", n_candidates=1,
        )
    assert str(exc.value) == "无法获取行情数据" and exc.value.reason == "data_unavailable"


# ---- 4. load_evolution_parent：完成态与迭代态 ----------------------------------

def _seed_iteration_task(task_id: str, parent_id: str, candidates: list[dict], *, profile: EvalProfile | None = None):
    params = {
        "parent_task_id": parent_id, "universe": "hs300", "benchmark": "hs300",
        "start_date": "2014-01-01", "end_date": "2026-12-04", "benchmark_source": "paired",
    }
    if profile is not None:
        params["eval_profile"] = frozen_snapshot(profile)
    tasks[task_id] = {
        "task_id": task_id, "user_id": "u-test", "status": "iteration_completed", "task_type": "iteration",
        "expression": "rank(close)", "params": params,
        "result": {"parent_task_id": parent_id, "candidates": candidates, "score_only": False},
        "candidates": candidates,
        "created_at": time.time(),
    }
    return task_id


def _cand(expr: str, score: float, grade: str, **extra) -> dict:
    return {
        "expression": expr, "status": "success", "score": score, "grade": grade,
        "strategy_used": "exploit", "report_url": f"/api/v1/reports/{expr[:6]}.html",
        "report_status": "ready",
        "metrics": {"backtest_summary": _parent_backtest_summary(), "report_metrics": {"cagr": 0.1}},
        **extra,
    }


def test_load_evolution_parent_from_completed_task():
    custom = _custom_profile()
    _seed_parent("p-done", profile=custom)
    state = iteration_service.load_evolution_parent("p-done")
    assert state["expression"] == "rank(close)"
    assert state["origin"] == "task"
    assert state["profile_version"] == custom.fingerprint()
    assert state["metrics"]["backtest_summary"]["ic_mean"] == 0.03
    assert state["report_status"] == "ready" and state["report_url"] == "/api/v1/reports/parent.html"


def test_load_evolution_parent_from_iteration_task_uses_best_candidate():
    candidates = [_cand("rank(volume)", 62.0, "B"), _cand("rank(ts_corr(close, volume, 20))", 88.0, "A"),
                  {"expression": "broken(", "status": "failed", "score": 0}]
    _seed_parent("gp")
    _seed_iteration_task("iter-1", "gp", candidates)

    state = iteration_service.load_evolution_parent("iter-1")
    # 读的是最优候选，不是迭代任务自己的父表达式
    assert state["expression"] == "rank(ts_corr(close, volume, 20))"
    assert state["origin"] == "iteration_candidate"
    assert state["candidate_index"] == 1
    # 候选自带的 score/grade 照原样沿用（重算会丢反过拟合分量，反而不可比）
    assert state["score"] == 88.0 and state["grade"] == "A"
    # 窗口与基准从迭代任务自己的 params 继承（跨会话续跑靠它）
    assert state["params"]["start_date"] == "2014-01-01" and state["params"]["benchmark"] == "hs300"


def test_load_evolution_parent_carries_frozen_profile_across_sessions():
    custom = _custom_profile()
    _seed_parent("gp")
    # 候选没有 profile_version 字段（旧数据）时，口径来自迭代任务 params 的冻结快照
    _seed_iteration_task("iter-old", "gp", [_cand("rank(volume)", 70.0, "B")], profile=custom)
    state = iteration_service.load_evolution_parent("iter-old")
    assert state["profile_version"] == custom.fingerprint()


def test_load_evolution_parent_states_are_explicit(monkeypatch):
    _seed_parent("p-running", status="running")
    with pytest.raises(iteration_service.ParentTaskNotCompletedError) as exc:
        iteration_service.load_evolution_parent("p-running")
    assert exc.value.reason == "not_completed"
    # iteration_completed 是显式列出的合法父态，不是把 completed 的判断放宽了
    assert exc.value.details["allowed_statuses"] == ["completed", "iteration_completed"]

    tasks.clear()
    seen: dict = {}

    def fake_row(tid, uid):
        seen["tid"] = tid
        return None

    monkeypatch.setattr(iteration_service, "_load_parent_row", fake_row)
    with pytest.raises(iteration_service.ParentTaskNotFoundError) as exc:
        iteration_service.load_evolution_parent("ghost")
    assert exc.value.reason == "not_found" and seen["tid"] == "ghost"

    _seed_iteration_task("iter-empty", "gp", [{"expression": "x(", "status": "failed", "score": 0}])
    with pytest.raises(iteration_service.NoUsableCandidateError) as exc:
        iteration_service.load_evolution_parent("iter-empty")
    assert exc.value.reason == "no_usable_candidate"


# ---- 父任务读取的事件循环口径（真机踩过的坑）----------------------------------

@pytest.mark.asyncio
async def test_parent_row_is_read_on_the_current_loop(monkeypatch):
    """MCP 工具本来就在事件循环里：父任务行必须在当前 loop 读，不能再投给主循环。

    真机表现：从 ``asyncio.to_thread`` 工作线程里用 ``run_coroutine_threadsafe(coro, main_loop)``
    读 DB → ``got Future attached to a different loop``，evolve_factors 直接 validation 失败。
    """
    seen: list[tuple] = []

    async def fake_row(parent_task_id, user_id):
        seen.append((parent_task_id, user_id))
        return {
            "task_id": parent_task_id, "user_id": "u-db", "status": "completed",
            "expression": "rank(close)",
            "result": {"backtest_summary": _parent_backtest_summary(), "metrics": {"cagr": 0.1}},
            "task_params": {"universe": "hs300"}, "candidates": [],
        }

    monkeypatch.setattr(iteration_service, "_fetch_parent_row", fake_row)
    monkeypatch.setattr(
        iteration_service, "_load_parent_row",
        lambda *args, **kwargs: pytest.fail("MCP 路径不应再走跨 loop 的同步入口"),
    )

    parent = await iteration_service.load_parent_async("p-db")
    assert parent["task_id"] == "p-db"
    state = await iteration_service.load_evolution_parent_async("p-db")
    assert state["expression"] == "rank(close)"
    assert seen == [("p-db", None), ("p-db", None)]


@pytest.mark.asyncio
async def test_async_parent_loader_keeps_status_errors(monkeypatch):
    """async 入口的三态与同步入口一致：running → not_completed，不把 iteration_completed 当 completed。"""
    async def fake_row(parent_task_id, user_id):
        return {"task_id": parent_task_id, "user_id": "u-db", "status": "running",
                "expression": "rank(close)", "result": {}, "task_params": {}, "candidates": []}

    monkeypatch.setattr(iteration_service, "_fetch_parent_row", fake_row)
    with pytest.raises(iteration_service.ParentTaskNotCompletedError) as exc:
        await iteration_service.load_parent_async("p-running")
    assert exc.value.details["reason"] == "not_completed"

    with pytest.raises(iteration_service.ParentTaskNotCompletedError) as exc2:
        await iteration_service.load_evolution_parent_async("p-running")
    assert exc2.value.details["allowed_statuses"] == list(iteration_service.ITERATION_PARENT_STATUSES)
