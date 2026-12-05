"""T18b P2-1 / P2-2：请求层就该拒绝的两种输入。

- `end < start`：以前是 202 → 跑一个任务 → failed（要跑完才知道写反了）→ 现在 422。
- 未知字段：以前被 pydantic 静默丢掉（202）→ 现在 `extra="forbid"` → 422。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

import quantgpt.routes.backtest_tasks as bt
from quantgpt.task_store import tasks

BASE = {
    "prompt": "rank(close/ts_mean(close,20))",
    "universe": "hs300",
    "start_date": "2024-01-01",
    "end_date": "2024-06-30",
    "n_groups": 5,
    "holding_period": 5,
    "benchmark": "sh000001",
}


@pytest.fixture(autouse=True)
def clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


@pytest.fixture()
def stub_runner(monkeypatch):
    seen: list = []

    def fake_run(task_id, req, user_id):  # noqa: ANN001
        seen.append((task_id, req))

    monkeypatch.setattr(bt, "_run_backtest_task", fake_run)
    return seen


# ---------------------------------------------------------------- end < start

def test_model_rejects_inverted_range() -> None:
    with pytest.raises(ValidationError) as exc:
        bt.AutoBacktestRequest(**{**BASE, "start_date": "2024-06-30", "end_date": "2024-01-01"})
    assert "开始日期必须早于结束日期" in str(exc.value)


def test_equal_dates_are_rejected_too() -> None:
    with pytest.raises(ValidationError):
        bt.AutoBacktestRequest(**{**BASE, "end_date": "2024-01-01"})


@pytest.mark.asyncio
async def test_route_rejects_inverted_range_with_422(client, auth_headers, stub_runner) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={
        **BASE, "start_date": "2024-06-30", "end_date": "2024-01-01",
    }, headers=auth_headers)
    assert resp.status_code == 422, resp.text
    assert "开始日期必须早于结束日期" in resp.text
    assert stub_runner == []
    assert tasks == {}


def test_valid_range_still_passes_the_model() -> None:
    req = bt.AutoBacktestRequest(**BASE)
    assert req.start_date == "2024-01-01" and req.end_date == "2024-06-30"


def test_defaults_still_fill_in_and_validate() -> None:
    """默认区间（2014-01-01 → 最新数据日）不能被新的区间校验误伤。"""
    req = bt.AutoBacktestRequest(prompt="rank(close)")
    assert req.start_date <= req.end_date


# ---------------------------------------------------------------- 未知字段

def test_unknown_field_is_rejected_by_the_model() -> None:
    with pytest.raises(ValidationError) as exc:
        bt.AutoBacktestRequest(**{**BASE, "unknown_field_xyz": 1})
    assert "unknown_field_xyz" in str(exc.value)


@pytest.mark.asyncio
async def test_route_rejects_unknown_field_with_422(client, auth_headers, stub_runner) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={**BASE, "unknown_field_xyz": 1}, headers=auth_headers)
    assert resp.status_code == 422, resp.text
    assert "unknown_field_xyz" in resp.text
    assert stub_runner == []


def test_every_documented_field_is_still_accepted() -> None:
    """extra='forbid' 不能把前端/脚本实际在用的字段挡掉。"""
    payload = {
        **BASE,
        "session_id": None,
        "neutralize_industry": False,
        "neutralize_cap": False,
        "universe_date": "2024-01-01",
        "rebalance_anchor": "2024-01-05",
        "lang": "en",
    }
    req = bt.AutoBacktestRequest(**payload)
    assert req.neutralize_cap is False
    assert req.lang == "en"
    dumped = req.model_dump(exclude={"session_id"})
    assert set(payload) - {"session_id"} <= set(dumped)
