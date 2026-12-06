"""T28 阶段 B/C 真实探针：新指标确实落进 PIT 面板，且逐值等于它声称的公式。

默认 skip。运行方式：

    INTEGRATION=1 .venv/Scripts/python.exe -m pytest tests/test_pit_absolutes_real_probe.py -q -s

真实路径，不 mock：读 `G:/ptrade/data/xingyao/fundamentals_pit/panel.parquet` 与
`G:/ptrade/data/xingyao/financials/balance_sheet.parquet`（阶段 B 重建之后的面板）。

判据（计划_PIT字段补齐_v1 §6 验收）：
- 11 个新指标都有行、覆盖代码数不低于同口径旧指标（同一批报表行派生出来的，缺一段就是漏了）；
- 派生指标逐值等于公式：``nav==equity``、``equity_multiplier==assets/equity``、
  ``dupont_roe==roe_ttm``（同一个公式，必须逐值相同）、``dupont_asset_turn==asset_turnover_ttm``、
  ``yoy_*==本期/同季度上年同期-1``；
- ``total_share`` 必须命中该报告期 balance_sheet 的 CAP_STOCK 原值（不换算、不平均）；
- 真实 hs300 样本请求 ps/net_profit/revenue/equity_multiplier/nav：不触发 baostock，
  ``fields_baostock=[]``，ps 等于 面板市值 / 面板 revenue_ttm。
"""
from __future__ import annotations

import logging
import os
import re

import numpy as np
import pandas as pd
import pytest

pytestmark = [
    pytest.mark.skipif(
        not (os.environ.get("INTEGRATION") == "1" or os.environ.get("XY_INTEGRATION") == "1"),
        reason="真实探针：需要重建后的 PIT 面板（INTEGRATION=1 才跑）",
    ),
]

START, END = "2023-01-01", "2023-06-30"
PROBE_PERIODS = ("20221231", "20230331")  # 公告日落在探针窗口内，面板里一定有生效行
SAMPLE_SIZE = 20

NEW_INDICATORS: tuple[str, ...] = (
    "revenue_ttm", "net_profit_ttm", "equity", "assets", "total_share",
    "nav", "equity_multiplier", "dupont_roe", "dupont_asset_turn",
    "yoy_asset", "yoy_equity",
)
#: 新指标 ↔ 同口径的既有指标（同一批报表行派生，覆盖代码数不应明显更低）
PEERS: dict[str, str] = {
    "equity": "bps",
    "assets": "debt_ratio",
    "total_share": "bps",
    "revenue_ttm": "asset_turnover_ttm",
    "net_profit_ttm": "roe_ttm",
    "nav": "bps",
    "equity_multiplier": "debt_ratio",
    "dupont_roe": "roe_ttm",
    "dupont_asset_turn": "asset_turnover_ttm",
}
#: 同比字段的分母不是「有本期报表的代码」，而是「本期与上年同期都有报表的代码」：
#: 缺上年同期必须是 NaN（计划写死不填 0），所以它相对「有本期数据的代码」天然低几个百分点。
YOY_BASE: dict[str, str] = {"yoy_equity": "equity", "yoy_asset": "assets"}

LOG_LINES: list[str] = []


def _digits6(code: str) -> str:
    return re.sub(r"\D", "", str(code))[-6:]


def _panel(indicators: tuple[str, ...], periods: tuple[str, ...]) -> pd.DataFrame:
    from quantgpt import fundamental_history as fh

    path = fh.panel_path()
    if not path.exists():
        pytest.skip(f"PIT 面板不存在（先跑 scripts/ops/rebuild_pit_panel.py）：{path}")
    frame = pd.read_parquet(
        path,
        columns=["code", "indicator", "value", "ann_date", "report_period", "trade_date"],
        filters=[("indicator", "in", list(indicators)), ("report_period", "in", list(periods))],
    )
    if frame.empty:
        pytest.skip("面板里没有这些指标/报告期（阶段 B 还没重建？）")
    frame["code"] = frame["code"].astype(str).map(_digits6)
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    return frame


