"""T13 lang 贯穿：API 接受 lang（缺省 zh）→ 任务参数 → 报告渲染语言 → 迭代报告标题。

HTTP 与重依赖全部 mock：不触网、不读真实行情、不写真实报告目录。
"""

import re
import threading
import time
import uuid
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

import quantgpt.iteration as it
import quantgpt.routes.backtest_tasks as bt
from quantgpt.task_store import tasks

pytestmark = pytest.mark.asyncio

ZH_TITLE = "因子分组回测报告"
EN_TITLE = "Factor Top-Group Backtest"


@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


def _fake_backtest_result() -> dict:
    idx = pd.bdate_range("2024-01-01", periods=120)
    return {
        "strategy_returns": pd.Series([0.001] * len(idx), index=idx),
        "long_short_sharpe": 1.2,
        "long_short_annual": 0.11,
        "top_group_sharpe": 1.4,
        "monotonicity_score": 0.9,
        "spread": 0.05,
        "group_returns": {
            "0": {"annual_return": 0.10, "sharpe": 1.1, "total_return": 0.10},
            "1": {"annual_return": 0.02, "sharpe": 0.3, "total_return": 0.02},
        },
        "ic_mean": 0.04,
        "rank_ic_mean": 0.045,
        "ic_ir": 0.6,
        "ic_win_rate": 0.7,
        "turnover": 0.2,
    }


class _FakeFuture:
    def __init__(self, result):
        self._result = result

    def result(self, timeout=None):
        return self._result


class _FakeExecutor:
    """submit_cpu_work 直接返回预置结果（不建进程池）。"""

    def __init__(self, result):
        self._result = result

    def submit_cpu_work(self, fn, *args, **kwargs):
        return _FakeFuture(self._result)


class _FakeFetcher:
    def fetch_stocks(self, codes, start, end):
        idx = pd.bdate_range(start, end)
        return pd.DataFrame({
            "trade_date": idx,
            "code": [codes[0]] * len(idx),
            "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0,
            "volume": 1000, "amount": 1000.0,
        })


def _install_mocks(monkeypatch, tmp_path) -> dict:
    """把回测任务与迭代评测的重依赖换成 mock，并记录 render/generate 的调用参数。"""
    seen = {"render": [], "generate": [], "persist": []}

    def _render(returns, benchmark_returns=None, title=None, output_dir=None,
                periods_per_year=252, lang=None, title_kind=None, **_ignored):
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / "backtest_report_mock.html"
        path.write_text("<html></html>", encoding="utf-8")
        seen["render"].append({"title": title, "lang": lang, "title_kind": title_kind})
        return str(path)

    monkeypatch.setenv("QUANTGPT_LLM_INTERPRET", "off")
    monkeypatch.setattr(bt, "_looks_like_expression", lambda s: True)
    monkeypatch.setattr(bt, "parse_expression", lambda expr: (lambda df: df["close"] / df["close"]))
    monkeypatch.setattr(bt, "get_llm_api_key", lambda: None)
    monkeypatch.setattr(bt, "fetch_universe_market_data",
                        lambda universe, start, end, *, rolling: (
                            _FakeFetcher().fetch_stocks(["600000.SH"], start, end), ["600000.SH"]))
    monkeypatch.setattr(bt, "get_executor", lambda: _FakeExecutor(_fake_backtest_result()))
    monkeypatch.setattr(bt, "fetch_benchmark_returns",
                        lambda benchmark, start, end: pd.Series([0.0005] * len(pd.bdate_range(start, end)),
                                                                index=pd.bdate_range(start, end)))
    monkeypatch.setattr(bt, "cleanup_reports", lambda user_id=None: None)
    monkeypatch.setattr(bt, "_user_report_dir", lambda user_id: tmp_path / "reports" / str(user_id))
    monkeypatch.setattr(bt, "compute_report_metrics",
                        lambda returns, benchmark_returns=None, periods_per_year=252, **_: {
                            "total_return": 0.12, "cagr": 0.05, "sharpe": 1.11, "sortino": 1.9,
                            "max_drawdown": -0.08, "volatility": 0.12, "win_rate": 0.55,
                            "profit_factor": 1.4,
                        })
    monkeypatch.setattr(bt, "render_report_html", _render)
    monkeypatch.setattr(bt, "persist_task_to_db",
                        lambda task_id, user_id, task_data, report_filename=None: seen["persist"].append(
                            {"task_id": task_id, "report_filename": report_filename}))

    # 迭代路径（iteration._evaluate_candidate）
    monkeypatch.setattr(it, "get_executor", lambda: _FakeExecutor(_fake_backtest_result()))

    def _generate_report(returns, benchmark_returns=None, title=None, output_dir=None, **kwargs):
        seen["generate"].append({"title": title, "lang": kwargs.get("lang")})
        return {"report_path": str(tmp_path / "iteration_report.html"),
                "metrics": {"total_return": 0.1, "cagr": 0.04, "sharpe": 1.0, "sortino": 1.5,
                            "max_drawdown": -0.05, "volatility": 0.1, "win_rate": 0.5,
                            "profit_factor": 1.3}}

    monkeypatch.setattr(it, "generate_report", _generate_report)
    import quantgpt.market_data as md
    monkeypatch.setattr(md, "fetch_benchmark_returns",
                        lambda benchmark, start, end: pd.Series([0.0005] * 30, index=pd.bdate_range("2024-01-01", periods=30)))
    return seen


