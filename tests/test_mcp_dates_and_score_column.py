"""T38：MCP 日期缺省统一为 2014-01-01→最新；score_factor 结果带 scoring（列表评分列/过滤）。

锁的行为：
- `run_backtest` / `score_factor` / `run_anti_overfit` / `run_rolling_validation` 的
  `start_date` / `end_date` 签名字面值是 None，调用时解析为研究下限→本地最新数据日；
- `run_batch` 的全局缺省同样跟随，显式传入的日期不被覆盖；
- `score_factor` 结果含 `scoring`，任务摘要因此有 score，`min_score` 过滤能命中评分任务；
- HTTP 面与 MCP 面不再出现写死的历史默认窗口。
"""

from __future__ import annotations

import inspect

import pytest

import quantgpt.mcp_server as mcp_server
from quantgpt.task_filters import (
    attach_report_summary,
    extract_report_summary,
    matches_report_filters,
    parse_report_filters,
)


MCP_DATE_TOOLS = (
    mcp_server.run_backtest,
    mcp_server.score_factor,
    mcp_server.run_anti_overfit,
    mcp_server.run_rolling_validation,
)


@pytest.mark.parametrize("tool", MCP_DATE_TOOLS)
def test_mcp_date_tools_have_dynamic_defaults(tool):
    params = inspect.signature(tool).parameters
    assert params["start_date"].default is None, f"{tool.__name__} start_date 仍写死默认值"
    assert params["end_date"].default is None, f"{tool.__name__} end_date 仍写死默认值"


def test_resolve_mcp_date_range_uses_floor_and_latest(monkeypatch):
    monkeypatch.setattr(mcp_server, "default_end_date", lambda: "2026-12-04")
    assert mcp_server._resolve_mcp_date_range(None, None) == ("2014-01-01", "2026-12-04")
    assert mcp_server._resolve_mcp_date_range("2020-01-01", None) == ("2020-01-01", "2026-12-04")
    assert mcp_server._resolve_mcp_date_range(None, "2021-06-30") == ("2014-01-01", "2021-06-30")


def test_batch_defaults_follow_same_window_and_explicit_dates_win(monkeypatch):
    monkeypatch.setattr(mcp_server, "default_end_date", lambda: "2026-12-04")
    plan = '[{"expression": "rank(close)"}]'
    [item] = mcp_server.normalize_batch_plan(plan)
    assert item["start_date"] == "2014-01-01"
    assert item["end_date"] == "2026-12-04"

    plan2 = '[{"expression": "rank(close)", "start_date": "2020-01-01", "end_date": "2021-01-01"}]'
    [item2] = mcp_server.normalize_batch_plan(plan2)
    assert (item2["start_date"], item2["end_date"]) == ("2020-01-01", "2021-01-01")


def _score_task(score: float, grade: str = "B") -> dict:
    return {
        "status": "completed",
        "expression": "rank(close)",
        "result": {
            "scoring": {"score": score, "grade": grade, "component_scores": {}},
            "interpretation": {"rating": grade},
            "backtest_summary": {
                "ic_mean": 0.03,
                "ic_ir": 0.4,
                "turnover": 0.2,
                "long_short_sharpe": 0.8,
                "long_short_annual": 0.1,
                "monotonicity_score": 0.9,
            },
            "metrics": {"max_drawdown": -0.12, "sharpe": 0.7},
            "params": {"expression": "rank(close)"},
        },
    }


def test_score_factor_scoring_key_feeds_score_column_and_min_score_filter():
    task = _score_task(72.5)
    summary = extract_report_summary(task)
    assert summary["score"] == 72.5
    assert summary["grade"] == "B"

    filters = parse_report_filters({"min_score": "70"})
    assert matches_report_filters(summary, filters) is True

    low = extract_report_summary(_score_task(55.0))
    assert matches_report_filters(low, filters) is False


def test_score_factor_result_source_contains_scoring_payload():
    """score_factor 必须把完整 scoring 放进 result，而不只是顶层 score/grade。"""
    source = inspect.getsource(mcp_server.score_factor)
    assert '"scoring": scoring' in source
