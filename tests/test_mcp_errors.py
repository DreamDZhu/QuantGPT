"""T29：MCP 工具统一错误语义（quantgpt/mcp_errors.py）。

契约（计划 v1 §4）：
1. 每个 MCP 工具的错误输出都带同一组字段：error / error_code / retryable / stage / details；
   `error` 必须还是**原来的那句原文案**（老客户端只读 error，不能因为加字段而变形状）。
2. 错误码只有六个：validation / data_unavailable / memory / worker_crash / timeout / internal；
   只有 memory / worker_crash / timeout 是瞬态（retryable=True）。
3. score_factor 不再渲染 HTML 报告（只算 metrics + scoring）；run_backtest 仍负责报告。
"""

import json
from concurrent.futures.process import BrokenProcessPool

import pytest

from quantgpt import mcp_errors
from quantgpt import mcp_server
from quantgpt.expression_parser import parse_expression
from quantgpt.pit_fundamentals import FundamentalDataUnavailable
from quantgpt.task_executor import WorkerCrashError

REQUIRED_FIELDS = {"error", "error_code", "retryable", "stage", "details"}
ALL_CODES = {"validation", "data_unavailable", "memory", "worker_crash", "timeout", "internal"}
TRANSIENT = {"memory", "worker_crash", "timeout"}


def _parse_error(expr: str = "rank(nope)") -> Exception:
    try:
        parse_expression(expr, mode="local")
    except Exception as exc:  # pragma: no cover - 只在表达式其实合法时才走到
        return exc
    raise AssertionError(f"expected {expr!r} to fail parsing")  # pragma: no cover


def _core_result(expression: str = "rank(close)", report_path: str | None = None) -> dict:
    """_execute_backtest_core 的返回契约（测试桩照这个形状给）。"""
    return {
        "expression": expression,
        "backtest": {"wq_brain": {}, "ls_returns": [], "ls_series": [], "benchmark_nav": []},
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
            "cost_adjusted": False,
            "cost_rate": 0,
            "total_cost_drag": 0,
        },
        "metrics": {
            "total_return": 0.2,
            "cagr": 0.15,
            "sharpe": 1.1,
            "sortino": 1.4,
            "volatility": 0.2,
            "max_drawdown": -0.18,
            "win_rate": 0.55,
            "profit_factor": 1.3,
            "benchmark_total_return": 0.05,
            "benchmark_cagr": 0.02,
        },
        "report_path": report_path,
        "report_status": "ready" if report_path else "skipped",
        "anti_overfit": None,
        "params": {
            "expression": expression,
            "universe": "hs300",
            "start_date": "2023-01-01",
            "end_date": "2023-06-30",
            "n_groups": 5,
            "holding_period": 5,
            "benchmark": "hs300",
            "benchmark_source": "paired",
            "neutralize_industry": True,
            "neutralize_cap": True,
            "stock_count": 300,
        },
    }


# ---------------------------------------------------------------------------
# 1. 分类表
# ---------------------------------------------------------------------------

def test_error_code_vocabulary_and_retry_table():
    assert set(mcp_errors.ERROR_CODES) == ALL_CODES
    assert set(mcp_errors.TRANSIENT_ERROR_CODES) == TRANSIENT
    for code in ALL_CODES:
        assert mcp_errors.retryable_for_code(code) is (code in TRANSIENT)


@pytest.mark.parametrize(
    "exc,expected_code,expected_retry",
    [
        (ValueError("字段不存在"), "validation", False),
        (SyntaxError("括号不平衡"), "validation", False),
        (_parse_error("rank(nope)"), "validation", False),
        (_parse_error("ts_ret(close,5)"), "validation", False),
        (FundamentalDataUnavailable("基本面字段不可用：roe"), "data_unavailable", False),
        (MemoryError("unable to allocate"), "memory", True),
        (BrokenProcessPool("worker died"), "worker_crash", True),
        (WorkerCrashError("worker 崩了"), "worker_crash", True),
        (WorkerCrashError("worker 内存不足", cause=MemoryError("alloc")), "memory", True),
        (TimeoutError("600s"), "timeout", True),
        (RuntimeError("未知内部错误"), "internal", False),
        (KeyError("boom"), "internal", False),
    ],
)
def test_classify_exception_maps_to_documented_codes(exc, expected_code, expected_retry):
    payload = mcp_errors.classify_exception(exc, "run_backtest")
    assert payload["error_code"] == expected_code
    assert payload["retryable"] is expected_retry
    assert payload["stage"] == "run_backtest"
    # error 字段与旧行为一致：就是 str(exc)
    assert payload["error"] == str(exc)
    assert isinstance(payload["details"], dict)
    assert REQUIRED_FIELDS <= set(payload)


