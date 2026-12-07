"""T35：MCP 任务的评级落位与异步报告（interpretation.rating + report_status 状态机）。

锁的行为（只修 bug，不改评分/数据口径）：
- `_execute_backtest_core` 的私有 `_report_inputs` 只在进程内用，**不进任务 JSON、不落库**；
- 每条批跑任务的 result 都有 `interpretation.rating == scoring.grade`（UI 读的就是这个字段）；
- `run_batch(async_report=True)`（默认）：任务先 completed + report_status="generating"，
  后台渲染成功后 result.report_url="/api/v1/reports/<文件名>" + report_status="ready"，并二次持久化；
- `include_report=true` 走同步渲染（不起后台线程）；`async_report=false` 才是 skipped；
- 渲染失败只把 report_status 置 failed，任务仍是 completed；
- `run_backtest` 的同步报告映射成可访问的 report_url（以前只有 report_path，前端按钮拿不到地址）；
- 报告语言/标题走 report_i18n（不改 REST 的报告路径）。

外部依赖（取数、进程池、渲染、持久化）默认全部 mock；只有文件末尾一条用例真渲染 HTML。
"""

import asyncio
import json
import time
from pathlib import Path

import pandas as pd
import pytest

import quantgpt.mcp_server as mcp_server
from quantgpt import mcp_task_helper
from quantgpt.report_i18n import report_title
from quantgpt.task_filters import extract_report_summary
from quantgpt.task_store import tasks

ITEM_FIELDS = {
    "index", "expression", "status", "task_id", "ic", "ls_sharpe", "score", "grade",
    "report_status", "report_url", "error", "error_code", "retryable", "attempts",
}


def _returns(periods: int = 60) -> pd.Series:
    index = pd.bdate_range("2024-01-01", periods=periods)
    return pd.Series([0.001 * (i % 5 - 2) for i in range(periods)], index=index)


