"""星耀基本面数据层（T4）——90 个基本面指标 + 57 张财务表的本地缓存。

数据事实（实测 2026-12-05，``POST /v1/compute/fundamental {"code":"600519"}``）：

- 只接受**单码** ``code``；传 ``code_list`` 会 ``BAD_REQUEST``。不带 category 时服务端算全部
  90 指标并分两段执行（季频 5 类 → 日频 4 类），响应带 ``segments`` / ``partial``；
  单段失败不影响另一段（本层照常落盘可用段并记录日志）。
- 响应结构：``data.result.categories.<category>`` 季频为 ``{name, freq, latest_period,
  total_periods, latest_values{指标:值}, history_limit, history:[{period, 指标:值}…]}``；
  日频（实测 2026-12-05）为 ``{…, latest_date:'YYYY-MM-DD', total_days, …}`` 且 history
  的 period 是 ``'YYYY-MM-DD 00:00:00'`` —— 本层统一归一为 8 位紧凑期次存储。
- **比率是小数**（0.519 = 51.9%），本层原样存储、绝不乘 100；"资产负债率"的水平值字段是
  ``资产负债比``（safety 类）。
- 9 个 category 与频率（``GET /v1/compute/catalog`` 实测 90 项）：季频
  profitability/growth/efficiency/earnings_quality/safety；日频 governance/valuation/
  shareholder/size。

存储布局（统一数据根，允许 ``QUANTGPT_XINGYAO_DIR`` 重定向）::

    G:/ptrade/data/xingyao/fundamentals/{period}/indicators.parquet   # 长表 code,period,category,indicator,value,unit
    G:/ptrade/data/xingyao/fundamentals/{period}/state.json           # 批量断点（done/failed）
    G:/ptrade/data/xingyao/financials/{table}/{period}.parquet        # /v1/query 表快照

``{period}`` 是**快照标识**：``pull_compute`` 默认取响应里的 ``analysis_date``（YYYYMMDD），
``pull_indicators`` 由调用方显式给定（断点续传按它定位 state.json）。

纪律（对齐 xingyao-api 手册与 T1-T3 惯例）：

1. 只走 HTTP（:class:`quantgpt.xingyao_client.XingYao`），绝不 import 上游 SDK。
2. 计算接口串行：``UPSTREAM_BUSY`` 在本层做指数退避 2s → 4s → 8s（最多 3 次重试）；
   默认客户端 ``max_retries=0``，重试语义由本层统一拥有，4xx 参数错误不重试。
3. 落盘一律原子写（临时文件 + ``os.replace``）：写坏了旧缓存原样保留，不留临时文件。
4. ``truncated=true`` 或行数与 ``n`` 不符的表响应**不落盘**。
5. 读缓存 API（load_indicator / latest_snapshot）缺失/不可读返回 ``None``，不抛。

⚠️ 口径提醒：``enrich_with_fundamentals_xingyao`` 只有报告期（stat_date），没有公告日
（pub_date），季频指标按报告期 backward 对齐存在 1~2 个月的公告期前视风险；默认开关
``QUANTGPT_FUNDAMENTAL_SOURCE`` 关闭，开启需知情。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import time
from collections.abc import Iterable, Mapping
from datetime import date as _date
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from .xingyao_client import XingYao, XingYaoError

logger = logging.getLogger(__name__)

__all__ = [
    "CATEGORIES",
    "CATEGORY_FREQ",
    "INDICATOR_COLUMNS",
    "XINGYAO_TO_PROJECT",
    "FundamentalsServiceError",
    "base_url",
    "fundamentals_dir",
    "financials_dir",
    "indicators_path",
    "financial_table_path",
    "infer_unit",
    "load_indicator",
    "latest_snapshot",
    "pull_compute",
    "pull_indicators",
    "pull_table",
    "enrich_with_fundamentals_xingyao",
]

DEFAULT_BASE_URL = "http://localhost:8686"
DEFAULT_DATA_ROOT = Path(r"G:/ptrade/data/xingyao")

#: 9 个 category（compute 接口实测目录）。
CATEGORIES: tuple[str, ...] = (
    "profitability", "growth", "efficiency", "earnings_quality", "safety",
    "governance", "valuation", "shareholder", "size",
)

#: 各 category 的指标频率（/v1/compute/catalog 实测 2026-12-05：季频 5 类 / 日频 4 类）。
CATEGORY_FREQ: dict[str, str] = {
    "profitability": "quarterly", "growth": "quarterly", "efficiency": "quarterly",
    "earnings_quality": "quarterly", "safety": "quarterly",
    "governance": "daily", "valuation": "daily", "shareholder": "daily", "size": "daily",
}

#: 长表固定列。value 保持上游口径（比率=小数，绝不乘 100）。
INDICATOR_COLUMNS: tuple[str, ...] = ("code", "period", "category", "indicator", "value", "unit")

#: 星耀中文指标 → 项目 fundamental 变量（只映射已实测字段名的保守子集）。
XINGYAO_TO_PROJECT: dict[str, str] = {
    "资产负债比": "debt_ratio",
    "流动比率": "current_ratio",
    "净资产收益率TTM": "roe",
    "市盈率": "pe",
    "市净率": "pb",
    "市销率": "ps",
    "股息率": "dividend_yield",
}

_BUSY_CODES: frozenset[str] = frozenset({"UPSTREAM_BUSY"})
_MAX_BUSY_RETRIES = 3
_BACKOFF_BASE_SECONDS = 2.0
_QUERY_TIMEOUT = 65.0
_COMPUTE_TIMEOUT = 320.0  # 全量 90 指标分两段，可能达分钟级

_CODE_RE = re.compile(r"^\d{6}(?:\.[A-Za-z]{2})?$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PERIOD_RE = re.compile(r"^\d{8}$")


class FundamentalsServiceError(RuntimeError):
    """参数非法、上游忙尽（UPSTREAM_BUSY 重试耗尽）、被截断/行数不符的表响应。"""


# ─── 路径与归一化 ────────────────────────────────────────────────────

def base_url() -> str:
    return (os.environ.get("XINGYAO_BASE_URL") or DEFAULT_BASE_URL).strip()


def xingyao_root() -> Path:
    """星耀数据根：QUANTGPT_XINGYAO_DIR（测试重定向）> G:/ptrade/data/xingyao > 仓库内 data/。"""
    override = os.environ.get("QUANTGPT_XINGYAO_DIR")
    if override:
        return Path(override)
    if DEFAULT_DATA_ROOT.parent.exists():
        return DEFAULT_DATA_ROOT
    return Path(__file__).resolve().parent.parent / "data" / "xingyao"


def fundamentals_dir(period: str | None = None) -> Path:
    base = xingyao_root() / "fundamentals"
    return base / _require_slug(period, "period") if period else base


def financials_dir(table: str | None = None) -> Path:
    base = xingyao_root() / "financials"
    return base / _require_slug(table, "table") if table else base


def indicators_path(period: str) -> Path:
    return fundamentals_dir(period) / "indicators.parquet"


def financial_table_path(table: str, period: str | None = None) -> Path:
    slug = _require_slug(period or "latest", "period")
    return financials_dir(_require_slug(table, "table")) / f"{slug}.parquet"


def _require_slug(value: Any, what: str) -> str:
    text = str(value or "").strip()
    if not _SLUG_RE.match(text):
        raise FundamentalsServiceError(f"{what} 非法: {value!r}（只允许字母/数字/_/-，1-64 字符）")
    return text


def _require_code(code: Any) -> str:
    """'600519' / '600519.SH' → '600519'；'SH600519' 等其它形式拒绝（与上游归一规则一致）。"""
    text = str(code or "").strip()
    if not _CODE_RE.match(text):
        raise FundamentalsServiceError(f"非法股票代码: {code!r}（需要 6 位裸码，可带 .SH/.SZ 后缀）")
    return text[:6]


def _digits6(value: Any) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits if len(digits) == 6 else None


def infer_unit(indicator: str) -> str:
    """按指标名推断单位口径（确定性规则；value 本身一律原样存储，不做任何换算）：

    - 含 率/占比/比 → "ratio"（上游口径即小数，0.519=51.9%，绝不乘 100）
    - 含 对数 → "log"；含 市值/每股/金额/利润/盈利/收益 → "元"；含 数目/个数 → "个"
    """
    text = str(indicator)
    if any(key in text for key in ("率", "占比", "比")):
        return "ratio"
    if "对数" in text:
        return "log"
    if any(key in text for key in ("市值", "每股", "金额", "利润", "盈利", "收益")):
        return "元"
    if any(key in text for key in ("数目", "个数")):
        return "个"
    return ""


# ─── 重试（UPSTREAM_BUSY 指数退避；4xx 不重试） ──────────────────────

def _service_client(timeout: float) -> XingYao:
    """本层自建客户端：max_retries=0，退避重试统一由 _with_busy_retry 负责（避免双层重试）。"""
    return XingYao(base_url(), timeout=timeout, max_retries=0)


def _with_busy_retry(
    call: Callable[[], Any],
    *,
    sleep: Callable[[float], None],
    what: str,
    max_retries: int = _MAX_BUSY_RETRIES,
    backoff_base: float = _BACKOFF_BASE_SECONDS,
) -> Any:
    attempt = 0
    while True:
        try:
            return call()
        except XingYaoError as exc:
            busy = exc.code in _BUSY_CODES or exc.status == 429
            if busy and attempt < max_retries:
                sleep(backoff_base * (2 ** attempt))  # 2s → 4s → 8s
                attempt += 1
                continue
            raise FundamentalsServiceError(f"{what} 失败: [{exc.code}] {exc.message}") from exc


# ─── 原子写 ──────────────────────────────────────────────────────────

def _write_parquet_frame(df: pd.DataFrame, path: Path | str) -> None:
    df.to_parquet(path, index=False)


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".parquet.tmp", dir=str(path.parent))
    os.close(handle)
    tmp = Path(tmp_name)
    try:
        _write_parquet_frame(df, tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _atomic_write_json(payload: Mapping[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".json.tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# ─── compute 响应 → 长表行 ───────────────────────────────────────────

def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _norm_period(value: Any) -> str:
    """期次归一为 8 位紧凑串：季频 '20260930'；日频 latest_date '2026-12-04' 或
    history period '2025-11-25 00:00:00'（实测两种 schema 都存在）。无法归一返回 ''。"""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) < 8:
        return ""
    return digits[:8]


def _extract_indicator_rows(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """compute 响应 → 长表行（latest_values 用 latest_period/latest_date，history 用各自 period）。"""
    result = data.get("result") or {}
    code6 = _digits6(data.get("code")) or _digits6(result.get("code")) or ""
    rows: list[dict[str, Any]] = []
    skipped = 0
    for category, payload in (result.get("categories") or {}).items():
        if not isinstance(payload, Mapping):
            continue
        latest_period = _norm_period(payload.get("latest_period") or payload.get("latest_date"))
        sources: list[tuple[str, Mapping[str, Any]]] = []
        if isinstance(payload.get("latest_values"), Mapping):
            sources.append((latest_period, payload["latest_values"]))
        for hist in payload.get("history") or []:
            if isinstance(hist, Mapping):
                period = _norm_period(hist.get("period") or hist.get("date") or latest_period)
                sources.append((period, hist))
        for period, values in sources:
            if not code6 or not period:
                skipped += 1
                continue
            for indicator, raw in values.items():
                if indicator == "period":
                    continue
                number = _numeric(raw)
                if number is None:
                    skipped += 1
                    continue
                rows.append({
                    "code": code6,
                    "period": period,
                    "category": str(category),
                    "indicator": str(indicator),
                    "value": number,
                    "unit": infer_unit(str(indicator)),
                })
    if skipped:
        logger.warning("[fundamentals] %s 有 %s 个不可解析的值/期，已跳过", code6 or "?", skipped)
    return rows


def _indicator_frame(rows: Iterable[Mapping[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(list(rows), columns=list(INDICATOR_COLUMNS))
    for col in ("code", "period", "category", "indicator", "unit"):
        df[col] = df[col].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce").astype("float64")
    return df.sort_values(["code", "category", "indicator", "period"]).reset_index(drop=True)


def _snapshot_id(data: Mapping[str, Any], override: str | None) -> str:
    if override is not None:
        return _require_slug(override, "period")
    analysis_date = str(((data.get("result") or {}).get("analysis_date")) or "").strip()
    compact = re.sub(r"\D", "", analysis_date)
    if _PERIOD_RE.match(compact):
        return compact
    return _date.today().strftime("%Y%m%d")


# ─── 指标缓存读写 ────────────────────────────────────────────────────

def _merge_indicator_rows_into_cache(rows: list[dict[str, Any]], period: str) -> int:
    """合并写入 {period}/indicators.parquet：同 (code,category,indicator,period) 新值覆盖旧值。

    返回合并后文件总行数。原子写失败时旧缓存原样保留（异常向上传播）。
    """
    path = indicators_path(period)
    frames: list[pd.DataFrame] = []
    existing = _read_parquet_or_none(path)
    if existing is not None and set(INDICATOR_COLUMNS) <= set(existing.columns):
        frames.append(existing[list(INDICATOR_COLUMNS)])
    frames.append(_indicator_frame(rows))
    merged = pd.concat(frames, ignore_index=True)
    merged = merged.drop_duplicates(subset=["code", "category", "indicator", "period"], keep="last")
    merged = merged.sort_values(["code", "category", "indicator", "period"]).reset_index(drop=True)
    _atomic_write_parquet(merged, path)
    return len(merged)


def _read_parquet_or_none(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    try:
        return pd.read_parquet(path)
    except Exception as exc:
        logger.warning("[fundamentals] 缓存不可读 %s: %s", path, exc)
        return None


def _read_all_indicator_frames() -> pd.DataFrame | None:
    """读全部快照目录的 indicators.parquet，拼成一张长表；无任何可用数据 → None。"""
    base = fundamentals_dir()
    if not base.exists():
        return None
    frames: list[pd.DataFrame] = []
    for path in sorted(base.glob("*/indicators.parquet")):
        df = _read_parquet_or_none(path)
        if df is None or len(df) == 0:
            continue
        missing = [col for col in INDICATOR_COLUMNS if col not in df.columns]
        if missing:
            logger.warning("[fundamentals] 指标缓存缺列 %s: %s", missing, path)
            continue
        frames.append(df[list(INDICATOR_COLUMNS)])
    if not frames:
        return None
    frame = pd.concat(frames, ignore_index=True)
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    return frame.sort_values(["code", "category", "indicator", "period"]).reset_index(drop=True)


def latest_snapshot() -> pd.DataFrame | None:
    """全部缓存指标中，每个 (code, category, indicator) 的最新报告期行；无缓存 → None。"""
    frame = _read_all_indicator_frames()
    if frame is None:
        return None
    snapshot = frame.drop_duplicates(subset=["code", "category", "indicator"], keep="last")
    return snapshot.sort_values(["code", "category", "indicator"]).reset_index(drop=True)


def load_indicator(code: Any, indicator: str, period: Any = None) -> float | None:
    """读缓存里某只票某个指标的值（默认最新报告期；period 可指定报告期 yyyymmdd）。

    代码可带 .SH/.SZ 后缀；缺失/不可读一律返回 None（不抛、不返回 0）。
    """
    code6 = _digits6(code)
    if not code6:
        return None
    frame = _read_all_indicator_frames()
    if frame is None:
        return None
    rows = frame[(frame["code"] == code6) & (frame["indicator"] == str(indicator))]
    if period is not None:
        wanted = re.sub(r"\D", "", str(period))
        rows = rows[rows["period"] == wanted]
    if len(rows) == 0:
        return None
    latest = rows.sort_values("period").iloc[-1]
    value = _numeric(latest["value"])
    return value


# ─── pull_compute / pull_indicators ──────────────────────────────────

def pull_compute(
    code: Any,
    category: str | None = None,
    factor: str | None = None,
    *,
    client: Any | None = None,
    period: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """单码拉取基本面指标（/v1/compute/fundamental），落缓存并返回原始响应。

    ``category`` 取 :data:`CATEGORIES` 之一；``factor`` 指定单个指标名；都不给 = 全量 90 项
    （服务端分两段，partial 段照常落可用部分）。缓存快照目录默认取响应 analysis_date。
    """
    code6 = _require_code(code)  # 参数错误不发请求
    if category is not None and category not in CATEGORIES:
        raise FundamentalsServiceError(f"未知 category: {category!r}（可用: {list(CATEGORIES)}）")

    payload: dict[str, Any] = {"code": code6}  # 只允许单码；实测 code_list 会 BAD_REQUEST
    if category:
        payload["category"] = category
    if factor:
        payload["factor"] = str(factor)

    xingyao = client if client is not None else _service_client(_COMPUTE_TIMEOUT)
    data = _with_busy_retry(
        lambda: xingyao.post("/v1/compute/fundamental", payload),
        sleep=sleep,
        what=f"compute/fundamental {code6}",
    )
    if data is None or not isinstance(data, Mapping):
        raise FundamentalsServiceError(f"compute/fundamental {code6} 响应不是对象: {type(data).__name__}")

    rows = _extract_indicator_rows(data)
    snapshot = _snapshot_id(data, period)
    if data.get("partial"):
        logger.warning("[fundamentals] %s 分段计算 partial=true，只落可用段（snapshot=%s）", code6, snapshot)
    if rows:
        total = _merge_indicator_rows_into_cache(rows, snapshot)
        logger.info("[fundamentals] %s 落盘 %s 行（本次 %s 行, snapshot=%s）", code6, total, len(rows), snapshot)
    return dict(data)


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "done": [], "failed": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("state 不是对象")
    except Exception as exc:
        logger.warning("[fundamentals] 断点 state.json 不可读（%s），从头开始: %s", path, exc)
        return {"version": 1, "done": [], "failed": {}}
    state.setdefault("done", [])
    state.setdefault("failed", {})
    return state


def pull_indicators(
    codes: Iterable[Any],
    period: str,
    resume: bool = True,
    checkpoint_every: int = 50,
    *,
    client: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """批量顺序拉取单码全量指标（禁止并发/全市场硬怼），带断点续传与每 N 码落盘。

    - 断点：``fundamentals/{period}/state.json``（done/failed）。``resume=True`` 时跳过已
      完成码；失败码不进 done，下次重跑会重试。
    - 每处理 ``checkpoint_every`` 码原子落一次 indicators.parquet + state.json；中断
      （含 Ctrl-C）时在 finally 里把已完成部分落盘。
    - 单码 UPSTREAM_BUSY 退避耗尽 ⇒ 记入 failed 并继续下一码（不把整批拖死）。

    返回统计 ``{ok, failed, skipped, total, rows, period}``。
    """
    snapshot = _require_slug(period, "period")
    code_list: list[str] = []
    seen: set[str] = set()
    for raw in codes:
        code6 = _require_code(raw)
        if code6 not in seen:
            seen.add(code6)
            code_list.append(code6)
    if not code_list:
        raise FundamentalsServiceError("pull_indicators: codes 不能为空")

    xingyao = client if client is not None else _service_client(_COMPUTE_TIMEOUT)
    state_path = fundamentals_dir(snapshot) / "state.json"
    state = _load_state(state_path) if resume else {"version": 1, "done": [], "failed": {}}
    done: set[str] = {str(c) for c in state.get("done") or []}

    stats = {"ok": 0, "failed": 0, "skipped": 0, "total": len(code_list), "rows": 0, "period": snapshot}
    pending_rows: list[dict[str, Any]] = []
    processed_since_checkpoint = 0
    every = max(1, int(checkpoint_every))

    def checkpoint() -> None:
        if pending_rows:
            _merge_indicator_rows_into_cache(pending_rows, snapshot)
            pending_rows.clear()
        state["done"] = sorted(done)
        state["period"] = snapshot
        state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _atomic_write_json(state, state_path)

    try:
        for code6 in code_list:
            if code6 in done:
                stats["skipped"] += 1
                continue
            try:
                data = _with_busy_retry(
                    lambda c=code6: xingyao.post("/v1/compute/fundamental", {"code": c}),
                    sleep=sleep,
                    what=f"compute/fundamental {code6}",
                )
            except FundamentalsServiceError as exc:
                stats["failed"] += 1
                state["failed"][code6] = str(exc)
                logger.warning("[fundamentals] %s 拉取失败（跳过继续）: %s", code6, exc)
                checkpoint()
                continue

            rows = _extract_indicator_rows(data if isinstance(data, Mapping) else {})
            pending_rows.extend(rows)
            stats["rows"] += len(rows)
            done.add(code6)
            state["failed"].pop(code6, None)
            stats["ok"] += 1
            processed_since_checkpoint += 1
            if processed_since_checkpoint >= every:
                checkpoint()
                processed_since_checkpoint = 0
    finally:
        checkpoint()

    logger.info("[fundamentals] 批量指标拉取完成 period=%s ok=%s failed=%s skipped=%s rows=%s",
                snapshot, stats["ok"], stats["failed"], stats["skipped"], stats["rows"])
    return stats


# ─── pull_table（/v1/query 财务表） ──────────────────────────────────

def _rows_to_frame(rows: list[Mapping[str, Any]]) -> pd.DataFrame:
    columns: list[str] = []
    for row in rows:
        for key in row.keys():
            if key not in columns:
                columns.append(str(key))
    frame = pd.DataFrame([{col: row.get(col) for col in columns} for row in rows], columns=columns)
    return frame


def pull_table(
    table: str,
    code_list: Iterable[Any],
    period: str | None = None,
    *,
    client: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> pd.DataFrame:
    """拉取财务/股东等表（/v1/query），落 ``financials/{table}/{period}.parquet`` 并返回 DataFrame。

    - 请求体只带 ``{"table":…, "params":{"code_list":[…]}}``，**绝不传 begin_date**
      （服务端会重写 170GB 本地文件）。
    - ``truncated=true`` 或行数与 ``n`` 不符 ⇒ 抛 :class:`FundamentalsServiceError` 且不落盘。
    - ``period`` 只是快照文件标签（默认 ``latest``）；合并去重保留最新值。
    """
    table_slug = _require_slug(table, "table")
    codes = [str(raw) for raw in code_list]
    normalized: list[str] = []
    for raw in codes:
        code6 = _require_code(raw)
        if code6 not in normalized:
            normalized.append(code6)
    if not normalized:
        raise FundamentalsServiceError("pull_table: code_list 不能为空")

    xingyao = client if client is not None else _service_client(_QUERY_TIMEOUT)
    data = _with_busy_retry(
        lambda: xingyao.query(table_slug, {"code_list": normalized}),
        sleep=sleep,
        what=f"query {table_slug}",
    )
    if data is None or not isinstance(data, Mapping):
        raise FundamentalsServiceError(f"query {table_slug} 响应不是对象: {type(data).__name__}")

    rows = [row for row in (data.get("rows") or []) if isinstance(row, Mapping)]
    if data.get("truncated"):
        raise FundamentalsServiceError(f"query {table_slug} truncated=true，拒绝落盘半截表")
    declared = data.get("n")
    if isinstance(declared, (int, float)) and not isinstance(declared, bool) and int(declared) != len(rows):
        raise FundamentalsServiceError(f"query {table_slug} 行数与 n 不符: n={declared}, rows={len(rows)}")

    frame = _rows_to_frame(rows)
    if len(frame) == 0:
        logger.warning("[fundamentals] query %s 返回 0 行，不落盘", table_slug)
        return frame

    path = financial_table_path(table_slug, period)
    existing = _read_parquet_or_none(path)
    if existing is not None and len(existing) > 0:
        frame = pd.concat([existing, frame], ignore_index=True)
        frame = frame.drop_duplicates(keep="last")
    _atomic_write_parquet(frame, path)
    logger.info("[fundamentals] %s(%s 码) 落盘 %s 行 → %s", table_slug, len(normalized), len(frame), path)
    return frame


# ─── 供 fundamental_data 的可选开关（默认关） ────────────────────────

def enrich_with_fundamentals_xingyao(market_df: pd.DataFrame, needed_vars: set[str]) -> pd.DataFrame | None:
    """从星耀指标缓存向 market_df 增列（只覆盖 :data:`XINGYAO_TO_PROJECT` 已验证的变量）。

    季频指标按报告期 backward 对齐（只有 stat_date、无 pub_date → 有公告期前视风险）；
    日频指标只在同日期精确对齐。缓存缺失/无可用变量 → None（调用方回退原链路）。
    """
    frame = _read_all_indicator_frames()
    if frame is None:
        return None
    wanted: dict[str, tuple[str, str]] = {}  # project var → (indicator, freq)
    for indicator, var in XINGYAO_TO_PROJECT.items():
        if var in needed_vars:
            categories = set(frame.loc[frame["indicator"] == indicator, "category"])
            freq = "daily" if any(CATEGORY_FREQ.get(c) == "daily" for c in categories) else "quarterly"
            wanted[var] = (indicator, freq)
    if not wanted:
        return None

    out = market_df.copy()
    codes6 = out["stock_code"].map(_digits6)
    trade_dates = pd.to_datetime(out["trade_date"]).to_numpy(dtype="datetime64[ns]")
    for var, (indicator, freq) in wanted.items():
        sub = frame[frame["indicator"] == indicator]
        if len(sub) == 0:
            continue
        series: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        for code6, group in sub.groupby("code"):
            ordered = group.sort_values("period")
            times = pd.to_datetime(ordered["period"], format="%Y%m%d").to_numpy(dtype="datetime64[ns]")
            values = pd.to_numeric(ordered["value"], errors="coerce").to_numpy(dtype="float64")
            series[str(code6)] = (times, values)
        result = np.full(len(out), np.nan, dtype=float)
        for i in range(len(out)):
            entry = series.get(str(codes6.iloc[i]))
            if entry is None:
                continue
            times, values = entry
            pos = int(np.searchsorted(times, trade_dates[i], side="right")) - 1
            if pos < 0:
                continue
            if freq == "daily" and times[pos] != trade_dates[i]:
                continue
            result[i] = values[pos]
        if var in out.columns:
            out = out.drop(columns=[var])
        out[var] = result
    return out
