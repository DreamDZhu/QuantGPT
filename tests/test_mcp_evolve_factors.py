"""T40：MCP `evolve_factors`（第 18 工具）——多轮 / 预算 / 停止 / 跨轮谱系（全 mock）。

不联网、不连库、不投进程池：`prepare_market_data` 与 `run_iteration_from_state` 是替身，
但**多轮循环、预算、停止判定、任务生命周期、lineage 落盘**跑的都是真代码
（`quantgpt.evolution_service` + `mcp_server.evolve_factors`）。

锁的行为：
- 参数越界（rounds 1–3、candidates 1–5、max_backtests 1–20、target 非数）→ validation，
  不建任务、不取数；
- 父任务不存在 / 未完成 → validation + details.reason；`iteration_completed` 是显式可接的父态；
- 停止：达标即停；本轮没有新候选（全失败或重复）；连续 2 轮提升 < 2 分；预算用尽；
  否则跑满请求轮数；
- 每轮一个 MCP iteration 任务（task_type=iteration、params 带 evolution 谱系、终态
  iteration_completed），工具返回与该任务 result 同源；
- lineage.jsonl 逐行原子追加、坏行可跳过（可恢复）；某一轮炸了 → error 信封 + 已完成轮次不丢；
- 每一轮复用同一个 market_df / params / EvalProfile（分数可比）；
- final_best.task_id 可以当作下一次调用的 parent_task_id 续跑。
"""

from __future__ import annotations

import json

import pandas as pd
import pytest

import quantgpt.mcp_server as mcp_server
from quantgpt import evolution_service, iteration_service, mcp_task_helper
from quantgpt.eval_profile import DEFAULT_PROFILE, EvalProfile, frozen_snapshot
from quantgpt.task_store import tasks

pytestmark = pytest.mark.asyncio


# ---- fixtures / helpers ------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


@pytest.fixture
def no_db(monkeypatch):
    async def fake_async(task_id, user_id, task_data, report_filename=None):
        return None

    monkeypatch.setattr(mcp_task_helper, "persist_task_to_db_async", fake_async)
    monkeypatch.setattr(mcp_server, "persist_task_to_db_async", fake_async)


@pytest.fixture
def evolution_dir(tmp_path, monkeypatch):
    """谱系写进 tmp_path：测试不往仓库 reports/ 里丢文件。"""
    root = tmp_path / "evolution"
    monkeypatch.setenv("QUANTGPT_EVOLUTION_DIR", str(root))
    return root


@pytest.fixture
def fake_market(monkeypatch):
    """取数替身：同一份行情 + 固定窗口（真实取数不在测试范围）。"""
    rows = 30
    frame = pd.DataFrame({
        "stock_code": ["000001.SZ"] * rows,
        "trade_date": pd.bdate_range("2024-01-01", periods=rows),
        "open": [10.0] * rows, "high": [10.5] * rows, "low": [9.5] * rows,
        "close": [10.0 + i * 0.01 for i in range(rows)],
        "volume": [1_000_000] * rows, "amount": [10_000_000] * rows,
    })

    def fake_prepare(expression, params):
        return frame, ["000001.SZ"], {
            "universe": "hs300", "start_date": "2014-01-01", "end_date": "2026-12-04",
            "benchmark": "hs300", "benchmark_source": "paired",
            **({"eval_profile": params["eval_profile"]} if isinstance(params.get("eval_profile"), dict) else {}),
        }

    monkeypatch.setattr(iteration_service, "prepare_market_data", fake_prepare)
    return frame


def _summary() -> dict:
    return {"ic_mean": 0.03, "ic_ir": 0.5, "ic_win_rate": 0.6,
            "long_short_sharpe": 1.0, "monotonicity_score": 0.7, "spread": 0.05}


def _seed_parent(task_id="parent-1", status="completed", *, profile: EvalProfile | None = None):
    params = {"universe": "hs300", "benchmark": "hs300"}
    if profile is not None:
        params["eval_profile"] = frozen_snapshot(profile)
    tasks[task_id] = {
        "task_id": task_id, "user_id": "1", "status": status, "task_type": "backtest",
        "expression": "rank(close)", "params": params,
        "result": {"params": dict(params), "backtest_summary": _summary(),
                   "metrics": {"cagr": 0.1, "sharpe": 1.0}},
        "created_at": 1.0,
    }
    return task_id