def _core_result(expression: str, *, report_path: str | None = None) -> dict:
    """与 test_mcp_run_batch 同一形状的 core，外加 T35 的私有 `_report_inputs`（pandas 对象）。"""
    ls = _returns()
    return {
        "expression": expression,
        "backtest": {"wq_brain": {"wq_sharpe": 1.25}},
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


def _install_core(monkeypatch, *, report_path: str | None = None) -> list[dict]:
    """把单条回测核心换成桩（带私有 _report_inputs），返回每次调用的 kwargs。"""
    calls: list[dict] = []

    async def fake_core(expression: str, **kwargs):
        calls.append({"expression": expression, **kwargs})
        return _core_result(expression, report_path=report_path)

    monkeypatch.setattr(mcp_server, "_execute_backtest_core", fake_core)
    return calls


@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


@pytest.fixture
def persist_calls(monkeypatch):
    """记录所有持久化调用（不落库），既能断言“被调了”，也能断言落库时的 report_status。"""
    calls: list[dict] = []

    async def fake_async(task_id, user_id, task_data, report_filename=None):
        result = task_data.get("result") or {}
        calls.append({
            "via": "async", "task_id": task_id, "user_id": user_id,
            "status": task_data.get("status"), "task_type": task_data.get("task_type"),
            "report_status": result.get("report_status"), "report_url": result.get("report_url"),
            "has_interpretation": "interpretation" in result,
            "report_filename": report_filename,
            "result_keys": sorted(result),
        })

    def fake_sync(task_id, user_id, task_data, report_filename=None):
        result = task_data.get("result") or {}
        calls.append({
            "via": "sync", "task_id": task_id, "user_id": user_id,
            "status": task_data.get("status"), "task_type": task_data.get("task_type"),
            "report_status": result.get("report_status"), "report_url": result.get("report_url"),
            "has_interpretation": "interpretation" in result,
            "report_filename": report_filename,
            "result_keys": sorted(result),
        })

    monkeypatch.setattr(mcp_server, "persist_task_to_db_async", fake_async)
    monkeypatch.setattr(mcp_server, "persist_task_to_db", fake_sync)
    monkeypatch.setattr(mcp_task_helper, "persist_task_to_db_async", fake_async)
    return calls


@pytest.fixture
def fake_render(monkeypatch, tmp_path):
    """把 HTML 渲染换成“写一个文件就返回路径”，并把报告目录重定向到 tmp（不污染真实 reports/）。"""
    box: dict = {"calls": []}

    def _render(ls_returns, **kwargs):
        box["calls"].append({"kwargs": kwargs, "ls_returns": ls_returns})
        stamp = len(box["calls"])
        path = tmp_path / f"backtest_report_2024010{stamp}_00000{stamp}.html"
        path.write_text("<html><body>fake report</body></html>", encoding="utf-8")
        return str(path)

    monkeypatch.setattr(mcp_server, "render_report_html", _render)
    monkeypatch.setattr(mcp_server, "_mcp_report_dir", lambda _user_id: tmp_path)
    box["dir"] = tmp_path
    return box


def _wait_for(predicate, timeout=15.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _plan(*expressions) -> str:
    return json.dumps(list(expressions))


def _walk_keys(value):
    """递归遍历结果里的所有字典键（group_returns 这类字典的键是数字，不是字符串）。"""
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str):
                yield key
            yield from _walk_keys(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _walk_keys(child)


def _task_result(task_id: str) -> dict:
    return (tasks.get(task_id) or {}).get("result") or {}


# ---------------------------------------------------------------------------
# 1) 私有 inputs 不进任务 JSON / 不落库
# ---------------------------------------------------------------------------


def test_public_core_strips_private_report_inputs():
    core = _core_result("rank(close)")
    assert "_report_inputs" in core
    public = mcp_server._public_core(core)
    assert "_report_inputs" not in public
    assert not any(key.startswith("_") for key in public)
    # 公共字段一个都不能少（报告/评分/参数都要留给调用方）
    assert {"backtest_summary", "metrics", "report_path", "report_status", "params"} <= set(public)
    json.dumps(public, ensure_ascii=False, default=str)  # 去掉私有字段后必须可序列化


@pytest.mark.asyncio
async def test_batch_task_json_and_db_payload_have_no_private_inputs(monkeypatch, persist_calls, fake_render):
    _install_core(monkeypatch)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)")))

    assert out["completed"] == 1
    assert "_report_inputs" not in out
    assert "_report_inputs" not in json.dumps(out, ensure_ascii=False, default=str)
    for item in out["items"]:
        assert "_report_inputs" not in item
        task_result = _task_result(item["task_id"])
        leaked = [key for key in _walk_keys(task_result) if key.startswith("_")]
        assert leaked == [], leaked
        json.dumps(task_result, ensure_ascii=False)  # 真落库前会被 JSON 化：私有 pandas 对象会炸
    persisted = [c for c in persist_calls if c["task_type"] == "backtest"]
    assert persisted, "每条任务都必须持久化过"
    for record in persisted:
        assert "_report_inputs" not in record["result_keys"]


def test_execute_backtest_core_returns_private_inputs_and_renders_into_user_report_dir(monkeypatch, tmp_path):
    """真实 `_execute_backtest_core`（只桩掉取数与进程池）：私有字段齐、同步报告写进 reports/<user_id>。"""
    fake_df = pd.DataFrame({
        "close": [1.0, 2.0, 3.0],
        "trade_date": pd.to_datetime(["2023-01-03", "2023-01-04", "2023-01-05"]),
    })
    ls = pd.Series([0.01, 0.02, -0.01], index=pd.bdate_range("2023-01-03", periods=3))
    strategy = pd.Series([0.02, 0.03, -0.02], index=pd.bdate_range("2023-01-03", periods=3))
    fake_backtest_result = {
        "strategy_returns": strategy, "ls_returns": ls, "ls_series": ls, "benchmark_nav": None,
        "long_short_sharpe": 0.5, "top_group_sharpe": 0.9,
        "monotonicity_score": 0.5, "spread": 0.01, "group_returns": {},
    }
    captured: dict = {}

    class FakeFuture:
        def result(self, timeout=None):
            return fake_backtest_result

    class FakeExecutor:
        def submit_cpu_work(self, fn, *args, **kwargs):
            return FakeFuture()

    def fake_generate_report(returns, **kwargs):
        captured["returns"] = returns
        captured["generate_report_kwargs"] = kwargs
        path = tmp_path / "backtest_report_sync.html"
        path.write_text("<html></html>", encoding="utf-8")
        return {"report_path": str(path), "metrics": {"sharpe": 1.0}}

    monkeypatch.setattr(mcp_server, "_fetch_data_for_market", lambda *_a, **_k: (fake_df, ["sh.600519"]))
    monkeypatch.setattr(mcp_server, "_enrich_with_fundamentals", lambda *_a, **_k: fake_df)
    monkeypatch.setattr(mcp_server, "get_executor", lambda: FakeExecutor())
    monkeypatch.setattr(mcp_server, "_fetch_benchmark_for_market", lambda *_a, **_k: None)
    monkeypatch.setattr(mcp_server, "generate_report", fake_generate_report)
    monkeypatch.setattr(mcp_server, "_mcp_report_dir", lambda user_id: tmp_path)

    core = asyncio.run(mcp_server._execute_backtest_core(
        "rank(close)", universe="hs300", start_date="2023-01-01", end_date="2023-06-30",
        n_groups=5, holding_period=5, benchmark_name="hs300", benchmark_source="paired",
        include_report=True,
    ))

    report_inputs = core["_report_inputs"]
    assert report_inputs["strategy_returns"] is strategy
    assert report_inputs["ls_returns"] is not None
    assert report_inputs["ls_series"] is not None
    assert captured["returns"] is strategy, "MCP 报告必须用 Top 组多头序列，不能再用多空序列"
    assert core["backtest_summary"]["strategy_sharpe"] == core["metrics"]["sharpe"]
    assert core["backtest_summary"]["strategy_kind"] == "top_group"
    assert "benchmark_returns" in report_inputs and "benchmark_nav" in report_inputs
    # 同步报告的落盘目录必须是 /api/v1/reports/ 服务的那个目录，否则 URL 取不到文件
    assert captured["generate_report_kwargs"]["output_dir"] == str(tmp_path)
    assert mcp_server._public_core(core)["report_status"] == "ready"


# ---------------------------------------------------------------------------
# 2) 评级落位：interpretation.rating == scoring.grade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_task_result_interpretation_rating_equals_scoring_grade(monkeypatch, persist_calls, fake_render):
    _install_core(monkeypatch)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)", "rank(open)")))

    assert out["completed"] == 2
    for item in out["items"]:
        assert item["status"] == "completed"
        assert ITEM_FIELDS <= set(item)
        task_result = _task_result(item["task_id"])
        assert task_result["interpretation"]["rating"] == task_result["scoring"]["grade"]
        assert task_result["interpretation"]["rating"] == item["grade"]
        assert task_result["wq_brain"]["wq_sharpe"] == 1.25
        assert task_result["interpretation"]["rating"] in {"A", "B", "C", "D"}
        # 列表过滤与 UI 读的是同一条链（task_filters 早已回退到 scoring.grade，UI 以前没有）
        summary = extract_report_summary({"task_id": item["task_id"], "status": "completed", "result": task_result})
        assert summary["grade"] == item["grade"]
        assert summary["score"] == pytest.approx(item["score"])


