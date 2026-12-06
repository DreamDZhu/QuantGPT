"""T33：PIT 面板增量构建（水印法）。

口径与全量重建（:func:`quantgpt.fundamental_history.build_pit_panel`）**完全一致**，只是不再
重复计算全历史：

1. 水位：``meta.json`` 的 ``last_ann_date``；没有这个字段就用面板里 ``ann_date`` 的最大值；
   两者都没有 ⇒ 不猜，直接要求先做全量（``--full``）。
2. 只选四张报表中 ``ANN_DATE > 水位`` 的行，得到候选 ``(code, report_period)``。
3. 受影响集合 = 面板里还没有行的新期次 + 新代码（面板里没有这个 code ⇒ 对它做**全历史**派生，
   不是只看新公告）+ ``meta.pending_pairs``（上一轮没能落库的）。
4. 派生时带上该 code 的前 4 个季度（以及上年同期/上年年报）报表，TTM 与同比才有输入；
   调 :func:`derive_indicators` 后**只保留受影响 (code, report_period)** 的行。
5. **同报告期面板里已有行 ⇒ 跳过这条新公告**（保持"最早公告"PIT 口径，更正不覆盖已有期；
   要改用最新修订口径必须显式全量重建该期）。判据是面板里是否已有这个 (code, report_period)，
   不是公告日先后：面板里没有它、公告又早于水位，说明上一轮没能落库（例如只有分红公告），要重试。
6. 生效交易日 = 公告日的下一个交易日（星耀 ``/v1/calendar``；不可用时回退面板里已有的交易日，
   再回退工作日近似，并在结果里写 ``calendar_source``）。公告之后没有可用交易日（当天发布、
   日历只到今天）⇒ 本轮不落，记入 ``meta.pending_pairs``，水位照常推进，下一轮自动重试。
7. 写盘：读现有面板 → 去掉受影响 pair 的旧行 → 拼接受影响行 → 按
   ``(code, indicator, trade_date)`` 去重（keep last，排序与全量一致）→ tmp + 原子替换；
   失败保留旧文件（``_atomic_write_parquet``）。
8. meta：只重算受影响 ``(indicator, report_period)`` 的覆盖率（与 meta 已有记录取单调上界：
   新公告只会新增样本，不会让已记录的样本消失；面板行被同一生效日的后一期覆盖时面板现算会
   低估，所以 meta 已有真值优先），写 ``schema_version='pit-panel-v2'``、``last_ann_date``、
   ``last_build_at``、``build_mode='incremental'``、``pending_pairs``；其余期次逐值不动。
   "本地缺这张期的报表所以派生为空"也不是错误：同样记入 ``pending_pairs``，报表补齐后自动重算。
9. 锁：``fundamentals_pit/.build.lock`` 存在即不并发（CLI 据此退出 3）。

不改的东西：PIT 派生公式（在 ``fundamental_history``）、四表取数、覆盖率分母口径。
"""
from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import date as _date
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import fundamental_history as fh

logger = logging.getLogger(__name__)

__all__ = [
    "PANEL_SCHEMA_VERSION",
    "LOCK_FILENAME",
    "PitIncrementalError",
    "BuildLockHeldError",
    "lock_path",
    "build_lock",
    "read_meta",
    "read_watermark",
    "incremental_build",
    "verify_panel",
    "restore_backup",
]

#: meta.schema_version 的新值（T31 的 /pit/status 会把它透出到页面）。
PANEL_SCHEMA_VERSION = "pit-panel-v2"
# 挂起 pair 的清单上限：缺报表/生效日在以后的 (code, report_period)，下一轮自动重试
PENDING_CAP = 2000
LOCK_FILENAME = ".build.lock"
#: 重算一个期次最多要带上的前序季度数（TTM 要 4 季，同比要上年同期）。
LOOKBACK_QUARTERS = 4
QUARTER_ENDS = ("0331", "0630", "0930", "1231")
#: 面板窗口起点兜底（与 scripts/ops/rebuild_pit_panel.py 的 DEFAULT_START 一致）。
DEFAULT_PANEL_START = 20140101


class PitIncrementalError(RuntimeError):
    """增量构建的前置条件不成立（无面板、无水位、派生为空等）。"""


class BuildLockHeldError(PitIncrementalError):
    """已有构建在跑（.build.lock 存在）：不并发，CLI 退出 3。"""


_AUTO = object()


# ─── 锁 ──────────────────────────────────────────────────────────────

def lock_path() -> Path:
    return fh.pit_dir() / LOCK_FILENAME


@contextmanager
def build_lock(*, owner: str = "cli") -> Iterator[Path]:
    """独占构建锁：已存在就抛 :class:`BuildLockHeldError`，绝不删除别人的锁。"""
    path = lock_path()
    fh.pit_dir().mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        info = ""
        try:
            info = path.read_text(encoding="utf-8", errors="replace")[:200]
        except OSError:
            pass
        raise BuildLockHeldError(
            f"PIT 构建锁已存在（不并发）：{path} {info}".strip()) from None
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"pid": os.getpid(), "owner": owner,
                                "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")}, ensure_ascii=False))
    try:
        yield path
    finally:
        try:
            path.unlink()
        except OSError as exc:  # 锁没删干净不影响结果，但要看得见
            logger.warning("[pit_incremental] 构建锁未释放（请手工删除 %s）: %s", path, exc)


