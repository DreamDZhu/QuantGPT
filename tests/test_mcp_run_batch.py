"""T29：MCP `run_batch`（计划 v1 §4）——批量研究走 MCP 这一个集成面。

锁的行为：
- 预检（parse_expression local 模式 + 日期/池/参数）：非法项只标 invalid，**不提交**；
- 一条合法 + 一条非法：合法的照常完成，批不中断；
- 瞬态错误（worker_crash/memory/timeout）按 retry_transient 重试；validation/data 不重试；
- ledger 断点：已完成的条目不重跑、也不重复写；
- max_items 超限整批拒绝（validation），一条都不提交；
- 每条记录字段齐全（index/expression/status/task_id/ic/ls_sharpe/score/grade/error/error_code/retryable）；
- 全局覆盖参数与逐条参数（逐条优先）。

这些用例全部走桩（monkeypatch `_execute_backtest_core`），真实 3 条烟雾见交付说明。
"""

import json

import pytest

from quantgpt import mcp_server
from quantgpt.task_executor import WorkerCrashError

ITEM_FIELDS = {
    "index", "expression", "status", "task_id", "ic", "ls_sharpe", "score", "grade",
    "error", "error_code", "retryable", "attempts",
}


def _core_result(expression: str) -> dict:
    return {
        "expression": expression,
        "backtest": {"wq_brain": {}},
        "backtest_summary": {
            "long_short_sharpe": 1.23,
            "long_short_annual": 0.11,
            "top_group_sharpe": 0.9,
            "monotonicity_score": 0.8,
            "spread": 0.04,
            "group_returns": {1: 0.05, 2: 0.03},
            "ic_mean": 0.031,
            "rank_ic_mean": 0.033,
            "ic_ir": 0.42,
            "ic_win_rate": 0.61,
            "turnover": 0.12,
        },
        "metrics": {
            "total_return": 0.2, "cagr": 0.15, "sharpe": 1.1, "sortino": 1.4,
            "volatility": 0.2, "max_drawdown": -0.18, "win_rate": 0.55,
            "profit_factor": 1.3, "benchmark_total_return": 0.05, "benchmark_cagr": 0.02,
        },
        "report_path": None,
        "report_status": "skipped",
        "anti_overfit": None,
        "params": {
            "expression": expression, "universe": "hs300", "start_date": "2023-01-01",
            "end_date": "2023-06-30", "n_groups": 5, "holding_period": 5,
            "benchmark": "hs300", "benchmark_source": "paired",
            "neutralize_industry": True, "neutralize_cap": True, "stock_count": 300,
        },
    }


def _install_core(monkeypatch, calls: list, *, fail_first_n: int = 0, exc_factory=None):
    """把单条回测核心换成桩，并记录每次调用（用于断言“提交了几次 / 重试了几次”）。"""
    state = {"n": 0}

    async def fake_core(expression: str, **kwargs):
        state["n"] += 1
        calls.append({"expression": expression, **kwargs})
        if state["n"] <= fail_first_n and exc_factory is not None:
            raise exc_factory()
        return _core_result(expression)

    monkeypatch.setattr(mcp_server, "_execute_backtest_core", fake_core)
    return state


def _plan(*expressions) -> str:
    return json.dumps(list(expressions))


def _items_by_status(out: dict, status: str) -> list[dict]:
    return [i for i in out["items"] if i["status"] == status]


# ---------------------------------------------------------------------------
# 预检
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_expressions_are_preflighted_and_never_submitted(monkeypatch):
    calls: list = []
    _install_core(monkeypatch, calls)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(nope)", "ts_ret(close,5)")))

    assert out["total"] == 2
    assert out["invalid"] == 2
    assert out["completed"] == 0 and out["failed"] == 0
    assert out["ok"] is False
    assert calls == []  # 预检失败的一条都没有提交
    for item in out["items"]:
        assert item["status"] == "invalid"
        assert item["error_code"] == "validation"
        assert item["retryable"] is False
        assert item["task_id"] is None
        assert ITEM_FIELDS <= set(item)