@pytest.mark.asyncio
async def test_batch_envelope_exposes_report_policy_and_validates_lang(monkeypatch, persist_calls, fake_render):
    _install_core(monkeypatch)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)")))
    assert out["report_mode"] == "async" and out["report_lang"] == "zh"

    out_sync = json.loads(await mcp_server.run_batch(
        plan_json=_plan("rank(open)"), include_report=True))
    assert out_sync["report_mode"] == "sync"

    skipped = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(high)"), async_report=False))
    assert skipped["report_mode"] == "skipped"

    bad = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(low)"), lang="日本語"))
    assert bad["ok"] is False and bad["total"] == 0 and bad["items"] == []
    assert bad["error_code"] == "validation" and bad["stage"] == "validate_args"


# ---------------------------------------------------------------------------
# 3) 异步报告：generating → ready（含 URL 与二次持久化）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_report_default_renders_in_background_and_persists_ready(monkeypatch, persist_calls, fake_render):
    _install_core(monkeypatch)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)")))
    item = out["items"][0]
    task_id = item["task_id"]

    # 交付给调用方的那一刻还在生成中：这是异步语义的一部分，不是 bug
    assert item["report_status"] == "generating"
    assert item["report_url"] is None

    assert _wait_for(lambda: _task_result(task_id).get("report_status") == "ready"), "后台报告没有变成 ready"
    task_result = _task_result(task_id)
    filename = task_result["report_url"].rsplit("/", 1)[-1]
    written = fake_render["dir"] / filename
    assert written.is_file()
    assert task_result["report_url"] == f"/api/v1/reports/{filename}"
    assert task_result["report_error"] is None
    assert task_result["interpretation"]["rating"] == task_result["scoring"]["grade"]

    assert tasks[task_id]["status"] == "completed"
    # 生成前写一次 generating，渲染完成后再写一次 ready（带 report_filename）
    records = [c for c in persist_calls if c["task_id"] == task_id]
    assert "generating" in [c["report_status"] for c in records]
    final = [c for c in records if c["via"] == "sync" and c["report_status"] == "ready"]
    assert final, "渲染完成后必须二次持久化"
    assert final[0]["report_filename"] == filename
    assert final[0]["report_url"] == task_result["report_url"]