# ─── meta / 水位 ─────────────────────────────────────────────────────

def read_meta() -> dict[str, Any] | None:
    path = fh.panel_meta_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("[pit_incremental] meta.json 不可读: %s", exc)
        return None
    return data if isinstance(data, dict) else None


def _as_ann_int(value: Any) -> int | None:
    text = fh._norm_yyyymmdd(value)
    return int(text) if text else None


def read_watermark(meta: Any = _AUTO, *, panel: Any = _AUTO) -> dict[str, Any]:
    """当前水位：meta.last_ann_date → 面板 ann_date 最大值 → 都没有就是 None。

    返回 ``{"last_ann_date": int|None, "source": "meta"|"panel"|"none"}``。
    ``panel`` 可以传 :func:`_panel_scan` 的结果（调用方已经扫过，不再重复读盘），
    或显式传 ``None`` 表示"确认没有面板"。
    """
    meta = read_meta() if meta is _AUTO else meta
    if isinstance(meta, Mapping):
        value = _as_ann_int(meta.get("last_ann_date"))
        if value is not None:
            return {"last_ann_date": value, "source": "meta"}
    if panel is _AUTO:
        if not fh.panel_path().exists():
            scan = None
        else:
            try:
                scan = _panel_scan(None, need_trade_days=False)
            except (OSError, ValueError, pa.ArrowException) as exc:
                logger.warning("[pit_incremental] 读面板水位失败: %s", exc)
                scan = None
    else:
        scan = panel
    if scan and scan.get("max_ann_date") is not None:
        return {"last_ann_date": int(scan["max_ann_date"]), "source": "panel"}
    return {"last_ann_date": None, "source": "none"}


# ─── 面板侧只读扫描（pyarrow，只读需要的列）─────────────────────────

def _panel_scan(codes_of_interest: Iterable[str] | None, *, need_trade_days: bool = True) -> dict[str, Any]:
    """扫面板的 code/report_period/trade_date/ann_date 四列：码集合、期次集合、窗口。"""
    table = pq.read_table(str(fh.panel_path()), columns=["code", "report_period", "trade_date", "ann_date"])
    codes = {str(c.as_py()) for c in pc.unique(table["code"])}
    trade = table["trade_date"].to_numpy(zero_copy_only=False)
    ann = table["ann_date"].to_numpy(zero_copy_only=False)
    out: dict[str, Any] = {
        "rows": int(table.num_rows),
        "codes": codes,
        "min_trade_date": int(trade.min()) if trade.size else None,
        "max_trade_date": int(trade.max()) if trade.size else None,
        "max_ann_date": int(ann.max()) if ann.size else None,
        "pairs": {},
    }
    if need_trade_days:
        out["trade_days"] = sorted({int(d.as_py()) for d in pc.unique(table["trade_date"])})
    wanted = sorted({str(c) for c in (codes_of_interest or [])} & codes)
    if wanted:
        mask = pc.is_in(table["code"], value_set=pa.array(wanted))
        sub = table.filter(mask)
        pairs: dict[str, set[str]] = {}
        for code, period in zip(sub["code"].to_pylist(), sub["report_period"].to_pylist()):
            pairs.setdefault(str(code), set()).add(str(period))
        out["pairs"] = pairs
    return out


# ─── 报表公告索引（不触发派生，只做归一化）──────────────────────────