def _request(**overrides) -> bt.AutoBacktestRequest:
    payload = {
        "prompt": "rank(close/ts_mean(close,20))",
        "universe": "hs300",
        "start_date": "2024-01-01",
        "end_date": "2024-06-30",
        "n_groups": 5,
        "holding_period": 5,
        "benchmark": "hs300",
        "session_id": None,
        "neutralize_industry": False,
        "neutralize_cap": False,
        "universe_date": None,
        "rebalance_anchor": None,
    }
    payload.update(overrides)
    return bt.AutoBacktestRequest(**payload)


def _new_task(task_id: str, params: dict) -> dict:
    tasks[task_id] = {
        "task_id": task_id,
        "user_id": "u1",
        "status": "completed",
        "cancelled": False,
        "params": params,
        "created_at": time.time(),
        "is_guest": True,
    }
    return tasks[task_id]


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# ---- 1. 请求模型默认 zh ---------------------------------------------------


class TestRequestSchemaLang:
    def test_default_is_zh(self):
        assert _request().lang == "zh"

    def test_explicit_en(self):
        assert _request(lang="en").lang == "en"

    def test_locale_variants_normalize(self):
        assert _request(lang="zh-CN").lang == "zh"
        assert _request(lang="en-US").lang == "en"

    def test_invalid_lang_rejected(self):
        with pytest.raises(ValidationError) as exc:
            _request(lang="français")
        assert "lang" in str(exc.value)

    def test_none_falls_back_to_default(self):
        assert _request(lang=None).lang == "zh"

    def test_model_dump_keeps_lang(self):
        assert _request(lang="en").model_dump()["lang"] == "en"


# ---- 2. HTTP 提交 → 任务参数 → 报告语言 -----------------------------------


class TestSubmitTaskCarriesLang:
    async def test_post_without_lang_defaults_to_zh(self, client, auth_headers, monkeypatch, tmp_path):
        seen = _install_mocks(monkeypatch, tmp_path)
        resp = await client.post("/api/v1/auto_backtest", headers=auth_headers,
                                json={"prompt": "rank(close)", "start_date": "2024-01-01",
                                      "end_date": "2024-03-31"})
        assert resp.status_code == 202
        task_id = resp.json()["task_id"]
        assert tasks[task_id]["params"]["lang"] == "zh"
        assert _wait_for(lambda: any(c["lang"] is not None for c in seen["render"]))
        call = seen["render"][-1]
        assert call["lang"] == "zh"
        assert call["title"] == ZH_TITLE

    async def test_post_with_lang_en_keeps_english_report(self, client, auth_headers, monkeypatch, tmp_path):
        seen = _install_mocks(monkeypatch, tmp_path)
        resp = await client.post("/api/v1/auto_backtest", headers=auth_headers,
                                json={"prompt": "rank(close)", "lang": "en",
                                      "start_date": "2024-01-01", "end_date": "2024-03-31"})
        assert resp.status_code == 202
        task_id = resp.json()["task_id"]
        assert tasks[task_id]["params"]["lang"] == "en"
        assert _wait_for(lambda: any(c["lang"] is not None for c in seen["render"]))
        call = seen["render"][-1]
        assert call["lang"] == "en"
        assert call["title"] == EN_TITLE

    async def test_post_normalizes_locale(self, client, auth_headers, monkeypatch, tmp_path):
        _install_mocks(monkeypatch, tmp_path)
        resp = await client.post("/api/v1/auto_backtest", headers=auth_headers,
                                json={"prompt": "rank(close)", "lang": "zh-CN",
                                      "start_date": "2024-01-01", "end_date": "2024-03-31"})
        assert resp.status_code == 202
        assert tasks[resp.json()["task_id"]]["params"]["lang"] == "zh"

    async def test_invalid_lang_is_422(self, client, auth_headers, monkeypatch, tmp_path):
        _install_mocks(monkeypatch, tmp_path)
        resp = await client.post("/api/v1/auto_backtest", headers=auth_headers,
                                json={"prompt": "rank(close)", "lang": "de",
                                      "start_date": "2024-01-01", "end_date": "2024-03-31"})
        assert resp.status_code == 422
        assert "lang" in resp.text

    async def test_result_params_echo_lang_for_iteration(self, client, auth_headers, monkeypatch, tmp_path):
        """result.params 带 lang：迭代任务从父任务继承语言。"""
        seen = _install_mocks(monkeypatch, tmp_path)
        resp = await client.post("/api/v1/auto_backtest", headers=auth_headers,
                                json={"prompt": "rank(close)", "lang": "en",
                                      "start_date": "2024-01-01", "end_date": "2024-03-31"})
        task_id = resp.json()["task_id"]
        assert _wait_for(lambda: (tasks.get(task_id) or {}).get("status") == "completed")
        result_params = tasks[task_id]["result"]["params"]
        assert result_params["lang"] == "en"
        assert seen["render"][-1]["lang"] == "en"