def _cand(expr, score, *, grade="B", strategy="exploit", status="success", error=None):
    c = {
        "expression": expr, "status": status, "score": score, "grade": grade,
        "strategy_used": strategy, "metrics": {"backtest_summary": _summary(), "report_metrics": {}},
    }
    if status == "success":
        c["report_filename"] = f"{expr[:12]}.html"
        c["report_url"] = f"/api/v1/reports/{expr[:12]}.html"
        c["report_status"] = "ready"
    if error:
        c["error"] = error
    return c


def _iteration_tasks() -> list[dict]:
    return [t for t in tasks.values() if t.get("task_type") == "iteration"]


def _outcome(kwargs: dict, candidates: list[dict]) -> dict:
    """替身版的 run_iteration_from_state 返回值（形状与真服务一致）。"""
    params = kwargs.get("params") or {}
    parent_meta = {
        "parent_task_id": kwargs.get("parent_task_id"),
        "parent_expression": kwargs["parent_expression"],
        "parent_score": kwargs["parent_score"],
        "parent_grade": kwargs["parent_grade"],
        "start_date": params.get("start_date"), "end_date": params.get("end_date"),
        "universe": params.get("universe"), "benchmark": params.get("benchmark"),
        "benchmark_source": params.get("benchmark_source"),
        "n_candidates": kwargs["n_candidates"], "direction": kwargs.get("direction"),
        "profile_version": kwargs["profile"].fingerprint(),
    }
    return {
        "candidates": candidates,
        "trajectory_summary": iteration_service.summarize_trajectory(parent_meta, candidates),
        "parent_meta": parent_meta,
    }


def _install_rounds(monkeypatch, builders):
    """把 run_iteration_from_state 换成脚本化的逐轮候选生成器，记录每一轮的入参。"""
    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        idx = len(calls) - 1
        builder = builders[idx] if idx < len(builders) else builders[-1]
        candidates = builder(kwargs, idx)
        return _outcome(kwargs, candidates)

    monkeypatch.setattr(iteration_service, "run_iteration_from_state", fake)
    return calls


def _delta(delta: float):
    """每轮都产出**新的**表达式（表达式带轮次，否则第二轮全是重复候选）。"""
    def build(kwargs, idx):
        base = float(kwargs["parent_score"]) + delta
        return [
            _cand(f"rank(ts_corr(close, volume, {20 + idx * 7 + i}))", round(base + i * 0.1, 2))
            for i in range(kwargs["n_candidates"])
        ]
    return build


def _failed(kwargs, idx):
    return [_cand(f"broken{idx}(", 0.0, status="failed", error="表达式验证失败")
            for _ in range(kwargs["n_candidates"])]


def _duplicate(kwargs, idx):
    return [_cand(kwargs["parent_expression"], float(kwargs["parent_score"]), status="success")
            for _ in range(kwargs["n_candidates"])]


# ---- 1. 参数边界：越界不建任务、不取数 ---------------------------------------

@pytest.mark.parametrize("kwargs,reason", [
    ({"rounds": 0}, "invalid_rounds"),
    ({"rounds": 4}, "invalid_rounds"),
    ({"rounds": True}, "invalid_rounds"),
    ({"rounds": "2"}, "invalid_rounds"),
    ({"candidates_per_round": 0}, "invalid_candidates_per_round"),
    ({"candidates_per_round": 6}, "invalid_candidates_per_round"),
    ({"max_backtests": 0}, "invalid_max_backtests"),
    ({"max_backtests": 21}, "invalid_max_backtests"),
    ({"target_score": None}, "invalid_target_score"),
    ({"target_score": "80"}, "invalid_target_score"),
])
async def test_evolve_factors_rejects_out_of_range(kwargs, reason, no_db, fake_market, evolution_dir):
    _seed_parent()
    payload = json.loads(await mcp_server.evolve_factors("parent-1", **kwargs))
    assert payload["error_code"] == "validation"
    assert payload["stage"] == "evolve_factors"
    assert payload["details"]["reason"] == reason
    assert payload["retryable"] is False
    assert _iteration_tasks() == []  # 参数错在最前：不建任务


