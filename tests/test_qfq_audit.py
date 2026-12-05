# -*- coding: utf-8 -*-
"""前复权审计 audit_qfq.py + qfq 派生公共函数 qfq_derive.py 单测（T9）。

纪律：全部用 tmp_path mock parquet（不读真实 G:/ptrade 数据、不联网）。
真实探针只在文件末尾，标 skipif(XY_INTEGRATION != 1)。
覆盖：q_close/close≈adj_factor 一致与不一致 / 缺 q 列计数 / 坏 parquet 降级 /
panel 年度面板 qfq 与 raw_close 校验 / ETF(1/5 前缀) 复权事件覆盖 /
指数基准「不复权」标注 / 报告 md+json 原子落盘 / 空目录明确降级。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[1]
_MD = _REPO.parent / "market_data"
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"

if not (_MD / "audit_qfq.py").exists():
    pytest.skip(f"缺少 {_MD / 'audit_qfq.py'}（tools/market_data 不在本仓库旁侧）", allow_module_level=True)
sys.path.insert(0, str(_MD))

import audit_qfq as aq  # noqa: E402
import qfq_derive as qd  # noqa: E402

DAILY_REQUIRED_Q = ["q_open", "q_high", "q_low", "q_close", "adj_factor"]
M60_BASE = ["datetime", "open", "high", "low", "close", "volume", "amount", "is_final"]


# ─── mock 构造 ─────────────────────────────────────────────────────

def _mk_daily(path: Path, *, code="600000", dates=(20240102, 20240103), close=(10.0, 11.0),
             adj=(0.5, 0.5), q=True, with_raw_fields=True, bad_q=None):
    """写一个镜像日K文件：close=raw，q_close=round(close*adj,4)（bad_q 显式覆盖）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    dates = list(dates)[: len(close)]
    n = len(close)
    df = pd.DataFrame({"date": list(dates), "code": [code] * n,
                       "close": list(close), "volume": [1000] * n, "amount": [1e4] * n})
    if with_raw_fields:
        df["open"] = [c - 1 for c in close]
        df["high"] = [c + 1 for c in close]
        df["low"] = [c - 2 for c in close]
    if q:
        adj_arr = np.asarray(adj, dtype=float)
        qc = np.round(np.asarray(close, dtype=float) * adj_arr, 4)
        if bad_q is not None:
            qc = np.asarray(bad_q, dtype=float)
        df["adj_factor"] = list(adj_arr)
        df["q_close"] = qc
        if with_raw_fields:
            df["q_open"] = np.round((np.asarray(close) - 1) * adj_arr, 4)
            df["q_high"] = np.round((np.asarray(close) + 1) * adj_arr, 4)
            df["q_low"] = np.round((np.asarray(close) - 2) * adj_arr, 4)
    df.to_parquet(path, index=False)
    return df


def _mk_60m(path: Path, *, code="600000", adj=0.5, q=True, bar_end=True):
    """默认按 T9 后的口径造数据：datetime = bar 终点（10:30/11:30）。bar_end=False 是旧起点口径。"""
    clocks = ("10:30", "11:30") if bar_end else ("09:30", "10:30")
    path.parent.mkdir(parents=True, exist_ok=True)
    dt = pd.to_datetime([f"2024-05-06 {clocks[0]}", f"2024-05-06 {clocks[1]}", f"2024-05-07 {clocks[0]}"])
    close = [10.0, 11.0, 12.0]
    df = pd.DataFrame({"datetime": dt, "open": [c - 1 for c in close], "high": [c + 1 for c in close],
                       "low": [c - 2 for c in close], "close": close,
                       "volume": [100, 200, 300], "amount": [1e3, 2e3, 3e3], "is_final": True})
    if q:
        df["adj_factor"] = [adj] * 3
        for src, dst in (("open", "q_open"), ("high", "q_high"), ("low", "q_low"), ("close", "q_close")):
            df[dst] = np.round(np.asarray(df[src], dtype=float) * adj, 4)
    df.to_parquet(path, index=False)
    return df


def _mk_panel(panel_dir: Path, year: int, rows: list[dict], *, with_raw=True):
    panel_dir.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows)
    if not with_raw and "raw_close" in df.columns:
        df = df.drop(columns=["raw_close"])
    df.to_parquet(panel_dir / f"panel_{year}.parquet", index=False)
    return df


def _mk_events(path: Path, rows: list[tuple[str, int, float]]) -> pd.DataFrame:
    path.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows, columns=["code", "date", "cum"])
    df.to_parquet(path, index=False)
    return df