def _announcement_index(statements: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
    """四表 → (code, period, ann_date, table) 归一公告索引（与派生层同一套过滤）。"""
    frames: list[pd.DataFrame] = []
    for table, frame in statements.items():
        work = _announcement_table(str(table), frame)
        if work is not None and len(work):
            frames.append(work)
    if not frames:
        return pd.DataFrame(columns=["code", "period", "ann_date", "table"])
    return pd.concat(frames, ignore_index=True)


def _valid_variant_mask(frame: pd.DataFrame) -> np.ndarray:
    """``fh._valid_variant`` 的向量化版本（逐行结果必须一致，测试里逐值守卫）。"""
    st = pd.to_numeric(frame.get("STATEMENT_TYPE"), errors="coerce")
    ok = st.eq(1).fillna(False).to_numpy(dtype=bool)
    calc = frame.get("IS_CALCULATION")
    if calc is not None:
        values = pd.to_numeric(calc, errors="coerce")
        ok &= (values.isna() | values.eq(0)).to_numpy(dtype=bool)
    report_type = frame.get("REPORT_TYPE")
    if report_type is not None:
        values = pd.to_numeric(report_type, errors="coerce")
        ok &= (values.isna() | values.isin([1, 2, 3, 4])).to_numpy(dtype=bool)
    return ok


def _normalized_view(table: str, frame: pd.DataFrame | None) -> pd.DataFrame | None:
    """归一化的 code/period/ann_date 视图，**行序与原表一致**（不删行）：掩码能直接回切原表。"""
    if table not in fh.STATEMENT_TABLES or frame is None or len(frame) == 0:
        return None
    period_field = fh._PERIOD_FIELD[table]
    if period_field not in frame.columns or "ANN_DATE" not in frame.columns:
        return None
    work = pd.DataFrame(index=frame.index)
    if "code" in frame.columns:
        work["code"] = frame["code"].map(fh._norm_code)
    else:
        work["code"] = frame.get("MARKET_CODE", "").map(fh._norm_code)
    work["period"] = frame[period_field].map(fh._norm_yyyymmdd)
    work["ann_date"] = frame["ANN_DATE"].map(fh._norm_yyyymmdd)
    return work


def _announcement_table(table: str, frame: pd.DataFrame | None) -> pd.DataFrame | None:
    """归一 + 过滤后的公告索引行（只有有效变体、字段完整）。"""
    work = _normalized_view(table, frame)
    if work is None:
        return None
    if table != "dividend" and "STATEMENT_TYPE" in frame.columns:
        work = work[_valid_variant_mask(frame)]
    work = work[work["code"].notna() & work["period"].notna() & work["ann_date"].notna()]
    work = work.copy()
    work["table"] = table
    return work.reset_index(drop=True)


def _lookback_periods(period: str, quarters: int = LOOKBACK_QUARTERS) -> set[str]:
    """一个期次的 TTM/同比输入期：本期 + 上年同期 + 上年年报 + 前 N 个季度期次。"""
    year, md = int(period[:4]), period[4:]
    out = {period, f"{year - 1}{md}", f"{year - 1}1231"}
    if md not in QUARTER_ENDS:  # 非常规期次：只带同年与上一年的同月末日
        return out
    base = QUARTER_ENDS.index(md)
    for k in range(1, max(1, quarters) + 1):
        offset = base - k
        out.add(f"{year + (offset // 4)}{QUARTER_ENDS[offset % 4]}")
    return out


def _classify_pairs(index: pd.DataFrame, watermark: int | None, panel_info: Mapping[str, Any],
                    pending: Iterable[tuple[str, str]] | None = None) -> dict[str, Any]:
    """把候选公告分成"受影响 pair / 同报告期后到公告（跳过）"，并识别新代码。

    ``pending`` 是 meta 里挂起的 pair（上次因为缺报表或生效日在未来而没落库）：本地缓存里
    有它的公告行就继续重算，没有就丢掉（本地无法派生）。
    """
    empty = {"affected": [], "skipped": [], "new_codes": [], "max_new_ann": None,
             "new_announcement_rows": 0, "carried_pending_pairs": []}
    if index is None or len(index) == 0:
        index = pd.DataFrame(columns=["code", "period", "ann_date", "table"])
    known_pairs = {(str(c), str(p)) for c, p in zip(index["code"], index["period"])}
    pending_pairs = {pair for pair in ((str(c), str(p)) for c, p in (pending or ())) if pair in known_pairs}
    if not known_pairs and not pending_pairs:
        return empty
    if watermark is None:
        new_rows = index
    else:
        new_rows = index[index["ann_date"] > str(watermark)]
    panel_codes = set(panel_info.get("codes") or set())
    panel_pairs = panel_info.get("pairs") or {}
    new_codes = sorted({str(c) for c in index["code"].unique() if str(c) not in panel_codes})
    new_code_set = set(new_codes)
    affected: set[tuple[str, str]] = set(pending_pairs)
    skipped: set[tuple[str, str]] = set()
    for (code, period) in sorted({(str(c), str(p)) for c, p in zip(new_rows["code"], new_rows["period"])}):
        if (code, period) in affected:
            continue
        if code in new_code_set:
            affected.add((code, period))  # 新代码：所有期次都要算（含早于水位的）
            continue
        if period in panel_pairs.get(code, set()):
            skipped.add((code, period))  # 面板里这个期已有行 ⇒ 已有更早公告，不覆盖
            continue
        affected.add((code, period))
    for code in new_codes:  # 新代码全历史
        for period in index.loc[index["code"] == code, "period"].unique():
            affected.add((code, str(period)))
    skipped -= affected
    return {"affected": sorted(affected), "skipped": sorted(skipped), "new_codes": new_codes,
            "max_new_ann": int(new_rows["ann_date"].max()) if len(new_rows) else None,
            "new_announcement_rows": int(len(new_rows)),
            "carried_pending_pairs": sorted(pending_pairs)}


def _restricted_statements(statements: Mapping[str, pd.DataFrame], affected: Iterable[tuple[str, str]],
                           index: pd.DataFrame, new_codes: Iterable[str]) -> dict[str, pd.DataFrame]:
    """只把受影响 code 的相关期次喂给派生层（新代码给全历史）。"""
    affected = list(affected)
    codes = sorted({c for c, _ in affected})
    new_code_set = set(new_codes)
    keys: set[str] = set()
    for code in codes:
        if code in new_code_set:
            periods = {str(p) for p in index.loc[index["code"] == code, "period"].unique()}
        else:
            periods = set()
            for pair_code, period in affected:
                if pair_code == code:
                    periods |= _lookback_periods(period)
        keys.update(f"{code}|{period}" for period in periods)
    out: dict[str, pd.DataFrame] = {}
    for table, frame in statements.items():
        slug = str(table)
        view = _normalized_view(slug, frame)
        if view is None:
            continue
        join_key = (view["code"].astype(str) + "|" + view["period"].astype(str)).to_numpy()
        keep = np.isin(join_key, list(keys))  # 掩码与原表同长（无效行不匹配 keys，自然被排除）
        if keep.any():
            out[slug] = frame[keep]
    return out


# ─── 交易日历 ────────────────────────────────────────────────────────

def _fetch_calendar_days(start_i: int, end_i: int, client: Any = None,
                        sleep: Any = None) -> list[int]:
    """星耀 /v1/calendar（交易日历唯一正源）。失败抛 FundamentalHistoryError。"""
    return fh._load_trading_days(client, start_i, end_i, sleep or time.sleep)


def _resolve_calendar(start_i: int, end_i: int, panel_info: Mapping[str, Any],
                      client: Any, sleep: Any) -> tuple[list[int], str]:
    """日历窗口 + 来源标记（星耀 → 面板已有交易日 → 工作日近似，后两条必须记录）。"""
    try:
        days = _fetch_calendar_days(start_i, end_i, client=client, sleep=sleep)
        days = sorted({int(fh._compact_date(d)) for d in days if fh._compact_date(d) is not None})
        if days:
            return days, "xingyao"
        logger.warning("[pit_incremental] 星耀日历在窗口 %s..%s 返回空，改用回退日历", start_i, end_i)
    except Exception as exc:  # 网络/上游错误不能让增量崩掉
        logger.warning("[pit_incremental] 星耀日历不可用（%s: %s），改用回退日历", type(exc).__name__, exc)
    known = [int(d) for d in (panel_info.get("trade_days") or []) if start_i <= int(d) <= end_i]
    if known:
        logger.warning("[pit_incremental] 回退用面板已有交易日（%d 天）作为日历", len(known))
        return sorted(set(known)), "panel_calendar"
    start = pd.Timestamp(str(start_i))
    end = pd.Timestamp(str(end_i))
    if end < start:
        return [], "none"
    days = [int(d.strftime("%Y%m%d")) for d in pd.bdate_range(start, end)]
    logger.warning("[pit_incremental] 回退用工作日近似日历（%d 天，不含法定节假日）", len(days))
    return days, "weekday_fallback"


# ─── 覆盖率（只重算受影响期次）──────────────────────────────────────

def _financial_classifier(industry_df: Any):
    map_: dict[str, str] = {}
    if industry_df is not None and len(industry_df):
        frame = industry_df if isinstance(industry_df, pd.DataFrame) else pd.DataFrame(industry_df)
        code_col = "stock_code" if "stock_code" in frame.columns else ("code" if "code" in frame.columns else None)
        ind_col = next((c for c in ("sw1", "industry") if c in frame.columns), None)
        if code_col and ind_col:
            for row in frame.itertuples(index=False):
                code = fh._norm_code(getattr(row, code_col))
                if code:
                    map_[code] = str(getattr(row, ind_col))
    return lambda code: fh._is_financial_industry(map_.get(str(code), ""))


def _coverage_entry(codes: Iterable[str], ok_codes: Iterable[str], fin_codes: Iterable[str],
                    fin_ok: Iterable[str]) -> dict[str, Any]:
    denom = len(set(codes))
    values_ok = len(set(ok_codes))
    fin_denom = len(set(fin_codes))
    coverage = (values_ok / denom) if denom else None
    return {
        "codes": denom,
        "values_ok": values_ok,
        "coverage": coverage,
        "financial_codes": fin_denom,
        "financial_coverage": (len(set(fin_ok)) / fin_denom) if fin_denom else None,
        "usable": bool(denom > 0 and coverage is not None
                       and coverage >= fh.USABLE_COVERAGE_THRESHOLD),
    }


def _merge_coverage(existing: Mapping[str, Any] | None, recomputed: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """新公告只会给某期次**增加**样本；面板现算被同生效日覆盖时可能低估 ⇒ 取上界。"""
    if not isinstance(existing, Mapping):
        return recomputed, False
    merged = dict(recomputed)
    lowered = False
    for key in ("codes", "values_ok", "financial_codes"):
        old = existing.get(key)
        if isinstance(old, (int, float)) and not isinstance(old, bool) and old > merged[key]:
            merged[key] = int(old)
            lowered = True
    for key in ("coverage", "financial_coverage"):
        old = existing.get(key)
        if isinstance(old, (int, float)) and not isinstance(old, bool):
            fresh = merged[key]
            if fresh is None or old > fresh:
                merged[key] = float(old)
                lowered = True
    merged["usable"] = bool(existing.get("usable")) or bool(merged["usable"])
    return merged, lowered


# ─── 增量主流程 ──────────────────────────────────────────────────────

def _derive_and_apply(*, statements: Mapping[str, pd.DataFrame], affected: list[tuple[str, str]],
                      index: pd.DataFrame, new_codes: list[str], max_new_ann: int | None, end_i: int,
                      scan: Mapping[str, Any], meta: dict[str, Any] | None, result: dict[str, Any],
                      dry_run: bool, trading_days: Iterable[int | str] | None, industry_df: Any,
                      client: Any, sleep: Callable) -> dict[str, Any]:
    """派生受影响 pair → 算生效交易日 → upsert 面板 → 更新受影响期次覆盖率。

    返回 ``{"meta": 更新后的 meta, "pending": 本轮没能落库的 pair, "max_ann": 本轮处理的最大公告日,
    "write_failed": 面板写盘失败}``。没有可派生的报表、或公告的生效日还在日历之外，都不是错误：
    记入 pending，等报表补齐/日期到了再重算。
    """
    outcome: dict[str, Any] = {"meta": meta, "pending": set(affected), "max_ann": max_new_ann,
                               "write_failed": False}
    if industry_df is None:
        industry_df = fh.load_industry_map()
    restricted = _restricted_statements(statements, affected, index, new_codes)
    derived = fh.derive_indicators(restricted, industry_df)
    pair_keys = {f"{c}|{p}" for c, p in affected}
    if len(derived):
        derived = derived[
            (derived["code"].astype(str) + "|" + derived["report_period"].astype(str)).isin(pair_keys)
        ].copy()
    result["derived_rows"] = int(len(derived))
    if len(derived) == 0:
        # 全量口径同样不会为这种 pair 生成指标行。只有分红公告的 pair 永远不会生成行（分红不是
        # 期次报表），不挂起；有 income/balance/cash_flow 公告却没派生结果的才等报表补齐。
        statement_pairs = {(str(c), str(p)) for c, p in
                           zip(index.loc[index["table"] != "dividend", "code"],
                               index.loc[index["table"] != "dividend", "period"])}
        outcome["pending"] = {pair for pair in affected if pair in statement_pairs}
        result["skipped"] = True
        result["reason"] = "new_announcements_have_no_derivable_statements"
        result["warnings"].append(
            f"{len(affected)} 个新 (code, report_period) 没有可派生的报表（其中 "
            f"{len(affected) - len(outcome['pending'])} 个只有分红公告，全量口径也不会生成行）；"
            f"{len(outcome['pending'])} 个记入 meta.pending_pairs，报表补齐后自动重算")
        return outcome

    # 日历窗口：新代码要能把它的全历史铺到窗口起点；否则只需公告之后的交易日
    meta_window = (meta or {}).get("window")
    window_start = int(meta_window[0]) if isinstance(meta_window, (list, tuple)) and len(meta_window) == 2 \
        else int(scan["min_trade_date"] or DEFAULT_PANEL_START)
    if new_codes:
        calendar_start = min(window_start, int(scan["min_trade_date"] or window_start))
    else:
        calendar_start = max(window_start, min(int(a) for a in derived["ann_date"].astype(str) if str(a)))
    if trading_days is not None:
        days = sorted({int(fh._compact_date(d)) for d in trading_days})
        calendar_source = "injected"
    else:
        days, calendar_source = _resolve_calendar(calendar_start, end_i, scan, client, sleep)
    if not days:
        raise PitIncrementalError(f"交易日历为空（窗口 {calendar_start}..{end_i}），无法确定生效交易日")
    result["calendar_source"] = calendar_source
    result["calendar_window"] = [calendar_start, end_i]

    days_arr = np.asarray(days, dtype=np.int64)
    ann_num = pd.to_numeric(derived["ann_date"], errors="coerce").to_numpy(dtype="float64")
    has_ann = np.isfinite(ann_num)
    idx = np.searchsorted(days_arr, np.where(has_ann, ann_num, 0).astype(np.int64), side="right")
    in_range = has_ann & (idx < days_arr.size)
    eff = np.zeros(len(derived), dtype=np.int64)
    eff[in_range] = days_arr[idx[in_range]]
    keep_mask = in_range & (eff <= end_i)
    result["deferred_announcements"] = int((has_ann & ~in_range).sum()) + int((in_range & (eff > end_i)).sum())
    sub = derived.loc[keep_mask]
    written_pairs = {(str(c), str(p)) for c, p in zip(sub["code"], sub["report_period"])} \
        if len(sub) else set()
    outcome["pending"] = {pair for pair in affected if pair not in written_pairs}
    if outcome["pending"]:
        result["warnings"].append(
            f"{len(outcome['pending'])} 个 pair 的公告日之后没有可用交易日（公告在今天/最后一天之后）："
            "本轮不落，记入 meta.pending_pairs，下一轮自动重试")
    if not len(sub):
        result["skipped"] = True
        result["reason"] = "no_effective_trade_date_within_calendar_yet"
        return outcome

    new_rows = pd.DataFrame({
        "code": sub["code"].astype(str).to_numpy(dtype=object),
        "trade_date": eff[keep_mask],
        "indicator": sub["indicator"].astype(str).to_numpy(dtype=object),
        "value": pd.to_numeric(sub["value"], errors="coerce").to_numpy(dtype="float64"),
        "ann_date": sub["ann_date"].astype("int64").to_numpy(),
        "report_period": sub["report_period"].astype(str).to_numpy(dtype=object),
    }, columns=list(fh.PANEL_COLUMNS))
    result["new_trade_date_range"] = [int(new_rows["trade_date"].min()), int(new_rows["trade_date"].max())]
    affected_indicator_periods = sorted({(str(i), str(p)) for i, p in
                                        zip(new_rows["indicator"], new_rows["report_period"])})
    result["new_indicator_periods"] = affected_indicator_periods

    merged = pd.read_parquet(fh.panel_path())
    merged["code"] = merged["code"].astype(str)
    merged["report_period"] = merged["report_period"].astype(str)
    drop_key = (merged["code"] + "|" + merged["report_period"]).isin(pair_keys)
    result["rows_removed"] = int(drop_key.sum())  # 受影响 pair 的旧行（正常应为 0）
    merged = pd.concat([merged.loc[~drop_key], new_rows], ignore_index=True)
    merged = merged.sort_values(["code", "indicator", "report_period", "ann_date"])
    merged = merged.drop_duplicates(subset=["code", "indicator", "trade_date"], keep="last")
    merged = merged[list(fh.PANEL_COLUMNS)].sort_values(
        ["code", "indicator", "trade_date"]).reset_index(drop=True)
    result["rows_added"] = int(len(merged)) - int(scan["rows"]) + int(result["rows_removed"])
    result["panel_rows_after"] = int(len(merged))
    result["would_write"] = True

    # 覆盖率：只重算受影响 (indicator, report_period)，与 meta 已有真值取上界
    classify_fin = _financial_classifier(industry_df)
    updated_meta = dict(meta or {})
    updated_meta.setdefault("indicators", {})
    updated_meta.setdefault("coverage_rule", fh.COVERAGE_RULE_TEXT)
    target_keys = {f"{i}|{p}" for i, p in affected_indicator_periods}
    periods_of_interest = sorted({p for _, p in affected_indicator_periods})
    # 先按报告期切一小片（受影响期次只有几个），再按精确 (指标,期次) 过滤，避免整表拼字符串
    slice_ = merged[merged["report_period"].isin(periods_of_interest)]
    if len(slice_):
        exact = (slice_["indicator"].astype(str) + "|" + slice_["report_period"].astype(str)).isin(target_keys)
        slice_ = slice_[exact]
    for (indicator, period), chunk in slice_.groupby(["indicator", "report_period"], sort=False):
        codes = {str(c) for c in chunk["code"]}
        fin = {c for c in codes if classify_fin(c)}
        non_fin = codes - fin
        ok = {c for c, v in zip(chunk["code"], chunk["value"]) if c in non_fin and _is_finite(v)}
        fin_ok = {c for c, v in zip(chunk["code"], chunk["value"]) if c in fin and _is_finite(v)}
        recomputed = _coverage_entry(non_fin, ok, fin, fin_ok)
        existing_blob = ((updated_meta.get("indicators") or {}).get(indicator) or {}).get("periods") or {}
        entry, preserved = _merge_coverage(existing_blob.get(period), recomputed)
        updated_meta.setdefault("indicators", {}).setdefault(indicator, {"periods": {}})["periods"][period] = entry
        result["coverage_updated"] += 1
        if preserved:
            result["coverage_preserved_from_meta"] += 1
    del slice_

    # 面板窗口随新行延伸（meta.window 必须与面板一致，否则 verify 会报不一致）
    new_max = int(merged["trade_date"].max())
    window = updated_meta.get("window")
    if not (isinstance(window, (list, tuple)) and len(window) == 2):
        window = [int(merged["trade_date"].min()), new_max]
    else:
        window = [int(window[0]), max(int(window[1]), new_max)]
    updated_meta["window"] = list(window)

    if not dry_run:
        try:
            fh._atomic_write_parquet(merged, fh.panel_path())
        except Exception as exc:  # 写失败：旧面板保持原样（tmp+replace 语义）
            result["ok"] = False
            result["error"] = f"面板写入失败，旧面板保留: {type(exc).__name__}: {exc}"
            outcome["write_failed"] = True
            del merged
            return outcome
        result["wrote_panel"] = True
    del merged
    outcome["meta"] = updated_meta
    return outcome


def incremental_build(
    *,
    end: str | None = None,
    tables: Iterable[str] | None = None,
    dry_run: bool = False,
    trading_days: Iterable[int | str] | None = None,
    industry_df: Any = None,
    client: Any = None,
    sleep: Callable = time.sleep,
) -> dict[str, Any]:
    """跑一次增量：返回可读的结果字典。

    构建锁由调用方持有（CLI 在 :func:`quantgpt.pit_maintenance.main` 里取锁），
    这里不再重复取锁，避免同一进程自锁。
    """
    started = time.time()
    end_i = fh._compact_date(end) if end is not None else int(_date.today().strftime("%Y%m%d"))
    if not fh.panel_path().exists():
        raise PitIncrementalError(
            "PIT 面板不存在，增量没有基线：请先用 --full 做全量重建（scripts/ops/rebuild_pit_panel.py）")

    meta = read_meta()
    statements = fh.load_statements(tables or fh.STATEMENT_TABLES)
    if not statements:
        raise PitIncrementalError("本地报表缓存为空（financials/*.parquet），增量无法判断新公告")
    index = _announcement_index(statements)

    # 只读面板需要的四列（码集合 / 期次集合 / 窗口），不整表进内存
    candidate_codes = sorted({str(c) for c in index["code"].unique()})
    scan = _panel_scan(candidate_codes)
    watermark = read_watermark(meta, panel=scan)
    result: dict[str, Any] = {
        "mode": "incremental",
        "dry_run": bool(dry_run),
        "ok": True,
        "skipped": False,
        "window_end": end_i,
        "watermark_before": dict(watermark),
        "statements_scanned": int(len(index)),
        "new_announcement_rows": 0,
        "affected_pairs": [],
        "skipped_later_announcement_pairs": [],
        "new_codes": [],
        "derived_rows": 0,
        "rows_added": 0,
        "rows_removed": 0,
        "deferred_announcements": 0,
        "coverage_updated": 0,
        "coverage_preserved_from_meta": 0,
        "new_indicator_periods": [],
        "would_write": False,
        "wrote_panel": False,
        "wrote_meta": False,
        "warnings": [],
        "panel_rows_before": None,
        "panel_rows_after": None,
    }

    if watermark["last_ann_date"] is None:
        raise PitIncrementalError("没有可用的增量水位（meta.last_ann_date 与面板 ann_date 都读不到）："
                                  "请先用 --full 做一次全量重建")

    result["panel_rows_before"] = scan["rows"]
    carried_pending: set[tuple[str, str]] = set()
    for item in (meta or {}).get("pending_pairs") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            carried_pending.add((str(item[0]), str(item[1])))
    classification = _classify_pairs(index, watermark["last_ann_date"], scan, carried_pending)
    affected = classification["affected"]
    result["affected_pairs"] = affected
    result["skipped_later_announcement_pairs"] = classification["skipped"]
    result["new_codes"] = classification["new_codes"]
    result["new_announcement_rows"] = classification["new_announcement_rows"]
    logger.info("[pit_incremental] 水位 %s(%s)：新公告行 %d，受影响 pair %d（新代码 %d），"
                "同报告期后到公告 %d", watermark["last_ann_date"], watermark["source"],
                result["new_announcement_rows"], len(affected), len(result["new_codes"]),
                len(result["skipped_later_announcement_pairs"]))

    meta_mutated = False
    new_watermark = int(watermark["last_ann_date"])
    pending_now: set[tuple[str, str]] = set()

    if not affected:
        result["skipped"] = True
        result["reason"] = ("no_new_announcements" if result["new_announcement_rows"] == 0
                           else "all_new_announcements_are_later_for_existing_periods")
        if result["skipped_later_announcement_pairs"]:
            result["warnings"].append(
                "有后到公告但同报告期已有更早公告：保持最早公告口径，未覆盖任何行")
        meta_mutated = True  # 只补水位/last_build_at，不动面板与覆盖率
    else:
        outcome = _derive_and_apply(
            statements=statements, affected=affected, index=index,
            new_codes=classification["new_codes"], max_new_ann=classification["max_new_ann"],
            end_i=end_i, scan=scan, meta=meta, result=result, dry_run=dry_run,
            trading_days=trading_days, industry_df=industry_df, client=client, sleep=sleep)
        if outcome["write_failed"]:
            result["elapsed_seconds"] = round(time.time() - started, 1)
            return result
        meta = outcome["meta"]
        pending_now = set(outcome["pending"])
        # 水位 = 本轮处理过的最大公告日；没落库的 pair 记进 pending，不会被水位甩掉
        new_watermark = max(new_watermark, int(outcome["max_ann"] or 0))
        meta_mutated = True


    # meta 水印：无新行也记 last_build_at（不改面板、不改覆盖率）
    stamp = {
        "schema_version": PANEL_SCHEMA_VERSION,
        "last_ann_date": int(new_watermark),
        "last_build_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "build_mode": "incremental",
        "pending_pairs": [list(pair) for pair in sorted(pending_now)[:PENDING_CAP]],
    }
    result["pending_pairs"] = stamp["pending_pairs"]
    if len(pending_now) > PENDING_CAP:
        result["warnings"].append(f"挂起 pair 超过 {PENDING_CAP} 个，只保留最早的这些（建议做一次 --full）")
    result["watermark_after"] = {"last_ann_date": int(new_watermark), "source": "incremental"}
    if meta_mutated and not dry_run:
        meta = dict(meta or {})
        meta.update(stamp)
        fh._atomic_write_json(meta, fh.panel_meta_path())
        result["wrote_meta"] = True
    elif meta_mutated:
        result["would_write"] = True

    result["elapsed_seconds"] = round(time.time() - started, 1)
    logger.info("[pit_incremental] %s：面板 %s → %s 行（+%s/-%s），受影响 pair %s，"
                "覆盖率更新 %s，水位 %s→%s，dry_run=%s，%.1fs",
                "skip" if result["skipped"] else "增量完成",
                result["panel_rows_before"], result["panel_rows_after"], result["rows_added"],
                result["rows_removed"], len(affected), result["coverage_updated"],
                watermark["last_ann_date"], new_watermark, dry_run, result["elapsed_seconds"])
    return result


def _is_finite(value: Any) -> bool:
    try:
        return bool(np.isfinite(float(value)))
    except (TypeError, ValueError):
        return False


# ─── 校验（只读）─────────────────────────────────────────────────────

def verify_panel(*, start: str | None = None) -> dict[str, Any]:
    """只读校验面板与 meta 的基本一致性：行数/指标数/窗口/前视违规/期次覆盖记录。

    硬失败（exit≠0）：面板或 meta 不可读、前视违规 >0、面板里的 (指标,期次) 没有 meta 覆盖率
    记录、meta 声称有值的期次在面板里一行都没有、面板窗口越出 meta 窗口。
    软告警（不改退出码）：meta 缺 schema_version/last_ann_date/last_build_at（旧全量构建的产物）。
    """
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []
    report: dict[str, Any] = {"mode": "verify", "ok": False, "checks": checks,
                              "warnings": warnings, "hard_failures": []}

    def add(name: str, ok: bool, detail: Any) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["hard_failures"].append(name)

    panel_file, meta_file = fh.panel_path(), fh.panel_meta_path()
    if not panel_file.exists():
        add("panel_readable", False, f"面板不存在: {panel_file}")
        report["error"] = "面板不存在，无法校验"
        return report
    try:
        panel = pd.read_parquet(panel_file)
    except Exception as exc:
        add("panel_readable", False, f"{type(exc).__name__}: {exc}")
        report["error"] = "面板不可读"
        return report
    add("panel_readable", True, {"path": str(panel_file), "bytes": panel_file.stat().st_size})

    if not meta_file.exists():
        add("meta_readable", False, f"meta 不存在: {meta_file}")
        report["error"] = "meta.json 不存在，无法与面板对比"
        return report
    meta = read_meta()
    if meta is None:
        add("meta_readable", False, f"meta 不是合法 JSON: {meta_file}")
        report["error"] = "meta.json 不可解析"
        return report
    add("meta_readable", True, {"path": str(meta_file)})

    for col in ("code", "indicator", "report_period"):
        panel[col] = panel[col].astype(str)
    for col in ("code", "indicator", "report_period"):
        try:
            panel[col] = panel[col].astype("category")
        except Exception:
            pass

    violations = int((panel["trade_date"] <= panel["ann_date"]).sum())
    add("future_lookahead_violations", violations == 0,
        {"violations": violations, "rule": "trade_date 必须严格大于 ann_date"})

    meta_window = meta.get("window")
    meta_bounds = [int(v) for v in meta_window] if (isinstance(meta_window, (list, tuple))
                                                    and len(meta_window) == 2) else None
    window_min, window_max = int(panel["trade_date"].min()), int(panel["trade_date"].max())
    window_ok = bool(meta_bounds) and meta_bounds[0] <= window_min and window_max <= meta_bounds[1]
    add("window_matches_meta", window_ok,
        {"panel_window": [window_min, window_max], "meta_window": meta_bounds})

    panel_indicators = sorted(set(panel["indicator"].astype(str)))
    meta_indicators = sorted((meta.get("indicators") or {}).keys())
    uncovered = sorted(set(panel_indicators) - set(meta_indicators))
    add("meta_covers_panel_indicators", not uncovered,
        {"panel_indicators": len(panel_indicators), "meta_indicators": len(meta_indicators),
         "uncovered": uncovered})

    floor = str(start) if start else (str(meta_bounds[0]) if meta_bounds else "00000000")
    floor = f"{floor[:4]}0101"  # 早于窗口起点的期次只是生效种子，面板里本来就没有行
    pairs = panel.groupby(["indicator", "report_period"], sort=False, observed=True).size()
    panel_pairs = {(str(i), str(p)) for (i, p) in pairs.index}
    missing_records = sorted(p for (i, p) in panel_pairs if p >= floor
                            and not (((meta.get("indicators") or {}).get(i) or {}).get("periods") or {}).get(p))
    add("meta_covers_panel_periods", not missing_records,
        {"panel_periods": len(panel_pairs), "missing_meta_records": len(missing_records),
         "examples": missing_records[:5]})

    ghost: list[tuple[str, str]] = []
    for indicator, blob in (meta.get("indicators") or {}).items():
        periods = blob.get("periods") or {}
        claimed = {str(p) for p, info in periods.items()
                   if isinstance(info, Mapping) and info.get("values_ok", 0) > 0 and str(p) >= floor}
        ghost.extend((str(indicator), p) for p in claimed - {p for (i, p) in panel_pairs if i == str(indicator)})
    add("meta_periods_exist_in_panel", not ghost,
        {"ghost_periods": len(ghost), "examples": sorted(ghost)[:5]})

    report.update({
        "panel_rows": int(len(panel)),
        "codes": int(panel["code"].nunique()),
        "indicators": len(panel_indicators),
        "indicator_names": panel_indicators,
        "window": [window_min, window_max],
        "report_periods": int(panel["report_period"].nunique()),
        "meta_generated_at": meta.get("generated_at"),
        "meta_window": meta_window,
        "schema_version": meta.get("schema_version"),
        "last_ann_date": meta.get("last_ann_date"),
        "build_mode": meta.get("build_mode"),
        "last_build_at": meta.get("last_build_at"),
        "future_lookahead_violations": violations,
    })
    for key, label in (("schema_version", "schema_version"), ("last_ann_date", "last_ann_date"),
                       ("build_mode", "build_mode"), ("last_build_at", "last_build_at")):
        if meta.get(key) is None:
            warnings.append(f"meta 缺 {label}：面板来自旧的完整重建，尚未带增量水位（跑一次 --incremental 会补上）")
    report["ok"] = not report["hard_failures"]
    return report


# ─── 还原备份 ────────────────────────────────────────────────────────

def restore_backup(backup: str | Path) -> dict[str, Any]:
    """从 ``_backup_<ts>/`` 还原 panel.parquet + meta.json（原子替换，逐文件）。"""
    source = Path(backup)
    if not source.is_dir():
        raise PitIncrementalError(f"备份目录不存在: {source}")
    restored: list[str] = []
    for name in ("panel.parquet", "meta.json"):
        src = source / name
        if not src.exists():
            raise PitIncrementalError(f"备份缺少 {src}")
        target = fh.pit_dir() / name
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{name}.restore.tmp")
        _ = tmp.write_bytes(src.read_bytes())
        os.replace(tmp, target)
        restored.append(name)
    try:
        from . import pit_fundamentals
        pit_fundamentals.clear_panel_cache()
    except Exception as exc:  # 缓存清理失败不影响还原本身
        logger.warning("[pit_incremental] 面板缓存未清理: %s", exc)
    logger.info("[pit_incremental] 已还原 %s ← %s", restored, source)
    return {"mode": "restore", "ok": True, "restored": restored, "from": str(source)}