@pytest.mark.asyncio
async def test_one_valid_one_invalid_batch_continues_and_reports_both(monkeypatch):
    calls: list = []
    _install_core(monkeypatch, calls)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)", "rank(nope)", "rank(open)")))

    assert out["total"] == 3
    assert out["completed"] == 2 and out["invalid"] == 1 and out["failed"] == 0
    assert out["ok"] is False
    assert [c["expression"] for c in calls] == ["rank(close)", "rank(open)"]
    assert [i["index"] for i in out["items"]] == [0, 1, 2]
    # 批次层面的错误码取出现最多的那个码（全是预检失败 ⇒ validation）
    assert out["error_code"] == "validation" and out["retryable"] is False
    assert out["stage"] == "run_batch" and out["failure_codes"] == {"validation": 1}
    assert _items_by_status(out, "invalid")[0]["expression"] == "rank(nope)"
    for item in _items_by_status(out, "completed"):
        assert ITEM_FIELDS <= set(item)
        assert item["task_id"]
        assert item["ic"] == 0.031
        assert item["ls_sharpe"] == 1.23
        assert item["score"] is not None and item["grade"] in {"A", "B", "C", "D"}
        assert item["error"] is None and item["error_code"] is None and item["retryable"] is False


@pytest.mark.asyncio
async def test_bad_date_range_is_rejected_at_preflight(monkeypatch):
    calls: list = []
    _install_core(monkeypatch, calls)

    out = json.loads(
        await mcp_server.run_batch(
            plan_json=_plan("rank(close)"),
            start_date="2023-06-30",
            end_date="2023-01-01",
        )
    )
    assert out["invalid"] == 1 and calls == []
    item = out["items"][0]
    assert item["status"] == "invalid" and item["error_code"] == "validation"
    assert "2023-01-01" in item["error"] or "start" in item["error"].lower() or "日期" in item["error"]


@pytest.mark.asyncio
async def test_out_of_range_groups_and_holding_period_are_validation(monkeypatch):
    calls: list = []
    _install_core(monkeypatch, calls)
    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), n_groups=99, holding_period=0))
    assert out["invalid"] == 1 and calls == []
    assert out["items"][0]["error_code"] == "validation"


# ---------------------------------------------------------------------------
# 重试语义
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transient_worker_crash_is_retried_then_recorded_as_failed(monkeypatch):
    calls: list = []
    _install_core(
        monkeypatch,
        calls,
        fail_first_n=99,
        exc_factory=lambda: WorkerCrashError("worker 崩溃", available_mem_mb=201.0),
    )

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), retry_transient=1))

    assert len(calls) == 2  # 1 次原始 + 1 次重试
    item = out["items"][0]
    assert item["status"] == "failed"
    assert item["attempts"] == 2
    assert item["error_code"] == "worker_crash"
    assert item["retryable"] is True
    assert out["completed"] == 0 and out["failed"] == 1 and out["ok"] is False


@pytest.mark.asyncio
async def test_transient_retry_can_recover_the_item(monkeypatch):
    calls: list = []
    _install_core(
        monkeypatch,
        calls,
        fail_first_n=1,
        exc_factory=lambda: WorkerCrashError("worker 崩溃", available_mem_mb=201.0),
    )

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), retry_transient=2))

    assert len(calls) == 2
    assert out["completed"] == 1 and out["failed"] == 0 and out["ok"] is True
    assert out["items"][0]["status"] == "completed" and out["items"][0]["attempts"] == 2


@pytest.mark.asyncio
async def test_validation_failure_is_never_retried(monkeypatch):
    calls: list = []
    _install_core(monkeypatch, calls, fail_first_n=99, exc_factory=lambda: ValueError("分组回测数据不足"))

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), retry_transient=3))

    assert len(calls) == 1
    item = out["items"][0]
    assert item["status"] == "failed" and item["attempts"] == 1
    assert item["error_code"] == "validation" and item["retryable"] is False


