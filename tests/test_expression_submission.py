"""T18b P1-2：看起来是表达式但解析/求值失败 → 422（含原文与原因），不进 LLM 改写。

自然语言路径保留：LLM 仍可用，但任务必须记录 expression_original / expression_generated，
不能把用户写的定义悄悄换成别的因子（T18 实测：ts_ret(close,20) 被静默改成 ts_delta/ts_shift）。
"""

from __future__ import annotations

import uuid

import pandas as pd
import pytest

import quantgpt.routes.backtest_tasks as bt
from quantgpt.task_store import tasks

VALID_EXPR = "rank(close/ts_mean(close,20))"
BAD_FUNCTION = "ts_ret(close, 20)"  # 白名单里没有 ts_ret
BAD_PARENS = "rank(close"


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


@pytest.fixture()
def no_llm(monkeypatch):
    """LLM 不可用：任何"改写"都不许发生。"""
    calls: list = []

    monkeypatch.setattr(bt, "get_llm_api_key", lambda: "test-key")
    monkeypatch.setattr(bt, "_call_deepseek", lambda *a, **k: calls.append(("deepseek", a)) or "rank(close)")
    monkeypatch.setattr(bt, "_call_fix_expression",
                       lambda *a, **k: calls.append(("fix", a)) or "rank(close)")
    return calls


# ---------------------------------------------------------------- 判别式本身

@pytest.mark.parametrize("text", [VALID_EXPR, BAD_FUNCTION, BAD_PARENS, "close - open", "rank (close)"])
def test_expression_candidates_are_recognised(text) -> None:  # noqa: ANN001
    assert bt._looks_like_factor_expression(text) is True


@pytest.mark.parametrize("text", [
    "帮我测试一个20日动量因子",
    "test a 20 day momentum factor using closing price",
    "how do I build a low volatility factor?",
    "factor ideas please",
])
def test_natural_language_is_not_an_expression_candidate(text) -> None:  # noqa: ANN001
    assert bt._looks_like_factor_expression(text) is False


def test_valid_expression_has_no_input_error() -> None:
    assert bt.expression_input_error(VALID_EXPR) is None
    assert bt.expression_input_error("close - open") is None


def test_unknown_function_input_error_keeps_the_original_text_and_reason() -> None:
    message = bt.expression_input_error(BAD_FUNCTION)
    assert message is not None
    assert BAD_FUNCTION in message
    assert "ts_ret" in message
    assert "Unknown function" in message or "未知" in message
    assert len(message) <= 1000


def test_unbalanced_parentheses_input_error() -> None:
    message = bt.expression_input_error(BAD_PARENS)
    assert message is not None
    assert BAD_PARENS in message


# ---------------------------------------------------------------- 提交面 422

@pytest.mark.asyncio
async def test_unknown_function_is_422_and_no_task_is_created(client, auth_headers, stub_runner, no_llm) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={
        "prompt": BAD_FUNCTION, "start_date": "2024-01-01", "end_date": "2024-03-31",
    }, headers=auth_headers)
    assert resp.status_code == 422, resp.text
    assert BAD_FUNCTION in resp.text
    assert tasks == {}
    assert stub_runner == []
    assert no_llm == []  # 关键：没有进 LLM 改写


@pytest.mark.asyncio
async def test_unbalanced_parentheses_is_422_without_llm_fix(client, auth_headers, stub_runner, no_llm) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={
        "prompt": BAD_PARENS, "start_date": "2024-01-01", "end_date": "2024-03-31",
    }, headers=auth_headers)
    assert resp.status_code == 422, resp.text
    assert BAD_PARENS in resp.text
    assert no_llm == []


@pytest.mark.asyncio
async def test_valid_expression_still_submits_normally(client, auth_headers, stub_runner, no_llm) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={
        "prompt": VALID_EXPR, "start_date": "2024-01-01", "end_date": "2024-03-31",
    }, headers=auth_headers)
    assert resp.status_code == 202, resp.text
    assert len(stub_runner) == 1


@pytest.mark.asyncio
async def test_natural_language_still_goes_to_the_llm(client, auth_headers, stub_runner, no_llm) -> None:
    resp = await client.post("/api/v1/auto_backtest", json={
        "prompt": "帮我测试一个20日动量因子", "start_date": "2024-01-01", "end_date": "2024-03-31",
    }, headers=auth_headers)
    assert resp.status_code == 202, resp.text
    assert len(stub_runner) == 1


# ---------------------------------------------------------------- 任务参数记录原文/生成文

class _FakeFuture:
    def __init__(self, result):
        self._result = result

    def result(self, timeout=None):
        return self._result


class _FakeExecutor:
    def submit_cpu_work(self, fn, *args, **kwargs):
        return _FakeFuture(_fake_result())


def _fake_result() -> dict:
    idx = pd.bdate_range("2024-01-01", periods=120)
    return {
        "strategy_returns": pd.Series([0.001] * len(idx), index=idx),
        "long_short_sharpe": 1.2, "long_short_annual": 0.11, "top_group_sharpe": 1.4,
        "monotonicity_score": 0.9, "spread": 0.05,
        "group_returns": {"0": {"annual_return": 0.1}, "1": {"annual_return": 0.02}},
        "ic_mean": 0.04, "rank_ic_mean": 0.045, "ic_ir": 0.6, "ic_win_rate": 0.7, "turnover": 0.2,
    }