def _latest_row(frame: pd.DataFrame, indicator: str, period: str) -> pd.DataFrame:
    """每个代码在该报告期的最后一行（同报告期只保留最早公告，这里取唯一那行）。"""
    sub = frame[(frame["indicator"] == indicator) & (frame["report_period"] == period)]
    return sub.drop_duplicates(subset=["code"], keep="first")


def _prev_year_period(period: str) -> str:
    return f"{int(period[:4]) - 1}{period[4:]}"


def test_stage_b_indicators_are_in_the_panel_with_real_coverage() -> None:
    # 对照指标（bps/debt_ratio/roe_ttm/asset_turnover_ttm）与上年同期也必须一起读出来
    periods = tuple(PROBE_PERIODS) + tuple(_prev_year_period(p) for p in PROBE_PERIODS)
    needed = tuple(sorted({*PEERS, *PEERS.values(), *YOY_BASE, *YOY_BASE.values()}
                          | set(NEW_INDICATORS)))
    frame = _panel(needed, periods)
    rows: list[str] = []
    for period in PROBE_PERIODS:
        for indicator, peer in PEERS.items():
            new = _latest_row(frame, indicator, period)["value"].dropna()
            base = _latest_row(frame, peer, period)["value"].dropna()
            if base.shape[0] < 500:
                pytest.skip(f"{peer}@{period} 对照样本太少（{base.shape[0]} 码），无法判覆盖率")
            ratio = new.shape[0] / base.shape[0]
            rows.append(f"  {period} {indicator}: codes={new.shape[0]} "
                        f"peer={peer}({base.shape[0]}) coverage={ratio:.3f}")
            assert ratio >= 0.95, f"{indicator}@{period} 只覆盖 {ratio:.1%} 的 {peer} 代码"
        for indicator, base in YOY_BASE.items():
            prev_period = _prev_year_period(period)
            have_cur = set(_latest_row(frame, base, period).dropna(subset=["value"])["code"])
            have_prev = set(_latest_row(frame, base, prev_period).dropna(subset=["value"])["code"])
            got = set(_latest_row(frame, indicator, period).dropna(subset=["value"])["code"])
            denominator = have_cur & have_prev
            if len(denominator) < 500:
                pytest.skip(f"{base}@{period}∩{prev_period} 样本太少（{len(denominator)} 码）")
            ratio = len(got & denominator) / len(denominator)
            rows.append(f"  {period} {indicator}: codes={len(got)} 有上年同期={len(denominator)} "
                        f"coverage={ratio:.3f}（相对有本期数据的 {len(have_cur)} 码 = "
                        f"{len(got) / max(len(have_cur), 1):.3f}）")
            assert ratio >= 0.95, f"{indicator}@{period} 对「有上年同期报表」的代码只覆盖 {ratio:.1%}"
            # 不许有无中生有的同比值
            stray = got - have_cur
            assert not stray, f"{indicator}@{period} 有 {len(stray)} 个代码没有本期绝对额却有同比值"
    print("[t28-probe] 新指标覆盖率（对照同口径既有指标 / 有上年同期的代码）:\n" + "\n".join(rows))


def test_derived_indicators_match_their_formulas_row_by_row() -> None:
    frame = _panel(
        ("equity", "assets", "nav", "equity_multiplier", "dupont_roe", "roe_ttm",
         "dupont_asset_turn", "asset_turnover_ttm", "total_share"),
        PROBE_PERIODS,
    )
    checked = 0
    for period in PROBE_PERIODS:
        equity = _latest_row(frame, "equity", period).set_index("code")["value"]
        assets = _latest_row(frame, "assets", period).set_index("code")["value"]
        checks = (
            ("nav", _latest_row(frame, "nav", period), equity, "same"),
            ("equity_multiplier", _latest_row(frame, "equity_multiplier", period),
             (assets / equity.where(equity != 0)), "ratio"),
            ("dupont_roe", _latest_row(frame, "dupont_roe", period),
             _latest_row(frame, "roe_ttm", period).set_index("code")["value"], "same"),
            ("dupont_asset_turn", _latest_row(frame, "dupont_asset_turn", period),
             _latest_row(frame, "asset_turnover_ttm", period).set_index("code")["value"], "same"),
        )
        for indicator, got_frame, want, _kind in checks:
            got = got_frame.drop_duplicates(subset=["code"]).set_index("code")["value"]
            joined = pd.concat([got.rename("got"), want.rename("want")], axis=1, join="inner")
            both = joined[np.isfinite(joined["got"]) & np.isfinite(joined["want"])]
            if both.empty:
                continue
            bad = ~np.isclose(both["got"], both["want"], rtol=1e-9, atol=1e-12)
            assert not bad.any(), (
                f"{indicator}@{period} 有 {int(bad.sum())} 行与公式不符，例：\n"
                f"{both[bad].head(5)}")
            checked += len(both)
    print(f"[t28-probe] nav/equity_multiplier/dupont_* 逐值等于公式：{checked} 行通过")
    assert checked > 5000, f"可逐值比对的行数太少：{checked}"


