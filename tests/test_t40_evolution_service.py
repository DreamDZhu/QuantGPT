"""T40-3：`evolution_service` 纯件（停止判定 / 预算账本 / 多轮循环 / 谱系）。

不经过 MCP、不联网、不连库：`run_round` 是注入的假轮次，只验证循环本身的决策与落盘。
"""

from __future__ import annotations

import pytest

from quantgpt import evolution_service
from quantgpt.evolution_service import BudgetLedger, EvolveParams, decide_stop


@pytest.fixture(autouse=True)
def _evolution_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTGPT_EVOLUTION_DIR", str(tmp_path / "evolution"))
    return tmp_path


@pytest.mark.parametrize("kwargs,expected", [
    ({"best_score": 88.0, "target_score": 80.0, "gains": [-1.0], "new_candidate_count": 0,
      "budget_remaining": 0, "rounds_remaining": 2}, "target_reached"),
    ({"best_score": 40.0, "target_score": 80.0, "gains": [10.0], "new_candidate_count": 0,
      "budget_remaining": 9, "rounds_remaining": 2}, "no_new_candidates"),
    ({"best_score": 45.0, "target_score": 80.0, "gains": [1.5, 0.5], "new_candidate_count": 2,
      "budget_remaining": 9, "rounds_remaining": 2}, "plateau"),
    # 只有一轮涨幅不足不算停滞：要连续 PLATEAU_ROUNDS 轮都停滞
    ({"best_score": 45.0, "target_score": 80.0, "gains": [9.0, 1.5], "new_candidate_count": 2,
      "budget_remaining": 9, "rounds_remaining": 2}, None),
    ({"best_score": 45.0, "target_score": 80.0, "gains": [9.0, 5.0], "new_candidate_count": 2,
      "budget_remaining": 0, "rounds_remaining": 2}, "budget_exhausted"),
    ({"best_score": 45.0, "target_score": 80.0, "gains": [9.0], "new_candidate_count": 2,
      "budget_remaining": 5, "rounds_remaining": 0}, "rounds_exhausted"),
    ({"best_score": 45.0, "target_score": 80.0, "gains": [9.0], "new_candidate_count": 2,
      "budget_remaining": 5, "rounds_remaining": 1}, None),
])
def test_decide_stop_priority(kwargs, expected):
    assert decide_stop(**kwargs) == expected


def test_budget_ledger_hard_cap():
    ledger = BudgetLedger(4)
    assert ledger.allow(3) == 3
    ledger.spend(3)
    assert ledger.allow(3) == 1 and ledger.remaining == 1
    ledger.spend(1)
    assert ledger.allow(3) == 0 and ledger.snapshot() == {"max_backtests": 4, "used": 4, "remaining": 0}
    ledger.spend(99)  # 记账不会越过上限
    assert ledger.used == 4


def _params(**overrides) -> EvolveParams:
    base = dict(parent_task_id="p1", rounds=2, candidates_per_round=2, target_score=99.0,
                direction=None, max_backtests=12)
    base.update(overrides)
    return EvolveParams(**base)


def _initial_state(score: float = 50.0) -> dict:
    return {
        "task_id": "p1", "expression": "rank(close)", "score": score, "grade": "C",
        "metrics": {"backtest_summary": {}, "report_metrics": {}}, "params": {},
        "report_url": "/api/v1/reports/p1.html", "report_status": "ready",
        "profile_version": "deadbeefcafe",
    }


def _cand(expr: str, score: float) -> dict:
    return {"expression": expr, "status": "success", "score": score, "grade": "B",
            "strategy_used": "exploit", "report_url": f"/api/v1/reports/{expr[:8]}.html",
            "report_status": "ready"}