# ---- 3. 历史任务（params 里没有 lang）默认 zh -----------------------------


class TestLegacyTasksDefaultZh:
    def test_report_thread_defaults_to_zh_for_legacy_params(self, monkeypatch, tmp_path):
        seen = _install_mocks(monkeypatch, tmp_path)
        task = _new_task("legacy1", {"prompt": "rank(close)", "benchmark": "hs300"})  # 旧任务没有 lang
        idx = pd.bdate_range("2024-01-01", periods=60)
        returns = pd.Series([0.001] * len(idx), index=idx)
        thread = bt._start_report_thread("legacy1", "u1", task, returns, None, str(tmp_path / "r"))
        thread.join(20)
        assert seen["render"], "报告线程必须调用渲染"
        assert seen["render"][-1]["lang"] == "zh"
        assert seen["render"][-1]["title"] == ZH_TITLE

    def test_report_thread_honours_saved_lang(self, monkeypatch, tmp_path):
        seen = _install_mocks(monkeypatch, tmp_path)
        task = _new_task("legacy2", {"prompt": "rank(close)", "lang": "en"})
        idx = pd.bdate_range("2024-01-01", periods=60)
        returns = pd.Series([0.001] * len(idx), index=idx)
        bt._start_report_thread("legacy2", "u1", task, returns, None, str(tmp_path / "r")).join(20)
        assert seen["render"][-1]["lang"] == "en"
        assert seen["render"][-1]["title"] == EN_TITLE


# ---- 4. 迭代报告标题按 lang ----------------------------------------------


class TestIterationTitleFollowsLang:
    def _market_df(self) -> pd.DataFrame:
        idx = pd.bdate_range("2024-01-01", periods=60)
        return pd.DataFrame({
            "trade_date": idx,
            "code": ["600000.SH"] * len(idx),
            "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0,
            "volume": 1000, "amount": 1000.0,
        })

    def test_iteration_report_defaults_to_chinese(self, monkeypatch, tmp_path):
        seen = _install_mocks(monkeypatch, tmp_path)
        result = it._evaluate_candidate("rank(close)", {"n_groups": 5, "holding_period": 5},
                                       self._market_df(), "u1")
        assert seen["generate"], "迭代必须生成报告"
        assert seen["generate"][-1]["lang"] == "zh"
        assert seen["generate"][-1]["title"] == ZH_TITLE
        assert result["status"] == "success"

    def test_iteration_report_uses_english_when_params_say_so(self, monkeypatch, tmp_path):
        seen = _install_mocks(monkeypatch, tmp_path)
        it._evaluate_candidate("rank(close)", {"n_groups": 5, "holding_period": 5, "lang": "en"},
                              self._market_df(), "u1")
        assert seen["generate"][-1]["lang"] == "en"
        assert seen["generate"][-1]["title"] == EN_TITLE

    def test_iteration_title_helper_is_the_same_registry(self):
        from quantgpt.report_i18n import report_title

        assert report_title("top_group", "zh") == ZH_TITLE
        assert report_title("top_group", "en") == EN_TITLE


# ---- 5. 报告文件名与静态服务不变（只改文案，不改路径口径） --------------


class TestReportPathContractUnchanged:
    async def test_rendered_report_is_served_under_reports_prefix(self, client, auth_headers, monkeypatch, tmp_path):
        seen = _install_mocks(monkeypatch, tmp_path)
        resp = await client.post("/api/v1/auto_backtest", headers=auth_headers,
                                json={"prompt": "rank(close)", "start_date": "2024-01-01",
                                      "end_date": "2024-03-31"})
        task_id = resp.json()["task_id"]
        assert _wait_for(lambda: ((tasks.get(task_id) or {}).get("result") or {}).get("report_status") == "ready")
        url = tasks[task_id]["result"]["report_url"]
        assert url.startswith("/api/v1/reports/") and url.endswith(".html")
        assert re.match(r"^/api/v1/reports/backtest_report_.+\.html$", url)