@pytest.mark.asyncio
async def test_async_report_title_and_lang_come_from_report_i18n(monkeypatch, persist_calls, fake_render):
    _install_core(monkeypatch)

    await mcp_server.run_batch(plan_json=_plan("rank(close)"), lang="en")
    assert _wait_for(lambda: any(
        (_task_result(t).get("report_status") == "ready") for t in list(tasks)))

    kwargs = fake_render["calls"][0]["kwargs"]
    assert kwargs["lang"] == "en"
    assert kwargs["title_kind"] == mcp_server.MCP_REPORT_TITLE_KIND
    assert kwargs["title"] == report_title(mcp_server.MCP_REPORT_TITLE_KIND, "en")
    assert kwargs["periods_per_year"] == 252

    zh = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(open)")))
    assert _wait_for(lambda: _task_result(zh["items"][0]["task_id"]).get("report_status") == "ready")
    assert fake_render["calls"][-1]["kwargs"]["title"] == report_title(mcp_server.MCP_REPORT_TITLE_KIND, "zh")


@pytest.mark.asyncio
async def test_concurrent_reports_never_overwrite_each_other(monkeypatch, persist_calls, tmp_path):
    """报告文件名只精确到秒：两条同时渲染必须拿到两个不同文件、两份不同内容。"""
    _install_core(monkeypatch)
    same_name = "backtest_report_20240101_000000.html"
    state = {"n": 0}

    def same_second_render(ls_returns, *, output_dir, **kwargs):
        state["n"] += 1
        path = Path(output_dir) / same_name  # 渲染器自己给的命名撞了
        path.write_text(f"<html><body>report #{state['n']}</body></html>", encoding="utf-8")
        return str(path)

    monkeypatch.setattr(mcp_server, "render_report_html", same_second_render)
    monkeypatch.setattr(mcp_server, "_mcp_report_dir", lambda _user_id: tmp_path)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)", "rank(open)")))
    ids = [i["task_id"] for i in out["items"]]
    assert _wait_for(lambda: all(_task_result(t).get("report_status") == "ready" for t in ids))

    urls = [_task_result(t)["report_url"] for t in ids]
    assert len(set(urls)) == 2, urls
    bodies = [(tmp_path / url.rsplit("/", 1)[-1]).read_text(encoding="utf-8") for url in urls]
    assert all("report #" in body for body in bodies), bodies
    assert len(set(bodies)) == 2, "一份报告被另一条覆盖了"
    # 落盘名仍满足报告路由的 SAFE_FILENAME_RE（路由没改）
    from quantgpt.task_store import SAFE_FILENAME_RE

    for url in urls:
        assert SAFE_FILENAME_RE.match(url.rsplit("/", 1)[-1]), url


@pytest.mark.asyncio
async def test_render_failure_marks_report_failed_but_keeps_task_completed(monkeypatch, persist_calls, fake_render):
    _install_core(monkeypatch)
    boom = RuntimeError("quantstats 炸了")

    def failing_render(ls_returns, **kwargs):
        raise boom

    monkeypatch.setattr(mcp_server, "render_report_html", failing_render)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)")))
    task_id = out["items"][0]["task_id"]

    assert _wait_for(lambda: _task_result(task_id).get("report_status") == "failed")
    task_result = _task_result(task_id)
    assert task_result["report_url"] is None
    assert "quantstats" in task_result["report_error"]
    assert tasks[task_id]["status"] == "completed"
    assert task_result["metrics"]["sharpe"] == 1.1  # 指标不丢
    assert any(c["report_status"] == "failed" for c in persist_calls if c["task_id"] == task_id)


