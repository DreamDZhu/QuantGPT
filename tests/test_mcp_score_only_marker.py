"""T36：score_factor 的「仅评分」标记与完整指标返回（只加字段，不改评分口径、不生成报告）。

锁的行为：
- score_factor 在旧字段（score / grade / component_scores / key_metrics / interpretation /
  report_rendered / params）之外新增 `backtest_summary`、`metrics`、`report_status="skipped"`、
  `score_only=true`、`report_note`；评分数值口径不变；
- 这条路径不渲染报告：没有 report_url / report_path，也不起渲染线程（初筛就该便宜）；
- 工具返回值与任务 result 是同一个 dict，所以两边的标记必须一致：
  score_factor → `score_only=true`；run_backtest / run_batch → `score_only=false`；
  界面徽标只认真正的 true，旧任务（没有这个字段）不打徽标；
- 私有 `_report_inputs` 不进结果、不落库；
- 工作流约束写在 docs/FACTOR_MINING.md 的「工具选择」与 docs/MCP_GUIDE.md 的 score_factor 字段表 +
  报告三态里，且引用的提示文案与代码里的那条常量逐字相同（文档与实现只允许一处定义）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import pytest

import quantgpt.mcp_server as mcp_server
from quantgpt import mcp_task_helper
from quantgpt.task_store import tasks

ROOT = Path(__file__).resolve().parents[1]

# 旧客户端依赖的字段（T29 起就在返回里），一个都不能少
LEGACY_SCORE_FIELDS = {
    "score", "grade", "component_scores", "key_metrics",
    "interpretation", "report_rendered", "params",
}
NEW_SCORE_FIELDS = {"backtest_summary", "metrics", "report_status", "score_only", "report_note"}


def _returns(periods: int = 60) -> pd.Series:
    index = pd.bdate_range("2024-01-01", periods=periods)
    return pd.Series([0.001 * (i % 5 - 2) for i in range(periods)], index=index)


def _core_result(expression: str, *, report_path: str | None = None) -> dict:
    """与 test_mcp_run_batch / test_mcp_rating_and_async_report 同一形状的 core（含私有 `_report_inputs`）。"""
    ls = _returns()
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
        "report_path": report_path,
        "report_status": "ready" if report_path else "skipped",
        "anti_overfit": None,
        "_report_inputs": {
            "ls_returns": ls,
            "benchmark_returns": _returns(),
            "ls_series": ls,
            "benchmark_nav": None,
        },
        "params": {
            "expression": expression, "universe": "hs300", "start_date": "2023-01-01",
            "end_date": "2023-06-30", "n_groups": 5, "holding_period": 5,
            "benchmark": "hs300", "benchmark_source": "paired",
            "neutralize_industry": True, "neutralize_cap": True, "stock_count": 300,
        },
    }


@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


@pytest.fixture
def render_calls(monkeypatch, tmp_path):
    """任何渲染入口都记下来：score_factor 必须一次都不调，run_batch 默认会调（后台）。"""
    box: dict = {"calls": []}

    def _render(ls_returns, **kwargs):
        path = tmp_path / f"backtest_report_20240101_00000{len(box['calls']) + 1}.html"
        path.write_text("<html><body>fake report</body></html>", encoding="utf-8")
        box["calls"].append(path)
        return str(path)

    def _generate(ls_returns, **kwargs):
        produced = _render(ls_returns, **kwargs)
        return {"report_path": produced, "metrics": _core_result("x")["metrics"]}

    monkeypatch.setattr(mcp_server, "render_report_html", _render)
    monkeypatch.setattr(mcp_server, "generate_report", _generate)
    monkeypatch.setattr(mcp_server, "_mcp_report_dir", lambda _user_id: tmp_path)
    box["dir"] = tmp_path
    return box


@pytest.fixture
def core_stub(monkeypatch, render_calls):
    """桩掉单条回测核心（保留私有字段）。`state["report_path"]` 让用例决定这条核心是否产出了文件。"""
    calls: list[dict] = []
    state: dict = {"report_path": None}

    async def fake_core(expression: str, **kwargs):
        calls.append({"expression": expression, **kwargs})
        return _core_result(expression, report_path=state["report_path"])

    monkeypatch.setattr(mcp_server, "_execute_backtest_core", fake_core)
    return {"calls": calls, "state": state}


@pytest.fixture
def persist_calls(monkeypatch):
    """记录落库时的 result 键，用来断言「落库的标记与返回一致、私有字段没漏进去」。"""
    records: list[dict] = []

    async def fake_async(task_id, user_id, task_data, report_filename=None):
        _record(records, "async", task_id, user_id, task_data, report_filename)

    def fake_sync(task_id, user_id, task_data, report_filename=None):
        _record(records, "sync", task_id, user_id, task_data, report_filename)

    monkeypatch.setattr(mcp_server, "persist_task_to_db", fake_sync)
    monkeypatch.setattr(mcp_server, "persist_task_to_db_async", fake_async)
    monkeypatch.setattr(mcp_task_helper, "persist_task_to_db_async", fake_async)
    return records


def _record(records, via, task_id, user_id, task_data, report_filename):
    result = task_data.get("result") or {}
    records.append({
        "via": via, "task_id": task_id, "user_id": user_id,
        "status": task_data.get("status"), "task_type": task_data.get("task_type"),
        "result_keys": sorted(result), "score_only": result.get("score_only"),
        "report_status": result.get("report_status"), "report_url": result.get("report_url"),
        "report_filename": report_filename,
    })


def _task_result(task_id: str) -> dict:
    return (tasks.get(task_id) or {}).get("result") or {}


def _plan(*expressions) -> str:
    return json.dumps(list(expressions))


def _normalized(value):
    """比较两处结果时把字典键统一成字符串：内存任务保留 `group_returns` 的整数键，
    工具返回值经 JSON 往返后是字符串键 —— 值本身必须逐值相等。"""
    if isinstance(value, dict):
        return {str(k): _normalized(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalized(v) for v in value]
    return value


def _walk_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str):
                yield key
            yield from _walk_keys(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _walk_keys(child)


# ---------------------------------------------------------------------------
# 1) score_factor：旧字段一个不少，新字段一个不多（除了这五个）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_score_factor_adds_summary_metrics_and_score_only_without_dropping_old_fields(core_stub):
    out = json.loads(await mcp_server.score_factor("rank(close)"))

    assert LEGACY_SCORE_FIELDS <= set(out), "旧字段不能被删（老 Agent 只读这些）"
    assert NEW_SCORE_FIELDS <= set(out), "T36 新增字段必须齐"
    # 报告三态之外没有第四种可能：这条路径恒 skipped，且不生成任何 URL
    assert out["report_status"] == "skipped"
    assert out["report_rendered"] is False
    assert "report_url" not in out and "report_path" not in out
    # score_only 必须是布尔 true（界面判据是 === true，字符串会被漏掉）
    assert out["score_only"] is True
    assert out["report_note"] == mcp_server.SCORE_FACTOR_REPORT_NOTE
    assert "完整报告" in out["report_note"] and "async_report=true" in out["report_note"]


@pytest.mark.asyncio
async def test_score_factor_returns_the_same_backtest_summary_and_metrics_as_run_backtest(core_stub):
    core = _core_result("rank(close)")
    out = json.loads(await mcp_server.score_factor("rank(close)"))

    assert _normalized(out["backtest_summary"]) == _normalized(core["backtest_summary"])
    assert _normalized(out["metrics"]) == _normalized(core["metrics"])
    # key_metrics 仍是摘要视图，数值必须来自同一份 summary/metrics（不是第二套口径）
    assert out["key_metrics"]["ic_mean"] == core["backtest_summary"]["ic_mean"]
    assert out["key_metrics"]["ic_ir"] == core["backtest_summary"]["ic_ir"]
    assert out["key_metrics"]["sharpe"] == core["metrics"]["sharpe"]
    assert out["key_metrics"]["max_drawdown"] == core["metrics"]["max_drawdown"]
    # 评级照旧落进 interpretation.rating（研究总览读的就是这个字段）
    assert out["interpretation"]["rating"] == out["grade"]
    assert out["interpretation"]["rating"] in {"A", "B", "C", "D"}
    # 结果必须可 JSON 化：私有 pandas 字段漏进来时这行就会炸
    json.dumps(out, ensure_ascii=False, default=str)
    assert "_report_inputs" not in json.dumps(out, ensure_ascii=False, default=str)


@pytest.mark.asyncio
async def test_score_factor_renders_nothing_even_though_metrics_are_complete(core_stub, render_calls):
    await mcp_server.score_factor("rank(close)")
    assert render_calls["calls"] == [], "score_factor 不能起同步或异步渲染"
    # 调用核心的参数形状：include_report 必须是 False（这条路径唯一与 run_backtest 的差别）
    assert core_stub["calls"][0]["include_report"] is False


# ---------------------------------------------------------------------------
# 2) 任务 result 与工具返回值同源：score_only 标记两边一致
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_score_factor_task_result_and_db_payload_carry_score_only(core_stub, persist_calls):
    out = json.loads(await mcp_server.score_factor("rank(close)"))

    task_id = next((r["task_id"] for r in persist_calls if r["task_type"] == "score"), None)
    assert task_id, "score_factor 也必须建任务并落库"
    task_result = _task_result(task_id)

    assert task_result["score_only"] is True
    assert task_result["report_status"] == "skipped"
    assert task_result["report_note"] == out["report_note"]
    assert _normalized(task_result["backtest_summary"]) == _normalized(out["backtest_summary"])
    assert _normalized(task_result["metrics"]) == _normalized(out["metrics"])
    assert task_result["interpretation"]["rating"] == out["grade"]
    assert tasks[task_id]["status"] == "completed", "只有评分不是失败，任务必须 completed"

    persisted = [r for r in persist_calls if r["task_id"] == task_id]
    final = persisted[-1]
    assert final["score_only"] is True and final["report_status"] == "skipped"
    assert final["report_url"] is None
    assert "_report_inputs" not in final["result_keys"]
    leaked = [key for key in _walk_keys(task_result) if key.startswith("_")]
    assert leaked == [], leaked


@pytest.mark.asyncio
async def test_run_backtest_and_run_batch_task_results_are_not_score_only(core_stub, persist_calls, render_calls):
    core_stub["state"]["report_path"] = "reports/00000000-0000-0000-0000-000000000099/backtest_report_20240101_000001.html"
    backtest_out = json.loads(await mcp_server.run_backtest("rank(close)"))
    assert backtest_out["score_only"] is False
    assert backtest_out["report_status"] == "ready" and backtest_out["report_url"]

    core_stub["state"]["report_path"] = None  # 批跑走默认异步渲染：核心本身不该已经产出文件
    batch_out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(open)")))
    assert batch_out["items"][0]["report_status"] == "generating"  # 默认异步报告，不是 skipped

    with_result = [r for r in persist_calls if r["task_type"] == "backtest" and r["result_keys"]]
    assert with_result, "两条路径都要把结果落库"
    for record in with_result:
        assert record["score_only"] is False, "带报告的路径不能被打成仅评分"
        assert record["report_status"] in {"generating", "ready", "failed"}
    assert "score_only" in json.dumps(backtest_out, ensure_ascii=False)


@pytest.mark.asyncio
async def test_batch_async_report_false_is_skipped_but_still_not_score_only(core_stub, persist_calls, render_calls):
    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(high)"), async_report=False))
    item = out["items"][0]

    assert item["report_status"] == "skipped" and item["report_url"] is None
    task_result = _task_result(item["task_id"])
    assert task_result["score_only"] is False
    assert render_calls["calls"] == []
    # 「没有报告」有两种原因，界面只能把 score_factor 那种标成仅评分
    assert task_result["interpretation"]["rating"] == item["grade"]


def test_score_only_marker_direction_is_hard_wired_in_the_server():
    """标记方向只允许这一种写法：score_factor true，带报告的两条 false。"""
    src = (ROOT / "quantgpt" / "mcp_server.py").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert src.count('"score_only": True') == 1, "只有 score_factor 能写 true"
    assert src.count('"score_only": False') >= 2, "run_backtest 与 run_batch 都要显式写 false"
    assert re.search(r'"report_status": "skipped",\s*\n\s*"score_only": True', src), (
        "score_factor 的 report_status 与 score_only 必须一起写死")


# ---------------------------------------------------------------------------
# 3) 工作流约束文档与代码同源（文档里的开关名必须就是参数名）
# ---------------------------------------------------------------------------


def _read_doc(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_factor_mining_doc_states_the_tool_selection_rule():
    doc = _read_doc("docs/FACTOR_MINING.md")
    assert "## Tool Selection（工具选择）" in doc, "FACTOR_MINING 必须有「工具选择」一节"
    for needle in (
        "score_factor` is screening only",
        "Candidate and final batches must produce reports",
        "async_report=true",
        "Never set `async_report=false` for a batch that needs reports",
        "score_only=true",
    ):
        assert needle in doc, f"FACTOR_MINING 缺这条约束：{needle}"


def test_mcp_guide_documents_score_factor_fields_and_report_tri_state():
    guide = _read_doc("docs/MCP_GUIDE.md")
    assert "### 快速评分：`score_factor`" in guide
    assert "### 报告三态" in guide
    for field in ("backtest_summary", "metrics", "score_only", "report_note", "report_status"):
        assert f"`{field}`" in guide, f"MCP_GUIDE 的 score_factor 字段表缺 {field}"
    # 文档引用的提示文案与代码里的常量逐字相同（不允许两份版本各自漂移）
    assert mcp_server.SCORE_FACTOR_REPORT_NOTE in guide
    assert "async_report = true" in guide, "run_batch 的默认报告策略要在参数示例里可见"
