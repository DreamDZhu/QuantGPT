"""T28 阶段 A 真实探针：pe/pb/total_share/float_share/dividend_yield 对照 stockdb 面板逐值。

默认 skip。运行方式：

    INTEGRATION=1 .venv/Scripts/python.exe -m pytest tests/test_fundamental_local_derivation_real_probe.py -q -s

真实路径，不 mock：真实镜像日线（G:/ptrade/data/mirror/daily）+ 真实 PIT 面板
（G:/ptrade/data/xingyao/fundamentals_pit/panel.parquet）+ 真实沪深300 时点成分缓存。

对照口径（计划_PIT字段补齐_v1 §1 验收）：
- ``pe``/``pb`` 与面板列 ``pe_ttm``/``pb`` **逐值一致**（抽样 20 码 × 2023-01-01→2023-06-30）；
- ``total_share`` = ``total_mv / raw_close``、``float_share`` = ``float_mv / raw_close``（相对误差 <1e-6）；
- ``dividend_yield`` × raw_close 必须命中该码在 PIT 面板里的某个 dps_ttm 值（用原始价，不是复权价）；
- 全程不联网、不触发 baostock（日志里没有 ``Fetching fundamentals``），三分组日志齐。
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
        reason="真实探针：需要本机 stockdb 镜像 + PIT 面板（INTEGRATION=1 才跑）",
    ),
]

START, END = "2023-01-01", "2023-06-30"
SAMPLE_SIZE = 20
FIELDS = ("pe", "pb", "total_share", "float_share", "dividend_yield")

#: 增列全过程的日志（各用例共用，用来证明没走慢链路）
LOG_LINES: list[str] = []


def _digits6(code: str) -> str:
    return re.sub(r"\D", "", str(code))[-6:]


def _hs300_sample() -> list[str]:
    """从真实沪深300 时点成分里确定性地抽 20 只（跨段取样，不是列表前 20）。"""
    from quantgpt import universe_service

    members = universe_service.members("hs300", END) or []
    if len(members) < 50:
        pytest.skip("hs300 时点成分缓存不可用（先跑一次成分回填）")
    step = max(1, len(members) // SAMPLE_SIZE)
    return list(members[::step])[:SAMPLE_SIZE]


def _read_daily_mirror(code: str, columns: list[str] | None = None) -> pd.DataFrame | None:
    """直读 stockdb 镜像日线（引擎之外的第二只眼睛），date 归一成 int。"""
    from quantgpt.market_data import _mirror_file_path

    path = _mirror_file_path(code)
    if path is None or not path.exists():
        return None
    frame = pd.read_parquet(path, columns=columns) if columns else pd.read_parquet(path)
    frame["date"] = pd.to_numeric(frame["date"], errors="coerce")
    return frame


def _join_out(out: pd.DataFrame, code: str, raw: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """把镜像原始列贴到增列后的帧上；一律加 ``pnl_`` 前缀：引擎侧已经有 close/raw_close/pb 这些同名列。"""
    mine = out[out["stock_code"].astype(str) == str(code)].copy()
    if mine.empty:
        return mine
    mine["d"] = pd.to_datetime(mine["trade_date"]).dt.strftime("%Y%m%d").astype("int64")
    right = raw[["date", *columns]].rename(columns={c: f"pnl_{c}" for c in columns})
    return mine.merge(right, left_on="d", right_on="date", how="inner")


@pytest.fixture()
def enriched(monkeypatch):
    """真实取数 + 真实增列（镜像 + PIT），全过程日志抓下来。"""
    monkeypatch.setenv("QUANTGPT_DATA_SOURCE", "mirror")
    monkeypatch.setenv("QUANTGPT_PRICE_ADJ", "qfq")
    monkeypatch.setenv("QUANTGPT_OFFLINE", "1")
    monkeypatch.delenv("QUANTGPT_FUNDAMENTALS_SOURCE", raising=False)

    from quantgpt import fundamental_data as fd
    from quantgpt.market_data import MarketDataFetcher

    codes = _hs300_sample()
    market_df = MarketDataFetcher().fetch_stocks(codes, START, END)
    assert market_df is not None and len(market_df) > 0, "真实镜像没有取到行情"
    assert "raw_close" in market_df.columns, "行情帧必须带 raw_close（估值派生的分母）"

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            LOG_LINES.append(record.getMessage())

    handler = _Capture(level=logging.INFO)
    root = logging.getLogger("quantgpt")
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        out = fd.enrich_market_data(market_df, set(FIELDS), codes, START, END)
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)
    assert LOG_LINES, "增列过程没有任何日志，说明抓日志的方式不对"
    return out, codes


def test_pe_pb_match_the_panel_columns_value_by_value(enriched) -> None:
    out, codes = enriched
    checked_codes = checked_rows = 0
    for code in codes:
        raw = _read_daily_mirror(code)
        if raw is None or "pe_ttm" not in raw.columns:
            continue
        merged = _join_out(out, code, raw, ["pe_ttm", "pb"])
        if merged.empty:
            continue
        for field, panel_col in (("pe", "pe_ttm"), ("pb", "pb")):
            got = pd.to_numeric(merged[field], errors="coerce").to_numpy("float64")
            want = pd.to_numeric(merged[f"pnl_{panel_col}"], errors="coerce").to_numpy("float64")
            ok = np.isfinite(want)
            assert ok.sum() > 0, f"{code} 面板 {panel_col} 全空"
            # 逐值相等（不是「大致接近」）：面板给什么就是什么
            np.testing.assert_array_equal(got[ok], want[ok])
            checked_rows += int(ok.sum())
        checked_codes += 1
    print(f"[t28-probe] pe/pb 与面板 pe_ttm/pb 逐值一致: {checked_codes} 码 / {checked_rows} 行")
    assert checked_codes >= 10, f"可比对的代码太少：{checked_codes}"
    assert checked_rows > 1000, f"逐值比对的行数太少：{checked_rows}"


def test_total_share_and_float_share_match_market_cap_over_raw_close(enriched) -> None:
    out, codes = enriched
    checked = 0
    for code in codes:
        raw = _read_daily_mirror(code, columns=["date", "close", "q_close", "total_mv", "float_mv"])
        if raw is None:
            continue
        merged = _join_out(out, code, raw, ["close", "q_close", "total_mv", "float_mv"])
        if merged.empty:
            continue
        raw_close = pd.to_numeric(merged["pnl_close"], errors="coerce").to_numpy("float64")
        for field, mv_col in (("total_share", "total_mv"), ("float_share", "float_mv")):
            want = (pd.to_numeric(merged[f"pnl_{mv_col}"], errors="coerce").to_numpy("float64") / raw_close)
            got = pd.to_numeric(merged[field], errors="coerce").to_numpy("float64")
            ok = np.isfinite(want) & np.isfinite(got)
            assert ok.sum() > 0, f"{code} {field} 没有可比对的有效值"
            rel = np.abs(got[ok] - want[ok]) / np.maximum(np.abs(want[ok]), 1.0)
            assert rel.max() < 1e-6, f"{code} {field} 与 市值/raw_close 不一致（{rel.max():.2e}）"
            # 分母必须是原始价：复权过的票整体会被复权因子带偏，专门验一次
            qfq = pd.to_numeric(merged["pnl_q_close"], errors="coerce").to_numpy("float64")
            ratio = float(np.median(qfq[ok] / raw_close[ok])) if ok.any() else 1.0
            if abs(ratio - 1.0) > 1e-6:
                adjusted = pd.to_numeric(merged[f"pnl_{mv_col}"], errors="coerce").to_numpy("float64") / (raw_close * ratio)
                assert not np.allclose(got[ok], adjusted[ok], rtol=1e-6), f"{code} {field} 用的是复权价"
        checked += 1
    print(f"[t28-probe] total_share/float_share = 市值/raw_close: {checked} 码 通过 (rtol<1e-6)")
    assert checked >= 10, f"可比对的代码太少：{checked}"


def test_dividend_yield_uses_panel_dps_over_raw_close(enriched) -> None:
    out, codes = enriched
    from quantgpt import fundamental_history as fh

    panel_path = fh.panel_path()
    if not panel_path.exists():
        pytest.skip(f"PIT 面板不存在：{panel_path}")
    panel = pd.read_parquet(panel_path, columns=["code", "indicator", "value"])
    panel["code"] = panel["code"].astype(str).map(lambda v: _digits6(v) or "")
    dps = panel[panel["indicator"] == "dps_ttm"]
    if dps.empty:
        pytest.skip("PIT 面板里没有 dps_ttm")

    checked = checked_rows = 0
    for code in codes:
        six = _digits6(code)
        raw = _read_daily_mirror(code, columns=["date", "close"])
        if raw is None:
            continue
        merged = _join_out(out, code, raw, ["close"])
        if merged.empty:
            continue
        dy = pd.to_numeric(merged["dividend_yield"], errors="coerce").to_numpy("float64")
        if not np.isfinite(dy).any():
            continue
        known = set(np.round(pd.to_numeric(dps[dps["code"] == six]["value"], errors="coerce")
                             .dropna().to_numpy("float64"), 10))
        if not known:
            continue
        implied = np.round(dy * pd.to_numeric(merged["pnl_close"], errors="coerce").to_numpy("float64"), 10)
        ok = np.isfinite(implied)
        stray = sorted(set(implied[ok]) - known)
        assert not stray, f"{code}: dividend_yield×raw_close 得到面板里没有的每股分红 {stray[:5]}"
        checked += 1
        checked_rows += int(ok.sum())
    print(f"[t28-probe] dividend_yield×raw_close 命中面板 dps_ttm: {checked} 码 / {checked_rows} 行")
    assert checked >= 3, f"有分红数据的样本太少：{checked}"
    assert checked_rows > 50, f"有分红数据的行数太少：{checked_rows}"


def test_no_baostock_and_the_three_groups_are_logged(enriched) -> None:
    out, _codes = enriched
    joined = "\n".join(LOG_LINES)
    assert "Fetching fundamentals" not in joined, "这些字段不该再触发 baostock 逐码取数"
    assert "[baostock]" not in joined
    assert "fields_local_derived=['dividend_yield', 'float_share', 'pb', 'pe', 'total_share']" in joined
    assert "fields_baostock=[]" in joined
    for column in FIELDS:
        assert column in out.columns, f"{column} 没有增列"
        assert pd.to_numeric(out[column], errors="coerce").notna().any(), f"{column} 全空"