@pytest.mark.asyncio
async def test_report_timeout_override_is_honoured_and_rejects_bad_values(monkeypatch):
    monkeypatch.delenv("QUANTGPT_REPORT_TIMEOUT", raising=False)
    assert mcp_server._report_timeout_seconds() == mcp_server.DEFAULT_REPORT_TIMEOUT_SECONDS == 120.0
    monkeypatch.setenv("QUANTGPT_REPORT_TIMEOUT", "3")
    assert mcp_server._report_timeout_seconds() == 3.0
    monkeypatch.setenv("QUANTGPT_REPORT_TIMEOUT", "abc")
    assert mcp_server._report_timeout_seconds() == 120.0
    monkeypatch.setenv("QUANTGPT_REPORT_TIMEOUT", "0")
    assert mcp_server._report_timeout_seconds() == 120.0


# ---------------------------------------------------------------------------
# 4) 同步 / 跳过两条路
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_include_report_true_is_sync_ready_and_starts_no_background_render(
    monkeypatch, persist_calls, fake_render):
    report_path = str(Path("reports/00000000-0000-0000-0000-000000000099/backtest_report_sync.html"))
    _install_core(monkeypatch, report_path=report_path)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), include_report=True))
    item = out["items"][0]

    assert item["report_status"] == "ready"
    assert item["report_url"] == "/api/v1/reports/backtest_report_sync.html"
    task_result = _task_result(item["task_id"])
    assert task_result["report_status"] == "ready"
    assert task_result["report_url"] == item["report_url"]
    # 已经同步渲染过了，不能再起后台线程重复渲染
    assert fake_render["calls"] == []
    assert [c for c in persist_calls if c["task_id"] == item["task_id"] and c["report_status"] == "generating"] == []


@pytest.mark.asyncio
async def test_async_report_false_skips_report_without_render(monkeypatch, persist_calls, fake_render):
    _install_core(monkeypatch)

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), async_report=False))
    item = out["items"][0]

    assert item["report_status"] == "skipped" and item["report_url"] is None
    task_result = _task_result(item["task_id"])
    assert task_result["report_status"] == "skipped" and task_result["report_url"] is None
    assert fake_render["calls"] == []
    assert task_result["interpretation"]["rating"] == item["grade"]  # 评级与报告开关无关


@pytest.mark.asyncio
async def test_ledger_resume_carries_previous_report_fields(monkeypatch, persist_calls, fake_render, tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps({
        "key": "placeholder", "status": "completed", "task_id": "oldtask", "grade": "B",
        "report_status": "ready", "report_url": "/api/v1/reports/old.html",
    }) + "\n", encoding="utf-8")

    entries = mcp_server.normalize_batch_plan(_plan("rank(close)"))
    monkeypatch.setattr(mcp_server, "read_batch_ledger", lambda _path: {entries[0]["key"]: json.loads(ledger.read_text())})

    out = json.loads(await mcp_server.run_batch(plan_json=_plan("rank(close)"), ledger_path=str(ledger)))
    item = out["items"][0]

    assert item["status"] == "skipped_existing"
    assert item["report_status"] == "ready"
    assert item["report_url"] == "/api/v1/reports/old.html"
    assert out["resumed"] == 1


# ---------------------------------------------------------------------------
# 5) run_backtest：同步报告 → report_url / ready / 评级
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_backtest_result_has_report_url_ready_and_rating(monkeypatch, persist_calls):
    report_path = "C:\\ptrade\\tools\\QuantGPT\\reports\\00000000-0000-0000-0000-000000000099\\backtest_report_20240101_000001.html"
    _install_core(monkeypatch, report_path=report_path)

    out = json.loads(await mcp_server.run_backtest("rank(close)"))

    assert out["report_path"] == report_path
    assert out["report_url"] == "/api/v1/reports/backtest_report_20240101_000001.html"
    assert out["report_status"] == "ready"
    assert out["report_error"] is None
    assert out["interpretation"]["rating"] == out["scoring"]["grade"]
    assert out["interpretation"]["rating"] in {"A", "B", "C", "D"}
    assert {"metrics", "backtest_summary", "anti_overfit", "params"} <= set(out)
    assert "_report_inputs" not in json.dumps(out, ensure_ascii=False, default=str)

    records = [c for c in persist_calls if c["task_type"] == "backtest"]
    assert records, "run_backtest 也必须落库"
    final = records[-1]
    assert final["report_status"] == "ready"
    assert final["report_url"] == out["report_url"]
    assert final["has_interpretation"] is True
    assert "_report_inputs" not in final["result_keys"]
    assert tasks[final["task_id"]]["status"] == "completed"


