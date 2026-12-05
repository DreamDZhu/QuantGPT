"""T15 真实探针：本地 PIT 面板 + 真实 ``rank(ts_delta(roe, 60))`` 回测。

默认 skip。运行方式：

    INTEGRATION=1 .venv/Scripts/python.exe -m pytest tests/test_pit_fundamentals_real_probe.py -q -s

可选 QUANTGPT_BASE_URL（默认 http://127.0.0.1:8003，真实服务 + 真实行情镜像 + 真实面板）。

探针做四件事（都不 mock）：
1. 真实面板可用、有 roe_ttm，且 2023–2024 窗口的覆盖率判定能给出可用报告期；
2. **无未来函数抽查**（5 只票）：每条 PIT 记录的生效日必须晚于它的公告日；
   某报告期公告日**前一天**能取到的值必须还是上一报告期的值；
3. 真实回测 ``rank(ts_delta(roe, 60))``（hs300，2023-01-01→2024-12-31）跑到 completed，
   且 IC/分组收益这些指标非空——引擎当时的备用源 baostock 处于本地冻结期，
   能完成本身就说明走的是本地面板；
4. roe 取不到时（面板被重定向到空目录 + source=pit）必须给可读的双语文案。
"""
from __future__ import annotations

import os
import time
from collections.abc import Mapping

import pandas as pd
import pytest

try:
    from httpx import Client
except ImportError:  # pragma: no cover
    Client = None

from quantgpt import pit_fundamentals as pf
from quantgpt.fundamental_data import enrich_market_data
from quantgpt.pit_fundamentals import FundamentalDataUnavailable

pytestmark = [
    pytest.mark.skipif(
        not (os.environ.get("INTEGRATION") == "1" or os.environ.get("XY_INTEGRATION") == "1"),
        reason="真实探针：需要本机 PIT 面板 / 运行中的服务（INTEGRATION=1 才跑）",
    ),
]

BASE = os.environ.get("QUANTGPT_BASE_URL", "http://127.0.0.1:8003").rstrip("/")
WINDOW = ("2023-01-01", "2024-12-31")
EXPRESSION = "rank(ts_delta(roe, 60))"
TASK_TIMEOUT_S = 900.0
SAMPLE_CODES = 5


# ─── 1. 面板可用性与 roe_ttm 覆盖率 ────────────────────────────────


def test_real_panel_is_ready_and_roe_ttm_is_usable() -> None:
    status = pf.panel_status()
    assert status["available"] is True, f"PIT 面板不可用: {status['reason']}"
    assert "roe_ttm" in status["indicators"], status["indicators"]
    assert status["window"][0] <= 20230101 and status["window"][1] >= 20241231, status["window"]

    report = pf.indicator_coverage_report("roe_ttm", *WINDOW)
    assert report["reason"] is None, report["reason"]
    assert report["usable_periods"], "2023–2024 没有任何覆盖率达标的报告期"
    # 只对请求窗口内的报告期做阈值断言；lookback 的早期期次只作种子，可能样本极少
    in_window = [p for p in report["usable_periods"] if p >= WINDOW[0].replace("-", "")]
    assert in_window, report["usable_periods"]
    worst = min(report["periods"][p]["coverage"] for p in in_window)
    assert worst >= pf.COVERAGE_THRESHOLD
    # meta 的 usable 判定必须被采信（而不是被本地估算覆盖）
    meta_sources = {info["coverage_source"] for info in report["periods"].values()}
    assert "meta" in meta_sources, f"meta.json 没被采信: {meta_sources}"


# ─── 2. 无未来函数抽查（5 只票） ───────────────────────────────────


def _sample_codes(frame: pd.DataFrame, need: int) -> list[str]:
    """确定性抽样：取 roe_ttm 期次最多的前 N 只（不用随机，结果可复现）。"""
    roe = frame[frame["indicator"] == "roe_ttm"]
    counts = roe.groupby("code")["report_period"].nunique().sort_values(ascending=False)
    picked = [str(code) for code, n in counts.items() if n >= 3][:need]
    assert len(picked) >= need, f"可抽查的票不足: {len(picked)}"
    return picked