# ─── qfq_derive 公共派生函数 ───────────────────────────────────────

def test_derive_file_adds_q_columns_and_is_idempotent(tmp_path):
    p = tmp_path / "sh_600000.parquet"
    _mk_60m(p, q=False)
    # 两次事件：bars(2024-05) 落在两次事件之间 → f = 0.5/1.0
    events = {"600000": (np.array([20200101, 20260101], dtype=np.int64), np.array([0.5, 1.0], dtype=float))}
    assert qd.derive_file(p, events) is True
    df = pd.read_parquet(p)
    assert all(c in df.columns for c in DAILY_REQUIRED_Q)
    assert np.allclose(df["q_close"].to_numpy(), np.round(df["close"].to_numpy() * 0.5, 4))
    assert np.allclose(df["adj_factor"].to_numpy(), 0.5)
    # 已有 q 列 → 不重复改写；force=True 才重算
    assert qd.derive_file(p, events) is False
    assert qd.derive_file(p, events, force=True) is True


def test_derive_file_writes_atomically(tmp_path):
    p = tmp_path / "sh_600001.parquet"
    _mk_60m(p, q=False)
    events = {"600001": (np.array([20240505], dtype=np.int64), np.array([0.25], dtype=float))}
    qd.derive_file(p, events)
    assert not list(tmp_path.glob("*.tmp*")), "临时文件未清理"


def test_qfq_factor_convention_matches_mirror(tmp_path):
    """与 build_mirror/add_60m_qfq 一致的口径：f(d)=cum(最近≤d)/cum(最后)。

    注意两个不同的『无事件』：
    - 该代码完全没有复权事件 → 1.0（不复权）
    - 有事件但 d 早于第一个事件 → 1/cum(最后)（与 stockdb qfq 一致，非 1.0）
    """
    ev = (np.array([20240505, 20240605], dtype=np.int64), np.array([2.0, 4.0], dtype=float))
    dates = np.array([20240101, 20240505, 20240604, 20240605], dtype=np.int64)
    f = qd.qfq_factor(dates, ev)
    assert np.allclose(f, [1.0 / 4.0, 2.0 / 4.0, 2.0 / 4.0, 1.0])
    assert np.allclose(qd.qfq_factor(dates, None), 1.0)
    assert np.allclose(qd.qfq_factor(dates, (np.array([], dtype=np.int64), np.array([], dtype=float))), 1.0)


def test_load_events_cache_reads_and_reports_missing(tmp_path):
    ev = _mk_events(tmp_path / "adj_events.parquet",
                    [("600000", 20240101, 1.0), ("600000", 20240201, 2.0), ("510300", 20240101, 1.5)])
    got = qd.load_events_cache(tmp_path / "adj_events.parquet")
    assert set(got) == {"600000", "510300"}
    d, c = got["600000"]
    assert list(d) == [20240101, 20240201] and list(c) == [1.0, 2.0]
    assert qd.load_events_cache(tmp_path / "nope.parquet") is None
    (tmp_path / "bad.parquet").write_bytes(b"not-a-parquet")
    assert qd.load_events_cache(tmp_path / "bad.parquet") is None
    assert ev["code"].nunique() == 2


# ─── 日K 镜像审计 ──────────────────────────────────────────────────

def test_daily_audit_clean_and_flagged(tmp_path):
    d = tmp_path / "daily"
    _mk_daily(d / "sh_600000.parquet", code="600000", adj=(0.5, 0.5))
    _mk_daily(d / "sz_000001.parquet", code="000001", adj=(1.0, 1.0))
    # q_close 未随复权缩放 → 必须被标记
    _mk_daily(d / "sh_600002.parquet", code="600002", adj=(0.5, 0.5), bad_q=(10.0, 11.0))
    res = aq.audit_daily_files(d)
    assert res["available"] is True
    assert res["files"] == 3 and res["files_scanned"] == 3
    assert res["files_ok"] == 2
    assert res["files_with_violations"] == 1
    assert res["ratio_violations"] == 2          # 该文件 2 行都未随复权缩放
    assert res["files_missing_q_columns"] == 0
    assert res["rows_checked"] == 6
    # stats 只统计通过校验的行（缺陷行单独计数并进 worst）
    assert res["stats"]["n"] > 0 and res["stats"]["abs"]["max"] <= 1e-4
    assert res["worst"][0]["code"] == "600002"