def test_classify_marks_exception_type_and_memory_watermark():
    payload = mcp_errors.classify_exception(
        WorkerCrashError("内存不足", cause=None, rebuilds=1, available_mem_mb=212.0), "score_factor"
    )
    assert payload["error_code"] == "worker_crash"
    assert payload["details"]["exception_type"] == "WorkerCrashError"
    assert payload["details"]["available_mem_mb"] == 212.0
    assert payload["details"]["rebuilds"] == 1


def test_classify_keeps_explicit_code_of_mcp_tool_error():
    exc = mcp_errors.McpToolError(
        "没有行情数据", error_code="data_unavailable", stage="fetch_data", details={"universe": "hs300"}
    )
    payload = mcp_errors.classify_exception(exc, "run_backtest")
    assert payload["error_code"] == "data_unavailable"
    assert payload["retryable"] is False
    assert payload["stage"] == "fetch_data"  # 异常自带的 stage 优先于调用方给的
    assert payload["details"]["universe"] == "hs300"


def test_classify_unknown_code_falls_back_to_internal():
    exc = mcp_errors.McpToolError("怪东西", error_code="not_a_real_code")
    payload = mcp_errors.classify_exception(exc, "run_batch")
    assert payload["error_code"] == "internal"
    assert payload["details"]["declared_error_code"] == "not_a_real_code"


def test_error_json_is_json_and_keeps_error_field_compatible():
    raw = mcp_errors.error_json(ValueError("字段 nope 不存在"), "run_backtest")
    payload = json.loads(raw)
    assert payload["error"] == "字段 nope 不存在"
    assert payload["error_code"] == "validation"
    assert payload["retryable"] is False
    assert payload["stage"] == "run_backtest"
    assert payload["details"]["exception_type"] == "ValueError"


def test_hard_error_json_carries_code_without_an_exception():
    payload = json.loads(
        mcp_errors.hard_error_json("没有行情数据", "data_unavailable", "fetch_data", {"universe": "hs300"})
    )
    assert payload["error_code"] == "data_unavailable"
    assert payload["retryable"] is False
    assert payload["stage"] == "fetch_data"
    assert payload["details"] == {"universe": "hs300"}


def test_transient_predicate_drives_retry_decisions():
    assert mcp_errors.is_transient(mcp_errors.classify_exception(BrokenProcessPool("x"), "s")) is True
    assert mcp_errors.is_transient(mcp_errors.classify_exception(ValueError("x"), "s")) is False
    assert mcp_errors.is_transient({"error_code": "validation"}) is False
    assert mcp_errors.is_transient(mcp_errors.classify_exception(TimeoutError("x"), "s")) is True


# ---------------------------------------------------------------------------
# 2. 每个 MCP 工具的错误分支都走同一套字段
# ---------------------------------------------------------------------------


