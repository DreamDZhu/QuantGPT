"""T31：PIT 目录 / 状态 API（只读，不改任何数据、不触发重建）。

端点:
  GET /api/v1/pit/status   面板可用性 + 行数/码数/指标数/窗口/最后构建(generated_at)/
                           schema_version/增量水位(last_ann_date)/前视违规(future_violations)
                           last_ann_date 取 meta.last_ann_date（增量水位，T34 起优先），
                           面板 ann_date 最大值只在 meta 没有该字段时回退；两个原值分别落在
                           meta_last_ann_date / panel_last_ann_date，来源标 last_ann_date_source。
  GET /api/v1/pit/catalog  四大分类（盈利/成长/质量/估值）× 逐指标公式/源表/单位/别名 +
                           meta 真值覆盖率 + 日频派生(pe/pb/ps/dividend_yield)口径说明

边界纪律（与 data-health 同一套）:
- 缺面板/缺 meta 一律 `available=false` + `reason`，**不抛 404/500**；非法 query 参数 → 422。
- status 需要全表扫描（panel.parquet 只读 code/trade_date/indicator/ann_date 四列）：
  按 (面板路径, mtime_ns, 大小) 做缓存键，TTL :data:`STATUS_CACHE_TTL_SECONDS`(60s)——
  首次扫描一次，60s 内重复请求不再扫表；面板被重建（文件变了）自动失效重扫。
- catalog 只读 meta.json（每指标每报告期的真实覆盖率），不扫面板。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import APIRouter, HTTPException

from ..fundamental_history import panel_meta_path, panel_path
from ..pit_catalog import (
    CATEGORY_IDS,
    SCHEMA_VERSION,
    STATUS_CACHE_TTL_SECONDS,
    build_catalog_payload,
    resolve_category,
)

router = APIRouter(prefix="/api/v1/pit", tags=["pit"])
logger = logging.getLogger(__name__)

#: 扫描只需要这四列（value/report_period 不读，压住解析成本）。
_SCAN_COLUMNS = ["code", "trade_date", "indicator", "ann_date"]

#: status 全表扫描结果的进程内缓存（key → payload），见模块 docstring。
_STATUS_CACHE: dict[str, Any] = {"key": None, "expires_at": 0.0, "payload": None}
#: 真实发生过几次全表扫描（单测断言「缓存不重复扫描」用的计数器）。
_panel_scan_count = 0


def _cache_key() -> tuple:
    def _stat(path: Path) -> tuple | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    p, m = panel_path(), panel_meta_path()
    return (str(p), _stat(p), str(m), _stat(m))


def _read_meta() -> dict[str, Any] | None:
    path = panel_meta_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number)


def _meta_last_ann_date(meta: Any) -> int | None:
    """增量水位 meta.last_ann_date（T34：它比面板里的 ann_date 最大值更新——
    公告到达但还没到生效交易日时，水位已经推进而面板没有那一行）。"""
    if not isinstance(meta, dict):
        return None
    return _as_int(meta.get("last_ann_date"))


def _scan_panel_stats() -> dict[str, Any] | None:
    """全表扫描面板统计；不可读/空表 → None（调用方按 available=false 处理）。"""
    global _panel_scan_count
    _panel_scan_count += 1
    path = panel_path()
    if not path.exists():
        return None
    try:
        frame = pd.read_parquet(path, columns=_SCAN_COLUMNS)
    except Exception:
        logger.exception("PIT 面板不可读: %s", path)
        return None
    if frame is None or len(frame) == 0:
        return None
    trade = pd.to_numeric(frame["trade_date"], errors="coerce")
    ann = pd.to_numeric(frame["ann_date"], errors="coerce")
    window = [int(trade.min()), int(trade.max())] if trade.notna().any() else [None, None]
    return {
        "rows": int(len(frame)),
        "codes": int(frame["code"].nunique()),
        "indicators": int(frame["indicator"].nunique()),
        "window": window,
        "last_ann_date": int(ann.max()) if ann.notna().any() else None,
        "future_violations": int((trade <= ann).sum()),
    }


@router.get("/status")
def pit_status(refresh: bool = False) -> dict[str, Any]:
    """PIT 面板状态。缺面板 → available=false + reason（不 500）。全表扫描缓存 60s。"""
    key = _cache_key()
    now = time.time()
    cached = _STATUS_CACHE
    if not refresh and cached["key"] == key and cached["payload"] is not None and now < cached["expires_at"]:
        payload = dict(cached["payload"])
        payload["cache"] = {"hit": True, "ttl_seconds": STATUS_CACHE_TTL_SECONDS,
                           "cached_at": cached["cached_at"], "scans_total": _panel_scan_count}
        return payload

    meta = _read_meta()
    meta_indicators = (meta or {}).get("indicators")
    stats = _scan_panel_stats()
    # 增量水位的口径（T34）：meta.last_ann_date 优先，面板 ann_date 最大值只作回退。
    # 两者经常不同：公告已处理完（水位推进）但生效交易日还没到 → 面板里没有那一行。
    meta_last_ann = _meta_last_ann_date(meta)
    panel_last_ann = _as_int((stats or {}).get("last_ann_date"))

    generated_at = (meta or {}).get("generated_at")
    schema_version = (meta or {}).get("schema_version") or SCHEMA_VERSION
    if stats is None:
        payload: dict[str, Any] = {
            "available": False,
            "reason": ("panel.parquet 不存在或不可读（未构建 PIT 面板）"
                       if not panel_path().exists() else "panel.parquet 存在但不可读/为空"),
            "rows": None, "codes": None, "indicators": None, "window": None,
            "last_ann_date": None, "future_violations": None,
            "last_ann_date_source": "none",
            "panel_last_ann_date": None,
            "meta_last_ann_date": meta_last_ann,
            "generated_at": generated_at,
            "schema_version": schema_version,
            "meta_available": meta is not None,
            "meta_indicators": len(meta_indicators) if meta_indicators else 0,
            "build_mode": (meta or {}).get("build_mode"),
            "last_build_at": (meta or {}).get("last_build_at"),
        }
    else:
        resolved_last_ann = meta_last_ann if meta_last_ann is not None else panel_last_ann
        payload = {
            "available": True,
            "reason": None,
            **stats,
            "last_ann_date": resolved_last_ann,
            "last_ann_date_source": ("meta" if meta_last_ann is not None
                                     else ("panel" if panel_last_ann is not None else "none")),
            "panel_last_ann_date": panel_last_ann,
            "meta_last_ann_date": meta_last_ann,
            "generated_at": generated_at,
            "schema_version": schema_version,
            "meta_available": meta is not None,
            "meta_indicators": len(meta_indicators) if meta_indicators else 0,
            "coverage_rule": (meta or {}).get("coverage_rule"),
            "build_mode": (meta or {}).get("build_mode"),
            "last_build_at": (meta or {}).get("last_build_at"),
            "degradation_note": ("面板可读但缺 meta.json：覆盖率/构建时间不可得"
                                 if meta is None else None),
        }

    cached.update({"key": key, "payload": payload, "expires_at": now + STATUS_CACHE_TTL_SECONDS,
                   "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    out = dict(payload)
    out["cache"] = {"hit": False, "ttl_seconds": STATUS_CACHE_TTL_SECONDS,
                    "cached_at": cached["cached_at"], "scans_total": _panel_scan_count}
    return out


@router.get("/catalog")
def pit_catalog(category: str | None = None) -> dict[str, Any]:
    """四大分类 × 逐指标公式/源表/单位/别名 + meta 真值覆盖率。

    `category` 可选过滤（id 或中文标签：profitability|growth|quality|valuation /
    盈利|成长|质量|估值）；无法识别 → 422。meta.json 缺失 → available=false +
    reason，但目录静态契约（公式/分类）照常完整返回，coverage 置空。
    """
    cat = resolve_category(category)
    if category is not None and cat is None:
        raise HTTPException(status_code=422, detail={
            "error": f"unknown category: {category!r}",
            "allowed": list(CATEGORY_IDS),
        })
    meta = _read_meta()
    meta_indicators = (meta or {}).get("indicators")
    if meta is None:
        return build_catalog_payload(
            None, category=cat, available=False,
            reason="fundamentals_pit/meta.json 缺失或不可读：覆盖率不可得（指标目录静态契约不受影响）",
        )
    if meta_indicators is None:
        return build_catalog_payload(
            None, category=cat, available=False,
            reason="meta.json 里没有 indicators 段：覆盖率不可得",
        )
    return build_catalog_payload(meta_indicators, category=cat, available=True, reason=None)
