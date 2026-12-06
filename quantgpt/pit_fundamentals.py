"""T15：把本地 PIT 面板接进回测引擎的基本面增列（离线、只读、不改原始报表）。

数据源：``<xingyao 根>/fundamentals_pit/panel.parquet``，由
:func:`quantgpt.fundamental_history.build_pit_panel` 从本地四大报表派生，long 格式
``code / trade_date / indicator / value / ann_date / report_period``。面板里每条记录的
``trade_date`` 已经是「公告日的下一交易日」，所以本层**不再做任何公告日换算**，只做
「按 (code, trade_date) 向前取最近一条」：公告日当天与之前仍是上一期的值，绝不提前用
未来的数，也不给停牌/退市补 NaN 之外的东西。

字段口径：表达式里的字段名与 ``fundamental_data.ALL_FUNDAMENTAL_NAMES`` 同源，映射见
:data:`PIT_INDICATOR_ALIASES`（``roe→roe_ttm``、``roa→roa_ttm``、``gp_margin→gross_margin``
……；面板里同名的指标同名匹配）。面板没有对应口径 ⇒ 字段不可用：不补 0、不补均值，
调用方拿到 :class:`FundamentalDataUnavailable`（中英双语、点名字段与原因）。

缺失值策略（T16，与 ``fundamental_history`` 共用同一套开关，只改读取口径、不改数据）::

    QUANTGPT_PIT_COVERAGE_POLICY = lenient(默认) | strict
    QUANTGPT_PIT_MIN_COVERAGE    = 0.10
    QUANTGPT_PIT_IMPUTE          = none(默认) | industry_median

- **默认 lenient**：字段可用性只问「请求窗口内有没有任何一个有效值」——低覆盖率**不再**判
  不可用，缺值以 NaN 交付，由 ``rank / zscore / ts_* / IC`` 自行跳过。只有 coverage 低于
  ``QUANTGPT_PIT_MIN_COVERAGE`` 或有效样本 < ``PIT_MIN_VALID_SAMPLES`` 的报告期才整期不取；
  窗口内一个有效值都没有 ⇒ 仍然报错（``no_valid_values``，中英双语）。
- **strict 复现旧行为**：按覆盖率 60% 阈值/meta 的 usable 判定期次，低覆盖字段照旧报
  ``low_coverage`` 不可用。
- 每个字段都带覆盖率诊断：``coverage.periods``（逐期 codes/values_ok/coverage/usable/retained
  与剔除原因）+ ``coverage.summary``（periods / usable / retained 计数），随 ``missing`` 清单
  与日志一起给出。
- ``QUANTGPT_PIT_IMPUTE=industry_median`` 时，宽表里的 NaN 才按 (交易日 × 申万一级行业)
  中位数填（金融单独一组，不跨行业；见 :mod:`quantgpt.pit_impute`），并给出
  ``<字段>_imputed`` 标记列；默认 ``none`` 时本层不调用它。

覆盖率口径与 ``build_pit_panel`` 的 meta 一致：分母是**该 (指标, 报告期) 在面板里出现的全部
代码**（不是请求的股票池）；meta.json 有 coverage/usable 时以它为准（它是剔除金融行业的口径）。

口径变化提醒（对照 ``reports/计划_T15_基本面接入引擎.md`` §6）：走 PIT 之后 ``roe`` 是
**TTM 归母净利 / 期末归母权益**（面板 ``roe_ttm``，与 ``dupont_roe`` 同一个公式），``roa``/``gross_margin``/``net_margin``
同理是 TTM 或时点口径，与原来 baostock 的 ``roeAvg``（单报告期口径）**不同源**：切源前后的
历史回测结果不可直接比较。要旧口径请显式 ``QUANTGPT_FUNDAMENTALS_SOURCE=baostock``。

本层不联网、不改 financials 原始表、不引入新依赖。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping

import pandas as pd

from .fundamental_history import (
    COVERAGE_POLICY_STRICT,
    INDICATORS,
    USABLE_COVERAGE_THRESHOLD,
    coverage_policy,
    min_valid_samples,
    panel_meta_path,
    panel_path,
    period_coverage_facts,
    pit_min_coverage,
    retain_period,
)
from .pit_impute import IMPUTE_INDUSTRY_MEDIAN, apply_impute_policy, impute_policy

logger = logging.getLogger(__name__)

#: 旧版（strict）的可用性阈值：低于它的报告期在 strict 策略下不可用（与 build_pit_panel 的
#: meta 同一条规则）。默认 lenient 策略下它只出现在诊断里，不再决定字段可用性。
COVERAGE_THRESHOLD = USABLE_COVERAGE_THRESHOLD

#: 窗口起点之前还要看多久的公告，用来给「向前取值」做种子（年报最迟次年 4 月末公告）。
SEED_LOOKBACK_DAYS = 1095

PANEL_COLUMNS: tuple[str, ...] = ("code", "trade_date", "indicator", "value", "ann_date", "report_period")

_CODE6_RE = re.compile(r"\d{6}")

#: 每日估值/规模类字段（T28 阶段 A/C，计划_PIT字段补齐_v1 §1/§3）：**不是 PIT 口径**，
#: 由 ``fundamental_data.derive_valuation_fields`` 在合并层用 stockdb 镜像列
#: （``pe_ttm``/``pb``/``total_mv``/``float_mv``/``raw_close``）+ PIT 的 ``dps_ttm``/``revenue_ttm``
#: 派生。它们因此不进 PIT 请求、不进 PIT missing，也不触发 baostock 慢链路。
#: ``total_share`` 是个例外：它同时有 PIT 口径（期末 CAP_STOCK），但**优先**用面板
#: ``total_mv/raw_close``（当日真实股数，比最近一次公告的期末值新），PIT 只在面板列缺失时兜底。
LOCALLY_DERIVED_FIELDS: frozenset[str] = frozenset(
    {"pe", "pb", "total_share", "float_share", "dividend_yield", "ps"}
)

#: 引擎字段名 → 面板指标名候选（按优先级）。空元组 = 明确「面板不提供这个口径」，
#: 不做近似换算（roeAvg≠roe_ttm、权益乘数≠1/(1-负债率) 这类猜测一律不做）。
#: 阶段 A 的估值/规模字段（``pe``/``pb``/``total_share``/``float_share``/``dividend_yield``）走
#: :data:`LOCALLY_DERIVED_FIELDS`；阶段 B/C 的绝对额与杜邦/同比口径已经落到面板指标里
#: （见 ``fundamental_history.INDICATORS``），这里的空元组全部换成真实映射——
#: 表达式白名单不再有「PIT 不供」的空洞，也就不会再整批回退 baostock。
PIT_INDICATOR_ALIASES: dict[str, tuple[str, ...]] = {
    "roe": ("roe_ttm",),
    "roa": ("roa_ttm",),
    "np_margin": ("net_margin",),
    "gp_margin": ("gross_margin",),
    "eps_ttm": ("eps_ttm",),
    "bps": ("bps",),
    "current_ratio": ("current_ratio",),
    "debt_ratio": ("debt_ratio",),
    "asset_turnover": ("asset_turnover_ttm",),
    "inv_turnover": ("inventory_turnover_ttm",),
    "cfo_to_np": ("ocf_to_netprofit",),
    "yoy_ni": ("net_profit_yoy",),
    "yoy_pni": ("net_profit_yoy",),
    # ── T28 阶段 B/C：绝对额与由它派生的口径（面板已落库，不再是空元组）──
    "net_profit": ("net_profit_ttm",),          # 近 4 季归母净利（TTM），不是 baostock 的季度 netProfit
    "revenue": ("revenue_ttm",),                # 近 4 季营业收入（TTM）
    "equity": ("equity",),                      # 期末归母权益
    "assets": ("assets",),                      # 期末总资产
    "total_share": ("total_share",),            # 期末股本（面板市值列缺失时的兜底口径）
    "nav": ("nav",),                            # 净资产（= equity）
    "equity_multiplier": ("equity_multiplier",),    # assets / equity
    "dupont_roe": ("dupont_roe",),                  # net_profit_ttm / equity
    "dupont_asset_turn": ("dupont_asset_turn",),    # revenue_ttm / assets
    "yoy_asset": ("yoy_asset",),                    # 对同季度上年同期
    "yoy_equity": ("yoy_equity",),
    # ps 不在这里：它是「市值 / 营收」的行情侧口径（total_mv 来自面板），由合并层派生。
}


_REASON_TEXT: dict[str, tuple[str, str]] = {
    "no_mapping": ("引擎字段不在 PIT 字段映射表里", "engine field has no PIT mapping entry"),
    "local_derived": (
        "这个字段由合并层本地派生（stockdb 面板的 pe_ttm/pb/total_mv/float_mv/raw_close 与 PIT 的 "
        "dps_ttm/revenue_ttm），PIT 面板不单独供这个口径",
        "field is derived locally in the merge layer (from the stockdb panel pe_ttm/pb/total_mv/float_mv/raw_close "
        "and the PIT dps_ttm/revenue_ttm); the PIT panel does not serve it as an indicator",
    ),
    "no_pit_indicator": ("PIT 指标清单里没有这个口径", "no matching indicator in the PIT indicator registry"),
    "indicator_absent": ("面板里没有这个指标的任何记录（该口径没有落库）", "panel has no rows for this indicator"),
    "no_rows_in_window": ("请求窗口内没有该字段的公告记录", "no records for this field inside the requested window"),
    "no_rows_for_universe": ("面板里这个字段对请求股票池没有记录", "panel has no rows for the requested universe"),
    "low_coverage": ("窗口内所有报告期的覆盖率都低于阈值，字段不可用", "every report period in the window is below the coverage threshold"),
    "coverage_below_floor": ("窗口内所有报告期的覆盖率都低于最低覆盖率下限", "every report period in the window is below the minimum coverage floor"),
    "no_valid_values": ("窗口内这个字段没有任何有效值（面板有记录但全是缺失），因子只能是 NaN", "the field has no valid value inside the requested window (panel rows exist but every value is missing)"),
    "bad_market_frame": ("行情帧缺 stock_code/trade_date 列", "market frame lacks stock_code/trade_date columns"),
}


def _reason(code: str, extra_zh: str = "", extra_en: str = "") -> dict[str, str]:
    """结构化的不可用原因（reason/reason_en/reason_code 三件套，API 与日志共用）。"""
    zh, en = _REASON_TEXT.get(code, ("原因未知", "unknown reason"))
    if extra_zh:
        zh = f"{zh}（{extra_zh}）"
    if extra_en:
        en = f"{en} ({extra_en})"
    return {"reason_code": code, "reason": zh, "reason_en": en}


class FundamentalDataUnavailable(RuntimeError):
    """基本面字段取不到（PIT 面板未就绪 / 没有该口径 / 覆盖率不足 / 备用源被拒）。

    ``str(exc)`` 就是给 API 与日志用的中英双语文案；``fields``/``details`` 是给接口做
    结构化返回用的。它不是「内部错误」：调用方要原样透出，不要转成 500 或通用文案。
    """

    def __init__(self, message: str, *, fields: Iterable[str] = (), details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.fields: tuple[str, ...] = tuple(sorted({str(f) for f in fields}))
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": "fundamental_data_unavailable",
            "fields": list(self.fields),
            "message": str(self),
            "details": self.details,
        }


def _block_text(block: Mapping[str, Any] | None) -> tuple[str, str]:
    if not isinstance(block, Mapping):
        return "", ""
    return str(block.get("reason") or ""), str(block.get("reason_en") or "")


def unavailable_message(
    fields: Iterable[str],
    *,
    pit: Mapping[str, Any] | None = None,
    baostock: Mapping[str, Any] | None = None,
    field_reasons: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """组装中英双语错误文案：同一件事写两种语言，界面和日志都能直接读。"""
    ordered = sorted({str(f).strip().lower() for f in fields if str(f).strip()})
    if not ordered:
        ordered = ["(未指明字段)"]
    pit_zh, pit_en = _block_text(pit)
    zh_parts: list[str] = []
    en_parts: list[str] = []
    for field in ordered:
        field_zh, field_en = _block_text((field_reasons or {}).get(field))
        zh_parts.append(f"{field}（{field_zh or pit_zh or '无可用数据源'}）")
        en_parts.append(f"{field} ({field_en or pit_en or 'no available source'})")
    message_zh = "基本面字段不可用：" + "；".join(zh_parts)
    message_en = "Fundamental data unavailable for: " + "; ".join(en_parts)
    baostock_zh, baostock_en = _block_text(baostock)
    if baostock_zh:
        message_zh += f"；备用源 baostock：{baostock_zh}"
        message_en += f"; fallback source baostock: {baostock_en}"
    return f"{message_zh}\n[EN] {message_en}"


# ─── 代码 / 日期归一 ───────────────────────────────────────────────


def _digits6(value: Any) -> str | None:
    """'sh.600000' / '600000.SH' / '600000' → '600000'（面板用的就是 6 位裸码）。"""
    match = _CODE6_RE.search(str(value if value is not None else ""))
    return match.group(0) if match else None


def _compact_date(value: Any) -> int:
    text = str(value).strip().replace("-", "")
    if not re.fullmatch(r"\d{8}", text):
        raise ValueError(f"日期非法: {value!r}（要 YYYY-MM-DD 或 YYYYMMDD）")
    return int(text)


def _shift_date(compact: int, days: int) -> int:
    stamp = datetime.strptime(str(compact), "%Y%m%d") + timedelta(days=days)
    return int(stamp.strftime("%Y%m%d"))


def _codes6(stock_codes: Iterable[str]) -> list[str]:
    return sorted({c for c in (_digits6(code) for code in stock_codes) if c})


# ─── 面板读取（进程内缓存） ────────────────────────────────────────
#
# 三档缓存，各管各的用途：
# - ``rows``：回测热路径用的**按指标 + 生效日窗口过滤后**的行（parquet 谓词下推，只装
#   本次要用的那几个指标）——一次 hs300×2 年的 roe 请求只装 roe_ttm 那段，不会把整表面板
#   抬进 worker 内存。
# - ``status``：可用性判定结果（判定完就把整表丢掉，不驻留 GB 级帧）。
# - ``full``：整表面板（``load_panel``，供测试/探针与直接检查）。

_PANEL_LOCK = threading.Lock()
_PANEL_CACHE: dict[str, Any] = {
    "full": {"key": None, "frame": None},
    "rows": {"key": None, "frame": None},
    "status": {"key": None, "status": None},
    "disk_reads": 0,
    "cache_hits": 0,
}


def clear_panel_cache() -> None:
    with _PANEL_LOCK:
        _PANEL_CACHE["full"] = {"key": None, "frame": None}
        _PANEL_CACHE["rows"] = {"key": None, "frame": None}
        _PANEL_CACHE["status"] = {"key": None, "status": None}


def panel_cache_stats() -> dict[str, Any]:
    with _PANEL_LOCK:
        return {
            "disk_reads": int(_PANEL_CACHE["disk_reads"]),
            "cache_hits": int(_PANEL_CACHE["cache_hits"]),
            "cached_full": _PANEL_CACHE["full"]["frame"] is not None,
            "cached_rows": _PANEL_CACHE["rows"]["frame"] is not None,
            "cached_status": _PANEL_CACHE["status"]["status"] is not None,
        }


def _file_key(path: Path, stat: os.stat_result) -> tuple[str, int, int]:
    return (str(path), stat.st_mtime_ns, stat.st_size)


def _normalize_panel_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """面板的最小归一：``code``→6 位字符串、日期列→int、``value``→float、期次→字符串。"""
    if "code" in frame.columns:
        frame["code"] = frame["code"].map(lambda v: _digits6(v) or "")
    for column in ("trade_date", "ann_date"):
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "value" in frame.columns:
        frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    if "report_period" in frame.columns:
        frame["report_period"] = frame["report_period"].astype(str)
    if {"code", "trade_date"} <= set(frame.columns):
        frame = frame.dropna(subset=["code", "trade_date"])
    return frame


def _read_panel_file(path: Path, filters: list[list[tuple[str, str, Any]]] | None = None) -> pd.DataFrame | None:
    try:
        frame = pd.read_parquet(path, filters=filters) if filters else pd.read_parquet(path)
    except Exception as exc:
        logger.warning("[pit_fundamentals] 面板读取失败 %s: %s", path, exc)
        return None
    with _PANEL_LOCK:
        _PANEL_CACHE["disk_reads"] = int(_PANEL_CACHE["disk_reads"]) + 1
    return _normalize_panel_frame(frame)


def load_panel(*, refresh: bool = False) -> pd.DataFrame | None:
    """读整张 PIT 面板（按 路径+mtime+size 缓存，面板重建落盘后自动失效）。

    返回的是缓存对象本身，调用方要改就先 copy（本模块内部只过滤、不原地改）。
    回测热路径请用 :func:`load_panel_rows`（只取需要的指标与日期段）。
    """
    path = panel_path()
    if not path.exists():
        with _PANEL_LOCK:
            _PANEL_CACHE["full"] = {"key": None, "frame": None}
        return None
    key = _file_key(path, path.stat())
    with _PANEL_LOCK:
        entry = _PANEL_CACHE["full"]
        if not refresh and entry["key"] == key and entry["frame"] is not None:
            _PANEL_CACHE["cache_hits"] = int(_PANEL_CACHE["cache_hits"]) + 1
            return entry["frame"]
    frame = _read_panel_file(path)
    if frame is None:
        return None
    with _PANEL_LOCK:
        _PANEL_CACHE["full"] = {"key": key, "frame": frame}
    return frame


def load_panel_rows(
    indicators: Iterable[str],
    lower_bound: int | None = None,
    upper_bound: int | None = None,
    *,
    refresh: bool = False,
) -> pd.DataFrame:
    """只读需要的指标与生效日区间（parquet 谓词下推），按过滤条件缓存。

    覆盖率判定要的是「该 (指标, 报告期) 在面板里的全部代码」，所以过滤只按指标与日期，
    **不按股票池**——池子过滤留给调用方。
    """
    wanted = sorted({str(i) for i in indicators if str(i)})
    path = panel_path()
    if not path.exists() or not wanted:
        return pd.DataFrame(columns=list(PANEL_COLUMNS))
    key = (*_file_key(path, path.stat()), tuple(wanted), lower_bound, upper_bound)
    with _PANEL_LOCK:
        entry = _PANEL_CACHE["rows"]
        if not refresh and entry["key"] == key and entry["frame"] is not None:
            _PANEL_CACHE["cache_hits"] = int(_PANEL_CACHE["cache_hits"]) + 1
            return entry["frame"]
    filters: list[Any] = [[("indicator", "in", wanted)]]
    if upper_bound is not None:
        filters.append([("trade_date", "<=", int(upper_bound))])
    if lower_bound is not None:
        filters.append([("trade_date", ">=", int(lower_bound))])
    frame = _read_panel_file(path, filters)
    frame = pd.DataFrame(columns=list(PANEL_COLUMNS)) if frame is None else frame
    with _PANEL_LOCK:
        _PANEL_CACHE["rows"] = {"key": key, "frame": frame}
    return frame


def load_panel_meta() -> dict[str, Any] | None:
    path = panel_meta_path()
    if not path.exists():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("[pit_fundamentals] meta.json 不可读（覆盖率改用面板本地估算）: %s", exc)
        return None
    return dict(loaded) if isinstance(loaded, Mapping) else None


def panel_status(*, refresh: bool = False) -> dict[str, Any]:
    """面板可用性 + 不可用的原因（中英）。不可用时 available=False 且带 reason_code。

    判定结果按 (路径, mtime, size) 缓存；整表面板只在判定那一次读进来、用完即弃，
    不让 GB 级的帧驻留在回测 worker 里。
    """
    path = panel_path()
    file_key = _file_key(path, path.stat()) if path.exists() else (str(path), 0, 0)
    with _PANEL_LOCK:
        entry = _PANEL_CACHE["status"]
        if not refresh and entry["key"] == file_key and entry["status"] is not None:
            _PANEL_CACHE["cache_hits"] = int(_PANEL_CACHE["cache_hits"]) + 1
            return dict(entry["status"])

    status: dict[str, Any] = {
        "available": False,
        "path": str(path),
        "rows": 0,
        "codes": 0,
        "indicators": [],
        "window": None,
        "reason": "",
        "reason_en": "",
        "reason_code": "",
    }
    if not path.exists():
        status.update({
            "reason_code": "panel_missing",
            "reason": "本地 PIT 面板未就绪（panel.parquet 未落盘，面板重建未完成）",
            "reason_en": "local PIT panel not ready (panel.parquet missing, rebuild in progress)",
        })
    else:
        frame = _read_panel_file(path)
        if frame is None:
            status.update({
                "reason_code": "panel_unreadable",
                "reason": "本地 PIT 面板不可读（文件损坏或格式不符）",
                "reason_en": "local PIT panel unreadable (corrupt or unexpected format)",
            })
        else:
            missing_columns = [c for c in PANEL_COLUMNS if c not in frame.columns]
            if missing_columns:
                status.update({
                    "reason_code": "panel_columns",
                    "reason": f"PIT 面板列不全，缺少 {missing_columns}",
                    "reason_en": f"PIT panel is missing columns {missing_columns}",
                    "rows": int(len(frame)),
                })
            elif len(frame) == 0:
                status.update({
                    "reason_code": "panel_empty",
                    "reason": "PIT 面板为空（面板重建未完成）",
                    "reason_en": "PIT panel is empty (rebuild incomplete)",
                })
            else:
                dates = frame["trade_date"].dropna()
                status.update({
                    "available": True,
                    "rows": int(len(frame)),
                    "codes": int(frame["code"].nunique()),
                    "indicators": sorted(str(i) for i in frame["indicator"].dropna().unique()),
                    "window": [int(dates.min()), int(dates.max())] if len(dates) else None,
                })
            del frame
    with _PANEL_LOCK:
        _PANEL_CACHE["status"] = {"key": file_key, "status": dict(status)}
    return status


# ─── 字段 → 指标映射 ───────────────────────────────────────────────


def resolve_indicator(field: str) -> dict[str, Any]:
    """引擎字段名 → 面板指标名。映射不到时 indicator=None 且带原因（绝不猜口径）。"""
    name = str(field).strip().lower()
    result: dict[str, Any] = {"field": name, "indicator": None, "reason_code": "", "reason": "", "reason_en": ""}
    if name in INDICATORS:
        result.update({"indicator": name, "reason_code": "direct"})
        return result
    if name in LOCALLY_DERIVED_FIELDS:
        # 阶段 A：这些字段由合并层派生，不向面板要口径，也不算「缺失」
        result.update(_reason("local_derived"))
        return result
    candidates = PIT_INDICATOR_ALIASES.get(name)
    if candidates is None:
        ttm = f"{name}_ttm"
        if ttm in INDICATORS:
            result.update({"indicator": ttm, "reason_code": "direct"})
            return result
        result.update(_reason("no_mapping", f"字段 {name}", f"field {name}"))
        return result
    for candidate in candidates:
        if candidate in INDICATORS:
            result.update({"indicator": candidate, "reason_code": "mapped"})
            return result
    result.update(_reason(
        "no_pit_indicator",
        f"字段 {name} 的候选指标 {', '.join(candidates) or '无'} 都不在面板指标清单里",
        f"candidates {', '.join(candidates) or 'none'} are not in the PIT indicator registry",
    ))
    return result


# ─── 覆盖率与取行 ──────────────────────────────────────────────────


def indicator_coverage_report(
    indicator: str,
    start_date: str,
    end_date: str,
    *,
    meta: Mapping[str, Any] | None = None,
    frame: pd.DataFrame | None = None,
    policy: str | None = None,
) -> dict[str, Any]:
    """该指标在窗口内每个报告期的覆盖率与保留判定（分母 = 面板里该期出现的全部代码）。

    数字口径与 meta 一致（meta 有 coverage/values_ok 时采信 meta，否则按面板现算）。每期给两条
    结论：``usable`` 是旧口径（meta.usable，没有就现算 coverage ≥ :data:`COVERAGE_THRESHOLD`），
    ``retained`` 是当前策略实际会用的期次——默认 lenient 只剔 coverage 低于
    ``QUANTGPT_PIT_MIN_COVERAGE`` 或有效样本 < ``PIT_MIN_VALID_SAMPLES`` 的期，strict 等同 ``usable``。
    ``summary`` 汇总 periods / usable / retained / 有效值样本数。

    ``reason`` 只在「这个字段真的取不到」时给：面板没有这个指标、窗口内没有行、窗口内一个有效值
    都没有（``no_valid_values``）；strict 策略下再加旧的 ``low_coverage``。**低覆盖率本身在默认
    策略下不是错误**——缺值以 NaN 交付，下游 rank/zscore/IC 自己跳过。
    """
    chosen = coverage_policy(policy)
    if frame is None:
        lower = _shift_date(_compact_date(start_date), -SEED_LOOKBACK_DAYS)
        frame = load_panel_rows([indicator], lower, _compact_date(end_date))
    if meta is None:
        meta = load_panel_meta()
    report: dict[str, Any] = {
        "indicator": indicator,
        "policy": chosen,
        "threshold": COVERAGE_THRESHOLD,
        "min_coverage": pit_min_coverage(),
        "min_valid_samples": min_valid_samples(),
        "periods": {},
        "usable_periods": [],
        "retained_periods": [],
        "summary": {"periods": 0, "usable": 0, "retained": 0, "valid_value_samples": 0},
        "reason": None,
    }
    if frame is None or "indicator" not in frame.columns:
        report["reason"] = _reason("indicator_absent", f"指标 {indicator}", f"indicator {indicator}")
        return report
    sub = frame[frame["indicator"] == indicator]
    if len(sub) == 0:
        report["reason"] = _reason("indicator_absent", f"指标 {indicator}", f"indicator {indicator}")
        return report

    start_i, end_i = _compact_date(start_date), _compact_date(end_date)
    lower = _shift_date(start_i, -SEED_LOOKBACK_DAYS)
    sub = sub[(sub["trade_date"] >= lower) & (sub["trade_date"] <= end_i)]
    if len(sub) == 0:
        report["reason"] = _reason("no_rows_in_window", f"{start_i}..{end_i}", f"{start_i}..{end_i}")
        return report

    facts = period_coverage_facts(
        indicator, sub, meta=meta, only_periods=sub["report_period"].astype(str).unique()
    )
    for period, fact in facts.items():
        usable, _ = retain_period(fact, policy=COVERAGE_POLICY_STRICT, strict_without_meta="coverage_threshold")
        retained, drop_reason = retain_period(fact, policy=chosen, strict_without_meta="coverage_threshold")
        report["periods"][str(period)] = {
            "codes": int(fact["codes"]),
            "values_ok": int(fact["values_ok"]),
            "coverage": fact["coverage"],
            "usable": bool(usable),
            "retained": bool(retained),
            "drop_reason": drop_reason,
            "coverage_source": fact["coverage_source"],
        }
    report["usable_periods"] = sorted(p for p, info in report["periods"].items() if info["usable"])
    report["retained_periods"] = sorted(p for p, info in report["periods"].items() if info["retained"])
    report["summary"] = {
        "periods": len(report["periods"]),
        "usable": len(report["usable_periods"]),
        "retained": len(report["retained_periods"]),
        "valid_value_samples": sum(info["values_ok"] for info in report["periods"].values() if info["retained"]),
    }
    if not report["retained_periods"]:
        best = max((info["coverage"] or 0.0 for info in report["periods"].values()), default=0.0)
        if chosen == COVERAGE_POLICY_STRICT:
            report["reason"] = _reason(
                "low_coverage",
                f"最高覆盖率 {best:.0%} < 阈值 {COVERAGE_THRESHOLD:.0%}",
                f"best coverage {best:.0%} < threshold {COVERAGE_THRESHOLD:.0%}",
            )
        else:
            report["reason"] = _reason(
                "coverage_below_floor",
                f"最高覆盖率 {best:.0%} < 下限 {report['min_coverage']:.0%} 或有效样本 < {report['min_valid_samples']}",
                f"best coverage {best:.0%} < floor {report['min_coverage']:.0%} or fewer than {report['min_valid_samples']} valid samples",
            )
    elif report["summary"]["valid_value_samples"] == 0:
        report["reason"] = _reason(
            "no_valid_values",
            f"{start_i}..{end_i} 内 {report['summary']['periods']} 个报告期没有任何有效值",
            f"no valid value in {report['summary']['periods']} report periods inside {start_i}..{end_i}",
        )
    return report


def build_wide_frame(
    fields: Iterable[str],
    stock_codes: Iterable[str],
    start_date: str,
    end_date: str,
) -> tuple[pd.DataFrame | None, list[dict[str, Any]]]:
    """请求字段 → 宽表（列 code / trade_date / 字段名…）；不可用的字段进第二个返回值。

    行只含请求股票池；覆盖率判定用全市场口径（见模块 docstring）。为了让窗口第一根日线
    也能取到值，取行下界比 start_date 早 :data:`SEED_LOOKBACK_DAYS` 天（只用于向前取值，
    不参与覆盖率判定）。
    """
    wanted = sorted({str(f).strip().lower() for f in fields if str(f).strip()})
    codes6 = _codes6(stock_codes)
    if not wanted or not codes6:
        return None, []

    status = panel_status()
    if not status["available"]:
        raise FundamentalDataUnavailable(
            unavailable_message(wanted, pit=status),
            fields=wanted,
            details={"pit_status": status, "kind": "panel_unavailable"},
        )
    meta = load_panel_meta()
    end_i = _compact_date(end_date)
    start_i = _compact_date(start_date)
    lower_bound = _shift_date(start_i, -SEED_LOOKBACK_DAYS)
    resolved_map = {field: resolve_indicator(field) for field in wanted}
    # 一次过滤读取：只装本次映射到的那几个指标，日期上界=窗口末点、下界=种子段起点。
    # 覆盖率判定就在这个读取窗口内做——它正是引擎能取到的那批记录，口径自洽
    # （meta.json 有 usable 标记时仍以 meta 为准，见 indicator_coverage_report）。
    frame = load_panel_rows(
        sorted({r["indicator"] for r in resolved_map.values() if r.get("indicator")}),
        lower_bound,
        end_i,
    )

    wide: pd.DataFrame | None = None
    missing: list[dict[str, Any]] = []
    for field in wanted:
        resolved = resolved_map[field]
        indicator = resolved["indicator"]
        if indicator is None:
            missing.append({
                "field": field,
                "indicator": None,
                "reason_code": resolved["reason_code"],
                "reason": resolved["reason"],
                "reason_en": resolved["reason_en"],
                "coverage": {"policy": coverage_policy(), "threshold": COVERAGE_THRESHOLD,
                            "periods": {}, "usable_periods": [], "retained_periods": [],
                            "summary": {"periods": 0, "usable": 0, "retained": 0,
                                        "valid_value_samples": 0}},
            })
            continue
        report = indicator_coverage_report(indicator, start_date, end_date, meta=meta, frame=frame)
        coverage_block = {
            "policy": report["policy"],
            "threshold": report["threshold"],
            "min_coverage": report["min_coverage"],
            "min_valid_samples": report["min_valid_samples"],
            "periods": report["periods"],
            "usable_periods": report["usable_periods"],
            "retained_periods": report["retained_periods"],
            "summary": report["summary"],
        }
        if report["reason"] is not None:
            coverage_reason: dict[str, str] = report["reason"]
            missing.append({
                "field": field,
                "indicator": indicator,
                "reason_code": coverage_reason["reason_code"],
                "reason": coverage_reason["reason"],
                "reason_en": coverage_reason["reason_en"],
                "coverage": coverage_block,
            })
            continue
        kept = set(report["retained_periods"])
        rows = frame[(frame["indicator"] == indicator)
                     & (frame["report_period"].isin(kept))
                     & (frame["trade_date"] >= lower_bound)
                     & (frame["trade_date"] <= end_i)
                     & (frame["code"].isin(codes6))]
        if len(rows) == 0:
            reason = _reason("no_rows_for_universe", f"指标 {indicator}", f"indicator {indicator}")
            missing.append({
                "field": field,
                "indicator": indicator,
                "reason_code": reason["reason_code"],
                "reason": reason["reason"],
                "reason_en": reason["reason_en"],
                "coverage": coverage_block,
            })
            continue
        # 字段可用性 = 窗口内（请求股票池里）是否存在任何一个有效值；低覆盖率本身不是错误。
        if int(pd.to_numeric(rows["value"], errors="coerce").notna().sum()) == 0:
            reason = _reason(
                "no_valid_values",
                f"指标 {indicator} 对请求的 {len(codes6)} 只票在 {start_i}..{end_i} 没有任何有效值",
                f"indicator {indicator} has no valid value for the {len(codes6)} requested codes in {start_i}..{end_i}",
            )
            missing.append({
                "field": field,
                "indicator": indicator,
                "reason_code": reason["reason_code"],
                "reason": reason["reason"],
                "reason_en": reason["reason_en"],
                "coverage": coverage_block,
            })
            continue
        pivoted = (
            rows.pivot_table(index=["code", "trade_date"], columns="indicator", values="value", aggfunc="last")
            .rename(columns={indicator: field})
            .reset_index()
        )
        pivoted[field] = pd.to_numeric(pivoted[field], errors="coerce")
        wide = pivoted if wide is None else wide.merge(pivoted, on=["code", "trade_date"], how="outer")
        logger.info(
            "[pit_fundamentals] %s → %s：%s 行 / %s 只 / policy=%s 保留报告期 %s（旧口径可用 %s、覆盖率 %s/%s）"
            "（生效日窗口 %s..%s，请求窗口 %s..%s）",
            field, indicator, len(rows), rows["code"].nunique(), report["policy"], len(kept),
            len(report["usable_periods"]), report["summary"]["usable"], report["summary"]["periods"],
            lower_bound, end_i, start_i, end_i,
        )
    return wide, missing


def _merge_wide(market_df: pd.DataFrame, wide: pd.DataFrame) -> pd.DataFrame:
    """按 (code, trade_date) 向前取值（merge_asof, direction='backward'）。

    每只票每根日线只能看到**当时已经公告**的那一条 PIT 记录——面板的 trade_date 已经是
    公告后的首个交易日，所以公告日当天与之前必然还是上一期的值。行数与行序都不变。
    """
    out = market_df.copy()
    if "stock_code" not in out.columns or "trade_date" not in out.columns:
        reason = _reason("bad_market_frame")
        raise FundamentalDataUnavailable(unavailable_message([], pit=reason), fields=[], details={"kind": "bad_market_frame"})
    fields = [c for c in wide.columns if c not in ("code", "trade_date")]
    out = out.reset_index(drop=True)
    out["_pit_code"] = out["stock_code"].map(_digits6)
    out["_row"] = list(range(len(out)))
    out["trade_date"] = pd.to_datetime(out["trade_date"]).astype("datetime64[ns]")
    for field in fields:
        if field in out.columns:
            logger.warning("[pit_fundamentals] 行情帧已有同名列，按 PIT 口径覆盖: %s", field)
            out = out.drop(columns=[field])

    keyed = out["_pit_code"].notna()
    right = wide.rename(columns={"code": "_pit_code"})
    right = right.drop_duplicates(subset=["_pit_code", "trade_date"], keep="last")
    right["_pit_code"] = right["_pit_code"].astype(str)
    right["trade_date"] = pd.to_datetime(right["trade_date"].astype("int64"), format="%Y%m%d").astype("datetime64[ns]")
    right = right[right["_pit_code"].isin(set(out.loc[keyed, "_pit_code"]))]

    if len(right) and bool(keyed.any()):
        left_part = out.loc[keyed].sort_values(["trade_date", "_pit_code"])
        right_sorted = right.sort_values(["trade_date", "_pit_code"])
        merged = pd.merge_asof(left_part, right_sorted, on="trade_date", by="_pit_code", direction="backward")
        # 只把值按 _row 贴回原帧：没有 PIT 记录的行（含代码无法归一的行）自动是 NaN
        out = out.merge(merged[["_row", *fields]], on="_row", how="left")
    for field in fields:
        if field not in out.columns:
            out[field] = pd.Series(index=out.index, dtype="float64")
        out[field] = pd.to_numeric(out[field], errors="coerce").astype("float64")
    return out.sort_values("_row").drop(columns=["_pit_code", "_row"]).reset_index(drop=True)


def enrich_market_data_pit(
    market_df: pd.DataFrame,
    fund_vars: Iterable[str],
    stock_codes: list,
    start_date: str,
    end_date: str,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """用本地 PIT 面板给 market_df 增列，返回 (增列后的帧, 不可用字段清单)。

    面板整体不可用 → 抛 :class:`FundamentalDataUnavailable`（调用方决定是否回退别的源）；
    个别字段不可用 → 只进 missing 清单，不猜口径也不填 0。
    """
    fields = sorted({str(f).strip().lower() for f in fund_vars if str(f).strip()})
    if not fields:
        return market_df, []
    status = panel_status()
    if not status["available"]:
        raise FundamentalDataUnavailable(
            unavailable_message(fields, pit=status),
            fields=fields,
            details={"pit_status": status, "kind": "panel_unavailable"},
        )
    wide, missing = build_wide_frame(fields, stock_codes, start_date, end_date)
    if wide is None or len(wide) == 0:
        return market_df, missing
    merged = _merge_wide(market_df, wide)
    supplied = sorted({c for c in wide.columns if c not in ("code", "trade_date")})
    imputed: dict[str, int] = {}
    if supplied and impute_policy() == IMPUTE_INDUSTRY_MEDIAN:
        # 只有显式打开 QUANTGPT_PIT_IMPUTE=industry_median 才填：按 (交易日 × 申万一级行业)
        # 中位数填 NaN（金融单独一组、不跨行业），并给 <字段>_imputed 标记列，便于把这批
        # 填充样本从 IC/分组检验里排除。默认 none，这条路径不会被走到。
        for field in supplied:
            filled, mask = apply_impute_policy(
                merged[["stock_code", "trade_date", field]].copy(), None,
                value_col=field, code_col="stock_code", date_col="trade_date", indicator_col=None,
            )
            merged[field] = filled[field].to_numpy()
            merged[f"{field}_imputed"] = mask.to_numpy(dtype=bool)
            imputed[field] = int(mask.sum())
    logger.info(
        "[pit_fundamentals] PIT 增列：字段 %s，不可用 %s（面板 %s 行 / 窗口 %s..%s / imputed %s）",
        supplied, [m["field"] for m in missing], status["rows"], _compact_date(start_date), _compact_date(end_date),
        imputed or "none",
    )
    return merged, missing
