# -*- coding: utf-8 -*-
"""60m bar 标签口径（bar 起点 → bar 终点）单测 + 真实对账探针（T9）。

背景：星耀 /v1/kline 的 date 是 bar 起点（09:30/10:30/13:00/14:00），
stockdb get_data(frequency="60m") 与引擎口径是 bar 终点（10:30/11:30/14:00/15:00）。
本测试覆盖：
- xingyao_sync.rows_to_frame：起点标签输入 → 终点标签落盘（根因修复）
- fix_60m_bar_labels：现存文件整体 +1h（保留 q_*、原子写、可备份、可续跑、可反向还原）
- data_loader.load_60m：默认返回终点标签，bar_labels='start' 可还原
真实探针（只读，不写正式目录）：skipif(XY_INTEGRATION!=1)，抽样 600519/000001
断言与 stockdb 60m 对齐后 close 中位差 < 0.01。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[1]
_MD = _REPO.parent / "market_data"
_FR = _REPO.parent / "factor_research"
_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"

if not (_MD / "xingyao_sync.py").exists():
    pytest.skip(f"缺少 {_MD / 'xingyao_sync.py'}", allow_module_level=True)
sys.path.insert(0, str(_MD))
sys.path.insert(0, str(_FR))

import fix_60m_bar_labels as fx  # noqa: E402
import qfq_derive as qd  # noqa: E402
import xingyao_sync as xy  # noqa: E402

START_CLOCKS = ["09:30", "10:30", "13:00", "14:00"]
END_CLOCKS = ["10:30", "11:30", "14:00", "15:00"]


def _mk_60m_file(dir_60m: Path, code: str, *, clocks=None, days=("2025-01-02", "2025-01-03"),
                 with_q=True, ex="sh") -> pd.DataFrame:
    clocks = list(clocks or START_CLOCKS)
    stamps = [pd.Timestamp(f"{d} {c}") for d in days for c in clocks]
    dt = pd.to_datetime(stamps)
    df = pd.DataFrame({"datetime": dt,
                      "open": 10.0 + dt.day, "high": 11.0 + dt.day, "low": 9.0 + dt.day,
                      "close": 10.5 + dt.day, "volume": 1000, "amount": 1e4,
                      "is_final": True})
    if with_q:
        df[qd.ADJ_COLUMN] = 0.5
        for src, dst in qd.PRICE_COLUMNS:
            df[dst] = np.round(df[src].astype(float) * 0.5, 4)
    dir_60m.mkdir(parents=True, exist_ok=True)
    df.to_parquet(dir_60m / f"{ex}_{code}.parquet", index=False)
    return df


def _isolated(tmp_path, monkeypatch):
    """把迁移脚本的目录常量指到 tmp_path，不碰真实数据根。"""
    monkeypatch.setattr(fx, "DIR_60M", tmp_path / "60m")
    monkeypatch.setattr(fx, "STATE", tmp_path / "60m_bar_labels_state.json")
    monkeypatch.setattr(fx, "BACKUP_DIR_DEFAULT", tmp_path / "backup")
    return tmp_path / "60m"


# ---------------------------------------------------------------- 根因：落盘换算

def test_rows_to_frame_converts_start_labels_to_end():
    rows = [{"code": "600519", "date": f"2025-01-02 {c}", "open": 1, "high": 2, "low": 0.5,
             "close": 1.5, "volume": 1, "amount": 1.5, "is_final": True} for c in START_CLOCKS]
    df = xy.rows_to_frame(rows)
    assert [t.strftime("%H:%M") for t in df["datetime"]] == END_CLOCKS
    # 数值不动，只有标签口径变
    assert list(df["close"]) == [1.5] * 4


def test_classify_labels_distinguishes_conventions():
    assert fx.classify_labels(tuple(START_CLOCKS)) == "start"
    assert fx.classify_labels(tuple(END_CLOCKS)) == "end"
    # 只有共用钟点（10:30/14:00）时无法判定
    assert fx.classify_labels(("10:30", "14:00")) == "unknown"


# ---------------------------------------------------------------- 一次性迁移

def test_migrate_shifts_datetime_and_keeps_values(tmp_path, monkeypatch):
    d = _isolated(tmp_path, monkeypatch)
    before = _mk_60m_file(d, "600519")
    summary = fx.migrate(d, jobs=1)
    assert summary["shifted"] == 1 and summary["files"] == 1

    after = pd.read_parquet(d / "sh_600519.parquet")
    assert [t.strftime("%H:%M") for t in after["datetime"] if t.day == 2] == END_CLOCKS
    assert (after["datetime"].to_numpy() - pd.to_datetime(before["datetime"]).to_numpy()
            == np.timedelta64(1, "h")).all()
    # 数值与 q_* 列保持原样（复权列不被重算、不丢失）
    for col in [c for c in before.columns if c != "datetime"]:
        assert col in after.columns, col
        assert np.allclose(after[col].astype(float), before[col].astype(float))
    assert (tmp_path / "60m_bar_labels_state.json").exists()
    assert not list(d.glob("*.tmp*"))  # 原子写，无残留临时文件


def test_migrate_is_resumable_and_does_not_double_shift(tmp_path, monkeypatch):
    d = _isolated(tmp_path, monkeypatch)
    _mk_60m_file(d, "600519")
    _mk_60m_file(d, "000001", ex="sz")
    first = fx.migrate(d, jobs=1)
    snap = pd.read_parquet(d / "sh_600519.parquet")
    second = fx.migrate(d, jobs=1)
    again = pd.read_parquet(d / "sh_600519.parquet")
    assert first["shifted"] == 2
    # 已迁移的不再重复 +1h
    assert second["shifted"] == 0
    assert second["skip_migrated"] + second["already_end"] == 2
    assert np.allclose(again["close"].astype(float), snap["close"].astype(float))
    assert again["datetime"].max() == snap["datetime"].max()


def test_migrate_skips_files_already_normalized(tmp_path, monkeypatch):
    d = _isolated(tmp_path, monkeypatch)
    _mk_60m_file(d, "600519", clocks=END_CLOCKS)
    summary = fx.migrate(d, jobs=1)
    assert summary["already_end"] == 1 and summary["shifted"] == 0
    after = pd.read_parquet(d / "sh_600519.parquet")
    assert sorted({t.strftime("%H:%M") for t in after["datetime"]}) == END_CLOCKS


def test_dry_run_writes_nothing(tmp_path, monkeypatch):
    d = _isolated(tmp_path, monkeypatch)
    _mk_60m_file(d, "600519")
    before = (d / "sh_600519.parquet").read_bytes()
    summary = fx.migrate(d, dry_run=True, jobs=1)
    assert summary["would_shift"] == 1 and summary["shifted"] == 0
    assert (d / "sh_600519.parquet").read_bytes() == before
    assert not (tmp_path / "60m_bar_labels_state.json").exists()


def test_backup_keeps_original_labels(tmp_path, monkeypatch):
    d = _isolated(tmp_path, monkeypatch)
    _mk_60m_file(d, "600519")
    fx.migrate(d, backup_dir=tmp_path / "backup", jobs=1)
    bak = pd.read_parquet(tmp_path / "backup" / "sh_600519.parquet")
    now = pd.read_parquet(d / "sh_600519.parquet")
    assert sorted({t.strftime("%H:%M") for t in bak["datetime"]}) == START_CLOCKS
    assert sorted({t.strftime("%H:%M") for t in now["datetime"]}) == END_CLOCKS


def test_reverse_restores_start_labels(tmp_path, monkeypatch):
    d = _isolated(tmp_path, monkeypatch)
    before = _mk_60m_file(d, "600519")
    fx.migrate(d, jobs=1)
    fx.migrate(d, direction=-1, jobs=1)
    after = pd.read_parquet(d / "sh_600519.parquet")
    assert [t.strftime("%H:%M") for t in after["datetime"] if t.day == 2] == START_CLOCKS
    assert np.all(after["datetime"].to_numpy() == before["datetime"].to_numpy())


def test_unreadable_file_degrades_without_crash(tmp_path, monkeypatch):
    d = _isolated(tmp_path, monkeypatch)
    d.mkdir(parents=True, exist_ok=True)
    (d / "sh_600519.parquet").write_bytes(b"not a parquet")
    summary = fx.migrate(d, jobs=1)
    assert summary["unreadable"] == 1 and summary["shifted"] == 0
    assert summary["failed"][0]["file"] == "sh_600519.parquet"


# ---------------------------------------------------------------- loader 口径

def test_loader_returns_bar_end_labels_and_can_convert(tmp_path, monkeypatch):
    import data_loader as dl

    xdir = tmp_path / "xingyao" / "60m"
    _mk_60m_file(xdir, "600519", clocks=END_CLOCKS)  # 迁移后的文件：已是终点标签
    monkeypatch.setenv("XINGYAO_DATA_DIR", str(tmp_path / "xingyao"))
    end = dl.load_60m(codes=["600519"], start="20250102", end="20250102")
    assert sorted({t.strftime("%H:%M") for t in end["datetime"]}) == END_CLOCKS
    start = dl.load_60m(codes=["600519"], start="20250102", end="20250102", bar_labels="start")
    assert sorted({t.strftime("%H:%M") for t in start["datetime"]}) == START_CLOCKS
    # 只有标签不同，数值/行数一致
    assert len(start) == len(end)
    assert np.allclose(start["close"].astype(float).to_numpy(), end["close"].astype(float).to_numpy())
    with pytest.raises(ValueError, match="bar_labels"):
        dl.load_60m(codes=["600519"], bar_labels="both")


# ---------------------------------------------------------------- 真实对账探针

REAL_60M = Path(os.environ.get("XINGYAO_DATA_DIR", r"G:/ptrade/data/xingyao")) / "60m"


@pytest.mark.skipif(not _INTEGRATION, reason="真实对账探针：设 XY_INTEGRATION=1 才跑（只读）")
@pytest.mark.parametrize("code,ex", [("600519", "sh"), ("000001", "sz")])
def test_real_local_60m_matches_stockdb_after_label_shift(code, ex):
    """本地 60m（终点标签）与 stockdb 60m 对齐后，close 中位差必须 < 0.01。"""
    path = REAL_60M / f"{ex}_{code}.parquet"
    if not path.exists():
        pytest.skip(f"缺少 {path}")
    local = pd.read_parquet(path, columns=["datetime", "close"])
    local["datetime"] = pd.to_datetime(local["datetime"])
    # 标签必须是终点口径
    clocks = sorted({t.strftime("%H:%M") for t in local["datetime"]})
    assert not any(c in fx.START_ONLY_CLOCKS for c in clocks), f"{code} 仍是起点标签 {clocks}"

    sys.path.insert(0, str(qd.SDK_DIR))
    from stock_sdk import rd  # noqa: E402

    day = local["datetime"].max().strftime("%Y%m%d")
    ref = rd.get_data(code, start=day, end=day, frequency="60m")
    assert ref, "stockdb 无该日 60m 数据"
    ref_df = pd.DataFrame(ref)
    ref_df["datetime"] = pd.to_datetime(ref_df["date"].astype(str), format="%Y%m%d%H%M%S")
    merged = local.merge(ref_df[["datetime", "close"]], on="datetime", suffixes=("", "_ref"))
    assert len(merged) >= 1, "对齐后没有重叠 bar"
    diff = (pd.to_numeric(merged["close"]) - pd.to_numeric(merged["close_ref"])).abs()
    assert float(diff.median()) < 0.01, f"{code} 中位差 {diff.median()}"