def test_daily_audit_counts_missing_q_columns(tmp_path):
    d = tmp_path / "daily"
    _mk_daily(d / "sh_600000.parquet")
    _mk_daily(d / "sh_600003.parquet", code="600003", q=False)
    res = aq.audit_daily_files(d)
    assert res["files_missing_q_columns"] == 1
    assert res["files_missing_q_columns_sample"] == ["sh_600003.parquet"]
    assert res["ratio_violations"] == 0


def test_daily_audit_bad_parquet_degrades(tmp_path):
    d = tmp_path / "daily"
    _mk_daily(d / "sh_600000.parquet")
    (d / "sh_600004.parquet").write_bytes(b"broken-parquet")
    res = aq.audit_daily_files(d)
    assert res["files_unreadable"] == 1
    assert res["files_scanned"] == 1 and res["rows_checked"] == 2
    assert res["unreadable_sample"] == ["sh_600004.parquet"]


def test_daily_audit_rounding_only_is_not_a_violation(tmp_path):
    """q_* 落盘 4 位小数：相对偏差可 >1e-4 但绝对偏差在舍入内 → 不算缺陷，只计数。"""
    d = tmp_path / "daily"
    # 0.7 × 0.0157 = 0.01099 → 落盘 0.011：绝对偏差 1e-5（舍入内），相对偏差 9.1e-4（超参考阈值）
    _mk_daily(d / "sh_600100.parquet", code="600100", close=(0.7,), adj=(0.0157,))
    res = aq.audit_daily_files(d)
    assert res["ratio_violations"] == 0
    assert res["rounding_only_over_ratio_tol"] >= 1
    assert res["stats"]["rel"]["max"] > res["tolerance"]["ratio_rel"]
    assert res["stats"]["abs"]["max"] < res["tolerance"]["price_abs"]


def test_daily_audit_empty_dir(tmp_path):
    res = aq.audit_daily_files(tmp_path / "nope")
    assert res["available"] is False
    assert res["files"] == 0 and res["reason"]


# ─── 60m 审计 ──────────────────────────────────────────────────────

def test_m60_audit_coverage(tmp_path):
    d = tmp_path / "60m"
    _mk_60m(d / "sh_600000.parquet")
    _mk_60m(d / "sz_000001.parquet", code="000001", adj=1.0)
    _mk_60m(d / "sh_600002.parquet", code="600002", q=False)
    res = aq.audit_m60_files(d)
    assert res["files"] == 3
    assert res["files_with_q_columns"] == 2
    assert res["files_missing_q_columns"] == 1
    assert res["files_missing_q_columns_sample"] == ["sh_600002.parquet"]
    assert res["ratio_violations"] == 0
    assert res["rows_checked"] == 6
    assert "bar 终点" in res["note"]
    # 已统一的文件判定为 end
    assert res["bar_label_kinds"] == {"end": 2}


def test_m60_audit_detects_not_normalized_bar_labels(tmp_path):
    """还没换算（bar 起点）的文件必须被点名，不能悄悄混进引擎。"""
    d = tmp_path / "60m"
    _mk_60m(d / "sh_600000.parquet")
    _mk_60m(d / "sz_000001.parquet", code="000001", adj=1.0, bar_end=False)
    res = aq.audit_m60_files(d)
    assert res["bar_label_kinds"] == {"end": 1, "start": 1}


def test_m60_audit_flags_unscaled_q(tmp_path):
    d = tmp_path / "60m"
    p = _mk_60m(d / "sh_600000.parquet", adj=0.5).copy()
    p["q_close"] = p["close"]
    p.to_parquet(d / "sh_600000.parquet", index=False)
    res = aq.audit_m60_files(d)
    assert res["ratio_violations"] == 3          # 3 根 bar 都未复权
    assert res["files_ok"] == 0
    assert res["worst"][0]["code"] == "600000"


# ─── panel 年度面板审计 ────────────────────────────────────────────

def _panel_rows(year, codes, q_close, raw_close, dates=None):
    """面板样本行：所有代码同一天（与镜像日K 对得上，才能校验口径来源）。"""
    dates = [pd.Timestamp(d) for d in (dates or [f"{year}-01-02"])]
    rows = []
    for i, c in enumerate(codes):
        ex = "sh" if c.startswith("6") else "sz"
        for d in dates:
            rows.append({"trade_date": d, "code": c,
                         "open": q_close[i], "high": q_close[i], "low": q_close[i], "close": q_close[i],
                         "volume": 1000, "amount": 1e4, "raw_close": raw_close[i],
                         "stock_code": f"{ex}.{c}"})
    return rows