def test_yoy_fields_use_the_same_quarter_of_last_year() -> None:
    periods = tuple(PROBE_PERIODS) + tuple(_prev_year_period(p) for p in PROBE_PERIODS)
    frame = _panel(("equity", "assets", "yoy_equity", "yoy_asset"), periods)
    checked = 0
    for period in PROBE_PERIODS:
        prev = _prev_year_period(period)
        for indicator, base in (("yoy_equity", "equity"), ("yoy_asset", "assets")):
            cur = _latest_row(frame, base, period).set_index("code")["value"]
            prior = _latest_row(frame, base, prev).set_index("code")["value"]
            got = _latest_row(frame, indicator, period).set_index("code")["value"]
            want = cur / prior.where(prior != 0) - 1.0
            joined = pd.concat([got.rename("got"), want.rename("want")], axis=1, join="inner")
            both = joined[np.isfinite(joined["got"]) & np.isfinite(joined["want"])]
            if both.empty:
                continue
            bad = ~np.isclose(both["got"], both["want"], rtol=1e-9, atol=1e-9)
            assert not bad.any(), (
                f"{indicator}@{period} 对 {prev} 的同比有 {int(bad.sum())} 行不符，例：\n"
                f"{both[bad].head(5)}")
            checked += len(both)
    print(f"[t28-probe] yoy_equity/yoy_asset = 本期/上年同期-1：{checked} 行通过")
    assert checked > 3000, f"可逐值比对的行数太少：{checked}"


def test_total_share_is_the_balance_sheet_capital_stock() -> None:
    from quantgpt import fundamental_history as fh

    frame = _panel(("total_share",), PROBE_PERIODS)
    raw_path = fh.financials_dir() / "balance_sheet.parquet"
    if not raw_path.exists():
        pytest.skip(f"原始报表不存在：{raw_path}")
    # 落盘的报表已按「合并报表实际数」过滤过（IS_CALCULATION 列不落库），这里只再确认 STATEMENT_TYPE=1
    raw = pd.read_parquet(
        raw_path,
        columns=["code", "REPORTING_PERIOD", "ANN_DATE", "CAP_STOCK", "STATEMENT_TYPE"],
        filters=[("REPORTING_PERIOD", "in", list(PROBE_PERIODS))],
    )
    raw["code"] = raw["code"].astype(str).map(_digits6)
    raw = raw[raw["STATEMENT_TYPE"].astype(str).eq("1") & raw["CAP_STOCK"].notna()]
    if raw.empty:
        pytest.skip("原始表里没有可用的 CAP_STOCK")
    allowed = raw.groupby(["code", "REPORTING_PERIOD"])["CAP_STOCK"].apply(lambda s: {round(float(v), 6) for v in s})

    checked = 0
    for period in PROBE_PERIODS:
        panel_rows = _latest_row(frame, "total_share", period)
        for code, value in zip(panel_rows["code"], panel_rows["value"]):
            options = allowed.get((code, period))
            if not options or not np.isfinite(value):
                continue
            assert round(float(value), 6) in options, (
                f"{code}@{period} total_share={value} 不在该期 CAP_STOCK 候选 {sorted(options)[:5]}")
            checked += 1
    print(f"[t28-probe] total_share == balance_sheet.CAP_STOCK：{checked} 行通过")
    assert checked > 1000, f"可比对的行数太少：{checked}"


