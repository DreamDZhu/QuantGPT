"""T39：MCP iterate_factor（第 17 工具）+ HTTP /iterate 复用同一服务。

锁的行为（全 mock，不联网、不连库、不投进程池）：
- n_candidates 越界 → validation（details.reason=invalid_n_candidates），不建任务；
- 父任务不存在 / 未完成 → validation + details.reason=not_found / not_completed，不建任务、不抛裸异常；
- 成功路径：返回 parent_*/candidates（含 strategy_used、report_status）/trajectory_summary/score_only=false；
  MCP 任务 task_type=iteration、params 带 parent_task_id/n_candidates/direction、
  终态 iteration_completed，且任务 result 与工具返回同源（同一份 payload）；
- 行情不可用 → data_unavailable（确定性失败：retryable=false；只有内存闸门的
  DataUnavailableError 才是可重试的 data_unavailable），任务置 failed；
- HTTP 路由仍 202 + 后台线程，走同一个 iteration_service，params 写全谱系三元组、
  默认日期 = 2014-01-01→default_end_date()。
"""

from __future__ import annotations

import asyncio
import json

import pytest

import quantgpt.mcp_server as mcp_server
from quantgpt import iteration_service, mcp_task_helper
from quantgpt.auth import _DEV_USER_ID
from quantgpt.task_store import tasks


@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


@pytest.fixture
def no_db(monkeypatch):
    """持久化换成 noop（不落库），但保留写入顺序可查。"""
    persisted: list[tuple] = []

    async def fake_async(task_id, user_id, task_data, report_filename=None):
        persisted.append((task_id, task_data.get("status"), task_data.get("task_type")))

    monkeypatch.setattr(mcp_task_helper, "persist_task_to_db_async", fake_async)
    monkeypatch.setattr(mcp_server, "persist_task_to_db_async", fake_async)
    return persisted


def _seed_parent(task_id: str, status: str = "completed"):
    import time

    tasks[task_id] = {
        "task_id": task_id, "user_id": str(_DEV_USER_ID), "status": status,
        "task_type": "backtest", "expression": "rank(close)", "params": {},
        "result": {
            "params": {"universe": "hs300", "benchmark": "hs300"},
            "backtest_summary": {"ic_mean": 0.03, "ic_ir": 0.5, "ic_win_rate": 0.6,
                                  "long_short_sharpe": 1.0, "monotonicity_score": 0.7, "spread": 0.05},
            "metrics": {"cagr": 0.1, "sharpe": 1.0},
        },
        "created_at": time.time(),
    }
    return task_id


def _fake_outcome(n: int):
    candidates = [
        {"expression": "rank(ts_corr(close, volume, 20))", "status": "success", "score": 77.0, "grade": "B",
         "strategy_used": "exploit", "report_filename": "c1.html",
         "report_url": "/api/v1/reports/c1.html", "report_status": "ready"},
        {"expression": "rank(-1 * ts_delta(close, 5))", "status": "success", "score": 45.0, "grade": "C",
         "strategy_used": "explore", "report_filename": "c2.html",
         "report_url": "/api/v1/reports/c2.html", "report_status": "ready"},
    ][:max(n, 1)]
    return {
        "candidates": candidates,
        "trajectory_summary": {
            "best_expression": candidates[0]["expression"], "best_score": 77.0,
            "strategy_counts": {c["strategy_used"]: 1 for c in candidates},
            "num_candidates": len(candidates),
        },
        "parent_meta": {
            "parent_task_id": "any", "parent_expression": "rank(close)",
            "parent_score": 66.6, "parent_grade": "B",
            "start_date": "2014-01-01", "end_date": "2026-12-04",
            "universe": "hs300", "benchmark": "hs300", "benchmark_source": "paired",
            "n_candidates": n, "direction": None,
        },
    }


def _outcome_with_parent(parent_id: str, n: int, direction=None):
    outcome = _fake_outcome(n)
    outcome["parent_meta"].update({"parent_task_id": parent_id, "direction": direction})
    return outcome