def test_real_panel_has_no_lookahead_for_five_codes() -> None:
    frame = pf.load_panel()
    assert frame is not None and len(frame) > 0
    roe = frame[frame["indicator"] == "roe_ttm"].copy()
    assert len(roe) > 0

    # 全局不变式：任何记录的生效日都必须严格晚于公告日（公告当天还没有这条数据）
    bad = roe[roe["trade_date"] <= roe["ann_date"]]
    assert len(bad) == 0, f"生效日不晚于公告日的记录 {len(bad)} 条，样例:\n{bad.head(5).to_string()}"

    checked_pairs = 0
    for code in _sample_codes(roe, SAMPLE_CODES):
        rows = roe[roe["code"] == code].sort_values("trade_date")
        periods = (
            rows.groupby("report_period")
            .agg(ann_date=("ann_date", "min"), first_effective=("trade_date", "min"))
            .sort_index()
        )
        ordered = list(periods.index)
        for i in range(1, len(ordered)):
            prev_period, cur_period = ordered[i - 1], ordered[i]
            ann = int(periods.loc[cur_period, "ann_date"])
            first_effective = int(periods.loc[cur_period, "first_effective"])
            # ① 本期数据不可能在公告日或之前出现
            assert first_effective > ann, f"{code} {cur_period}: 生效日 {first_effective} 不晚于公告日 {ann}"
            # ② 公告日**前一天**能取到的值仍然是上一期（取上一期最近一条生效记录）
            prior = rows[rows["trade_date"] < ann]
            assert len(prior) > 0, f"{code} {cur_period}: 公告日前没有任何可得值"
            last_visible = prior.iloc[-1]
            assert str(last_visible["report_period"]) == str(prev_period), (
                f"{code}@公告{ann} 前一天取到的是 {last_visible['report_period']}，期望上一期 {prev_period}"
            )
            assert int(last_visible["trade_date"]) <= ann, "可得值必须来自公告日之前的记录"
            checked_pairs += 1
    assert checked_pairs >= SAMPLE_CODES, f"抽查到的 (票, 期次) 对太少: {checked_pairs}"


# ─── 3. 真实回测 ───────────────────────────────────────────────────


@pytest.mark.skipif(Client is None, reason="需要 httpx")
def test_real_backtest_rank_ts_delta_roe_60_completes() -> None:
    assert Client is not None
    payload = {
        "prompt": EXPRESSION,
        "universe": "hs300",
        "start_date": WINDOW[0],
        "end_date": WINDOW[1],
        "n_groups": 5,
        "holding_period": 5,
        "benchmark": "sh000001",
        "lang": "zh",
    }
    with Client(base_url=BASE, timeout=30.0) as c:
        health = c.get("/api/v1/health")
        assert health.status_code == 200, f"服务不可用: {BASE} {health.status_code}"

        resp = c.post("/api/v1/auto_backtest", json=payload)
        assert resp.status_code == 202, resp.text
        task_id = resp.json()["task_id"]

        deadline = time.time() + TASK_TIMEOUT_S
        task: dict = {}
        while time.time() < deadline:
            got = c.get(f"/api/v1/tasks/{task_id}")
            assert got.status_code == 200, got.text
            task = got.json()
            if task.get("status") in ("completed", "failed", "cancelled"):
                break
            time.sleep(3.0)

        assert task.get("status") == "completed", (
            f"任务未完成: status={task.get('status')} error={task.get('error')}"
        )
        error = task.get("error") or ""
        assert "内部错误" not in error, error

    result = task.get("result") or {}
    summary = result.get("backtest_summary") or {}
    metrics = result.get("metrics") or {}
    assert summary, "result.backtest_summary 为空"
    assert metrics, "result.metrics 为空"
    groups = summary.get("group_returns")
    # 真实契约：group_returns 是 {index: {group, mean_return, ...}} 的映射（旧实现可能是 list）
    assert isinstance(groups, (Mapping, list)) and len(groups) == payload["n_groups"], groups
    # roe 真的进了因子：IC 必须算出来了（全 NaN 因子不会有非零 IC）
    import math

    ics = [summary.get("ic_mean"), summary.get("rank_ic_mean")]
    assert any(v is not None and math.isfinite(float(v)) and abs(float(v)) > 1e-9 for v in ics), (
        f"IC 全为零/缺失，roe 很可能没进因子: {ics}"
    )
    assert task.get("expression") == EXPRESSION, task.get("expression")


# ─── 4. roe 取不到时的错误文案 ─────────────────────────────────────


def test_real_roe_unavailable_message_is_readable(monkeypatch, tmp_path) -> None:
    """面板没就绪 + 指定只用 PIT：报错必须点名 roe 并说清「面板未就绪」，不是内部错误。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "pit")
    monkeypatch.delenv("QUANTGPT_FUNDAMENTAL_SOURCE", raising=False)
    pf.clear_panel_cache()

    market = pd.DataFrame({
        "stock_code": ["sh.600519"] * 3,
        "trade_date": pd.to_datetime(["2023-01-03", "2023-01-04", "2023-01-05"]),
        "close": [10.0, 11.0, 12.0],
    })
    with pytest.raises(FundamentalDataUnavailable) as exc:
        enrich_market_data(market, {"roe"}, ["sh.600519"], *WINDOW)
    text = str(exc.value)
    assert "基本面字段不可用" in text and "roe" in text
    assert "PIT 面板未就绪" in text
    assert "[EN]" in text and "fundamental" in text.lower()
    assert "内部错误" not in text
    assert exc.value.fields == ("roe",)
    pf.clear_panel_cache()
