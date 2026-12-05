# -*- coding: utf-8 -*-
"""tools/market_data/xingyao_sync.py：daily-60m 自动派生 qfq 列的单测（T9）。

纪律：tmp_path 目录 + 注入假 get_codes/fetch_kline，不联网、不读真实数据根。
验证：写入当日增量后自动补 q_open/q_high/q_low/q_close + adj_factor（复用
qfq_derive 公共函数）、--no-qfq 可关闭、缺复权事件缓存时明确降级不抛。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[1]
_MD = _REPO.parent / "market_data"

if not (_MD / "xingyao_sync.py").exists():
    pytest.skip(f"缺少 {_MD / 'xingyao_sync.py'}", allow_module_level=True)
sys.path.insert(0, str(_MD))

import qfq_derive as qd  # noqa: E402
import xingyao_sync as xy  # noqa: E402

Q_COLS = list(qd.Q_COLUMNS)
ADJ = qd.ADJ_COLUMN
DATE = "20240506"
CODES = ["600000", "000001"]


def _rows(code: str, day: str = "2024-05-06") -> list[dict]:
    return [{"code": code, "date": f"{day} 09:30", "open": 10.0, "high": 11.0, "low": 9.0,
             "close": 10.5, "volume": 100, "amount": 1050.0, "is_final": True},
            {"code": code, "date": f"{day} 10:30", "open": 10.5, "high": 12.0, "low": 10.0,
             "close": 11.5, "volume": 200, "amount": 2300.0, "is_final": True},
            {"code": code, "date": f"{day} 13:00", "open": 11.5, "high": 11.8, "low": 11.0,
             "close": 11.2, "volume": 150, "amount": 1680.0, "is_final": False}]


def _patch(tmp_path, monkeypatch, *, events=True, factor=0.5):
    root = tmp_path / "xingyao"
    mirror = tmp_path / "mirror"
    monkeypatch.setattr(xy, "OUT", root)
    monkeypatch.setattr(xy, "DAILY_DIR", root / "60m")
    monkeypatch.setattr(xy, "STATE", root / "state.json")
    monkeypatch.setattr(xy, "META", root / "meta.json")
    monkeypatch.setattr(xy, "ADJ_EVENTS", mirror / "adj_events.parquet")
    if events:
        # 事件对：bars(2024-05-06) 落在两事件之间 → f = factor/1.0
        mirror.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"code": ["600000", "600000"], "date": [20240101, 20260101],
                      "cum": [factor, 1.0]}).to_parquet(mirror / "adj_events.parquet", index=False)
    monkeypatch.setattr(xy, "get_codes", lambda: list(CODES))
    seen: list[list[str]] = []

    def fake_fetch(codes, start, end, period="min60", retries=5):
        seen.append(list(codes))
        out = []
        for c in codes:
            out.extend(_rows(c))
        return out

    monkeypatch.setattr(xy, "fetch_kline", fake_fetch)
    return {"root": root, "daily": root / "60m", "mirror": mirror, "seen": seen}


def test_daily_60m_derives_q_columns(tmp_path, monkeypatch):
    env = _patch(tmp_path, monkeypatch)
    res = xy.daily_60m(DATE)
    assert res["codes"] == 2 and res["rows"] == 4  # is_final=False 的那根被丢弃
    df = pd.read_parquet(env["daily"] / "sh_600000.parquet")
    for col in ("adj_factor", "q_open", "q_high", "q_low", "q_close"):
        assert col in df.columns, col
    # 星耀给的是 bar 起点(09:30/10:30/13:00)，落盘统一换算成 bar 终点(+1h)
    assert [t.strftime("%H:%M") for t in df["datetime"]] == ["10:30", "11:30"]
    assert np.allclose(df["adj_factor"], 0.5)
    assert np.allclose(df["q_close"].to_numpy(), np.round(df["close"].to_numpy() * 0.5, 4))
    assert df["is_final"].astype(bool).all()
    assert res["qfq"]["derived"] == 2 and res["qfq"]["reason"] is None
    assert res["qfq"]["factor_source"] == "复权事件缓存"


def test_daily_60m_without_qfq_flag_keeps_bfq_only(tmp_path, monkeypatch):
    env = _patch(tmp_path, monkeypatch)
    xy.daily_60m(DATE, with_qfq=False)
    df = pd.read_parquet(env["daily"] / "sh_600000.parquet")
    assert "q_close" not in df.columns and "adj_factor" not in df.columns


def test_daily_60m_without_events_degrades_not_raises(tmp_path, monkeypatch):
    env = _patch(tmp_path, monkeypatch, events=False)
    res = xy.daily_60m(DATE)
    assert res["qfq"]["derived"] == 0
    assert "复权事件" in res["qfq"]["reason"]
    df = pd.read_parquet(env["daily"] / "sh_600000.parquet")
    assert "q_close" not in df.columns  # 原始 bfq 增量仍正常落盘


def test_daily_60m_code_without_events_gets_factor_one(tmp_path, monkeypatch):
    env = _patch(tmp_path, monkeypatch)  # 只有 600000 有事件，000001 没有
    xy.daily_60m(DATE)
    df = pd.read_parquet(env["daily"] / "sz_000001.parquet")
    assert np.allclose(df["adj_factor"], 1.0)
    assert np.allclose(df["q_close"].to_numpy(), np.round(df["close"].to_numpy(), 4))


def test_daily_60m_is_idempotent_on_rerun(tmp_path, monkeypatch):
    """重复跑同一日：行数不变、值不变；派生列按当前事件缓存重算（不残留半截 q 值）。"""
    env = _patch(tmp_path, monkeypatch)
    xy.daily_60m(DATE)
    first = pd.read_parquet(env["daily"] / "sh_600000.parquet")
    res = xy.daily_60m(DATE)
    again = pd.read_parquet(env["daily"] / "sh_600000.parquet")
    assert len(again) == len(first) == 2
    assert np.allclose(again["q_close"], first["q_close"])
    assert again[Q_COLS + [ADJ]].notna().all().all()
    assert res["qfq"]["derived"] == 2 and res["qfq"]["failed"] == []


def test_save_codes_reports_written_paths_and_meta(tmp_path, monkeypatch):
    env = _patch(tmp_path, monkeypatch)
    res = xy.daily_60m(DATE)
    assert (env["root"] / "meta.json").exists()
    meta = pd.read_parquet(env["daily"] / "sh_600000.parquet")
    assert res["files"] == 2 and len(meta) == 2


def test_derive_qfq_public_helper_is_reusable(tmp_path):
    """daily-60m 与 add_60m_qfq 共用同一派生函数（qfq_derive）。"""
    p = tmp_path / "sh_600000.parquet"
    pd.DataFrame({"datetime": pd.to_datetime(["2026-12-05 09:30"]), "close": [10.0],
                  "open": [10.0], "high": [11.0], "low": [9.0], "volume": [1], "amount": [1.0],
                  "is_final": True}).to_parquet(p, index=False)
    # 事件对：bar 落在两事件之间 → f = 0.25/1.0
    events = qd.events_from_frame(pd.DataFrame({"code": ["600000", "600000"],
                                                "date": [20200101, 20300101], "cum": [0.25, 1.0]}))
    assert qd.derive_file(p, events) is True
    df = pd.read_parquet(p)
    assert np.allclose(df["q_close"], 2.5) and np.allclose(df["adj_factor"], 0.25)
    assert qd.derive_file(p, events) is False  # 已有 q 列不重复改写