@pytest.mark.asyncio
async def test_data_unavailable_is_never_retried(monkeypatch):
    from quantgpt.pit_fundamentals import FundamentalDataUnavailable

    calls: list = []
    _install_core(
        monkeypatch, calls, fail_first_n=99,
        exc_factory=lambda: FundamentalDataUnavailable("基本面字段不可用：roe"),
    )

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(roe)"), retry_transient=2))
    assert len(calls) == 1
    assert out["items"][0]["error_code"] == "data_unavailable"
    assert out["items"][0]["retryable"] is False


@pytest.mark.asyncio
async def test_retry_transient_zero_disables_retries(monkeypatch):
    calls: list = []
    _install_core(
        monkeypatch, calls, fail_first_n=99,
        exc_factory=lambda: WorkerCrashError("worker 崩溃", available_mem_mb=201.0),
    )
    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), retry_transient=0))
    assert len(calls) == 1 and out["items"][0]["attempts"] == 1


@pytest.mark.asyncio
async def test_failed_item_does_not_stop_the_batch(monkeypatch):
    calls: list = []

    async def fake_core(expression: str, **kwargs):
        calls.append(expression)
        if expression == "rank(pe)":
            raise WorkerCrashError("worker 崩溃", available_mem_mb=180.0)
        return _core_result(expression)

    monkeypatch.setattr(mcp_server, "_execute_backtest_core", fake_core)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(pe)", "rank(close)"), retry_transient=0))
    assert calls == ["rank(pe)", "rank(close)"]
    assert out["failed"] == 1 and out["completed"] == 1 and out["ok"] is False
    assert out["failure_codes"] == {"worker_crash": 1}


# ---------------------------------------------------------------------------
# plan 解析 / max_items
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_accepts_strings_and_objects_with_per_item_overrides(monkeypatch):
    calls: list = []
    _install_core(monkeypatch, calls)

    plan = json.dumps([
        "rank(close)",
        {"expression": "rank(open)", "universe": "small_scale", "n_groups": 3, "holding_period": 10},
    ])
    out = json.loads(await mcp_server.run_batch(
        plan_json=plan, universe="hs300", start_date="2023-01-01", end_date="2023-06-30",
        n_groups=5, holding_period=5, include_report=True,
    ))
    assert out["completed"] == 2 and out["ok"] is True
    first, second = calls
    assert first["universe"] == "hs300" and first["n_groups"] == 5 and first["holding_period"] == 5
    # 逐条参数优先于全局参数
    assert second["universe"] == "small_scale" and second["n_groups"] == 3 and second["holding_period"] == 10
    assert all(c["include_report"] is True for c in calls)


@pytest.mark.asyncio
async def test_max_items_over_limit_rejects_the_whole_batch(monkeypatch):
    calls: list = []
    _install_core(monkeypatch, calls)

    out = json.loads(await mcp_server.run_batch(
        plan_json=_plan("rank(close)", "rank(open)", "rank(high)"), max_items=2))

    assert out["ok"] is False
    assert out["total"] == 0 and out["items"] == []
    assert out["error_code"] == "validation" and out["retryable"] is False
    assert out["stage"] == "normalize_plan"
    assert "max_items" in out["error"]
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_plan", ["not json at all", "{}", '{"expression": "rank(close)"}', "[]", '"rank(close)"', "42"])
async def test_malformed_plan_is_validation_error(monkeypatch, bad_plan):
    calls: list = []
    _install_core(monkeypatch, calls)
    out = json.loads(await mcp_server.run_batch(plan_json=bad_plan))
    assert out["ok"] is False and out["items"] == [] and out["total"] == 0
    assert out["error_code"] == "validation"
    assert out["stage"] == "normalize_plan"
    assert calls == []