def test_panel_audit_confirms_qfq_source(tmp_path):
    mirror = tmp_path / "mirror"
    daily, panel = mirror / "daily", mirror / "panel"
    _mk_daily(daily / "sh_600000.parquet", code="600000", dates=(20240102,), close=(10.0,), adj=(0.5,))
    _mk_daily(daily / "sz_000001.parquet", code="000001", dates=(20240102,), close=(20.0,), adj=(1.0,))
    _mk_panel(panel, 2024, _panel_rows(2024, ["600000", "000001"], [5.0, 20.0], [10.0, 20.0]))
    res = aq.audit_panel_files(panel, daily)
    assert res["available"] is True
    assert res["files"] == 1 and res["years"] == [2024]
    assert res["missing_columns"] == {}
    assert res["sample_rows_checked"] == 2
    assert res["qfq_mismatches"] == 0 and res["raw_close_mismatches"] == 0


def test_panel_detects_raw_price_panel_and_missing_raw_close(tmp_path):
    mirror = tmp_path / "mirror"
    daily, panel = mirror / "daily", mirror / "panel"
    _mk_daily(daily / "sh_600000.parquet", code="600000", dates=(20240102,), close=(10.0,), adj=(0.5,))
    # 面板用了 raw 价 → close 与镜像 q_close 不一致
    _mk_panel(panel, 2024, _panel_rows(2024, ["600000"], [10.0], [10.0]))
    _mk_panel(panel, 2025, _panel_rows(2025, ["600000"], [5.0], [10.0]), with_raw=False)
    res = aq.audit_panel_files(panel, daily)
    assert res["qfq_mismatches"] >= 1
    assert res["missing_columns"]["2025"] == ["raw_close"]
    assert res["sample_rows_checked"] >= 1


def test_panel_missing_required_column_is_reported(tmp_path):
    panel = tmp_path / "panel"
    _mk_panel(panel, 2024, _panel_rows(2024, ["600000"], [5.0], [10.0]))
    df = pd.read_parquet(panel / "panel_2024.parquet").drop(columns=["amount"])
    df.to_parquet(panel / "panel_2024.parquet", index=False)
    res = aq.audit_panel_files(panel, tmp_path / "daily")
    assert res["missing_columns"]["2024"] == ["amount"]


# ─── ETF / 转债复权事件覆盖 ────────────────────────────────────────

def test_etf_event_coverage(tmp_path):
    daily = tmp_path / "daily"
    events = tmp_path / "mirror" / "adj_events.parquet"
    # 510300 有事件且 adj 偏离 1；159915 无事件、adj 恒 1（合理）；512345 无事件却 adj≠1（异常）
    _mk_daily(daily / "sh_510300.parquet", code="510300", dates=(20240102, 20240201),
              close=(3.0, 3.0), adj=(1.0, 0.5))
    _mk_daily(daily / "sz_159915.parquet", code="159915", close=(1.0, 1.0), adj=(1.0, 1.0))
    _mk_daily(daily / "sh_512345.parquet", code="512345", close=(1.0, 1.0), adj=(0.5, 0.5))
    _mk_daily(daily / "sh_600000.parquet", code="600000", close=(10.0, 10.0), adj=(0.5, 0.5))
    _mk_events(events, [("510300", 20240110, 1.0), ("510300", 20240201, 2.0)])
    ev = qd.load_events_cache(events)
    res = aq.audit_etf_events(daily, ev)
    assert res["available"] is True
    assert res["prefixes"] == ["1", "5"]
    assert res["codes_total"] == 3
    assert res["codes_with_events"] == 1
    assert res["codes_without_events"] == 2
    assert res["codes_without_events_but_adj_ne_1"] == 1
    assert res["sample_without_events_but_adj_ne_1"] == ["512345"]
    assert res["codes_with_events_but_all_adj_eq_1"] == 0
    assert "ETF/转债" in res["note"]


def test_etf_section_when_no_etf_files(tmp_path):
    res = aq.audit_etf_events(tmp_path / "daily", {})
    assert res["available"] is True and res["codes_total"] == 0


# ─── 指数/基准：不复权标注 ─────────────────────────────────────────

def test_benchmark_marked_unadjusted(tmp_path):
    bdir = tmp_path / "benchmark_xingyao"
    bdir.mkdir(parents=True)
    pd.DataFrame({"trade_date": pd.to_datetime(["2024-01-02"]), "close": [3000.0], "ret": [0.0]}).to_parquet(
        bdir / "hs300.parquet", index=False)
    res = aq.audit_index_benchmark(bdir)
    assert res["available"] is True
    assert res["adjusted"] is False
    assert res["files"] == ["hs300"]
    assert "指数不复权" in res["note"]