def _install_boom_core(monkeypatch, exc: Exception, captured: dict | None = None):
    async def _boom(expression: str, **kwargs):
        if captured is not None:
            captured.update(kwargs)
        raise exc

    monkeypatch.setattr(mcp_server, "_execute_backtest_core", _boom)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,stage",
    [("run_backtest", "run_backtest"), ("score_factor", "score_factor")],
)
async def test_backtest_tools_emit_unified_error_fields(monkeypatch, tool_name, stage):
    boom = WorkerCrashError("worker 进程崩溃（可用内存 210MB）", available_mem_mb=210.0)
    _install_boom_core(monkeypatch, boom)
    out = json.loads(await getattr(mcp_server, tool_name)("rank(close)"))
    assert REQUIRED_FIELDS <= set(out)
    assert out["error"] == "worker 进程崩溃（可用内存 210MB）"
    assert out["error_code"] == "worker_crash"
    assert out["retryable"] is True
    assert out["stage"] == stage


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["run_anti_overfit", "run_rolling_validation"])
async def test_validation_tools_report_data_unavailable(monkeypatch, tool_name):
    def _boom(*_a, **_k):
        raise FundamentalDataUnavailable("基本面字段不可用：roe（本地 PIT 面板未就绪）")
    monkeypatch.setattr(mcp_server, "_fetch_data_for_market", _boom)
    out = json.loads(await getattr(mcp_server, tool_name)("rank(roe)"))
    assert REQUIRED_FIELDS <= set(out)
    assert out["error_code"] == "data_unavailable"
    assert out["retryable"] is False
    assert out["stage"] == tool_name


@pytest.mark.asyncio
async def test_compute_factor_values_reports_validation(monkeypatch):
    out = json.loads(await mcp_server.compute_factor_values("rank(nope)"))
    assert REQUIRED_FIELDS <= set(out)
    assert out["error_code"] == "validation"
    assert out["retryable"] is False
    assert out["stage"] == "compute_factor_values"


@pytest.mark.asyncio
async def test_wq_submit_reports_timeout_as_retryable(monkeypatch):
    class FakeClient:
        def authenticate(self):
            return True

        def close(self):
            return None

    def boom(*_a, **_k):
        raise TimeoutError("WQ 模拟超时")

    import quantgpt.wq_brain_client as wqc
    import quantgpt.wq_brain_service as wqs

    monkeypatch.setattr(wqc, "is_configured", lambda *_a, **_k: True)
    monkeypatch.setattr(wqc, "get_client", lambda *_a, **_k: FakeClient())
    monkeypatch.setattr(mcp_server, "run_single_simulation", boom)

    out = json.loads(await mcp_server.wq_brain_submit("rank(close)", tag="t29-test"))
    assert REQUIRED_FIELDS <= set(out)
    assert out["error_code"] == "timeout"
    assert out["retryable"] is True
    assert out["stage"] == "wq_brain_submit"


# ---------------------------------------------------------------------------
# 3. score_factor 不再渲染报告；run_backtest 仍然渲染
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_score_factor_does_not_render_html_report(monkeypatch):
    """真跑一遍 `_execute_backtest_core`（只把取数/进程池换桩）：证明 score_factor 走的是不渲染路径。"""
    import pandas as pd

    server = mcp_server
    calls = {"generate_report": 0, "compute_report_metrics": 0}

    fake_df = pd.DataFrame({
        "open": [1.0, 2.0, 3.0], "high": [1.1, 2.1, 3.1], "low": [0.9, 1.9, 2.9],
        "close": [1.0, 2.0, 3.0], "volume": [100, 200, 300], "amount": [100, 400, 900],
        "trade_date": pd.to_datetime(["2023-01-03", "2023-01-04", "2023-01-05"]),
        "stock_code": ["sh.600519"] * 3,
    })
    fake_backtest_result = {
        "ls_returns": pd.Series([0.01, -0.02, 0.015], index=pd.to_datetime(["2023-01-04", "2023-01-05", "2023-01-06"])),
        "ls_series": pd.Series([0.01, -0.02, 0.015], index=pd.to_datetime(["2023-01-04", "2023-01-05", "2023-01-06"])),
        "benchmark_nav": None,
        "long_short_sharpe": 1.23, "monotonicity_score": 0.8, "spread": 0.04,
        "group_returns": {"1": 0.05}, "ic_mean": 0.031, "rank_ic_mean": 0.033,
        "ic_ir": 0.42, "ic_win_rate": 0.61, "turnover": 0.12,
    }

    class FakeFuture:
        def result(self, timeout=None):
            return fake_backtest_result

    class FakeExecutor:
        def submit_cpu_work(self, fn, *args, **kwargs):
            return FakeFuture()

    def fake_fetch(universe, start_date, end_date):
        return fake_df, ["sh.600519"]

    def fake_metrics(ls_returns, **kwargs):
        calls["compute_report_metrics"] += 1
        return _core_result()["metrics"]

    def fake_generate_report(*args, **kwargs):
        calls["generate_report"] += 1
        return {"report_path": "reports/should_not_exist.html", "metrics": _core_result()["metrics"]}

    monkeypatch.setattr(server, "_fetch_data_for_market", fake_fetch)
    monkeypatch.setattr(server, "_enrich_with_fundamentals", lambda *_a, **_k: fake_df)
    monkeypatch.setattr(server, "get_executor", lambda: FakeExecutor())
    monkeypatch.setattr(server, "_fetch_benchmark_for_market", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "compute_report_metrics", fake_metrics)
    monkeypatch.setattr(server, "generate_report", fake_generate_report)

    out = json.loads(await server.score_factor("rank(close)"))
    assert calls == {"generate_report": 0, "compute_report_metrics": 1}
    assert out["report_rendered"] is False
    assert "report_path" not in out
    assert out["score"] is not None
    assert out["grade"] in {"A", "B", "C", "D"}
    assert out["key_metrics"]["sharpe"] == 1.1
    assert out["key_metrics"]["ic_mean"] == 0.031