@pytest.mark.asyncio
async def test_loop_stops_on_target_and_writes_one_line_per_candidate(_evolution_dir):
    seen_rounds: list[int] = []

    async def run_round(ctx):
        seen_rounds.append(ctx["round"])
        n = ctx["n_candidates"]
        cands = [_cand(f"rank(ts_corr(close, volume, {ctx['round']}_{i}))", 60.0 + i) for i in range(n)]
        cands[0]["score"] = 91.0  # 第一轮就达标
        return {"iteration_task_id": f"iter-{ctx['round']}", "candidates": cands,
                "candidates_evaluated": len(cands), "trajectory_summary": {"strategy_counts": {"exploit": n}},
                "parent_meta": {"profile_version": "deadbeefcafe"}}

    result = await evolution_service.run_evolution_loop(
        params=_params(rounds=3, target_score=90.0), initial_state=_initial_state(), run_round=run_round,
    )

    assert seen_rounds == [1]
    assert result["rounds_completed"] == 1 and result["stop_reason"] == "target_reached"
    assert result["final_best"]["score"] == 91.0 and result["final_best"]["task_id"] == "iter-1"
    assert result["final_best"]["origin"] == "candidate" and result["final_best"]["round"] == 1
    rows = evolution_service.read_lineage(result["lineage_path"])
    assert [r["candidate_index"] for r in rows] == [0, 1]
    assert [r["stop_reason"] for r in rows] == ["target_reached", "target_reached"]
    assert rows[0]["parent_task_id"] == "p1" and rows[0]["round"] == 1
    assert result["score_only"] is False and result["budget_used"] == 2


@pytest.mark.asyncio
async def test_loop_never_runs_past_the_budget(_evolution_dir):
    asked: list[int] = []

    async def run_round(ctx):
        asked.append(ctx["n_candidates"])
        base = ctx["state"]["score"] + 5.0
        cands = [_cand(f"rank(ts_corr(close, volume, {ctx['round']}_{i}))", base) for i in range(ctx["n_candidates"])]
        return {"iteration_task_id": f"iter-{ctx['round']}", "candidates": cands,
                "candidates_evaluated": len(cands), "trajectory_summary": {}, "parent_meta": {}}

    result = await evolution_service.run_evolution_loop(
        params=_params(rounds=3, candidates_per_round=3, max_backtests=5), initial_state=_initial_state(),
        run_round=run_round,
    )
    assert asked == [3, 2]  # 第 3 轮没有额度：根本不进入
    assert result["stop_reason"] == "budget_exhausted" and result["budget"]["used"] == 5
    assert result["rounds_completed"] == 2


@pytest.mark.asyncio
async def test_interrupted_round_raises_with_partial_and_keeps_lines(_evolution_dir, monkeypatch):
    calls: list[int] = []

    async def run_round(ctx):
        calls.append(ctx["round"])
        if ctx["round"] == 2:
            raise RuntimeError("worker 炸了")
        cands = [_cand(f"rank(ts_corr(close, volume, {ctx['round']}_{i}))", 60.0) for i in range(ctx["n_candidates"])]
        return {"iteration_task_id": f"iter-{ctx['round']}", "candidates": cands,
                "candidates_evaluated": len(cands), "trajectory_summary": {}, "parent_meta": {}}

    with pytest.raises(evolution_service.EvolutionInterruptedError) as exc:
        await evolution_service.run_evolution_loop(
            params=_params(rounds=3, candidates_per_round=2), initial_state=_initial_state(), run_round=run_round,
        )

    partial = exc.value.partial
    assert exc.value.cause is not None and str(exc.value.cause) == "worker 炸了"
    assert partial["rounds_completed"] == 1 and partial["stop_reason"] == "error"
    rows = evolution_service.read_lineage(partial["lineage_path"])
    done = [r for r in rows if r["round"] == 1]
    assert len(done) == 2 and all(r["stop_reason"] is None for r in done)  # 已完成轮次一条不丢
    assert rows[-1]["round"] == 2 and rows[-1]["stop_reason"] == "error"
    assert rows[-1]["error"].endswith("worker 炸了")