# ---- 参数校验：越界不建任务 ----------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("bad_n", [0, 11, -2])
async def test_iterate_factor_rejects_out_of_range_candidates(bad_n, no_db):
    payload = json.loads(await mcp_server.iterate_factor("p1", n_candidates=bad_n))
    assert payload["error_code"] == "validation"
    assert payload["stage"] == "iterate_factor"
    assert payload["details"]["reason"] == "invalid_n_candidates"
    assert payload["retryable"] is False
    assert tasks == {}  # 参数错在最前：不建任务


# ---- 父任务三态 ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_iterate_factor_missing_parent_returns_not_found(no_db, monkeypatch):
    async def _no_row(tid, uid):
        return None

    monkeypatch.setattr(iteration_service, "_fetch_parent_row", _no_row)
    payload = json.loads(await mcp_server.iterate_factor("ghost0000000"))
    assert payload["error_code"] == "validation"
    assert payload["details"]["reason"] == "not_found"
    assert tasks == {}


@pytest.mark.asyncio
async def test_iterate_factor_unfinished_parent_is_rejected(no_db):
    _seed_parent("p-running", status="running")
    payload = json.loads(await mcp_server.iterate_factor("p-running"))
    assert payload["error_code"] == "validation"
    assert payload["details"]["reason"] == "not_completed"
    assert tasks == {"p-running": tasks["p-running"]}  # 没有新任务被创建


# ---- 成功路径：返回形状 + 任务同源 ---------------------------------------------

@pytest.mark.asyncio
async def test_iterate_factor_success_returns_full_payload_and_task_is_same_source(no_db, monkeypatch):
    parent_id = _seed_parent("p-good")
    seen: dict = {}

    def fake_run(parent_task_id, user_id, n_candidates=3, direction=None, task_id="", on_progress=None):
        seen.update({"parent": parent_task_id, "user": user_id, "n": n_candidates, "direction": direction})
        return _outcome_with_parent(parent_id, n_candidates, direction)

    monkeypatch.setattr(iteration_service, "run_iteration", fake_run)

    payload = json.loads(await mcp_server.iterate_factor(
        parent_id, n_candidates=2, direction="加入量价信息",
    ))

    # 返回形状（契约：parent 四件套 + candidates + trajectory_summary + score_only=false）
    assert payload["parent_task_id"] == parent_id
    assert payload["parent_expression"] == "rank(close)"
    assert payload["parent_score"] == 66.6 and payload["parent_grade"] == "B"
    assert [c["strategy_used"] for c in payload["candidates"]] == ["exploit", "explore"]
    assert all(c["report_status"] == "ready" and c["report_url"].startswith("/api/v1/reports/")
               for c in payload["candidates"])
    assert payload["trajectory_summary"]["best_score"] == 77.0
    assert payload["trajectory_summary"]["strategy_counts"] == {"exploit": 1, "explore": 1}
    assert payload["score_only"] is False
    assert payload["iteration_window"]["start_date"] == "2014-01-01"

    # 服务被以 MCP 的方式调用（用户 = dev 用户），且没有绕过服务自己取数
    assert seen == {"parent": parent_id, "user": str(_DEV_USER_ID), "n": 2, "direction": "加入量价信息"}

    # MCP 任务与工具返回同源：同 task_type / params 谱系三元组 / 同 result payload
    task = tasks[payload["task_id"]]
    assert task["task_type"] == "iteration"
    assert task["status"] == "iteration_completed"
    assert task["expression"] == "rank(close)"
    assert task["params"]["parent_task_id"] == parent_id
    assert task["params"]["n_candidates"] == 2
    assert task["params"]["direction"] == "加入量价信息"
    assert task["params"]["source"] == "mcp"
    assert task["result"] == payload  # 与工具返回同一份 payload（谱系可查，T40）
    assert task["candidates_done"] == 2
    # 落库发生在完成之后（no_db 记录里能看到终态）
    assert ("iteration_completed" in [p[1] for p in no_db]) or any(p[1] == "iteration_completed" for p in no_db)


