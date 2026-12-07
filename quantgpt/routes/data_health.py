"""数据健康 / 校验 API（P5 + T5 v2）

数据来源（只读，不改任何数据）:
- stockdb 镜像: `data/mirror/{meta.json, codes.json, daily/*.parquet, panel/panel_YYYY.parquet}`
- 星耀落盘: `data/xingyao/` —— `60m/*.parquet` + 覆盖统计 meta.json + 回补断点 state.json、
  `index_constituent/{hs300,zz500,csi1000}.parquet`、`financials/*`、
  `fundamentals_pit/{panel.parquet,meta.json}`、`fundamentals/{period}/indicators.parquet`
- 星耀基准: `data/benchmark_xingyao/{hs300,zz500,csi1000}.parquet`
- 每日同步编排: `data/state/sync_status.json`（18:00 编排写，缺失即视为未运行）
- baostock 守卫状态: `quantgpt/baostock_guard.state()`
- 审计结果: `logs/mirror_audit_*.json`（build_mirror.py --audit 生成）

边界纪律:
- 缺文件/缺目录一律 `available=false` + `reason`，**不抛 404/500**；参数校验失败返回 `error` 字段。
- 所有读操作不阻塞超过 ~3s：星耀 healthz 用 2s HTTP 超时 + 2.5s 硬截止（超时也按不可用处理）。
- 对账一律「星耀日K(source=sdk) ↔ stockdb 镜像 raw」（两侧都不复权）；旧的新浪对照数据集已删除。

端点:
  GET  /api/v1/data-health/sources      三源清单 + 每个数据集的明细/缺失项
  GET  /api/v1/data-health/sync-status  每日同步状态（编排文件 + 镜像/60m/冻结状态）
  GET  /api/v1/data-health/compare      星耀日K vs 镜像 raw 抽样对账（缓存 24 小时）
  GET  /api/v1/data-health/diff         已废弃：/compare 的兼容别名（deprecated=true）
  GET  /api/v1/data-health/summary      镜像覆盖概览 + 回测默认日期口径（min/default_start/default_end，T10）
                                        + 停牌占位行统计（placeholder_rows / placeholder，方案A）
  GET  /api/v1/data-health/anomalies    真异常明细；停牌占位行单列在 placeholder 小节，不计入真异常
  POST /api/v1/data-health/audit        重新跑全量镜像审计（保留）
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout
from datetime import date as _date
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

import pandas as pd
from fastapi import APIRouter, HTTPException, Query

from ..baostock_guard import state as baostock_state
from ..schemas import FACTOR_RESEARCH_MIN_DATE
from ..schemas import iso_date as _iso_date
from ..xingyao_client import XingYao, XingYaoError

router = APIRouter(prefix="/api/v1/data-health", tags=["data-health"])

MIRROR = Path(os.environ.get("QUANTGPT_MIRROR_DIR", r"G:/ptrade/data/mirror"))
LOG_DIR = Path(os.environ.get("QUANTGPT_LOG_DIR", r"G:/ptrade/logs"))
XINGYAO_DIR = Path(os.environ.get("QUANTGPT_XINGYAO_DIR", r"G:/ptrade/data/xingyao"))
BENCHMARK_DIR = Path(os.environ.get("QUANTGPT_BENCHMARK_XINGYAO_DIR", r"G:/ptrade/data/benchmark_xingyao"))
STATE_DIR = Path(os.environ.get("QUANTGPT_STATE_DIR") or (MIRROR.parent / "state"))
BUILD_SCRIPT = Path(os.environ.get("QUANTGPT_MIRROR_SCRIPT", r"G:/ptrade/tools/market_data/build_mirror.py"))
XY_BASE_URL = (os.environ.get("XINGYAO_BASE_URL") or "http://localhost:8686").rstrip("/")

#: 指数名 → 星耀指数代码（与 universe_service / benchmark_service 一致）。
INDEX_NAMES: dict[str, str] = {"hs300": "000300.SH", "zz500": "000905.SH", "csi1000": "000852.SH"}

#: healthz 的 HTTP 超时与请求侧硬截止：星耀卡住也不许把 /sources 拖慢。
_XY_HEALTH_TIMEOUT = 2.0
_XY_HEALTH_DEADLINE = 2.5
#: 对账的日K 请求超时（对账结果缓存 24 小时，不会每问一次打一次上游）。
_XY_KLINE_TIMEOUT = 30.0

SUMMARY_FILE_NAME = "sync_status.json"
EXPECTED_SCHEDULE = "18:00"

#: 占位行统计（由 `python -m quantgpt.mirror_placeholder_clean --apply` 写，这里只读）。
PLACEHOLDER_STATS_NAME = "placeholder_stats.json"
#: 与 quantgpt/placeholder_rows.py 同一条口径的对外说明（健康页展示用）。
PLACEHOLDER_DEFINITION = {
    "zh": ("占位行：volume=0 且 (open=high=low=0 或 open=high=low=close 冻结价)。"
           "一字板/涨跌停（volume>0）不算占位。占位行的开高低已置 NaN，收盘保留，不删除任何行；"
           "占位行不计入真异常。"),
    "en": ("Placeholder row: volume=0 and (open=high=low=0 or a frozen open=high=low=close). "
           "Limit-up/down one-price bars with volume>0 are never placeholders. "
           "Placeholder rows have O/H/L set to NaN while close is kept; no row is deleted, "
           "and they are excluded from real anomalies."),
}
PLACEHOLDER_KIND_LABELS = {
    "ohl_zero": {"zh": "停牌占位（开高低=0 且零成交）", "en": "Suspended placeholder (O=H=L=0, zero volume)"},
    "zero_volume_frozen": {"zh": "零成交冻结价", "en": "Zero-volume frozen price"},
}

_summary_cache: dict = {}
_sources_cache: dict = {}
_compare_cache: dict = {}
_probe_cache: dict = {}
_cache_lock = threading.Lock()
_PROBE_TTL = 30
_HEALTH_TTL = 24 * 60 * 60
_MAX_CACHE_KEYS = 32
_sync_generations: dict = {}
_audit_generation = 0


def _health_cache_key(*params):
    state_path = STATE_DIR / SUMMARY_FILE_NAME
    raw = _read_json(state_path)
    if isinstance(raw, Mapping) and raw.get("ok") is True:
        completed = raw.get("finished_at") or raw.get("ran_at")
        if completed:
            _sync_generations[state_path] = completed
    return (MIRROR, XINGYAO_DIR, BENCHMARK_DIR, state_path, _sync_generations.get(state_path), *params)


def _cached_snapshot(cache: dict, key: tuple, now: float):
    entry = cache.get(key)
    if entry is not None and 0 <= now - entry[0] < _HEALTH_TTL:
        return entry
    return None


def _store_snapshot(cache: dict, key: tuple, now: float, data: dict) -> None:
    with _cache_lock:
        cache.pop(key, None)
        cache[key] = (now, data)
        while len(cache) > _MAX_CACHE_KEYS:
            cache.pop(next(iter(cache)), None)


# ─── 通用读取助手（一律容错，不抛） ────────────────────────────────

def _read_json(path: Path) -> Any:
    try:
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _count_parquets(directory: Path) -> int:
    try:
        return sum(1 for p in directory.glob("*.parquet") if p.is_file())
    except Exception:
        return 0


def _first_existing(candidates: Iterable[Path]) -> Path | None:
    for candidate in candidates:
        try:
            if candidate.exists():
                return candidate
        except Exception:
            continue
    return None


def _parquet_rows(path: Path) -> int | None:
    """parquet 行数（只读 footer，不载入数据）。读不到返回 None。"""
    try:
        import pyarrow.parquet as pq

        return int(pq.ParquetFile(str(path)).metadata.num_rows)
    except Exception:
        pass
    try:
        return int(len(pd.read_parquet(path)))
    except Exception:
        return None


def _parquet_columns(path: Path) -> list[str]:
    try:
        import pyarrow.parquet as pq

        return [str(field.name) for field in pq.ParquetFile(str(path)).schema]
    except Exception:
        try:
            return [str(column) for column in pd.read_parquet(path).columns]
        except Exception:
            return []


def _as_int(value: Any) -> int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number)


def _compact_date(value: Any) -> int | None:
    """任意日期表示 → yyyymmdd 整数；解析失败返回 None。"""
    if value is None:
        return None
    if isinstance(value, (_date, datetime)):
        return int(value.strftime("%Y%m%d"))
    direct = _as_int(value)
    if direct is not None and 19000101 <= direct <= 21001231:
        return direct
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(datetime.strptime(text[: len(fmt) + 2].strip(), fmt).strftime("%Y%m%d"))
        except ValueError:
            continue
    return None


def _iso_age_hours(iso: Any) -> float | None:
    """ISO 时间字符串 → 距今小时数；不可解析返回 None。"""
    if not iso:
        return None
    try:
        parsed = datetime.fromisoformat(str(iso))
    except ValueError:
        return None
    return round((datetime.now() - parsed).total_seconds() / 3600.0, 2)


def _stats(values: Iterable[float]) -> dict:
    """一组相对差的 median/p95/max（入参已 round 8 位）。"""
    vals = [float(v) for v in values]
    if not vals:
        return {"n": 0, "median": None, "p95": None, "max": None}
    series = pd.Series(vals, dtype="float64")
    return {"n": int(len(series)), "median": round(float(series.median()), 8),
            "p95": round(float(series.quantile(0.95)), 8), "max": round(float(series.max()), 8)}


def _latest_audit() -> tuple[str | None, dict | None, float | None]:
    files = sorted(LOG_DIR.glob("mirror_audit_*.json"))
    if not files:
        return None, None, None
    path = files[-1]
    try:
        return path.name, json.loads(path.read_text(encoding="utf-8")), path.stat().st_mtime
    except Exception:
        return path.name, None, None


def _placeholder_unavailable(reason: str) -> dict:
    return {"available": False, "reason": reason, "rows": None, "files": None,
            "by_kind": {}, "by_year": {}, "unclassified_zero_volume": None,
            "unmarked_placeholder_rows": None, "samples": [],
            "definition": PLACEHOLDER_DEFINITION, "kind_labels": PLACEHOLDER_KIND_LABELS}


def _placeholder_stats() -> dict:
    """停牌占位行统计（只读）。缺文件一律 available=false，不抛 404/500。

    首选 ``<mirror>/placeholder_stats.json``（清洗工具写的验收快照）；
    没有则退回最新审计文件里的 ``placeholder_*`` 字段；都没有就报不可用。
    """
    stats = _read_json(MIRROR / PLACEHOLDER_STATS_NAME)
    if isinstance(stats, Mapping) and stats.get("placeholder_rows") is not None:
        return {
            "available": True, "reason": None,
            "source": f"mirror/{PLACEHOLDER_STATS_NAME}",
            "generated_at": stats.get("generated_at"),
            "rows": int(stats.get("placeholder_rows") or 0),
            "files": int(stats.get("files_with_placeholder") or 0),
            "files_scanned": stats.get("files_scanned"),
            "rows_scanned": stats.get("rows_scanned"),
            "by_kind": dict(stats.get("by_kind") or {}),
            "by_year": dict(stats.get("by_year") or {}),
            "unclassified_zero_volume": int(stats.get("unclassified_zero_volume") or 0),
            "unmarked_placeholder_rows": int(stats.get("unmarked_placeholder_rows") or 0),
            "samples": list(stats.get("samples") or [])[:10],
            "definition": PLACEHOLDER_DEFINITION,
            "kind_labels": stats.get("kinds") or PLACEHOLDER_KIND_LABELS,
        }
    _, audit, audit_mtime = _latest_audit()
    if isinstance(audit, Mapping) and (audit.get("placeholder_rows") is not None
                                       or audit.get("placeholder_files") is not None):
        return {
            "available": True, "reason": None, "source": "mirror_audit (audit 快照)",
            "generated_at": audit_mtime,
            "rows": int(audit.get("placeholder_rows") or 0),
            "files": int(audit.get("placeholder_files") or 0),
            "by_kind": dict(audit.get("placeholder_by_kind") or {}),
            "by_year": {}, "unclassified_zero_volume": None,
            "unmarked_placeholder_rows": audit.get("unmarked_placeholder_rows"),
            "samples": [], "definition": PLACEHOLDER_DEFINITION,
            "kind_labels": PLACEHOLDER_KIND_LABELS,
        }
    return _placeholder_unavailable(
        f"缺少 mirror/{PLACEHOLDER_STATS_NAME}：先跑 python -m quantgpt.mirror_placeholder_clean --apply")


# ─── 星耀客户端与在线探测 ──────────────────────────────────────────

def _xy_client(timeout: float, *, retries: int = 0, backoff: float = 0.0) -> Any:
    token = os.environ.get("XINGYAO_API_TOKEN") or os.environ.get("XY_API_TOKEN") or None
    return XingYao(XY_BASE_URL, token=token, timeout=timeout, max_retries=retries, backoff_base=backoff)


def _probe_xingyao_health() -> dict:
    """healthz：2s HTTP 超时 + 硬截止；任何失败都是 online=false，不抛。"""
    started = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xy-health")

    def elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    try:
        future = pool.submit(_xy_client(_XY_HEALTH_TIMEOUT).healthz)
        try:
            detail = future.result(timeout=max(0.01, _XY_HEALTH_DEADLINE))
        except _FutureTimeout:
            return {"online": False, "latency_ms": elapsed_ms(),
                    "reason": f"healthz 超时（硬截止 >{_XY_HEALTH_DEADLINE}s），已放弃等待", "detail": None}
        except XingYaoError as exc:
            return {"online": False, "latency_ms": elapsed_ms(),
                    "reason": f"星耀不可用: [{exc.code}] {exc.message}", "detail": None}
        except Exception as exc:  # 客户端构造/未知异常也不许冒到 HTTP 层
            return {"online": False, "latency_ms": elapsed_ms(),
                    "reason": f"healthz 探测失败: {type(exc).__name__}: {exc}", "detail": None}
        if isinstance(detail, Mapping):
            slim = {key: value for key, value in list(detail.items())[:10]
                    if isinstance(value, (str, int, float, bool)) or value is None}
        elif isinstance(detail, (str, int, float, bool)) or detail is None:
            slim = detail
        else:
            slim = str(detail)[:200]
        return {"online": True, "latency_ms": elapsed_ms(), "reason": None, "detail": slim}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# ─── 各数据集明细（available=false 而非异常） ──────────────────────

def _mirror_codes(codes_meta: Mapping[str, Any]) -> set[str]:
    """meta["codes"] 的键（`{ex}_{code}`）→ 裸 6 位码集合。"""
    codes: set[str] = set()
    for key in (codes_meta or {}):
        name = str(key)
        codes.add(name.split("_", 1)[1] if "_" in name else name)
    return codes


def _stockdb_section(problems: list[str]) -> dict:
    meta_path = MIRROR / "meta.json"
    meta = _read_json(meta_path)
    meta_ok = isinstance(meta, Mapping)
    if not meta_ok:
        problems.append(f"stockdb.meta: {meta_path} 不存在或不可读（未运行 build_mirror.py）")

    codes_meta: Mapping[str, Any] = (meta.get("codes") or {}) if meta_ok else {}
    firsts = [d for d in (_as_int((info or {}).get("first")) for info in codes_meta.values()) if d]
    lasts = [d for d in (_as_int((info or {}).get("last")) for info in codes_meta.values()) if d]
    daily_dir = MIRROR / "daily"
    daily_files = _count_parquets(daily_dir)

    panel_dir = MIRROR / "panel"
    panel_files = _count_parquets(panel_dir)
    years = sorted({y for y in (_as_int(p.stem.rsplit("_", 1)[-1]) for p in panel_dir.glob("panel_*.parquet")) if y})

    sample_file = None
    if daily_files:
        try:
            matches = sorted(daily_dir.glob("*.parquet"))
            sample_file = matches[0] if matches else None
        except Exception:
            sample_file = None
    columns = _parquet_columns(sample_file) if sample_file else []
    q_cols = [c for c in columns if c.startswith("q_")]
    adj_cols = q_cols + (["adj_factor"] if "adj_factor" in columns else [])
    if q_cols:
        adjustment = {"available": True, "method": "qfq", "columns": adj_cols,
                      "factor_column": "adj_factor" if "adj_factor" in columns else None,
                      "reason": None,
                      "note": "镜像 raw 不复权 + q_* 前复权列（由 stockdb 复权表事件派生）；引擎默认读 q_*"}
    else:
        problems.append("stockdb.adjustment: 镜像日K 未找到 q_* 复权列")
        adjustment = {"available": False, "method": None, "columns": [], "factor_column": None,
                      "reason": "缺 q_* 复权列（复权口径未构建，或样本文件不可读）"}

    minute_dir = _first_existing([MIRROR / "60m", MIRROR / "minute"])
    minute_files = _count_parquets(minute_dir) if minute_dir else 0
    if minute_dir:
        minute = {"available": minute_files > 0, "dir": str(minute_dir), "files": minute_files,
                  "rows": None, "reason": None if minute_files else "镜像分钟目录为空"}
    else:
        minute = {"available": False, "dir": None, "files": 0, "rows": None, "by_design": True,
                  "reason": "一期镜像只含日线；分钟口径以星耀 60m 为主源（stockdb 分钟仅 2025 起）"}

    snapshot = _read_json(MIRROR / "codes.json")
    want = {str(item.get("code")) for item in snapshot
            if isinstance(item, Mapping) and item.get("code")} if isinstance(snapshot, list) else set()
    have = _mirror_codes(codes_meta) if codes_meta else set()
    missing = sorted(want - have)

    return {
        "role": "本地权威源（stockdb 镜像）：日K 全历史 + 复权表；研究热路径只读 parquet",
        "available": bool(meta_ok and daily_files),
        "mirror_dir": str(MIRROR),
        "meta": {
            "available": meta_ok,
            "path": str(meta_path),
            "reason": None if meta_ok else "缺 meta.json",
            "built_at": meta.get("built_at") if meta_ok else None,
            "files": meta.get("files") if meta_ok else None,
            "rows": meta.get("total_rows") if meta_ok else None,
            "mode": (meta.get("stats") or {}).get("mode") if meta_ok else None,
            "age_hours": _iso_age_hours(meta.get("built_at")) if meta_ok else None,
        },
        "daily": {
            "available": daily_files > 0,
            "dir": str(daily_dir),
            "files": daily_files,
            "rows": meta.get("total_rows") if meta_ok else None,
            "latest": max(lasts) if lasts else None,
            "start": min(firsts) if firsts else None,
            "end": max(lasts) if lasts else None,
            "coverage": {
                "daily_start": min(firsts) if firsts else None,
                "daily_end": max(lasts) if lasts else None,
                "codes_with_data": len(have),
                "note": "日K 口径：raw 不复权全字段 + q_* 前复权；起点受 stockdb 源限制（2000-01-04 起）",
            },
        },
        "panel": {
            "available": bool(years),
            "dir": str(panel_dir),
            "files": panel_files,
            "years": list(years),
            "reason": None if years else "缺 panel/panel_YYYY.parquet（按年全市场面板未构建）",
        },
        "minute": minute,
        "adjustment": adjustment,
        "codes": {"snapshot": len(want), "mirror": len(have)},
        "missing": {"count": len(missing), "sample": missing[:50]},
    }


def _xy_60m_section(problems: list[str]) -> dict:
    daily_dir = XINGYAO_DIR / "60m"
    meta_path = _first_existing([daily_dir / "meta.json", XINGYAO_DIR / "meta.json"])
    state_path = _first_existing([daily_dir / "state.json", XINGYAO_DIR / "state.json"])
    meta = _read_json(meta_path) if meta_path else None
    meta_ok = isinstance(meta, Mapping)
    files = _count_parquets(daily_dir)
    state_raw = _read_json(state_path) if state_path else None
    windows = (state_raw.get("windows") or {}) if isinstance(state_raw, Mapping) else {}

    if not meta_ok:
        problems.append("xingyao.60m: 缺 meta.json（未运行 xingyao_sync build-meta）")
    return {
        "available": bool(meta_ok),
        "dir": str(daily_dir),
        "files": files,
        "rows": _as_int(meta.get("rows")) if meta_ok else None,
        "first": meta.get("first") if meta_ok else None,
        "last": meta.get("last") if meta_ok else None,
        "built_at": meta.get("built_at") if meta_ok else None,
        "meta_file": str(meta_path) if meta_path else None,
        "meta_available": meta_ok,
        "reason": None if meta_ok else "缺 60m 覆盖统计 meta.json（只有 parquet 时给不出 rows/first/last）",
        "state": {
            "available": isinstance(state_raw, Mapping),
            "path": str(state_path) if state_path else None,
            "windows_total": len(windows),
            "reason": None if isinstance(state_raw, Mapping) else "缺回补断点 state.json",
        },
        "note": "60m 为星耀主源（时间戳是 bar 起点，bfq 不复权）；1m/5m 不落库",
    }


def _constituent_dir() -> Path:
    """成分缓存目录：优先 <xingyao 根>/index_constituent，兼容把 QUANTGPT_XINGYAO_DIR 直接指向该目录的写法。"""
    candidates = [XINGYAO_DIR / "index_constituent", XINGYAO_DIR]
    for candidate in candidates:
        try:
            if any((candidate / f"{name}.parquet").exists() for name in INDEX_NAMES):
                return candidate
        except Exception:
            continue
    return candidates[0]


def _constituent_items(as_of: int, problems: list[str]) -> dict:
    directory = _constituent_dir()
    items: dict[str, dict] = {}
    for name, index_code in INDEX_NAMES.items():
        path = directory / f"{name}.parquet"
        base = {"available": False, "index_code": index_code, "path": str(path),
                "records": 0, "current_members": 0}
        if not path.exists():
            problems.append(f"xingyao.index_constituent.{name}: 缺 {path}")
            items[name] = {**base, "reason": "缺成分缓存文件（未运行成分刷新）"}
            continue
        try:
            frame = pd.read_parquet(path, columns=["stock6", "indate", "outdate"])
        except Exception as exc:
            problems.append(f"xingyao.index_constituent.{name}: 读取失败 {type(exc).__name__}")
            items[name] = {**base, "reason": f"缓存不可读: {type(exc).__name__}"}
            continue
        if frame.empty:
            problems.append(f"xingyao.index_constituent.{name}: 缓存为空")
            items[name] = {**base, "reason": "缓存为空"}
            continue
        indate = pd.to_numeric(frame["indate"], errors="coerce")
        outdate = pd.to_numeric(frame["outdate"], errors="coerce")
        current = frame[(indate <= as_of) & (outdate.isna() | (outdate > as_of))]
        items[name] = {
            "available": True, "index_code": index_code, "path": str(path),
            "records": int(len(frame)), "current_members": int(current["stock6"].nunique()),
            "first_indate": int(indate.min()) if indate.notna().any() else None,
            "last_indate": int(indate.max()) if indate.notna().any() else None,
            "reason": None,
        }
    return items


def _benchmark_items(problems: list[str]) -> dict:
    items: dict[str, dict] = {}
    for name, index_code in INDEX_NAMES.items():
        path = BENCHMARK_DIR / f"{name}.parquet"
        base = {"available": False, "index_code": index_code, "path": str(path),
                "rows": 0, "first": None, "last": None}
        if not path.exists():
            problems.append(f"xingyao.benchmark.{name}: 缺 {path}")
            items[name] = {**base, "reason": "缺基准缓存文件"}
            continue
        rows = _parquet_rows(path)
        first = last = None
        try:
            series = pd.to_datetime(pd.read_parquet(path, columns=["trade_date"])["trade_date"], errors="coerce")
            if series.notna().any():
                first = int(series.min().strftime("%Y%m%d"))
                last = int(series.max().strftime("%Y%m%d"))
        except Exception:
            first = last = None
        if not rows:
            problems.append(f"xingyao.benchmark.{name}: 缓存无数据行")
        items[name] = {
            "available": bool(rows), "index_code": index_code, "path": str(path),
            "rows": int(rows or 0), "first": first, "last": last,
            "reason": None if rows else "基准缓存为空/不可读",
        }
    return items


def _financials_section(problems: list[str]) -> dict:
    directory = XINGYAO_DIR / "financials"
    files = sorted(directory.glob("*.parquet")) if directory.exists() else []
    items: dict[str, dict] = {}
    for path in files:
        table = path.stem
        state = _read_json(directory / f"{table}.state.json")
        done = state.get("done_batches") if isinstance(state, Mapping) else None
        failed = state.get("failed_batches") if isinstance(state, Mapping) else None
        rows = _parquet_rows(path)
        items[table] = {
            "available": bool(rows), "path": str(path), "rows": int(rows or 0),
            "state": {
                "available": isinstance(state, Mapping),
                "done_batches": len(done) if isinstance(done, Mapping) else 0,
                "failed_batches": len(failed) if isinstance(failed, Mapping) else 0,
            },
            "reason": None if rows else "财报表为空/不可读",
        }
    if not items:
        problems.append("xingyao.financials: 缺财报表缓存（financials/*.parquet 为空）")
    return {
        "available": bool(items), "dir": str(directory), "items": items,
        "reason": None if items else "缺 financials/*.parquet（未运行财报复补）",
    }


def _pit_section(problems: list[str]) -> dict:
    directory = XINGYAO_DIR / "fundamentals_pit"
    panel_path = directory / "panel.parquet"
    meta_path = directory / "meta.json"
    rows = _parquet_rows(panel_path) if panel_path.exists() else None
    meta = _read_json(meta_path)
    meta_ok = isinstance(meta, Mapping)
    indicators = meta.get("indicators") if meta_ok else None
    indicators = indicators if isinstance(indicators, Mapping) else {}
    periods_total = periods_usable = indicators_with_usable = 0
    for body in indicators.values():
        periods = body.get("periods") if isinstance(body, Mapping) else None
        if not isinstance(periods, Mapping):
            continue
        periods_total += len(periods)
        usable = sum(1 for value in periods.values() if isinstance(value, Mapping) and value.get("usable") is True)
        periods_usable += usable
        indicators_with_usable += int(usable > 0)
    available = bool(rows)
    if not available:
        problems.append("xingyao.fundamentals_pit: 缺 panel.parquet（未构建 PIT 面板）")
    return {
        "available": available,
        "panel_path": str(panel_path),
        "panel_rows": int(rows or 0),
        "meta": {
            "available": meta_ok, "path": str(meta_path),
            "reason": None if meta_ok else "缺 fundamentals_pit/meta.json",
            "generated_at": meta.get("generated_at") if meta_ok else None,
            "window": meta.get("window") if meta_ok else None,
            "coverage_rule": meta.get("coverage_rule") if meta_ok else None,
            "indicator_count": len(indicators),
            "periods_total": periods_total,
            "periods_usable": periods_usable,
            "indicators_with_usable": indicators_with_usable,
        },
        "reason": None if available else "缺 fundamentals_pit/panel.parquet",
    }


def _fundamentals_snapshots(problems: list[str]) -> dict:
    directory = XINGYAO_DIR / "fundamentals"
    items: list[dict] = []
    if directory.exists():
        try:
            subdirs = sorted((p for p in directory.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
        except Exception:
            subdirs = []
        for snapshot in subdirs:
            indicators = snapshot / "indicators.parquet"
            rows = _parquet_rows(indicators) if indicators.exists() else None
            items.append({
                "period": snapshot.name,
                "available": bool(rows),
                "rows": int(rows or 0),
                "path": str(indicators),
                "state_available": (snapshot / "state.json").exists(),
                "reason": None if rows else "快照缺 indicators.parquet 或为空",
            })
    if not items:
        problems.append("xingyao.fundamentals: 无基本面快照（fundamentals/{date}/indicators.parquet）")
    else:
        problems.extend(f"xingyao.fundamentals.{item['period']}: {item['reason']}"
                        for item in items if not item["available"])
    return {
        "available": any(item["available"] for item in items), "dir": str(directory), "items": items,
        "reason": None if any(item["available"] for item in items) else "缺可用基本面快照（未运行基本面刷新）",
    }


def _xingyao_section(as_of: int, problems: list[str]) -> dict:
    minute_60m = _xy_60m_section(problems)
    constituents = _constituent_items(as_of, problems)
    benchmark = _benchmark_items(problems)
    financials = _financials_section(problems)
    pit = _pit_section(problems)
    snapshots = _fundamentals_snapshots(problems)
    local_ok = any([
        minute_60m["available"], financials["available"], pit["available"], bool(snapshots["items"]),
        any(item["available"] for item in constituents.values()),
        any(item["available"] for item in benchmark.values()),
    ])
    return {
        "role": "星耀服务（HTTP only）：基本面/成分/基准 + 60 分钟主源；日K 只用于与镜像对账",
        "available": local_ok,
        "base_url": XY_BASE_URL,
        "minute_60m": minute_60m,
        "index_constituent": {
            "available": any(item["available"] for item in constituents.values()),
            "dir": str(_constituent_dir()),
            "as_of": as_of,
            "rule": "INDATE<=as_of 且 (OUTDATE 为空 或 as_of<OUTDATE)：入池当日算入，出池当日不算",
            "items": constituents,
        },
        "benchmark": {
            "available": any(item["available"] for item in benchmark.values()),
            "dir": str(BENCHMARK_DIR),
            "items": benchmark,
        },
        "financials": financials,
        "fundamentals_pit": pit,
        "fundamentals_snapshots": snapshots,
    }


def _baostock_section() -> dict:
    """只读历史 Baostock 守卫状态，不表示供应商仍在使用。"""
    fallback = {"role": "已停用（仅历史守卫记录）", "active": False, "available": False,
                "used": None, "limit": None, "remaining": None, "blocked_until": None,
                "blocked_until_iso": None, "blocked_now": None, "year_blacklist_events": None}
    try:
        state = baostock_state()
    except Exception as exc:
        return {**fallback, "reason": f"守卫状态不可读: {type(exc).__name__}: {exc}"}
    blocked_until = state.get("blocked_until")
    iso = None
    if blocked_until:
        try:
            iso = datetime.fromtimestamp(float(blocked_until)).isoformat(timespec="seconds")
        except (TypeError, ValueError, OSError):
            iso = None
    return {
        "role": "已停用（仅历史守卫记录）",
        "active": False,
        "available": True,
        "date": state.get("date"),
        "used": state.get("used"),
        "limit": state.get("limit"),
        "remaining": state.get("remaining"),
        "blocked_until": blocked_until,
        "blocked_until_iso": iso,
        "blocked_now": bool(state.get("blocked_now")),
        "year_blacklist_events": state.get("year_blacklist_events"),
        "state_file": state.get("state_file"),
        "reason": None,
    }


# ─── qfq 前复权审计小节（读 tools/market_data/audit_qfq.py 的产物）─────────

REPORTS_DIR = Path(os.environ.get("QUANTGPT_REPORTS_DIR", r"G:/ptrade/reports"))
QFQ_AUDIT_DIR = REPORTS_DIR / "data_quality"
QFQ_AUDIT_PATH = QFQ_AUDIT_DIR / "qfq_audit.json"
QFQ_AUDIT_MD_PATH = QFQ_AUDIT_DIR / "qfq_audit.md"

_QFQ_EMPTY = {
    "daily": {"files": 0, "files_scanned": 0, "files_ok": 0, "files_missing_q_columns": 0,
              "files_unreadable": 0, "rows_checked": 0, "ratio_violations": 0},
    "panel": {"files": 0, "years": [], "qfq_mismatches": 0, "raw_close_mismatches": 0},
    "m60": {"files": 0, "files_with_q_columns": 0, "files_missing_q_columns": 0,
            "files_unreadable": 0, "rows_checked": 0, "ratio_violations": 0},
    "etf": {"codes_total": 0, "codes_with_events": 0, "codes_without_events": 0,
            "codes_without_events_but_adj_ne_1": 0},
    "index_benchmark": {"files": [], "adjusted": False, "note": "无审计结果"},
    "summary": {"ok": False, "problem_count": 0, "problems": []},
}


def _qfq_section(problems: list[str]) -> dict:
    """qfq 审计小节：读 reports/data_quality/qfq_audit.json。

    缺文件 / 坏 JSON 一律 available=false + reason（不 500），并把问题写进 problems。
    """
    section: dict[str, Any] = {
        "available": False,
        "reason": None,
        "path": str(QFQ_AUDIT_PATH),
        "md_path": str(QFQ_AUDIT_MD_PATH),
        "generated_at": None,
        "age_hours": None,
        "tolerance": {},
        "daily": dict(_QFQ_EMPTY["daily"]),
        "panel": dict(_QFQ_EMPTY["panel"]),
        "m60": dict(_QFQ_EMPTY["m60"]),
        "etf": dict(_QFQ_EMPTY["etf"]),
        "index_benchmark": dict(_QFQ_EMPTY["index_benchmark"]),
        "summary": dict(_QFQ_EMPTY["summary"]),
        "problems": [],
    }
    if not QFQ_AUDIT_PATH.exists():
        section["reason"] = (f"未生成前复权审计（缺 {QFQ_AUDIT_PATH}）；"
                            "运行 python tools/market_data/audit_qfq.py 生成")
        problems.append("qfq.audit: 缺 qfq_audit.json（未运行 tools/market_data/audit_qfq.py）")
        return section
    payload = _read_json(QFQ_AUDIT_PATH)
    if not isinstance(payload, dict) or not payload:
        section["reason"] = f"{QFQ_AUDIT_PATH.name} 不可解析（JSON 损坏），请重跑 audit_qfq.py"
        problems.append("qfq.audit: qfq_audit.json 不可解析")
        return section

    generated_at = payload.get("generated_at")
    daily = payload.get("mirror_daily") or {}
    panel = payload.get("panel") or {}
    m60 = payload.get("m60") or {}
    etf = payload.get("etf") or {}
    index_b = payload.get("index_benchmark") or {}
    summary = payload.get("summary") or {}
    section.update({
        "available": True,
        "generated_at": generated_at,
        "age_hours": _iso_age_hours(generated_at),
        "tolerance": payload.get("tolerance") or {},
        "daily": {**_QFQ_EMPTY["daily"], **{k: daily.get(k) for k in _QFQ_EMPTY["daily"]}},
        "panel": {**_QFQ_EMPTY["panel"], **{k: panel.get(k) for k in _QFQ_EMPTY["panel"]}},
        "m60": {**_QFQ_EMPTY["m60"], **{k: m60.get(k) for k in _QFQ_EMPTY["m60"]}},
        "etf": {**_QFQ_EMPTY["etf"], **{k: etf.get(k) for k in _QFQ_EMPTY["etf"]}},
        "index_benchmark": {**_QFQ_EMPTY["index_benchmark"],
                            **{k: index_b.get(k) for k in _QFQ_EMPTY["index_benchmark"]}},
        "summary": {**_QFQ_EMPTY["summary"], **{k: summary.get(k) for k in _QFQ_EMPTY["summary"]}},
        "problems": list(summary.get("problems") or []),
        "sections_available": {k: bool(payload.get(k, {}).get("available"))
                               for k in ("mirror_daily", "panel", "m60", "etf", "index_benchmark")},
    })
    if not section["summary"]["ok"]:
        problems.append(
            f"qfq.audit: 前复权审计有 {section['summary']['problem_count']} 个问题"
            "（详见 reports/data_quality/qfq_audit.md）")
    return section


def _with_live_sources(data: dict, now: float, refresh: bool) -> dict:
    # Service availability and remaining quota are not part of the 24h inventory.
    key = (XY_BASE_URL, STATE_DIR)
    cached = _probe_cache.get(key)
    if refresh or cached is None or not 0 <= now - cached[0] < _PROBE_TTL:
        cached = (now, _probe_xingyao_health())
        _store_snapshot(_probe_cache, key, *cached)
    health = cached[1]
    sources = data["sources"]
    xingyao = sources["xingyao"]
    return {**data, "sources": {**sources,
        "xingyao": {**xingyao, "health": health, "available": bool(health["online"] or xingyao.get("available"))},
        "baostock": _baostock_section(),
    }}


# ─── GET /sources ──────────────────────────────────────────────────

@router.get("/sources", summary="三源清单与数据集明细")
def sources(as_of: str | None = Query(None, description="成分在册判定基准日 YYYYMMDD（默认今天）"),
           refresh: bool = False):
    now = time.time()
    as_of_int = _compact_date(as_of) if as_of else int(_date.today().strftime("%Y%m%d"))
    if as_of_int is None:
        return {"available": False, "error": "as_of 需为 YYYYMMDD（8 位）", "reason": "参数校验失败"}
    key = _health_cache_key(_audit_generation, as_of_int)
    cached = None if refresh else _cached_snapshot(_sources_cache, key, now)
    if cached is not None:
        return _with_live_sources({**cached[1], "cache_age_seconds": round(now - cached[0], 1)}, now, refresh)

    problems: list[str] = []
    data = {
        "available": True,
        "generated_at": now,
        "ttl_seconds": _HEALTH_TTL,
        "cache_age_seconds": None,
        "data_root": {"mirror": str(MIRROR), "xingyao": str(XINGYAO_DIR),
                      "benchmark_xingyao": str(BENCHMARK_DIR), "state": str(STATE_DIR)},
        "sources": {
            "stockdb": _stockdb_section(problems),
            "xingyao": _xingyao_section(as_of_int, problems),
        },
        # T9：前复权口径覆盖情况（缺审计时 available=false，不影响其它端点）
        "qfq": _qfq_section(problems),
        "problems": problems,
    }
    _store_snapshot(_sources_cache, key, now, data)
    return _with_live_sources(data, now, refresh)


# ─── GET /sync-status ──────────────────────────────────────────────

@router.get("/sync-status", summary="每日同步状态（18:00 编排 + 各源新鲜度）")
def sync_status():
    path = STATE_DIR / SUMMARY_FILE_NAME
    raw = _read_json(path)
    known = {"ran_at", "finished_at", "started_at", "date", "steps", "duration_seconds"}
    if isinstance(raw, Mapping):
        raw_steps = raw.get("steps")
        steps: Mapping[str, Any] = raw_steps if isinstance(raw_steps, Mapping) else {}
        # 「可选步骤」（如 fundamentals_pit）失败只进 failed_optional_steps：
        # 它不表示行情同步失败（与 sync_orchestrator 的 OPTIONAL_STEPS 同一口径）。
        def _is_failed(step: Any) -> bool:
            return (isinstance(step, Mapping)
                    and str(step.get("status", "ok")).lower()
                    not in ("ok", "success", "done", "skip", "skipped"))

        failed = [name for name, step in steps.items() if _is_failed(step) and not step.get("optional")]
        optional_failed = [name for name, step in steps.items()
                           if _is_failed(step) and step.get("optional")]
        status = {
            "available": True, "has_run": True, "path": str(path), "reason": None,
            "ran_at": raw.get("ran_at") or raw.get("finished_at"),
            "started_at": raw.get("started_at"),
            "date": raw.get("date"),
            "duration_seconds": raw.get("duration_seconds"),
            "steps": dict(steps),
            "failed_steps": failed,
            "failed_optional_steps": list(raw.get("failed_optional_steps") or optional_failed),
            "extra_fields": sorted(key for key in raw if key not in known),
        }
    else:
        status = {
            "available": False, "has_run": False, "path": str(path),
            "reason": f"缺 {SUMMARY_FILE_NAME}（18:00 编排尚未运行或未落状态文件）",
            "ran_at": None, "started_at": None, "date": None, "duration_seconds": None,
            "steps": {}, "failed_steps": [], "failed_optional_steps": [], "extra_fields": [],
        }

    problems: list[str] = []
    stockdb = _stockdb_section(problems)
    xingyao_60m = _xy_60m_section(problems)
    baostock = _baostock_section()
    return {
        "available": True,
        "generated_at": time.time(),
        "expected_schedule": EXPECTED_SCHEDULE,
        "sync_status": status,
        "mirror": {
            "available": stockdb["available"],
            "built_at": stockdb["meta"]["built_at"],
            "age_hours": stockdb["meta"]["age_hours"],
            "files": stockdb["meta"]["files"],
            "rows": stockdb["meta"]["rows"],
            "latest_date": stockdb["daily"]["latest"],
            "panel_years": stockdb["panel"]["years"],
            "missing_count": stockdb["missing"]["count"],
            "reason": stockdb["meta"]["reason"],
        },
        "xingyao_60m": {
            "available": xingyao_60m["available"],
            "built_at": xingyao_60m["built_at"],
            "files": xingyao_60m["files"],
            "rows": xingyao_60m["rows"],
            "first": xingyao_60m["first"],
            "last": xingyao_60m["last"],
            "state": xingyao_60m["state"],
            "reason": xingyao_60m["reason"],
        },
        "baostock": {
            "available": baostock["available"],
            "used": baostock["used"],
            "limit": baostock["limit"],
            "remaining": baostock["remaining"],
            "blocked_until": baostock["blocked_until"],
            "blocked_until_iso": baostock["blocked_until_iso"],
            "blocked_now": baostock["blocked_now"],
            "year_blacklist_events": baostock["year_blacklist_events"],
            "reason": baostock["reason"],
        },
        "problems": problems,
    }


# ─── GET /compare（星耀日K ↔ stockdb 镜像 raw） ────────────────────

def _unavailable(reason: str, target: int | None = None, error: str | None = None) -> dict:
    return {
        "available": False, "reason": reason, "error": error,
        "date": target, "source": "sdk",
        "compared_against": "stockdb 镜像 raw（不复权）：close/volume/amount",
        "sample_codes": 0, "codes_requested": 0, "codes_returned": 0, "rows_compared": 0,
        "skipped": {"no_xingyao_row": 0, "no_mirror_row": 0},
        "close": _stats([]), "volume": _stats([]), "amount": _stats([]),
        "worst": [], "worst_rank_basis": "max(close_rel, volume_rel, amount_rel)",
        "flagged_over_1pct": 0, "ttl_seconds": _HEALTH_TTL, "cached": False,
        "generated_at": time.time(),
    }


def _mirror_latest_date() -> int | None:
    meta = _read_json(MIRROR / "meta.json")
    if not isinstance(meta, Mapping):
        return None
    codes_meta = meta.get("codes") or {}
    lasts = [d for d in (_as_int((info or {}).get("last")) for info in codes_meta.values()) if d]
    return max(lasts) if lasts else None


def _mirror_row(path: Path, target: int) -> Mapping[str, Any] | None:
    try:
        frame = pd.read_parquet(path, columns=["date", "close", "volume", "amount"])
        frame = frame[pd.to_numeric(frame["date"], errors="coerce") == target]
    except Exception:
        return None
    if frame.empty:
        return None
    return frame.iloc[-1]


def _rel_diff(value: Any, base: Any, floor: float) -> float | None:
    """相对差（分母下限 floor 防 0 除）；无法计算返回 None。"""
    try:
        xingyao_value = float(value)
        mirror_value = float(base)
    except (TypeError, ValueError):
        return None
    if xingyao_value != xingyao_value or mirror_value != mirror_value:
        return None
    return round(abs(xingyao_value - mirror_value) / max(abs(mirror_value), floor), 8)


def _compare_impl(target: int | None, sample: int, include_all: bool = False) -> dict:
    if target is None:
        return _unavailable("未指定 date，且镜像 meta 没有 latest（无法确定对账日）")
    daily_dir = MIRROR / "daily"
    if not daily_dir.exists():
        return _unavailable(f"镜像 daily 目录不存在: {daily_dir}", target)
    try:
        files = sorted(p for p in daily_dir.glob("*.parquet") if "_" in p.stem)
    except Exception as exc:
        return _unavailable(f"镜像 daily 目录不可读: {type(exc).__name__}", target)
    if not include_all:
        # 默认只对账股票（0/3/6/9）：基金/转债的 amount 口径与股票不一致（实测差异可达 10 万 %），
        # 混入会污染对账统计；需要时显式 include_all=true。
        files = [p for p in files if p.stem.split("_", 1)[1][:1] in ("0", "3", "6", "9")]
    if not files:
        return _unavailable(f"镜像 daily 目录为空: {daily_dir}", target)

    step = max(1, len(files) // sample)
    codes: list[str] = []
    by_code: dict[str, Path] = {}
    for path in files[::step][:sample]:
        code = path.stem.split("_", 1)[1]
        codes.append(code)
        by_code[code] = path
    if not codes:
        return _unavailable("镜像文件名里没有可解析的 code", target)

    try:
        payload = _xy_client(_XY_KLINE_TIMEOUT, retries=1, backoff=1.0).kline(
            codes, "day", str(target), str(target), source="sdk")
    except XingYaoError as exc:
        return _unavailable(f"星耀日K 请求失败: [{exc.code}] {exc.message}", target)
    except Exception as exc:
        return _unavailable(f"星耀日K 请求异常: {type(exc).__name__}: {exc}", target)

    rows = list(payload.get("rows") or []) if isinstance(payload, Mapping) else []
    xy_rows: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        code = "".join(ch for ch in str(row.get("code") or "") if ch.isdigit())
        if code:
            xy_rows[code] = row

    close_rel: list[float] = []
    volume_rel: list[float] = []
    amount_rel: list[float] = []
    worst: list[dict] = []
    no_xingyao = no_mirror = 0
    for code in codes:
        xrow = xy_rows.get(code)
        if xrow is None:
            no_xingyao += 1
            continue
        mrow = _mirror_row(by_code[code], target)
        if mrow is None:
            no_mirror += 1
            continue
        close = _rel_diff(xrow.get("close"), mrow.get("close"), 1e-9)
        volume = _rel_diff(xrow.get("volume"), mrow.get("volume"), 1.0)
        amount = _rel_diff(xrow.get("amount"), mrow.get("amount"), 1.0)
        if close is None and volume is None and amount is None:
            no_xingyao += 1
            continue
        if close is not None:
            close_rel.append(close)
        if volume is not None:
            volume_rel.append(volume)
        if amount is not None:
            amount_rel.append(amount)
        worst.append({
            "code": code, "date": target, "close_rel": close, "volume_rel": volume,
            "amount_rel": amount,
            "max_rel": max([v for v in (close, volume, amount) if v is not None] or [0.0]),
        })

    if not worst:
        return {**_unavailable(
            f"无可对账样本：星耀返回 {len(xy_rows)}/{len(codes)} 行，镜像命中 0 行"
            "（星耀不覆盖该日/该批代码，或镜像缺该交易日）", target),
            "codes_requested": len(codes), "codes_returned": len(xy_rows),
            "skipped": {"no_xingyao_row": no_xingyao, "no_mirror_row": no_mirror}}

    worst.sort(key=lambda item: -item["max_rel"])
    return {
        "available": True, "reason": None, "error": None,
        "date": target, "source": "sdk",
        "compared_against": "stockdb 镜像 raw（不复权）：close/volume/amount",
        "codes_requested": len(codes), "codes_returned": len(xy_rows),
        "sample_codes": len(worst), "rows_compared": len(worst),
        "skipped": {"no_xingyao_row": no_xingyao, "no_mirror_row": no_mirror},
        "close": _stats(close_rel), "volume": _stats(volume_rel), "amount": _stats(amount_rel),
        "worst": worst[:10], "worst_rank_basis": "max(close_rel, volume_rel, amount_rel)",
        "universe": "all" if include_all else "stocks",
        "flagged_over_1pct": sum(1 for item in worst if item["max_rel"] > 0.01),
        "tolerance_note": "两侧都不复权，正常应≈0；>1% 需查（星耀日K 仅 source=sdk，深度约 2013 起）",
        "ttl_seconds": _HEALTH_TTL, "cached": False, "generated_at": time.time(),
    }


@router.get("/compare", summary="星耀日K vs stockdb 镜像 抽样对账")
def compare(date: str | None = Query(None, description="对账日 YYYYMMDD（默认取镜像最新交易日）"),
            sample: int = Query(120, ge=1, le=500), refresh: bool = False,
            include_all: bool = Query(False, description="含基金/转债（默认仅股票 0/3/6/9）")):
    if date and _compact_date(date) is None:
        return _unavailable("date 需为 YYYYMMDD（8 位）", None, error="date 需为 YYYYMMDD（8 位）")
    target = _compact_date(date) if date else _mirror_latest_date()
    now = time.time()
    key = _health_cache_key(target, sample, include_all)
    cached = None if refresh else _cached_snapshot(_compare_cache, key, now)
    if cached is not None:
        return {**cached[1], "cached": True, "cache_age_seconds": round(now - cached[0], 1)}

    data_out = _compare_impl(target, sample, include_all=include_all)
    if data_out.get("available"):
        _store_snapshot(_compare_cache, key, now, data_out)
    return data_out


# ─── GET /diff（已废弃：/compare 的兼容别名） ──────────────────────

def _legacy_diff_shape(body: dict) -> dict:
    """旧前端字段（median_abs_rel_diff / worst_codes）：只加在别名上，不污染 /compare 缓存。

    旧口径按 per-code 中位数聚合；现在是单日逐码对账，所以 rows 恒为 1、
    median_rel_diff 就是该码当日 close 的相对差。
    """
    close = body.get("close") or {}
    legacy_worst = []
    for item in body.get("worst", []):
        rel = item.get("close_rel")
        legacy_worst.append({"code": item.get("code"), "rows": 1,
                            "median_rel_diff": rel,
                            "max_rel_diff": item.get("max_rel", rel)})
    body["median_abs_rel_diff"] = close.get("median")
    body["p95_abs_rel_diff"] = close.get("p95")
    body["max_abs_rel_diff"] = close.get("max")
    body["worst_codes"] = legacy_worst
    body["window_days"] = 1
    body["legacy_field_note"] = "rows 恒为 1（单日对账）；median/max_rel_diff 即该码当日 close 相对差"
    return body


@router.get("/diff", summary="[已废弃] 旧多源对账端点，现为 /compare 的别名")
def diff(date: str | None = Query(None), sample: int = Query(120, ge=1, le=500),
         days: int = Query(250, ge=1, le=2000), refresh: bool = False,
         include_all: bool = Query(False)):
    body = _legacy_diff_shape(dict(compare(date=date, sample=sample, refresh=refresh,
                                           include_all=include_all)))
    body["deprecated"] = True
    body["alias_of"] = "/api/v1/data-health/compare"
    body["superseded_note"] = (
        "旧 /diff 对照的是新浪全历史缓存（该数据集已随数据源切换删除）；现在等价于 "
        "GET /api/v1/data-health/compare 的单日抽样对账，days 参数已忽略。"
    )
    return body


# ─── 保留的 P5 端点（行为不变） ────────────────────────────────────

@router.get("/summary", summary="镜像覆盖概览")
def summary(refresh: bool = False):
    now = time.time()
    key = _health_cache_key(_audit_generation)
    cached = None if refresh else _cached_snapshot(_summary_cache, key, now)
    if cached is not None:
        return cached[1]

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
    latest_raw = max(last_dates) if last_dates else None
    placeholder = _placeholder_stats()
    data = {
        # T10：回测表单的默认日期口径（前端不得写死日期，一律从这里取）
        "min_start_date": FACTOR_RESEARCH_MIN_DATE,
        "default_start_date": FACTOR_RESEARCH_MIN_DATE,
        "default_end_date": _iso_date(latest_raw),
        "built_at": meta.get("built_at"),
        "files": meta.get("files"),
        "total_rows": meta.get("total_rows"),
        "codes_in_snapshot": len(want),
        "codes_in_mirror": len(have),
        "missing_from_mirror": missing[:50],
        "missing_count": len(missing),
        "extra_in_mirror": len(have - want),
        "first_year_histogram": dict(sorted(first_years.items())),
        "latest_date": latest_raw,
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
        # 方案A：停牌占位行单列，不与真异常混算（口径见 quantgpt/placeholder_rows.py）
        "placeholder_rows": placeholder.get("rows"),
        "placeholder": placeholder,
        "generated_at": now,
    }
    _store_snapshot(_summary_cache, key, now, data)
    return data


@router.get("/anomalies", summary="真异常明细（停牌占位行单列，不计入真异常）")
def anomalies(limit: int = Query(100, ge=1, le=1000)):
    _, audit, _ = _latest_audit()
    if audit is None:
        raise HTTPException(404, "尚无审计结果，请先 POST /audit")
    rows = [dict(item, kind="ohlc_violation") for item in audit.get("anomalies", [])]
    rows = sorted(rows, key=lambda x: -int(x.get("ohlc_violations") or 0))
    placeholder = _placeholder_stats()
    return {
        "count": len(rows),
        "true_anomaly_rows": sum(int(x.get("ohlc_violations") or 0) for x in rows),
        "items": rows[:limit],
        "definition": "真异常：high<low 或 close 越出 [low,high] 的日记录数（停牌占位行不计入，见 placeholder 小节）",
        "definition_en": ("Real anomalies: daily rows with high<low or close outside [low,high]; "
                          "suspension placeholder rows are excluded (see the placeholder block)"),
        "placeholder_rows": placeholder.get("rows"),
        "placeholder": placeholder,
        "note": ("占位行（open=high=low=0 且 volume=0，或 volume=0 的冻结价）已在 mirror/面板里标 is_placeholder "
                 "并把开高低置 NaN（收盘保留、不删行）；它们不是行情缺陷，所以单列在这里。"),
    }


@router.post("/audit", summary="重新运行全量审计")
def run_audit(timeout: int = Query(300, ge=30, le=900)):
    global _audit_generation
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
    _audit_generation += 1
    _summary_cache.clear()
    _sources_cache.clear()
    return {"ok": True, "seconds": round(time.time() - t0, 1), "file": name,
            "mtime": mtime, "summary": audit}