@pytest.fixture()
def enriched_stage_b(monkeypatch):
    """真实 hs300 样本 + 真实面板：请求阶段 B/C 的字段，看取源计划与 ps 的逐值。"""
    monkeypatch.setenv("QUANTGPT_DATA_SOURCE", "mirror")
    monkeypatch.setenv("QUANTGPT_PRICE_ADJ", "qfq")
    monkeypatch.setenv("QUANTGPT_OFFLINE", "1")
    monkeypatch.delenv("QUANTGPT_FUNDAMENTALS_SOURCE", raising=False)

    from quantgpt import fundamental_data as fd
    from quantgpt import universe_service
    from quantgpt.market_data import MarketDataFetcher

    members = universe_service.members("hs300", END) or []
    if len(members) < 50:
        pytest.skip("hs300 时点成分缓存不可用")
    codes = list(members[:: max(1, len(members) // SAMPLE_SIZE)])[:SAMPLE_SIZE]
    market_df = MarketDataFetcher().fetch_stocks(codes, START, END)
    assert market_df is not None and len(market_df) > 0, "真实镜像没有取到行情"

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            LOG_LINES.append(record.getMessage())

    handler = _Capture(level=logging.INFO)
    root = logging.getLogger("quantgpt")
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    fields = {"ps", "net_profit", "revenue", "equity_multiplier", "nav"}
    try:
        out = fd.enrich_market_data(market_df, fields, codes, START, END)
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)
    return out, codes


def test_stage_b_fields_enrich_without_any_baostock(enriched_stage_b) -> None:
    out, _codes = enriched_stage_b
    joined = "\n".join(LOG_LINES)
    assert "Fetching fundamentals" not in joined, "阶段 B 之后这些字段不该再触发 baostock 逐码取数"
    assert "[baostock]" not in joined
    assert "fields_baostock=[]" in joined, joined
    for column in ("ps", "net_profit", "revenue", "equity_multiplier", "nav"):
        assert column in out.columns, f"{column} 没有增列"
        valid = pd.to_numeric(out[column], errors="coerce")
        assert valid.notna().any(), f"{column} 全空"
        n = int(valid.notna().sum())
        print(f"[t28-probe] {column}: {n} 行有值，中位 {float(valid.dropna().median()):.6g}")


def test_ps_equals_panel_market_cap_over_panel_revenue_ttm(enriched_stage_b) -> None:
    out, codes = enriched_stage_b
    revenue = _panel(("revenue_ttm",), ("20221231", "20230331", "20220930", "20220630"))
    checked = 0
    for code in codes:
        six = _digits6(code)
        sub = out[out["stock_code"].astype(str).str.endswith(six)].copy()
        if sub.empty:
            continue
        sub["d"] = pd.to_datetime(sub["trade_date"]).dt.strftime("%Y%m%d").astype("int64")
        ps = pd.to_numeric(sub["ps"], errors="coerce").to_numpy("float64")
        mv = pd.to_numeric(sub["total_mv"], errors="coerce").to_numpy("float64")
        known = revenue[revenue["code"] == six]
        if known.empty or not np.isfinite(ps).any():
            continue
        # 每个 ps 值都必须等于 当日市值 / 面板里某个 revenue_ttm（不猜、不换算）
        wanted = known["value"].to_numpy("float64")
        ok = np.isfinite(ps) & np.isfinite(mv)
        diffs = np.min(np.abs(mv[ok][:, None] / wanted[None, :] - ps[ok][:, None]), axis=1)
        assert diffs.size and diffs.max() < 1e-6, (
            f"{six}: ps 与 市值/面板 revenue_ttm 不符，最大偏差 {diffs.max():.2e}")
        checked += int(ok.sum())
    print(f"[t28-probe] ps == total_mv / 面板 revenue_ttm：{checked} 行通过")
    assert checked > 200, f"可逐值比对的行数太少：{checked}"
