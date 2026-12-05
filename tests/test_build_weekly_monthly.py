# -*- coding: utf-8 -*-
"""tools/market_data/build_weekly_monthly.py 单测（T9 周月面板）。

纪律：不触发真实 stockdb 拉取——fetch 一律注入假实现（tmp_path 输出目录）。
真实探针只在文件末尾，标 skipif(XY_INTEGRATION != 1)。
覆盖：输出列契约与 qfq 语义 / 按年分块 + 代码批量≤100 / 断点续跑 /
单码失败只记录不崩 / 原子写 / 自聚合交叉校验（一致与 planted 差异）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[1]
_MD = _REPO.parent / "market_data"
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"

if not (_MD / "build_weekly_monthly.py").exists():
    pytest.skip(f"缺少 {_MD / 'build_weekly_monthly.py'}", allow_module_level=True)
sys.path.insert(0, str(_MD))

import build_weekly_monthly as bwm  # noqa: E402

OUT_COLUMNS = ["trade_date", "code", "stock_code", "open", "high", "low", "close", "volume", "amount"]


def _sdk_rows(code: str, dates: list[int], base: float = 10.0) -> list[dict]:
    """模拟 stockdb get_data(frequency='1w'|'1M', fq='qfq') 的单码返回（dict 行）。"""
    return [{"date": d, "code": code, "name": "X",
             "open": base, "high": base + 2, "low": base - 1, "close": base + 1,
             "volume": 200, "amount": 2000.0, "pre_close": base} for d in dates]


class FakeFetch:
    """记录调用、可按代码注入失败/空数据的假 fetch。"""

    def __init__(self, fail=(), empty=()):
        self.calls: list[tuple[str, str, str, str]] = []
        self.fail = set(fail)
        self.empty = set(empty)

    def __call__(self, rd, code, start, end, sdk_freq):
        self.calls.append((code, start, end, sdk_freq))
        if code in self.fail:
            raise RuntimeError(f"模拟拉取失败: {code}")
        if code in self.empty:
            return []
        return _sdk_rows(code, [20240105, 20240112])


# ─── 输出契约 ──────────────────────────────────────────────────────

def test_build_year_writes_expected_columns(tmp_path):
    out = tmp_path / "mirror"
    fetch = FakeFetch()
    stats = bwm.build_year(out, None, [("sh", "600000"), ("sz", "000001")], 2024, "weekly", fetch=fetch)
    path = out / "panel_weekly_2024.parquet"
    assert stats["rows"] == 4 and stats["codes"] == 2
    df = pd.read_parquet(path)
    assert list(df.columns) == OUT_COLUMNS
    assert df["trade_date"].dtype == "datetime64[ns]"
    assert set(df["code"]) == {"600000", "000001"}
    assert set(df["stock_code"]) == {"sh.600000", "sz.000001"}
    assert df[["trade_date", "code"]].astype(str).duplicated().sum() == 0
    assert df["trade_date"].is_monotonic_increasing
    # 按年分块：每个请求只覆盖该年区间
    assert all(c[1] == "20240101" and c[2] == "20241231" for c in fetch.calls)
    assert {c[3] for c in fetch.calls} == {"1w"}


def test_monthly_uses_1M_and_monthly_filename(tmp_path):
    out = tmp_path / "mirror"
    fetch = FakeFetch()
    bwm.build_year(out, None, [("sh", "600000")], 2024, "monthly", fetch=fetch)
    assert (out / "panel_monthly_2024.parquet").exists()
    assert {c[3] for c in fetch.calls} == {"1M"}


def test_batching_is_capped_at_100_codes(tmp_path):
    out = tmp_path / "mirror"
    fetch = FakeFetch()
    codes = [(("sh" if i % 2 else "sz"), f"6{i:05d}") for i in range(250)]
    stats = bwm.build_year(out, None, codes, 2024, "weekly", chunk=100, fetch=fetch)
    assert len(fetch.calls) == 250
    assert stats["chunks"] == 3
    assert stats["codes"] == 250


def test_empty_code_result_is_not_an_error(tmp_path):
    out = tmp_path / "mirror"
    fetch = FakeFetch(empty={"000001"})
    stats = bwm.build_year(out, None, [("sh", "600000"), ("sz", "000001")], 2024, "weekly", fetch=fetch)
    assert stats["rows"] == 2 and stats["empty_codes"] == ["000001"]
    assert stats["ok"] is True


# ─── 断点续跑 / 失败降级 ───────────────────────────────────────────

def test_resume_skips_finished_year(tmp_path):
    out = tmp_path / "mirror"
    first = FakeFetch()
    s1 = bwm.build_year(out, None, [("sh", "600000")], 2024, "weekly", fetch=first)
    assert s1["skipped"] is False
    second = FakeFetch()
    s2 = bwm.build_year(out, None, [("sh", "600000")], 2024, "weekly", fetch=second)
    assert s2["skipped"] is True and second.calls == []
    assert len(pd.read_parquet(out / "panel_weekly_2024.parquet")) == 2
    # resume=False 强制重建
    third = FakeFetch()
    s3 = bwm.build_year(out, None, [("sh", "600000")], 2024, "weekly", fetch=third, resume=False)
    assert s3["skipped"] is False and len(third.calls) == 1


def test_failed_code_keeps_other_codes_and_retries_next_run(tmp_path):
    out = tmp_path / "mirror"
    fetch = FakeFetch(fail={"600003"})
    codes = [("sh", "600000"), ("sh", "600003")]
    stats = bwm.build_year(out, None, codes, 2024, "weekly", fetch=fetch)
    assert stats["failed"] == ["600003"]
    assert stats["ok"] is False
    df = pd.read_parquet(out / "panel_weekly_2024.parquet")
    assert set(df["code"]) == {"600000"}
    # 未完成的年不得被标记为 done：下一次必须重试
    fetch2 = FakeFetch()
    again = bwm.build_year(out, None, codes, 2024, "weekly", fetch=fetch2)
    assert again["skipped"] is False
    assert {c[0] for c in fetch2.calls} == {"600000", "600003"}


def test_state_file_tracks_done_and_resumes_after_crash(tmp_path, monkeypatch):
    out = tmp_path / "mirror"
    fetch = FakeFetch()
    bwm.build_all(out, None, [("sh", "600000")], years=[2023, 2024], freqs=("weekly",), fetch=fetch)
    state = json.loads((out / bwm.STATE_NAME).read_text(encoding="utf-8"))
    assert sorted(int(y) for y in state["done"]["weekly"]) == [2023, 2024]
    fetch2 = FakeFetch()
    res = bwm.build_all(out, None, [("sh", "600000")], years=[2023, 2024, 2025], freqs=("weekly",), fetch=fetch2)
    assert [r["year"] for r in res if r.get("skipped")] == [2023, 2024]
    assert [r["year"] for r in res if not r.get("skipped")] == [2025]
    assert (out / "panel_weekly_2025.parquet").exists()


def test_no_tmp_files_left_after_write(tmp_path):
    out = tmp_path / "mirror"
    bwm.build_year(out, None, [("sh", "600000")], 2024, "weekly", fetch=FakeFetch())
    assert not list(out.glob("*.tmp*"))


# ─── 自聚合交叉校验（--audit） ─────────────────────────────────────

def _daily_frame(code: str, days: list[str], ohlc: list[tuple[float, float, float, float]]):
    return pd.DataFrame({"trade_date": pd.to_datetime(days), "code": [code] * len(days),
                         "open": [o for o, _, _, _ in ohlc], "high": [h for _, h, _, _ in ohlc],
                         "low": [l for _, _, l, _ in ohlc], "close": [c for _, _, _, c in ohlc],
                         "volume": [100] * len(days), "amount": [1e3] * len(days)})


def test_aggregate_daily_matches_weekly_semantics():
    days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    d = _daily_frame("600000", days, [(10, 11, 9, 10.5), (10.5, 12, 10, 11), (11, 11.5, 10.5, 11.2),
                                      (11.2, 13, 11, 12.0)])
    w = bwm.aggregate_daily_to_period(d, "weekly")
    assert len(w) == 1
    row = w.iloc[0]
    assert row["trade_date"] == pd.Timestamp("2024-01-05")      # 周期末交易日
    assert (row["open"], row["high"], row["low"], row["close"]) == (10.0, 13.0, 9.0, 12.0)
    assert row["volume"] == 400 and row["amount"] == 4e3


def test_aggregate_monthly_groups_by_month():
    days = ["2024-01-02", "2024-01-31", "2024-02-01"]
    d = _daily_frame("600000", days, [(10, 11, 9, 10.5), (10.5, 12, 10, 11), (11, 11.5, 10.5, 11.2)])
    m = bwm.aggregate_daily_to_period(d, "monthly")
    assert [str(x.date()) for x in m["trade_date"]] == ["2024-01-31", "2024-02-01"]


def test_compare_frames_detects_planted_gap():
    days = ["2024-01-05"]
    a = bwm.aggregate_daily_to_period(_daily_frame("600000", days, [(10, 11, 9, 10.5)]), "weekly")
    b = _rows_to_df([{"date": 20240105, "code": "600000", "open": 10.0, "high": 11.0,
                      "low": 9.0, "close": 10.52, "volume": 100, "amount": 1e3}])
    same = bwm.compare_frames(a, a, tol=0.005)
    assert same["ok"] is True and same["max_abs_diff"] == 0.0
    diff = bwm.compare_frames(a, b, tol=0.005)
    assert diff["ok"] is False
    assert diff["periods_compared"] == 1
    assert diff["max_abs_diff"] == pytest.approx(0.02, abs=1e-9)
    assert diff["worst"][0]["field"] == "close"


def _rows_to_df(rows):
    return bwm.rows_to_frame(rows, ex_map=bwm.EX_MAP)


def test_cross_check_against_mirror_panel(tmp_path):
    """--audit：自聚合(镜像 qfq 日线) ↔ 已落盘周面板 交叉校验。"""
    out = tmp_path / "mirror"
    fetch = FakeFetch()
    bwm.build_year(out, None, [("sh", "600000")], 2024, "weekly", fetch=fetch)
    # 假 SDK 周期值: open 10 / high 12 / low 9 / close 11 / vol 200 / amount 2000
    panel_dir = out / "panel"
    panel_dir.mkdir(parents=True, exist_ok=True)
    days = ["2024-01-02", "2024-01-05", "2024-01-09", "2024-01-12"]      # ISO 周 1 与 2
    ohlc = [(10.0, 12.0, 9.0, 10.5), (10.5, 12.0, 9.0, 11.0),      # 周1 → 与 SDK 完全一致
            (10.0, 12.0, 9.0, 10.5), (10.5, 12.0, 9.0, 10.5)]      # 周2 close 埋 0.5 的差异
    d = _daily_frame("600000", days, ohlc)
    d["stock_code"] = "sh.600000"
    d.to_parquet(panel_dir / "panel_2024.parquet", index=False)
    res = bwm.cross_check(out, out, freq_key="weekly", years=[2024], codes=[("sh", "600000")], tol=0.6)
    assert res["available"] is True
    assert res["checked_codes"] == 1 and res["periods_compared"] == 2
    assert res["max_abs_diff"] == pytest.approx(0.5, abs=1e-9)
    assert res["ok"] is True
    bad = bwm.cross_check(out, out, freq_key="weekly", years=[2024], codes=[("sh", "600000")], tol=0.1)
    assert bad["ok"] is False and bad["max_abs_diff"] > 0.1
    assert bad["worst"][0]["field"] == "close"


def test_cross_check_missing_period_file(tmp_path):
    res = bwm.cross_check(tmp_path / "none", tmp_path / "none", freq_key="monthly",
                          years=[2024], codes=[("sh", "600000")])
    assert res["available"] is False and res["reason"]


# ─── CLI（假 fetch，不联网） ───────────────────────────────────────

def test_main_cli_builds_both_frequencies(tmp_path, monkeypatch):
    out = tmp_path / "mirror"
    fetch = FakeFetch()
    monkeypatch.setattr(bwm, "connect", lambda: None)
    monkeypatch.setattr(bwm, "fetch_period_rows",
                       lambda rd, code, start, end, sdk_freq: fetch(rd, code, start, end, sdk_freq))
    rc = bwm.main(["--start-year", "2024", "--end-year", "2024", "--freq", "both",
                   "--out-dir", str(out), "--codes", "sh.600000,000001"])
    assert rc == 0
    assert (out / "panel_weekly_2024.parquet").exists()
    assert (out / "panel_monthly_2024.parquet").exists()
    state = json.loads((out / bwm.STATE_NAME).read_text(encoding="utf-8"))
    assert state["done"]["weekly"]["2024"]["rows"] == 4
    assert state["done"]["monthly"]["2024"]["rows"] == 4


def test_years_range_is_inclusive(tmp_path):
    assert bwm.years_range(2014, 2016) == [2014, 2015, 2016]
    assert bwm.years_range(2024, 2024) == [2024]


# ─── 真实探针（默认 skip） ─────────────────────────────────────────

@pytest.mark.skipif(not _INTEGRATION, reason="真实 stockdb 探针：XY_INTEGRATION=1 才运行")
def test_real_single_code_weekly_matches_self_aggregation(tmp_path):
    rd = bwm.connect()
    out = tmp_path / "mirror"
    stats = bwm.build_year(out, rd, [("sh", "600633")], 2024, "weekly")
    assert stats["rows"] > 40 and stats["ok"] is True
    weekly = pd.read_parquet(out / "panel_weekly_2024.parquet")
    panel = pd.read_parquet(Path(r"G:/ptrade/data/mirror/panel/panel_2024.parquet"),
                            filters=[("code", "==", "600633")])
    mine = bwm.aggregate_daily_to_period(panel, "weekly")
    cmp = bwm.compare_frames(mine, weekly, tol=0.005)
    assert cmp["periods_compared"] >= 40
    assert cmp["max_abs_diff"] <= 0.005, cmp["worst"][:3]