def test_benchmark_missing_dir(tmp_path):
    res = aq.audit_index_benchmark(tmp_path / "none")
    assert res["available"] is False
    assert res["adjusted"] is None and res["reason"]


# ─── 全量 run_audit 与报告落盘 ─────────────────────────────────────

def _full_fixture(tmp_path) -> dict:
    dirs = {k: tmp_path / k for k in ("mirror", "xingyao", "benchmark", "out")}
    daily, panel = dirs["mirror"] / "daily", dirs["mirror"] / "panel"
    _mk_daily(daily / "sh_600000.parquet", code="600000", adj=(0.5, 0.5))
    _mk_daily(daily / "sz_159915.parquet", code="159915", adj=(1.0, 1.0))
    _mk_events(dirs["mirror"] / "adj_events.parquet", [])
    _mk_panel(panel, 2024, _panel_rows(2024, ["600000"], [5.0, 10.0][0:1], [10.0]))
    _mk_60m(dirs["xingyao"] / "60m" / "sh_600000.parquet")
    (dirs["benchmark"] / "hs300.parquet").parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"trade_date": pd.to_datetime(["2024-01-02"]), "close": [3000.0], "ret": [0.0]}).to_parquet(
        dirs["benchmark"] / "hs300.parquet", index=False)
    return dirs


def test_run_audit_writes_md_and_json_atomically(tmp_path):
    dirs = _full_fixture(tmp_path)
    report = aq.run_audit(out_dir=dirs["out"], mirror_dir=dirs["mirror"],
                          xingyao_dir=dirs["xingyao"], benchmark_dir=dirs["benchmark"])
    md, js = dirs["out"] / "qfq_audit.md", dirs["out"] / "qfq_audit.json"
    assert md.exists() and js.exists()
    assert not list(dirs["out"].glob("*.tmp*")), "原子写临时文件未清理"
    payload = json.loads(js.read_text(encoding="utf-8"))
    assert payload["tool"] == "audit_qfq"
    assert payload["mirror_daily"]["files"] == 2
    assert payload["m60"]["files_with_q_columns"] == 1
    assert payload["index_benchmark"]["adjusted"] is False
    assert payload["summary"]["ok"] is True, payload["summary"]["problems"]
    text = md.read_text(encoding="utf-8")
    assert "前复权" in text and "缺列" in text
    assert "60m" in text and "ETF" in text and "指数" in text


def test_run_audit_cli(tmp_path, monkeypatch):
    dirs = _full_fixture(tmp_path)
    rc = aq.main(["--out-dir", str(dirs["out"]), "--mirror-dir", str(dirs["mirror"]),
                  "--xingyao-dir", str(dirs["xingyao"]), "--benchmark-dir", str(dirs["benchmark"])])
    assert rc == 0
    assert (dirs["out"] / "qfq_audit.json").exists()
    assert (dirs["out"] / "qfq_audit.md").exists()


def test_run_audit_empty_dirs_degrades_without_raising(tmp_path):
    dirs = {k: tmp_path / k for k in ("mirror", "xingyao", "benchmark", "out")}
    for p in dirs.values():
        p.mkdir(parents=True, exist_ok=True)
    report = aq.run_audit(out_dir=dirs["out"], mirror_dir=dirs["mirror"],
                          xingyao_dir=dirs["xingyao"], benchmark_dir=dirs["benchmark"])
    for key in ("mirror_daily", "panel", "m60", "index_benchmark"):
        assert report[key]["available"] is False, key
        assert report[key]["reason"], key
    assert report["summary"]["ok"] is False
    assert len(report["summary"]["problems"]) >= 3
    assert (dirs["out"] / "qfq_audit.json").exists()


# ─── 真实探针（默认 skip；XY_INTEGRATION=1 才跑） ──────────────────

@pytest.mark.skipif(not _INTEGRATION, reason="真实数据探针：XY_INTEGRATION=1 才运行")
def test_real_mirror_sample_20_codes_has_no_violations():
    mirror = Path(os.environ.get("QUANTGPT_MIRROR_DIR", r"G:/ptrade/data/mirror"))
    res = aq.audit_daily_files(mirror / "daily", limit=20)
    assert res["files_scanned"] > 0
    assert res["files_missing_q_columns"] == 0
    assert res["ratio_violations"] == 0

    m60 = aq.audit_m60_files(Path(os.environ.get("QUANTGPT_XINGYAO_DIR", r"G:/ptrade/data/xingyao")) / "60m",
                            limit=5)
    assert m60["files_missing_q_columns"] == 0
    assert m60["ratio_violations"] == 0