class _FakeFetcher:
    def fetch_stocks(self, codes, start, end):
        idx = pd.bdate_range(start, end)
        return pd.DataFrame({
            "trade_date": idx, "code": [codes[0]] * len(idx),
            "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 1000, "amount": 1000.0,
        })


def _install_runner_mocks(monkeypatch, tmp_path, generated: str) -> dict:
    seen: dict = {"deepseek": [], "fix": [], "render": []}

    def _deepseek(prompt, *a, **k):
        seen["deepseek"].append(prompt)
        return generated

    def _render(returns, benchmark_returns=None, title=None, output_dir=None,
                periods_per_year=252, lang=None, title_kind=None, **_ignored):
        from pathlib import Path

        p = Path(output_dir) / "backtest_report_mock.html"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("<html></html>", encoding="utf-8")
        seen["render"].append({"title": title, "lang": lang})
        return str(p)

    monkeypatch.setenv("QUANTGPT_LLM_INTERPRET", "off")
    monkeypatch.setattr(bt, "get_llm_api_key", lambda: "test-key")
    monkeypatch.setattr(bt, "_call_deepseek", _deepseek)
    monkeypatch.setattr(bt, "_call_fix_expression", lambda *a, **k: seen["fix"].append(a) or generated)
    monkeypatch.setattr(bt, "fetch_universe_market_data",
                        lambda universe, start, end, *, rolling: (
                            _FakeFetcher().fetch_stocks(["600000.SH"], start, end), ["600000.SH"]))
    monkeypatch.setattr(bt, "get_executor", lambda: _FakeExecutor())
    monkeypatch.setattr(bt, "fetch_benchmark_returns",
                       lambda benchmark, start, end: pd.Series([0.0005] * len(pd.bdate_range(start, end)),
                                                               index=pd.bdate_range(start, end)))
    monkeypatch.setattr(bt, "cleanup_reports", lambda user_id=None: None)
    monkeypatch.setattr(bt, "_user_report_dir", lambda user_id: tmp_path / "reports" / str(user_id))
    monkeypatch.setattr(bt, "compute_report_metrics",
                       lambda returns, benchmark_returns=None, periods_per_year=252, **_: {
                           "total_return": 0.12, "cagr": 0.05, "sharpe": 1.11, "sortino": 1.9,
                           "max_drawdown": -0.08, "volatility": 0.12, "win_rate": 0.55, "profit_factor": 1.4})
    monkeypatch.setattr(bt, "render_report_html", _render)
    monkeypatch.setattr(bt, "persist_task_to_db", lambda *a, **k: None)
    return seen


def _make_req(monkeypatch, prompt: str) -> bt.AutoBacktestRequest:
    monkeypatch.setenv("QUANTGPT_MIRROR_DIR", "unused")
    return bt.AutoBacktestRequest(
        prompt=prompt, universe="hs300", start_date="2024-01-01", end_date="2024-03-31",
        n_groups=5, holding_period=5, benchmark="sh000001",
    )


def _run_task(monkeypatch, tmp_path, prompt: str, generated: str) -> tuple[dict, dict]:
    seen = _install_runner_mocks(monkeypatch, tmp_path, generated)
    task_id = uuid.uuid4().hex[:12]
    tasks[task_id] = {
        "task_id": task_id, "user_id": "u1", "status": "pending", "cancelled": False,
        "params": {}, "created_at": 0.0, "is_guest": True,
    }
    try:
        bt._run_backtest_task(task_id, _make_req(monkeypatch, prompt), "u1")
        return dict(tasks[task_id]), seen
    finally:
        tasks.pop(task_id, None)


def test_llm_generated_expression_is_recorded_as_generated_not_user_input(monkeypatch, tmp_path) -> None:
    prompt = "帮我测试一个20日动量因子"
    generated = "rank(ts_delta(close,20)/ts_shift(close,20))"
    task, seen = _run_task(monkeypatch, tmp_path, prompt, generated)

    assert task["status"] == "completed", task.get("error")
    assert seen["deepseek"] == [prompt]
    for holder in (task["params"], task["result"]["params"]):
        assert holder["expression_original"] == prompt
        assert holder["expression_generated"] == generated
        assert holder["expression_rewritten"] is True
    assert task["expression"] == generated


def test_direct_expression_is_recorded_as_not_rewritten(monkeypatch, tmp_path) -> None:
    prompt = "rank(ts_delta(close,20)/ts_shift(close,20))"
    task, seen = _run_task(monkeypatch, tmp_path, prompt, prompt)

    assert task["status"] == "completed", task.get("error")
    assert seen["deepseek"] == []  # 表达式路径不叫 LLM
    for holder in (task["params"], task["result"]["params"]):
        assert holder["expression_original"] == prompt
        assert holder["expression_generated"] == prompt
        assert holder["expression_rewritten"] is False


def test_expression_like_input_is_never_sent_to_the_llm(monkeypatch, tmp_path) -> None:
    """直连求值失败的表达式：任务失败并给出原因，绝不叫 LLM 改写。"""
    task, seen = _run_task(monkeypatch, tmp_path, BAD_FUNCTION, "rank(ts_delta(close,20)/ts_shift(close,20))")
    assert task["status"] == "failed"
    assert seen["deepseek"] == [] and seen["fix"] == []
    assert BAD_FUNCTION in task["error"]
    assert "ts_ret" in task["error"]