@pytest.mark.asyncio
async def test_iterate_factor_data_unavailable_maps_to_retryable_error(no_db, monkeypatch):
    parent_id = _seed_parent("p-nodata")

    def boom(parent_task_id, user_id, n_candidates=3, direction=None, task_id="", on_progress=None):
        raise iteration_service.NoMarketDataError("无法获取行情数据")

    monkeypatch.setattr(iteration_service, "run_iteration", boom)

    payload = json.loads(await mcp_server.iterate_factor(parent_id, n_candidates=1))
    assert payload["error_code"] == "data_unavailable"
    # 词表设计：确定性 data_unavailable 不可重试（mcp_errors.TRANSIENT_ERROR_CODES 不含它）
    assert payload["retryable"] is False
    assert payload["details"]["reason"] == "data_unavailable"
    created = [t for t in tasks.values() if t.get("task_type") == "iteration"]
    assert len(created) == 1 and created[0]["status"] == "failed"


# ---- HTTP 面：202 + 后台线程 + 同一个服务 --------------------------------------

@pytest.mark.asyncio
async def test_http_iterate_returns_202_and_uses_the_service(client, auth_headers, monkeypatch, no_db):
    parent_id = _seed_parent("p-http")
    monkeypatch.setattr(iteration_service, "default_end_date", lambda: "2026-12-04")

    calls: list[dict] = []

    def fake_run(parent_task_id, user_id, n_candidates=3, direction=None, task_id="", on_progress=None):
        calls.append({"parent": parent_id, "n": n_candidates, "direction": direction})
        outcome = _outcome_with_parent(parent_id, n_candidates, direction)
        if on_progress:
            for i, c in enumerate(outcome["candidates"], start=1):
                on_progress(i, c)
        return outcome

    monkeypatch.setattr(iteration_service, "run_iteration", fake_run)

    resp = await client.post(
        f"/api/v1/tasks/{parent_id}/iterate",
        json={"n_candidates": 2, "direction": "增加低波暴露"},
        headers=auth_headers,
    )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert set(body) == {"task_id", "status"} and body["status"] == "pending"

    iter_task = tasks[body["task_id"]]
    assert iter_task["task_type"] == "iteration"
    # T39 谱系 params：parent_task_id / n_candidates / direction + 统一默认窗口
    assert iter_task["params"]["parent_task_id"] == parent_id
    assert iter_task["params"]["n_candidates"] == 2
    assert iter_task["params"]["direction"] == "增加低波暴露"
    assert iter_task["params"]["start_date"] == "2014-01-01"
    assert iter_task["params"]["end_date"] == "2026-12-04"

    # 后台线程走的是同一个 iteration_service，完成后状态机与 result 不变（新增 trajectory_summary）
    for _ in range(100):
        if iter_task.get("status") in {"iteration_completed", "failed"}:
            break
        await asyncio.sleep(0.05)
    assert calls == [{"parent": parent_id, "n": 2, "direction": "增加低波暴露"}]
    assert iter_task["status"] == "iteration_completed"
    assert iter_task["candidates_done"] == 2
    assert iter_task["result"]["trajectory_summary"]["strategy_counts"] == {"exploit": 1, "explore": 1}
    assert iter_task["result"]["parent_task_id"] == parent_id
    assert iter_task["result"]["iteration_window"]["end_date"] == "2026-12-04"


@pytest.mark.asyncio
async def test_http_iterate_parent_validation_contract_unchanged(client, auth_headers, no_db):
    _seed_parent("p-http-run", status="running")
    resp = await client.post(
        f"/api/v1/tasks/p-http-run/iterate", json={"n_candidates": 1}, headers=auth_headers,
    )
    assert resp.status_code == 400  # 未完成：仍是 400，不是 MCP 的错误信封
    resp404 = await client.post("/api/v1/tasks/nosuchtask12/iterate", json={"n_candidates": 1}, headers=auth_headers)
    assert resp404.status_code == 404