async def test_evolve_factors_rejects_empty_parent_id(no_db, fake_market, evolution_dir):
    payload = json.loads(await mcp_server.evolve_factors("   "))
    assert payload["error_code"] == "validation"
    assert payload["details"]["reason"] == "invalid_parent_task_id"
    assert _iteration_tasks() == []


# ---- 2. 父任务三态 -----------------------------------------------------------

async def test_missing_parent_returns_not_found(no_db, fake_market, evolution_dir, monkeypatch):
    async def _no_row(tid, uid):
        return None

    monkeypatch.setattr(iteration_service, "_fetch_parent_row", _no_row)
    payload = json.loads(await mcp_server.evolve_factors("ghost-0000"))
    assert payload["error_code"] == "validation"
    assert payload["details"]["reason"] == "not_found"
    assert _iteration_tasks() == []


async def test_unfinished_parent_is_rejected(no_db, fake_market, evolution_dir):
    _seed_parent("parent-run", status="running")
    payload = json.loads(await mcp_server.evolve_factors("parent-run"))
    assert payload["error_code"] == "validation"
    assert payload["details"]["reason"] == "not_completed"
    # iteration_completed 在允许列表里（显式接受），running 不在
    assert payload["details"]["allowed_statuses"] == ["completed", "iteration_completed"]
    assert not [t for t in tasks.values() if t.get("task_type") == "iteration" and t["task_id"] != "parent-run"]


# ---- 3. 停止条件 -------------------------------------------------------------