def test_normalize_batch_plan_accepts_wrapped_arrays_and_fills_defaults():
    entries = mcp_server.normalize_batch_plan(
        json.dumps({"items": ["rank(close)", {"expression": "rank(open)", "start_date": "2024-01-01"}]})
    )
    assert [e["expression"] for e in entries] == ["rank(close)", "rank(open)"]
    assert entries[0]["universe"] == mcp_server.BATCH_DEFAULTS["universe"]
    assert entries[0]["start_date"] == mcp_server.BATCH_DEFAULTS["start_date"]
    assert entries[1]["start_date"] == "2024-01-01"
    # T38：全局缺省终点是“本地最新数据日”，不是写死的 BATCH_DEFAULTS 字面值
    assert entries[1]["end_date"] == mcp_server.default_end_date()
    assert all("key" in e for e in entries)


def test_normalize_batch_plan_rejects_bad_shapes():
    for bad in ("[]", "{}", '{"nope": []}', '"rank(close)"'):
        with pytest.raises(ValueError):
            mcp_server.normalize_batch_plan(bad)


# ---------------------------------------------------------------------------
# ledger 断点与 summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ledger_resume_skips_completed_items_without_duplicates(monkeypatch, tmp_path):
    calls: list = []
    _install_core(monkeypatch, calls)

    plan = _plan("rank(close)", "rank(open)")
    entries = mcp_server.normalize_batch_plan(plan)
    done_key = entries[0]["key"]

    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps({"key": done_key, "index": 0, "expression": "rank(close)", "status": "completed",
                    "task_id": "alreadythere", "ic": 0.03}) + "\n",
        encoding="utf-8",
    )

    out = json.loads(await mcp_server.run_batch(plan_json=plan, ledger_path=str(ledger)))

    assert [c["expression"] for c in calls] == ["rank(open)"]  # 已完成的不重跑
    assert out["completed"] == 2 and out["resumed"] == 1 and out["ok"] is True
    assert out["items"][0]["status"] == "skipped_existing"
    assert out["items"][0]["task_id"] == "alreadythere"

    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len([r for r in rows if r["key"] == done_key]) == 1  # 不重复写
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_failed_item_is_written_to_ledger_and_can_be_retried_next_run(monkeypatch, tmp_path):
    ledger = tmp_path / "ledger.jsonl"

    async def always_crash(expression: str, **kwargs):
        raise WorkerCrashError("worker 崩溃", available_mem_mb=175.0)

    monkeypatch.setattr(mcp_server, "_execute_backtest_core", always_crash)
    out1 = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), ledger_path=str(ledger), retry_transient=0))
    assert out1["failed"] == 1

    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["status"] == "failed"

    # 第二轮：failed 不算已完成，会重跑
    calls: list = []
    _install_core(monkeypatch, calls)
    out2 = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), ledger_path=str(ledger)))
    assert len(calls) == 1 and out2["completed"] == 1
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2 and rows[-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_summary_csv_is_written_with_metrics_and_errors(monkeypatch, tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    summary = tmp_path / "summary.csv"

    async def boom(expression: str, **kwargs):
        if expression == "rank(pe)":
            raise WorkerCrashError("worker 崩溃", available_mem_mb=150.0)
        return _core_result(expression)

    monkeypatch.setattr(mcp_server, "_execute_backtest_core", boom)

    out = json.loads(await mcp_server.run_batch(
        plan_json=_plan("rank(pe)", "rank(close)", "rank(nope)"),
        ledger_path=str(ledger), summary_path=str(summary), retry_transient=0))

    assert out["completed"] == 1 and out["failed"] == 1 and out["invalid"] == 1
    assert out["ledger_path"] == str(ledger) and out["summary_path"] == str(summary)

    lines = summary.read_text(encoding="utf-8").splitlines()
    header = lines[0].split(",")
    assert {"index", "expression", "status", "task_id", "ic", "ls_sharpe", "score", "grade",
            "error_code", "retryable", "attempts"} <= set(header)
    assert len(lines) == 4
    assert "worker_crash" in "\n".join(lines)


@pytest.mark.asyncio
async def test_batch_without_paths_does_not_emit_path_fields(monkeypatch):
    calls: list = []
    _install_core(monkeypatch, calls)
    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)")))
    assert "ledger_path" not in out and "summary_path" not in out
    assert out["ok"] is True
