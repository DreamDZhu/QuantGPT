"""数据健康 / 校验 API（P5）

数据来源:
- 镜像元数据: data/mirror/meta.json（构建时间/每码 rows/first/last）
- 代码快照: data/mirror/codes.json
- 审计结果: logs/mirror_audit_*.json（build_mirror.py --audit 生成）
- 多源对照: market2/daily_full/stock_sina/*.parquet（sina 全历史，不复权）

端点:
  GET  /api/v1/data-health/summary    覆盖概览 + 缺失清单 + 最新审计摘要
  GET  /api/v1/data-health/anomalies  OHLC 异常明细（来自最近审计）
  GET  /api/v1/data-health/diff       与 sina 源抽样对账（缓存 10 分钟）
  POST /api/v1/data-health/audit      重新跑全量审计（约 30-60s）
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pandas as pd
from fastapi import APIRouter, HTTPException, Query

router = APIRouter(prefix="/api/v1/data-health", tags=["data-health"])

MIRROR = Path(os.environ.get("QUANTGPT_MIRROR_DIR", r"G:/ptrade/data/mirror"))
LOG_DIR = Path(os.environ.get("QUANTGPT_LOG_DIR", r"G:/ptrade/logs"))
LEGACY_DIR = Path(os.environ.get("QUANTGPT_LEGACY_DIR", r"G:/ptrade/data/market2/daily_full/stock_sina"))
BUILD_SCRIPT = Path(os.environ.get("QUANTGPT_MIRROR_SCRIPT", r"G:/ptrade/tools/market_data/build_mirror.py"))

_summary_cache: dict = {"ts": 0.0, "data": None}
_diff_cache: dict = {"ts": 0.0, "data": None}
_SUMMARY_TTL = 60
_DIFF_TTL = 600


def _latest_audit() -> tuple[str | None, dict | None, float | None]:
    files = sorted(LOG_DIR.glob("mirror_audit_*.json"))
    if not files:
        return None, None, None
    p = files[-1]
    try:
        return p.name, json.loads(p.read_text(encoding="utf-8")), p.stat().st_mtime
    except Exception:
        return p.name, None, None


@router.get("/summary", summary="镜像覆盖概览")
def summary():
    now = time.time()
    if _summary_cache["data"] is not None and now - _summary_cache["ts"] < _SUMMARY_TTL:
        return _summary_cache["data"]

    meta_path = MIRROR / "meta.json"
    if not meta_path.exists():
        raise HTTPException(404, "镜像尚未构建（缺 meta.json）")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    codes_meta = meta.get("codes", {})

    snapshot = []
    codes_path = MIRROR / "codes.json"
    if codes_path.exists():
        snapshot = json.loads(codes_path.read_text(encoding="utf-8"))
    have = set()
    for k in codes_meta:
        have.add(k.split("_", 1)[1] if "_" in k else k)
    want = {c["code"] for c in snapshot} if snapshot else set()
    missing = sorted(want - have)

    first_years = Counter()
    last_dates = Counter()
    short_codes = []
    for code, info in codes_meta.items():
        if info.get("error"):
            continue
        first = info.get("first")
        last = info.get("last")
        if first:
            first_years[str(first)[:4]] += 1
        if last:
            last_dates[str(last)] += 1
        rows = info.get("rows", 0)
        if rows and rows < 250:  # 约 1 年交易日，视为新股/短历史
            short_codes.append({"code": code, "rows": rows, "first": first})

    audit_name, audit, audit_mtime = _latest_audit()
    data = {
        "built_at": meta.get("built_at"),
        "files": meta.get("files"),
        "total_rows": meta.get("total_rows"),
        "codes_in_snapshot": len(want),
        "codes_in_mirror": len(have),
        "missing_from_mirror": missing[:50],
        "missing_count": len(missing),
        "extra_in_mirror": len(have - want),
        "first_year_histogram": dict(sorted(first_years.items())),
        "latest_date": max(last_dates) if last_dates else None,
        "date_tail": dict(last_dates.most_common(5)),
        "short_history_count": len(short_codes),
        "short_history_sample": sorted(short_codes, key=lambda x: x["rows"])[:15],
        "audit": {
            "file": audit_name,
            "mtime": audit_mtime,
            "files": (audit or {}).get("files"),
            "total_rows": (audit or {}).get("total_rows"),
            "latest_date": (audit or {}).get("latest_date"),
            "anomaly_files": (audit or {}).get("anomaly_files"),
        },
        "generated_at": now,
    }
    _summary_cache.update(ts=now, data=data)
    return data


@router.get("/anomalies", summary="OHLC 异常明细")
def anomalies(limit: int = Query(100, ge=1, le=1000)):
    _, audit, _ = _latest_audit()
    if audit is None:
        raise HTTPException(404, "尚无审计结果，请先 POST /audit")
    rows = audit.get("anomalies", [])
    rows = sorted(rows, key=lambda x: -(x.get("ohlc_violations") or 0))
    return {"count": len(rows), "items": rows[:limit],
            "definition": "high<low 或 close 越出 [low,high] 的日记录数"}


@router.post("/audit", summary="重新运行全量审计")
def run_audit(timeout: int = Query(300, ge=30, le=900)):
    if not BUILD_SCRIPT.exists():
        raise HTTPException(500, f"构建脚本不存在: {BUILD_SCRIPT}")
    t0 = time.time()
    try:
        proc = subprocess.run([sys.executable, str(BUILD_SCRIPT), "--audit"],
                              capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "QUANTGPT_LOG_DIR": str(LOG_DIR)})
    except subprocess.TimeoutExpired:
        raise HTTPException(504, f"审计超时（>{timeout}s）")
    if proc.returncode != 0:
        raise HTTPException(500, f"审计失败: {(proc.stderr or proc.stdout)[-500:]}")
    name, audit, mtime = _latest_audit()
    _summary_cache.update(ts=0.0, data=None)
    return {"ok": True, "seconds": round(time.time() - t0, 1), "file": name,
            "mtime": mtime, "summary": audit}


@router.get("/diff", summary="与 sina 源抽样对账")
def diff(sample: int = Query(120, ge=10, le=500), days: int = Query(250, ge=20, le=2000),
         refresh: bool = False):
    now = time.time()
    key = f"{sample}:{days}"
    if not refresh and _diff_cache["data"] is not None and _diff_cache.get("key") == key \
            and now - _diff_cache["ts"] < _DIFF_TTL:
        return _diff_cache["data"]

    if not MIRROR.exists() or not LEGACY_DIR.exists():
        raise HTTPException(404, "镜像或 sina 数据目录不存在")
    files = sorted((MIRROR / "daily").glob("*.parquet"))
    # 只对照股票前缀（sina 源只含 0/3/6/9）
    files = [p for p in files if p.stem.split("_")[1][:1] in ("0", "3", "6", "9")]
    if not files:
        raise HTTPException(404, "镜像 daily 目录为空")
    # 均匀抽样，保证覆盖不同板块
    step = max(1, len(files) // sample)
    picked = files[::step][:sample]

    rel_diffs = []
    worst = []
    compared = 0
    for p in picked:
        code = p.stem.split("_", 1)[1]
        lp = LEGACY_DIR / f"{p.stem.split('_')[0]}{code}.parquet"
        if not lp.exists():
            continue
        try:
            m = pd.read_parquet(p, columns=["date", "close", "amount"])
            s = pd.read_parquet(lp, columns=["date", "close", "amount"])
        except Exception:
            continue
        s["date"] = pd.to_datetime(s["date"]).dt.strftime("%Y%m%d").astype("int64")
        m = m.dropna(subset=["close"])
        s = s.dropna(subset=["close"])
        tail = m.sort_values("date").tail(days)
        merged = tail.merge(s, on="date", suffixes=("_m", "_s"))
        if merged.empty:
            continue
        merged = merged[merged["close_s"] > 0]
        rel = ((merged["close_m"] - merged["close_s"]).abs() / merged["close_s"])
        compared += len(rel)
        if len(rel):
            rel_diffs.append(float(rel.median()))
            worst.append({"code": code, "rows": int(len(rel)),
                          "median_rel_diff": round(float(rel.median()), 6),
                          "max_rel_diff": round(float(rel.max()), 6)})
    if not worst:
        raise HTTPException(404, "无可对照样本")

    all_med = pd.Series([w["median_rel_diff"] for w in worst])
    worst_sorted = sorted(worst, key=lambda x: -x["median_rel_diff"])[:10]
    data = {
        "sample_codes": len(worst),
        "rows_compared": compared,
        "median_abs_rel_diff": round(float(all_med.median()), 8),
        "p95_abs_rel_diff": round(float(all_med.quantile(0.95)), 8),
        "max_abs_rel_diff": round(float(all_med.max()), 8),
        "worst_codes": worst_sorted,
        "window_days": days,
        "note": "close 均为不复权；差异应≈0（同源新浪），>0.5% 属可疑",
        "generated_at": now,
    }
    _diff_cache.update(ts=now, data=data, key=key)
    return data
