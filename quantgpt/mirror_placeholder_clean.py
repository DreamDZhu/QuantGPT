"""mirror 日线与年度面板的停牌占位清洗执行器（方案A）。

只处理 ``<mirror>/daily/*.parquet`` 与 ``<mirror>/panel/panel_YYYY.parquet``：
不碰 financials / 60m / 周月面板 / 复权表，不删除任何行，不改变任何价格数值。

用法::

    python -m quantgpt.mirror_placeholder_clean --scan                 # 只统计（只读）
    python -m quantgpt.mirror_placeholder_clean --apply                # 备份 + 原子写 + 重建受影响年度 panel
    python -m quantgpt.mirror_placeholder_clean --apply --no-panel     # 只清洗日线
    python -m quantgpt.mirror_placeholder_clean --verify               # 重扫：断言未标记占位行 = 0

落盘纪律：
- 写之前把原文件复制到 ``<mirror>/_backup_placeholder_<时间戳>/``；
- 一律先写 ``*.tmp`` 再 ``os.replace`` 原子替换（同目录同盘，不会留下半截文件）；
- 统计写 ``<mirror>/placeholder_stats.json``（数据健康页只读这份，不现扫 1879 万行）。

口径只在 :mod:`quantgpt.placeholder_rows` 里实现，这里只做 I/O 与验收。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

from .placeholder_rows import (
    KIND_OHL_ZERO,
    KIND_ZERO_VOLUME_FROZEN,
    PLACEHOLDER_COLUMN,
    classify_frame,
    mark_frame,
    unmarked_placeholder_rows,
)

MIRROR = Path(os.environ.get("QUANTGPT_MIRROR_DIR", r"G:/ptrade/data/mirror"))
LOG_DIR = Path(os.environ.get("QUANTGPT_LOG_DIR", r"G:/ptrade/logs"))

#: 健康页只读这份统计（由本工具写，避免 /sources 现扫全量镜像）。
PLACEHOLDER_STATS_NAME = "placeholder_stats.json"
BACKUP_DIR_PREFIX = "_backup_placeholder_"
#: 旧版面板列顺序（build_mirror.py 的映射），新列只允许追加在最后。
PANEL_COLUMNS: tuple[str, ...] = ("trade_date", "code", "open", "high", "low", "close", "volume",
                                  "amount", "turnover", "pct_change", "amplitude", "is_st",
                                  "vol_ratio", "total_mv", "float_mv", "pe_ttm", "pb",
                                  "raw_close", "stock_code")
#: 镜像日线 → 面板列（与 build_mirror.build_panel 一致；raw_close 保留原始收盘）。
PANEL_RENAME: dict[str, str] = {
    "open": "q_open", "high": "q_high", "low": "q_low", "close": "q_close",
    "volume": "volume", "amount": "amount", "turnover": "turnover",
    "pct_change": "pct_chg", "amplitude": "amplitude", "is_st": "is_st",
    "vol_ratio": "vol_ratio", "total_mv": "total_mv", "float_mv": "float_mv",
    "pe_ttm": "pe_ttm", "pb": "pb", "raw_close": "close",
    PLACEHOLDER_COLUMN: PLACEHOLDER_COLUMN,
}


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def daily_dir(mirror: Path) -> Path:
    return mirror / "daily"


def panel_dir(mirror: Path) -> Path:
    return mirror / "panel"


def stats_path(mirror: Path) -> Path:
    return mirror / PLACEHOLDER_STATS_NAME


def daily_files(mirror: Path) -> list[Path]:
    return sorted(p for p in daily_dir(mirror).glob("*.parquet") if p.is_file())


def panel_year_files(mirror: Path) -> dict[int, Path]:
    """年度面板（严格 panel_YYYY.parquet）：周/月面板同名年份也不会被误认。"""
    pattern = re.compile(r"^panel_(\d{4})$")
    out: dict[int, Path] = {}
    for p in sorted(panel_dir(mirror).glob("panel_*.parquet")):
        m = pattern.match(p.stem)
        if m:
            out[int(m.group(1))] = p
    return out


def atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    """同目录临时文件 + os.replace：崩溃或断电都不会留下半截 parquet。"""
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)


def backup_dir_for(mirror: Path, stamp: str | None = None) -> Path:
    tag = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    return mirror / f"{BACKUP_DIR_PREFIX}{tag}"


def backup_file(path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / path.name
    if not dest.exists():
        shutil.copy2(path, dest)
    return dest


def empty_stats() -> dict[str, Any]:
    return {
        "files_scanned": 0, "files_with_placeholder": 0, "rows_scanned": 0,
        "placeholder_rows": 0, "unmarked_placeholder_rows": 0,
        "unclassified_zero_volume": 0,
        "by_kind": {KIND_OHL_ZERO: 0, KIND_ZERO_VOLUME_FROZEN: 0},
        "by_year": {}, "per_file": {}, "samples": [],
    }


def merge_frame_stats(target: dict[str, Any], *, file_stem: str, frame: pd.DataFrame,
                 sample_limit_per_run: int = 25) -> tuple[pd.DataFrame, dict[str, int]]:
    """对一帧做占位统计并累计到 target（只读，不改 frame）。返回 ``(flags, counts)``。"""
    flags, counts = classify_frame(frame)
    mask = flags[PLACEHOLDER_COLUMN].to_numpy()
    if PLACEHOLDER_COLUMN in frame.columns:
        stored = frame[PLACEHOLDER_COLUMN].fillna(False).astype(bool).to_numpy()
    else:
        stored = np.zeros(len(frame), dtype=bool)
    counts["unmarked_placeholder_rows"] = int((mask & ~stored).sum())
    target["files_scanned"] += 1
    target["rows_scanned"] += int(len(frame))
    target["unclassified_zero_volume"] += counts["unclassified_zero_volume"]
    for kind in (KIND_OHL_ZERO, KIND_ZERO_VOLUME_FROZEN):
        target["by_kind"][kind] += counts[kind]
    target["placeholder_rows"] += counts["total"]
    target["unmarked_placeholder_rows"] += counts["unmarked_placeholder_rows"]
    if counts["total"] and counts["unmarked_placeholder_rows"] == 0:
        # 已按口径标记过的文件：占位数仍然计入，但不算“待清洗”
        target["already_marked_rows"] = target.get("already_marked_rows", 0) + counts["total"]
    if counts["total"]:
        target["files_with_placeholder"] += 1
        target["per_file"][file_stem] = {
            "total": counts["total"],
            "ohl_zero": counts[KIND_OHL_ZERO],
            "zero_volume_frozen": counts[KIND_ZERO_VOLUME_FROZEN],
        }
        for year, kind_counts in _year_counts(frame, flags).items():
            bucket = target["by_year"].setdefault(str(year), {"total": 0, "ohl_zero": 0,
                                                              "zero_volume_frozen": 0})
            for key, value in kind_counts.items():
                bucket[key] += value
        if len(target["samples"]) < sample_limit_per_run:
            picked = frame.loc[flags[PLACEHOLDER_COLUMN].to_numpy()].head(5)
            for idx, row in picked.iterrows():
                target["samples"].append({
                    "file": file_stem,
                    "date": row.get("date"),
                    "code": row.get("code") or row.get("stock_code"),
                    "kind": flags.loc[idx, "placeholder_kind"],
                    "open": None if pd.isna(row.get("open")) else row.get("open"),
                    "high": None if pd.isna(row.get("high")) else row.get("high"),
                    "low": None if pd.isna(row.get("low")) else row.get("low"),
                    "close": row.get("close"),
                    "raw_close": row.get("raw_close", row.get("close")),
                    "volume": row.get("volume"),
                })
    return flags, counts


def _year_counts(frame: pd.DataFrame, flags: pd.DataFrame) -> dict[int, dict[str, int]]:
    """占位行按年份 × kind 计数（缺 date 列时按面板的 trade_date 推年）。"""
    mask = flags[PLACEHOLDER_COLUMN].to_numpy()
    if not mask.any():
        return {}
    if "date" in frame.columns:
        years = (pd.to_numeric(frame["date"], errors="coerce").to_numpy() // 10000)[mask]
    elif "trade_date" in frame.columns:
        years = pd.to_datetime(frame.loc[mask, "trade_date"]).dt.year.to_numpy()
    else:
        return {}
    kinds = flags["placeholder_kind"].to_numpy()[mask]
    out: dict[int, dict[str, int]] = {}
    for year, kind in zip(years, kinds):
        if pd.isna(year):
            continue
        bucket = out.setdefault(int(year), {"total": 0, "ohl_zero": 0, "zero_volume_frozen": 0})
        bucket["total"] += 1
        if kind in bucket:
            bucket[kind] += 1
    return out


# ─── 日线清洗 ───────────────────────────────────────────────────────

def clean_daily_files(mirror: Path, *, apply: bool = False, backup_dir: Path | None = None,
                      progress_every: int = 1500) -> dict[str, Any]:
    """扫描（apply=True 时同时清洗）全部日线文件。返回统计 dict。

    只重写「有占位行」或「缺 is_placeholder 列」的文件；两者都不需要的文件保持原样。
    """
    files = daily_files(mirror)
    stats = empty_stats()
    stats["files_total"] = len(files)
    files_rewritten = 0
    t0 = time.time()
    for i, path in enumerate(files, 1):
        try:
            df = pd.read_parquet(path)
        except Exception as exc:  # 坏文件不猜，记录后继续
            stats.setdefault("read_errors", []).append({"file": path.stem, "error": repr(exc)[:160]})
            continue
        flags, counts = merge_frame_stats(stats, file_stem=path.stem, frame=df)
        needs_flag_rows = counts["unmarked_placeholder_rows"] > 0
        needs_column = PLACEHOLDER_COLUMN not in df.columns
        if not apply or (not needs_flag_rows and not needs_column):
            continue
        if backup_dir is not None:
            backup_file(path, backup_dir)
        marked, _ = mark_frame(df)
        residual = unmarked_placeholder_rows(marked)   # 写完必须自己再验一遍
        if residual:
            stats.setdefault("clean_residual", []).append({"file": path.stem, "unmarked": residual})
        stats["unmarked_placeholder_rows"] = (stats["unmarked_placeholder_rows"]
                                             - counts["unmarked_placeholder_rows"] + residual)
        atomic_write_parquet(marked, path)
        files_rewritten += 1
        if progress_every and i % progress_every == 0:
            log(f"  日线 {i}/{len(files)} 已处理，占位 {stats['placeholder_rows']} 行")
    stats["files_rewritten"] = files_rewritten
    stats["elapsed_seconds"] = round(time.time() - t0, 1)
    return stats


# ─── 面板：重建受影响年度 / 其余年度补列 ─────────────────────────────

def _panel_from_daily_frame(df: pd.DataFrame, stem: str) -> pd.DataFrame:
    """日线帧 → 面板帧（列名/顺序/stock_code 与 build_mirror.build_panel 一致）。"""
    code = stem.split("_", 1)[1] if "_" in stem else stem
    cols = {panel: src for panel, src in PANEL_RENAME.items() if src in df.columns}
    sub = df[list(cols.values())].rename(columns={v: k for k, v in cols.items()})
    sub = sub.copy()
    sub["trade_date"] = pd.to_datetime(df["date"].astype(str), format="%Y%m%d")
    sub["code"] = code
    sub["stock_code"] = stem.replace("_", ".", 1)
    ordered = [c for c in PANEL_COLUMNS if c in sub.columns]
    extras = [c for c in sub.columns if c not in PANEL_COLUMNS]
    return sub[ordered + extras]


def rebuild_panel_year(mirror: Path, year: int, *, backup_dir: Path | None = None) -> dict[str, Any]:
    """用清洗后的日线重建某一年的 panel（保留 raw_close/stock_code 与 (trade_date, code) 排序）。"""
    files = daily_files(mirror)
    frames: list[pd.DataFrame] = []
    for i, path in enumerate(files, 1):
        try:
            df = pd.read_parquet(path, columns=None)
        except Exception:
            continue
        if "date" not in df.columns:
            continue
        dates = df["date"].astype("int64").to_numpy()
        sel = (dates // 10000) == year
        if not sel.any():
            continue
        frames.append(_panel_from_daily_frame(df[sel], path.stem))
        if i % 2000 == 0:
            log(f"  panel {year} 扫描 {i}/{len(files)}")
    if not frames:
        return {"year": year, "rows": 0, "written": False, "reason": "该年无镜像行"}
    out = pd.concat(frames, ignore_index=True).sort_values(["trade_date", "code"]).reset_index(drop=True)
    target = panel_dir(mirror) / f"panel_{year}.parquet"
    before_rows = before_close = None
    if target.exists():
        try:
            old = pd.read_parquet(target, columns=["close", "raw_close"])
            before_rows, before_close = len(old), old["raw_close"].to_numpy().copy()
        except Exception:
            pass
        if backup_dir is not None:
            backup_file(target, backup_dir)
    marked, counts = mark_frame(out)   # 面板同样带 is_placeholder，并对占位行置 NaN
    atomic_write_parquet(marked, target)
    result = {
        "year": year, "rows": int(len(marked)), "written": True,
        "placeholder_rows": counts["total"],
        "by_kind": {k: counts[k] for k in (KIND_OHL_ZERO, KIND_ZERO_VOLUME_FROZEN)},
        "columns": list(marked.columns),
        "previous_rows": before_rows,
        "raw_close_unchanged": (before_close is not None
                                and before_rows == len(marked)
                                and bool((before_close == marked["raw_close"].to_numpy()).all())),
    }
    log(f"  panel {year}: {result['rows']:,} 行（清洗前 {before_rows} 行）"
        f" 占位 {counts['total']} 行")
    return result


def ensure_panel_placeholder(mirror: Path, year: int, *, backup_dir: Path | None = None) -> dict[str, Any]:
    """未受影响的年度面板只补 is_placeholder 列（值由同一口径现算），不改行、不改列序、不改数值。"""
    target = panel_dir(mirror) / f"panel_{year}.parquet"
    if not target.exists():
        return {"year": year, "written": False, "reason": "面板文件不存在"}
    df = pd.read_parquet(target)
    if PLACEHOLDER_COLUMN in df.columns:
        return {"year": year, "written": False, "reason": "已有 is_placeholder 列"}
    marked, counts = mark_frame(df)
    if backup_dir is not None:
        backup_file(target, backup_dir)
    atomic_write_parquet(marked, target)
    return {"year": year, "written": True, "rows": int(len(marked)),
            "placeholder_rows": counts["total"], "columns": list(marked.columns)}


# ─── 验收重扫 ───────────────────────────────────────────────────────

def verify(mirror: Path, *, progress_every: int = 0) -> dict[str, Any]:
    """全量重扫：未标记的占位行必须为 0，且日线与面板的占位数一致。"""
    stats = empty_stats()
    for path in daily_files(mirror):
        try:
            df = pd.read_parquet(path)
        except Exception as exc:
            stats.setdefault("read_errors", []).append({"file": path.stem, "error": repr(exc)[:160]})
            continue
        merge_frame_stats(stats, file_stem=path.stem, frame=df)
    daily_total = stats["placeholder_rows"]

    panels: dict[str, Any] = {}
    for year, path in panel_year_files(mirror).items():
        try:
            df = pd.read_parquet(path)
        except Exception as exc:
            panels[str(year)] = {"available": False, "reason": repr(exc)[:160]}
            continue
        _, counts = classify_frame(df)
        panels[str(year)] = {"available": True, "rows": int(len(df)),
                             "placeholder_rows": counts["total"],
                             "has_column": PLACEHOLDER_COLUMN in df.columns,
                             "unmarked_placeholder_rows": unmarked_placeholder_rows(df)}
    panel_total = sum(p.get("placeholder_rows", 0) for p in panels.values())
    panel_unmarked = sum(p.get("unmarked_placeholder_rows", 0) for p in panels.values())
    ok = (stats["unmarked_placeholder_rows"] == 0 and panel_unmarked == 0
          and daily_total == panel_total)
    return {
        "ok": ok,
        "files_scanned": stats["files_scanned"],
        "rows_scanned": stats["rows_scanned"],
        "placeholder_rows": daily_total,
        "by_kind": stats["by_kind"],
        "by_year": stats["by_year"],
        "unmarked_placeholder_rows": stats["unmarked_placeholder_rows"],
        "unclassified_zero_volume": stats["unclassified_zero_volume"],
        "panel_total_placeholder_rows": panel_total,
        "panel_unmarked_placeholder_rows": panel_unmarked,
        "panel_years_missing_column": [y for y, p in panels.items() if not p.get("has_column")],
        "panels": panels,
        "read_errors": stats.get("read_errors", []),
    }


def write_stats(mirror: Path, stats: dict[str, Any]) -> Path:
    out = dict(stats)
    out["generated_at"] = datetime.now().isoformat(timespec="seconds")
    out["definition_zh"] = ("占位行 = volume==0 且 (open=high=low==0 或 open=high=low==close 冻结价)；"
                            "一字板/涨跌停（volume>0）不算占位；占位行的开高低置 NaN，收盘保留，不删行")
    out["kinds"] = {KIND_OHL_ZERO: "open=high=low=0 且 volume=0（开高低已置 NaN，close/q_close 保留）",
                    KIND_ZERO_VOLUME_FROZEN: "volume=0 且 open=high=low=close>0（冻结价，价格保留）"}
    path = stats_path(mirror)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return path


def apply_cleaning(mirror: Path, *, rebuild_all_panels: bool = False,
                   panel_years: Iterable[int] | None = None, backup_stamp: str | None = None,
                   with_panel: bool = True) -> dict[str, Any]:
    """备份 → 清洗日线 → 重建受影响年度面板（其余年度只补列）→ 写统计。"""
    bdir = backup_dir_for(mirror, backup_stamp)
    log(f"备份目录: {bdir}")
    daily_stats = clean_daily_files(mirror, apply=True, backup_dir=bdir)
    log(f"日线清洗完成: {daily_stats['placeholder_rows']} 行占位 / "
        f"重写 {daily_stats['files_rewritten']} 文件 / {daily_stats['elapsed_seconds']}s")
    panel_results: list[dict[str, Any]] = []
    if with_panel:
        years = sorted(panel_years) if panel_years is not None else \
            sorted(int(y) for y in daily_stats["by_year"])
        if rebuild_all_panels:
            years = sorted(panel_year_files(mirror)) or years
        have = panel_year_files(mirror)
        for year in sorted(set(years) | set(have)):
            if year in years and (year in have or year in daily_stats["by_year"]):
                panel_results.append(rebuild_panel_year(mirror, year, backup_dir=bdir))
            elif year in have:
                panel_results.append(ensure_panel_placeholder(mirror, year, backup_dir=bdir))
    stats = dict(daily_stats)
    stats["panels"] = panel_results
    stats["backup_dir"] = str(bdir)
    path = write_stats(mirror, stats)
    log(f"统计已写: {path}")
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="mirror 日线/面板的停牌占位清洗（方案A）")
    ap.add_argument("--scan", action="store_true", help="只统计不写")
    ap.add_argument("--apply", action="store_true", help="备份 + 原子写清洗 + 重建面板")
    ap.add_argument("--verify", action="store_true", help="全量重扫验收（未标记占位行必须为 0）")
    ap.add_argument("--mirror", default=str(MIRROR))
    ap.add_argument("--no-panel", action="store_true", help="只清洗日线，不动面板")
    ap.add_argument("--panel-years", default=None, help="逗号分隔的年份，强制重建这些年")
    ap.add_argument("--all-panels", action="store_true", help="重扫 mirror 重建全部年度面板")
    ap.add_argument("--json", default=None, help="把结果写到该文件")
    args = ap.parse_args(argv)

    mirror = Path(args.mirror)
    if not daily_dir(mirror).is_dir():
        log(f"镜像目录不存在: {daily_dir(mirror)}")
        return 2
    result: dict[str, Any] | None = None
    if args.scan:
        result = clean_daily_files(mirror, apply=False)
    if args.apply:
        years = [int(y) for y in args.panel_years.split(",")] if args.panel_years else None
        result = apply_cleaning(mirror, rebuild_all_panels=args.all_panels, panel_years=years,
                                with_panel=not args.no_panel)
    if args.verify:
        result = verify(mirror)
    if result is None:
        ap.print_help()
        return 2
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str),
                                   encoding="utf-8")
    summary = {k: v for k, v in result.items() if k not in ("per_file", "samples", "panels")}
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