async def test_target_reached_stops_after_first_round(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    calls = _install_rounds(monkeypatch, [lambda kw, i: [_cand("rank(ts_corr(close, volume, 20))", 85.0, grade="A")]])

    payload = json.loads(await mcp_server.evolve_factors("parent-1", rounds=3, candidates_per_round=3, target_score=80.0))

    assert payload["rounds_completed"] == 1
    assert payload["stop_reason"] == "target_reached"
    assert payload["budget_used"] == 1 and payload["budget"]["remaining"] == 11
    assert payload["final_best"]["score"] == 85.0 and payload["final_best"]["grade"] == "A"
    assert payload["final_best"]["origin"] == "candidate"
    assert payload["score_only"] is False
    assert len(calls) == 1  # 达标立即停：第二轮根本不跑
    iteration_tasks = [t for t in tasks.values() if t.get("task_type") == "iteration"]
    assert len(iteration_tasks) == 1


async def test_plateau_stops_after_two_low_gain_rounds(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    calls = _install_rounds(monkeypatch, [_delta(1.0), _delta(0.5)])

    payload = json.loads(await mcp_server.evolve_factors(
        "parent-1", rounds=3, candidates_per_round=1, target_score=99.0, max_backtests=20,
    ))

    assert payload["rounds_completed"] == 2
    assert payload["stop_reason"] == "plateau"
    gains = [r["gain"] for r in payload["rounds"]]
    assert len(gains) == 2 and all(g < 2.0 for g in gains), gains
    assert len(calls) == 2  # 第 3 轮不跑


async def test_improving_rounds_do_not_trigger_plateau(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    _install_rounds(monkeypatch, [_delta(9.0), _delta(7.0)])
    payload = json.loads(await mcp_server.evolve_factors(
        "parent-1", rounds=2, candidates_per_round=1, target_score=99.0, max_backtests=20,
    ))
    assert payload["rounds_completed"] == 2
    assert payload["stop_reason"] == "rounds_exhausted"  # 还在涨 → 跑到请求轮数才停


async def test_budget_exhausted_caps_candidates_and_stops(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    calls = _install_rounds(monkeypatch, [_delta(5.0)])

    payload = json.loads(await mcp_server.evolve_factors(
        "parent-1", rounds=3, candidates_per_round=3, target_score=99.0, max_backtests=4,
    ))

    assert [c["n_candidates"] for c in calls] == [3, 1]  # 第二轮只剩 1 条额度
    assert payload["rounds_completed"] == 2
    assert payload["stop_reason"] == "budget_exhausted"
    assert payload["budget"] == {"max_backtests": 4, "used": 4, "remaining": 0}
    assert payload["budget_used"] == 4
    assert payload["rounds"][1]["requested_candidates"] == 3
    assert payload["rounds"][1]["candidates_run"] == 1


async def test_all_candidates_failed_stops(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    calls = _install_rounds(monkeypatch, [_failed])
    payload = json.loads(await mcp_server.evolve_factors("parent-1", rounds=2, candidates_per_round=2))

    assert payload["rounds_completed"] == 1
    assert payload["stop_reason"] == "no_new_candidates"
    assert len(calls) == 1
    # 没有可用的新候选 → final_best 仍是起点（origin=parent），不是伪造出来的
    assert payload["final_best"]["origin"] == "parent"
    assert payload["final_best"]["task_id"] == "parent-1"
    assert payload["rounds"][0]["new_candidates"] == 0


async def test_duplicate_candidates_stop(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    _install_rounds(monkeypatch, [_duplicate])
    payload = json.loads(await mcp_server.evolve_factors("parent-1", rounds=2, candidates_per_round=2))
    assert payload["stop_reason"] == "no_new_candidates"
    assert payload["rounds"][0]["new_candidates"] == 0


# ---- 4. 谱系：原子追加、可恢复、字段齐全 -------------------------------------

LINEAGE_FIELDS = {"round", "parent_task_id", "iteration_task_id", "candidate_index", "expression",
                  "strategy_used", "score", "grade", "report_url", "stop_reason"}


async def test_lineage_file_is_written_and_matches_payload(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    _install_rounds(monkeypatch, [_delta(5.0), _delta(4.0)])
    payload = json.loads(await mcp_server.evolve_factors(
        "parent-1", rounds=2, candidates_per_round=2, target_score=99.0, max_backtests=20,
    ))

    path = evolution_dir / payload["evolution_id"] / "lineage.jsonl"
    assert path == evolution_service.lineage_path(payload["evolution_id"])
    assert payload["lineage_path"] == str(path) and path.exists()

    round_ids = [r["iteration_task_id"] for r in payload["rounds"]]
    rows = evolution_service.read_lineage(path)
    assert len(rows) == 4  # 每轮 2 条候选，逐行落盘
    assert rows == payload["lineage"]  # 返回与文件同源
    for row in rows:
        assert LINEAGE_FIELDS <= set(row)
        assert row["evolution_id"] == payload["evolution_id"]
        assert row["round"] in (1, 2)
        assert row["iteration_task_id"] == payload["rounds"][row["round"] - 1]["iteration_task_id"]
        expected_parent = payload["parent_task_id"] if row["round"] == 1 else round_ids[row["round"] - 2]
        assert row["parent_task_id"] == expected_parent  # 第 2 轮的父就是第 1 轮的迭代任务
        # 未停的轮次 stop_reason 是 null（还在往下跑），终止那一轮的行写明原因
        terminal_round = payload["rounds_completed"]
        if row["round"] < terminal_round:
            assert row["stop_reason"] is None
        else:
            assert row["stop_reason"] == payload["stop_reason"]
        assert row["report_url"].startswith("/api/v1/reports/")


async def test_lineage_survives_torn_line_and_replays(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    _install_rounds(monkeypatch, [_delta(5.0)])
    payload = json.loads(await mcp_server.evolve_factors("parent-1", rounds=1, candidates_per_round=2, max_backtests=5))
    path = evolution_service.lineage_path(payload["evolution_id"])
    original = path.read_text(encoding="utf-8")

    # 模拟「写到一半被杀」：半行不影响已完成的行被读回
    path.write_text(original + '{"round": 1, "expression": "rank(cl', encoding="utf-8")
    rows = evolution_service.read_lineage(path)
    assert len(rows) == len(payload["lineage"])
    assert all(r["expression"] for r in rows)

    # 继续追加（同一 evolution_id 的下一段谱系可以接在同一文件上）
    evolution_service.append_lineage_row(path, {"evolution_id": payload["evolution_id"], "round": 2})
    assert len(evolution_service.read_lineage(path)) == len(rows) + 1


async def test_round_failure_keeps_finished_rounds_and_returns_error(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise iteration_service.NoMarketDataError("无法获取行情数据")
        return _outcome(kwargs, _delta(5.0)(kwargs, 0))

    monkeypatch.setattr(iteration_service, "run_iteration_from_state", fake)

    payload = json.loads(await mcp_server.evolve_factors(
        "parent-1", rounds=3, candidates_per_round=2, target_score=99.0, max_backtests=20,
    ))
    assert payload["error_code"] == "data_unavailable"
    assert payload["error"] == "无法获取行情数据"
    assert payload["stage"] == "evolve_factors"
    details = payload["details"]
    assert details["evolution_id"] and details["lineage_path"]
    assert details["rounds_completed"] == 1

    rows = evolution_service.read_lineage(details["lineage_path"])
    done = [r for r in rows if r["round"] == 1]
    assert len(done) == 2  # 已完成轮次一条不丢
    assert rows[-1]["round"] == 2 and rows[-1]["stop_reason"] == "error"
    failed_tasks = [t for t in tasks.values() if t.get("status") == "failed"]
    assert len(failed_tasks) == 1


# ---- 5. 任务与工具返回同源 / 谱系可续跑 / 可比性 -----------------------------

async def test_every_round_creates_an_mcp_iteration_task_same_source(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    _install_rounds(monkeypatch, [_delta(5.0), _delta(4.0)])
    payload = json.loads(await mcp_server.evolve_factors(
        "parent-1", rounds=2, candidates_per_round=2, target_score=99.0, max_backtests=20, direction="加入量价信息",
    ))

    round_task_ids = [r["iteration_task_id"] for r in payload["rounds"]]
    assert len(round_task_ids) == 2 and len(set(round_task_ids)) == 2  # 每轮一个任务，不重用
    assert sorted(t["task_id"] for t in _iteration_tasks()) == sorted(round_task_ids)

    for idx, task_id in enumerate(round_task_ids):
        task = tasks[task_id]
        assert task["task_type"] == "iteration"
        assert task["status"] == "iteration_completed"
        assert task["params"]["source"] == "mcp"
        assert task["params"]["evolution_id"] == payload["evolution_id"]
        assert task["params"]["evolution_round"] == idx + 1
        assert task["params"]["direction"] == "加入量价信息"
        # 第 2 轮的父任务就是第 1 轮的迭代任务（不是起点父任务）
        assert task["params"]["parent_task_id"] == ("parent-1" if idx == 0 else round_task_ids[0])
        assert task["result"]["score_only"] is False
        assert task["result"]["evolution_id"] == payload["evolution_id"]
        # 与工具返回同源：任务里的候选与 lineage 行一致（expression/score/grade/report_url）
        for cand in task["result"]["candidates"]:
            row = next(r for r in payload["lineage"]
                       if r["iteration_task_id"] == task_id and r["expression"] == cand["expression"])
            assert (row["score"], row["grade"], row["report_url"]) == (cand["score"], cand["grade"], cand["report_url"])
            assert row["candidate_index"] == task["result"]["candidates"].index(cand)


async def test_final_best_task_id_can_be_reused_as_parent(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    calls = _install_rounds(monkeypatch, [_delta(10.0)])
    first = json.loads(await mcp_server.evolve_factors(
        "parent-1", rounds=1, candidates_per_round=2, target_score=99.0, max_backtests=6,
    ))
    assert first["stop_reason"] == "rounds_exhausted"
    best_task_id = first["final_best"]["task_id"]
    best_score = first["final_best"]["score"]

    # 续跑：final_best 是 iteration task（iteration_completed），不是 completed
    assert tasks[best_task_id]["status"] == "iteration_completed"
    second = json.loads(await mcp_server.evolve_factors(best_task_id, rounds=1, candidates_per_round=1, target_score=99.0))
    assert "error_code" not in second
    assert second["rounds_completed"] == 1
    # 第 2 次调用的起点就是上一次的最优候选（跨会话长链成立）
    assert second["parent_task_id"] == best_task_id
    assert second["rounds"][0]["parent_score"] == best_score
    assert second["rounds"][0]["parent_expression"] == first["final_best"]["expression"]
    assert calls[-1]["parent_score"] == best_score


async def test_all_rounds_share_one_market_window_and_profile(no_db, fake_market, evolution_dir, monkeypatch):
    payload_profile = json.loads(json.dumps(DEFAULT_PROFILE.payload()))
    payload_profile["scoring"]["anchors"]["ic_mean"] = 0.02
    custom = EvalProfile.from_payload(payload_profile)
    _seed_parent(profile=custom)
    calls = _install_rounds(monkeypatch, [_delta(1.0), _delta(0.5)])

    payload = json.loads(await mcp_server.evolve_factors(
        "parent-1", rounds=3, candidates_per_round=2, target_score=99.0, max_backtests=20,
    ))

    # 同一份行情对象、同一个口径、同一个窗口 —— 进化前后的分数才可比
    assert all(c["market_df"] is fake_market for c in calls)
    fingerprints = {c["profile"].fingerprint() for c in calls}
    assert fingerprints == {custom.fingerprint()}
    assert all(c["params"]["start_date"] == "2014-01-01" and c["params"]["benchmark"] == "hs300" for c in calls)
    assert payload["profile_version"] == custom.fingerprint()
    assert {r["profile_version"] for r in payload["rounds"]} == {custom.fingerprint()}
    assert payload["iteration_window"]["universe"] == "hs300"

    # 每轮任务里都带冻结口径快照与窗口，跨会话续跑时照它取数
    for r in payload["rounds"]:
        params = tasks[r["iteration_task_id"]]["params"]
        assert params["eval_profile"]["fingerprint"] == custom.fingerprint()
        assert params["start_date"] == "2014-01-01" and params["benchmark"] == "hs300"


async def test_returns_full_payload_shape_and_score_only_false(no_db, fake_market, evolution_dir, monkeypatch):
    _seed_parent()
    _install_rounds(monkeypatch, [_delta(5.0)])
    payload = json.loads(await mcp_server.evolve_factors("parent-1", rounds=1, candidates_per_round=1))

    for key in ("evolution_id", "rounds_completed", "stop_reason", "budget", "budget_used",
                "final_best", "lineage", "lineage_path", "rounds", "profile_version"):
        assert key in payload, f"返回缺字段 {key}"
    assert payload["score_only"] is False
    for key in ("task_id", "expression", "score", "grade", "report_url", "report_status"):
        assert key in payload["final_best"]
    assert payload["final_best"]["report_status"] == "ready"
    assert payload["requested"]["rounds"] == 1
    assert payload["rounds"][0]["strategy_counts"] == {"exploit": 1}


async def test_iteration_completed_parent_without_usable_candidate(no_db, fake_market, evolution_dir):
    tasks["iter-dead"] = {
        "task_id": "iter-dead", "user_id": "1", "status": "iteration_completed", "task_type": "iteration",
        "expression": "rank(close)", "params": {"universe": "hs300"},
        "result": {"candidates": [{"expression": "x(", "status": "failed", "score": 0}]},
        "candidates": [{"expression": "x(", "status": "failed", "score": 0}],
        "created_at": 1.0,
    }
    payload = json.loads(await mcp_server.evolve_factors("iter-dead", rounds=1, candidates_per_round=1))
    assert payload["error_code"] == "validation"
    assert payload["details"]["reason"] == "no_usable_candidate"


async def test_no_market_data_before_any_round(no_db, monkeypatch, evolution_dir):
    _seed_parent()

    def fake_prepare(expression, params):
        return None, [], {"universe": "hs300", "start_date": "2014-01-01", "end_date": "2026-12-04",
                          "benchmark": "hs300", "benchmark_source": "paired"}

    monkeypatch.setattr(iteration_service, "prepare_market_data", fake_prepare)
    payload = json.loads(await mcp_server.evolve_factors("parent-1", rounds=1, candidates_per_round=1))
    assert payload["error_code"] == "data_unavailable"
    assert payload["retryable"] is False
    assert not [t for t in tasks.values() if t.get("task_type") == "iteration"]