@pytest.mark.asyncio
async def test_run_backtest_is_the_path_that_renders_reports(monkeypatch):
    """同一套桩下 run_backtest 必须渲染一次报告（报告职责只在 run_backtest，计划 §4-5）。"""
    import pandas as pd

    server = mcp_server
    calls = {"generate_report": 0, "compute_report_metrics": 0}

    fake_df = pd.DataFrame({"close": [1.0, 2.0], "trade_date": pd.to_datetime(["2023-01-03", "2023-01-04"])})
    fake_backtest_result = {
        "ls_returns": pd.Series([0.01, 0.02]), "ls_series": None, "benchmark_nav": None,
        "long_short_sharpe": 0.5, "monotonicity_score": 0.5, "spread": 0.01, "group_returns": {},
    }

    class FakeFuture:
        def result(self, timeout=None):
            return fake_backtest_result

    class FakeExecutor:
        def submit_cpu_work(self, fn, *args, **kwargs):
            return FakeFuture()

    def fake_generate_report(*args, **kwargs):
        calls["generate_report"] += 1
        return {"report_path": "reports/factor.html", "metrics": _core_result()["metrics"]}

    monkeypatch.setattr(server, "_fetch_data_for_market", lambda *_a, **_k: (fake_df, ["sh.600519"]))
    monkeypatch.setattr(server, "_enrich_with_fundamentals", lambda *_a, **_k: fake_df)
    monkeypatch.setattr(server, "get_executor", lambda: FakeExecutor())
    monkeypatch.setattr(server, "_fetch_benchmark_for_market", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "compute_report_metrics", lambda *_a, **_k: calls.__setitem__("compute_report_metrics", 1) or _core_result()["metrics"])
    monkeypatch.setattr(server, "generate_report", fake_generate_report)

    out = json.loads(await server.run_backtest("rank(close)"))
    assert calls["generate_report"] == 1
    assert calls["compute_report_metrics"] == 0
    assert out["report_path"] == "reports/factor.html"


@pytest.mark.asyncio
async def test_run_backtest_still_renders_report_and_keeps_payload_shape(monkeypatch):
    server = mcp_server
    captured = {}

    async def fake_core(expression: str, **kwargs):
        captured.update(kwargs)
        return _core_result(expression, report_path="reports/factor.html")

    monkeypatch.setattr(server, "_execute_backtest_core", fake_core)

    out = json.loads(await server.run_backtest("rank(close)"))
    assert captured["include_report"] is True
    assert {"report_path", "metrics", "backtest_summary", "wq_brain", "anti_overfit", "params"} <= set(out)
    assert out["report_path"] == "reports/factor.html"
    assert out["backtest_summary"]["rank_ic_mean"] == 0.033
    assert out["params"]["benchmark"] == "hs300"