@pytest.mark.asyncio
async def test_score_factor_stays_report_free_but_keeps_rating(monkeypatch, persist_calls, fake_render):
    _install_core(monkeypatch)

    out = json.loads(await mcp_server.score_factor("rank(close)"))

    assert out["report_rendered"] is False
    assert "report_url" not in out
    assert out["interpretation"]["rating"] == out["grade"]
    assert fake_render["calls"] == []


# ---------------------------------------------------------------------------
# 6) 真实渲染探针：真的写出可下载的 HTML（默认跑，约 2-4s）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_render_writes_downloadable_html_for_dev_user(monkeypatch, persist_calls, tmp_path):
    """不走 mock 的渲染：验证 report_url 指向的文件确实存在且非空（前端按钮点下去有内容）。"""
    core = _core_result("rank(close)")
    core["report_status"] = "generating"
    task_id = await mcp_server.start_mcp_task("backtest", "rank(close)", {"universe": "hs300"})
    tasks[task_id]["status"] = "completed"
    tasks[task_id]["result"] = {"metrics": core["metrics"], "scoring": {"grade": "B"},
                               "interpretation": {"rating": "B"}}

    monkeypatch.setattr(mcp_server, "_mcp_report_dir", lambda _user_id: tmp_path)
    thread = await mcp_server._schedule_mcp_report(task_id, core, "zh")
    assert thread is not None
    thread.join(180)

    result = _task_result(task_id)
    assert result["report_status"] == "ready", result.get("report_error")
    filename = result["report_url"].rsplit("/", 1)[-1]
    written = tmp_path / filename
    assert written.is_file() and written.stat().st_size > 1000
    body = written.read_text(encoding="utf-8")
    assert "<html" in body.lower()
    assert report_title(mcp_server.MCP_REPORT_TITLE_KIND, "zh") in body

@pytest.mark.asyncio
async def test_mcp_research_instruction_and_original_expression_are_archived(monkeypatch, persist_calls):
    _install_core(monkeypatch)
    result = json.loads(await mcp_server.run_backtest(
        "rank(close)", start_date="2024-01-01", end_date="2024-03-31",
        research_instruction="检验横截面排序",
    ))
    assert "error" not in result
    (task,) = tasks.values()
    assert task["params"]["research_instruction"] == "检验横截面排序"
    assert task["params"]["expression_original"] == "rank(close)"
    assert task["params"]["source"] == "mcp"


@pytest.mark.asyncio
async def test_mcp_batch_instruction_is_inherited_and_overridden(monkeypatch, persist_calls):
    _install_core(monkeypatch)
    result = json.loads(await mcp_server.run_batch(
        json.dumps(["rank(close)", {"expression": "rank(open)", "research_instruction": "单独验证开盘价"}]),
        start_date="2024-01-01", end_date="2024-03-31", async_report=False,
        research_instruction="批量比较价格因子",
    ))
    assert result["ok"]
    assert [tasks[item["task_id"]]["params"]["research_instruction"] for item in result["items"]] == [
        "批量比较价格因子", "单独验证开盘价",
    ]

@pytest.mark.asyncio
async def test_completion_recovers_mcp_provenance_from_storage(monkeypatch, persist_calls):
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from quantgpt import db

    params = {"source": "mcp", "research_instruction": "Research the open",
              "expression_original": "rank(open)"}

    class Session:
        async def get(self, model, task_id):
            assert task_id == "evicted"
            return SimpleNamespace(params=params, task_type="backtest", expression="rank(open)",
                                   created_at=datetime(2026, 12, 7, 12), session_id=None,
                                   user_id=mcp_task_helper._DEV_USER_ID_STR)

    @asynccontextmanager
    async def session():
        yield Session()

    monkeypatch.setattr(db, "_get_session_factory", lambda: session)
    await mcp_task_helper.complete_mcp_task("evicted", {"metrics": {"sharpe": 1.0}})
    assert tasks["evicted"]["params"] == params
    assert tasks["evicted"]["task_type"] == "backtest"
    assert tasks["evicted"]["created_at"] == datetime(2026, 12, 7, 12, tzinfo=timezone.utc).timestamp()
