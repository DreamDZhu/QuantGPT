"""占位清洗执行器的端到端单测（临时镜像目录，不碰真实 G:/ptrade/data）。

覆盖：行数不变、close 数值不变、is_placeholder 计数与源一致、面板列与排序保持、
备份目录、原子写不留临时文件、重扫零遗漏、可重复运行不重写。
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from quantgpt import mirror_placeholder_clean as mpc
from quantgpt.placeholder_rows import (
    KIND_OHL_ZERO,
    KIND_ZERO_VOLUME_FROZEN,
    NAN_PRICE_COLUMNS,
    PLACEHOLDER_COLUMN,
    classify_frame,
    unmarked_placeholder_rows,
)

YEAR = 2026


def daily_frame(rows: list[dict]) -> pd.DataFrame:
    """按真实镜像日线的列构造（raw + q_* + adj_factor）。"""
    base = {"open": 10.0, "high": 11.0, "low": 9.5, "close": 10.5, "pre_close": 10.4,
            "volume": 12345, "amount": 129157.0, "turnover": 0.5, "pct_chg": 0.96,
            "amplitude": 1.4, "is_st": False, "vol_ratio": 1.1, "total_share": 1000,
            "float_share": 800, "total_mv": 10500.0, "float_mv": 8400.0,
            "pe_ttm": 12.0, "pb": 1.2, "adj_factor": 1.0}
    df = pd.DataFrame([{**base, **r} for r in rows])
    for src in ("open", "high", "low", "close"):
        df[f"q_{src}"] = (df[src] * df["adj_factor"]).round(4)
    return df


SUSPENDED = {"date": 20260624, "open": 0.0, "high": 0.0, "low": 0.0, "close": 8.92,
             "pre_close": 8.92, "volume": 0, "amount": 0.0, "pct_chg": 0.0}
FROZEN = {"date": 20260909, "open": 1.464, "high": 1.464, "low": 1.464, "close": 1.464,
          "pre_close": 1.477, "volume": 0, "amount": 0.0, "pct_chg": -0.88}
LIMIT_UP = {"date": 20260625, "open": 11.55, "high": 11.55, "low": 11.55, "close": 11.55,
            "pre_close": 10.5, "volume": 999, "amount": 11539.0, "pct_chg": 10.0}


def build_mirror(mirror):
    (mirror / "daily").mkdir(parents=True)
    (mirror / "panel").mkdir(parents=True)
    files = {
        "sh_600228": [dict(LIMIT_UP, date=20260623), SUSPENDED, LIMIT_UP],
        "sz_501037": [FROZEN, {"date": 20260910, "open": 1.5, "high": 1.51, "low": 1.45,
                               "close": 1.49, "pre_close": 1.464, "volume": 300, "amount": 447.0}],
        "sz_000001": [{"date": 20260623, "open": 11.0, "high": 11.2, "low": 10.9, "close": 11.1,
                       "volume": 5000, "amount": 55500.0}, LIMIT_UP],
    }
    for stem, rows in files.items():
        daily_frame(rows).to_parquet(mirror / "daily" / f"{stem}.parquet", index=False)
    # 旧版年度面板（无 is_placeholder 列）：用来验证列/排序/raw_close 被完整保留
    panel = build_expected_panel(mirror)
    panel.to_parquet(mirror / "panel" / f"panel_{YEAR}.parquet", index=False)
    pd.DataFrame({"trade_date": [pd.Timestamp("2025-01-02")], "code": ["600228"],
                  "open": [1.0], "high": [1.1], "low": [0.9], "close": [1.05],
                  "volume": [100], "amount": [105.0], "raw_close": [1.05],
                  "stock_code": ["sh.600228"]}).to_parquet(
        mirror / "panel" / f"panel_{YEAR - 1}.parquet", index=False)
    pd.DataFrame({"trade_date": [pd.Timestamp("2026-06-26")], "code": ["600228"],
                  "open": [0.0], "high": [0.0], "low": [0.0], "close": [8.92],
                  "volume": [0], "amount": [0.0]}).to_parquet(
        mirror / "panel" / "panel_weekly_2026.parquet", index=False)
    return files


def build_expected_panel(mirror) -> pd.DataFrame:
    frames = []
    for path in sorted((mirror / "daily").glob("*.parquet")):
        frames.append(mpc._panel_from_daily_frame(pd.read_parquet(path), path.stem))
    return (pd.concat(frames, ignore_index=True)
            .sort_values(["trade_date", "code"]).reset_index(drop=True))


@pytest.fixture()
def mirror(tmp_path):
    m = tmp_path / "mirror"
    build_mirror(m)
    return m


def snapshot_daily(mirror):
    return {p.stem: pd.read_parquet(p) for p in sorted((mirror / "daily").glob("*.parquet"))}


def test_apply_keeps_rows_and_close_and_marks_source_counts(mirror):
    before = snapshot_daily(mirror)
    before_counts = {stem: classify_frame(df)[1] for stem, df in before.items()}
    assert sum(c["total"] for c in before_counts.values()) == 2
    assert sum(c[KIND_OHL_ZERO] for c in before_counts.values()) == 1
    assert sum(c[KIND_ZERO_VOLUME_FROZEN] for c in before_counts.values()) == 1

    stats = mpc.apply_cleaning(mirror, backup_stamp="test")

    assert stats["placeholder_rows"] == 2
    assert stats["by_kind"] == {KIND_OHL_ZERO: 1, KIND_ZERO_VOLUME_FROZEN: 1}
    assert stats["files_with_placeholder"] == 2
    assert stats["unclassified_zero_volume"] == 0
    assert stats["by_year"][str(YEAR)] == {"total": 2, KIND_OHL_ZERO: 1, KIND_ZERO_VOLUME_FROZEN: 1}

    after = snapshot_daily(mirror)
    assert set(after) == set(before)
    for stem, old in before.items():
        new = after[stem]
        assert len(new) == len(old), "不许删除任何行"
        assert list(new.columns) == list(old.columns) + [PLACEHOLDER_COLUMN], "新列只能追加"
        # close/q_close/raw 价格数值一律不变
        for col in ("close", "q_close", "pre_close", "volume", "amount", "adj_factor", "date"):
            np.testing.assert_array_equal(new[col].to_numpy(), old[col].to_numpy())
        # is_placeholder 计数必须与源口径一致
        flags, counts = classify_frame(new)
        assert new[PLACEHOLDER_COLUMN].tolist() == flags[PLACEHOLDER_COLUMN].tolist()
        assert int(new[PLACEHOLDER_COLUMN].sum()) == counts["total"] == before_counts[stem]["total"]
        # 只有 ohl_zero 行的开高低被置 NaN；冻结价行与一字板行价格保留
        zero_rows = counts[KIND_OHL_ZERO]
        nan_ohl = int(new["open"].isna().sum())
        assert nan_ohl == zero_rows
        for col in NAN_PRICE_COLUMNS:
            if col == "close" or col == "q_close":
                continue
            changed = (new[col].isna() & old[col].notna()).sum()
            assert changed == zero_rows
    # 一字板（volume>0）在任何文件里都没有被标成占位
    lim = after["sh_600228"]
    row = lim[lim["date"] == LIMIT_UP["date"]].iloc[0]
    assert not bool(row[PLACEHOLDER_COLUMN]) and row["open"] == LIMIT_UP["open"]


def test_backup_dir_and_atomic_write(mirror):
    stats = mpc.apply_cleaning(mirror, backup_stamp="bk")
    bdir = mirror / f"{mpc.BACKUP_DIR_PREFIX}bk"
    assert bdir.is_dir()
    assert {p.stem for p in bdir.glob("sh_600228.parquet")} == {"sh_600228"}
    backed_up = pd.read_parquet(bdir / "sh_600228.parquet")
    assert PLACEHOLDER_COLUMN not in backed_up.columns          # 备份是清洗前的原文件
    assert backed_up["open"].tolist() == [11.55, 0.0, 11.55]
    leftovers = [p.name for p in (mirror / "daily").glob("*.tmp*")]
    assert leftovers == []
    assert stats["backup_dir"].endswith("bk")


def test_panel_rebuild_keeps_columns_order_and_prices(mirror):
    old_panel = pd.read_parquet(mirror / "panel" / f"panel_{YEAR}.parquet")
    stats = mpc.apply_cleaning(mirror, backup_stamp="p")
    new_panel = pd.read_parquet(mirror / "panel" / f"panel_{YEAR}.parquet")

    assert list(new_panel.columns) == list(old_panel.columns) + [PLACEHOLDER_COLUMN]
    assert len(new_panel) == len(old_panel)
    # 排序口径不变
    assert new_panel[["trade_date", "code"]].equals(
        old_panel[["trade_date", "code"]].sort_values(["trade_date", "code"]).reset_index(drop=True))
    # raw_close / stock_code / code 原样保留，close 数值不变
    np.testing.assert_array_equal(new_panel["raw_close"].to_numpy(), old_panel["raw_close"].to_numpy())
    assert new_panel["stock_code"].tolist() == old_panel["stock_code"].tolist()
    assert new_panel["code"].tolist() == old_panel["code"].tolist()
    # 面板里的占位数 = 日线里的占位数；占位行 OHL 为 NaN、close 保留
    assert int(new_panel[PLACEHOLDER_COLUMN].sum()) == stats["placeholder_rows"] == 2
    susp = new_panel[new_panel["code"] == "600228"].iloc[1]
    assert susp["open"] != susp["open"] and susp["close"] == 8.92
    frozen = new_panel[new_panel["code"] == "501037"].iloc[0]
    assert bool(frozen[PLACEHOLDER_COLUMN]) and frozen["open"] == 1.464
    # 未受影响的年度只补列，数值不动；周月面板一律不碰
    prev25 = pd.read_parquet(mirror / "panel" / f"panel_{YEAR - 1}.parquet")
    assert PLACEHOLDER_COLUMN in prev25.columns and len(prev25) == 1
    wk = pd.read_parquet(mirror / "panel" / "panel_weekly_2026.parquet")
    assert PLACEHOLDER_COLUMN not in wk.columns


def test_verify_reports_zero_unmarked_and_is_repeatable(mirror):
    mpc.apply_cleaning(mirror, backup_stamp="v")
    report = mpc.verify(mirror)
    assert report["ok"] is True
    assert report["unmarked_placeholder_rows"] == 0
    assert report["panel_unmarked_placeholder_rows"] == 0
    assert report["placeholder_rows"] == 2 == report["panel_total_placeholder_rows"]
    assert report["files_scanned"] == 3
    assert report["rows_scanned"] == 7

    second = mpc.apply_cleaning(mirror, backup_stamp="v2")
    assert second["files_rewritten"] == 0            # 已清洗的文件不再重写
    assert second["placeholder_rows"] == 2
    assert mpc.verify(mirror)["ok"] is True


def test_stats_file_written_for_health_page(mirror):
    mpc.apply_cleaning(mirror, backup_stamp="s")
    stats = json.loads(mpc.stats_path(mirror).read_text(encoding="utf-8"))
    assert stats["placeholder_rows"] == 2
    assert stats["by_kind"][KIND_OHL_ZERO] == 1
    assert stats["unmarked_placeholder_rows"] == 0
    assert stats["per_file"]["sh_600228"]["ohl_zero"] == 1
    assert stats["definition_zh"] and stats["kinds"]
    assert any(s["kind"] == KIND_ZERO_VOLUME_FROZEN for s in stats["samples"])


def test_scan_does_not_write(mirror):
    before = {p: p.stat().st_mtime_ns for p in sorted((mirror / "daily").glob("*.parquet"))}
    stats = mpc.clean_daily_files(mirror, apply=False)
    after = {p: p.stat().st_mtime_ns for p in sorted((mirror / "daily").glob("*.parquet"))}
    assert before == after
    assert stats["placeholder_rows"] == 2
    assert stats["unmarked_placeholder_rows"] == 2      # 未清洗时验收必须是 2
    assert not mpc.stats_path(mirror).exists()


def test_panel_year_discovery_skips_weekly_monthly(mirror):
    years = mpc.panel_year_files(mirror)
    assert sorted(years) == [YEAR - 1, YEAR]
