"""T4b 财报驱动因子层：57 张表中的四大报表 → ≥20 个基本面指标 → ANN_DATE+1 交易日 PIT 面板。

数据事实（2026-12-05 实测探针，固化在 tests/fixtures/xingyao_financials_probe.json）：

- ``POST /v1/query`` 的 income/balance_sheet/cash_flow/dividend 接受参数
  ``code_list / start_date / end_date / begin_date / is_local``（``GET /v1/tables``），
  **绝不传 ``begin_date``**（服务端会重写 170GB 本地 H5 文件）。
- 实测 ``start_date/end_date`` 被接受但**不产生服务端过滤**：无窗口 / 2020 窗口 /
  2024Q1 窗口返回同一全量历史（income n=734，ANN_DATE 20010726..20261031）。
  因此本层请求只带 ``code_list``，**季度窗口一律在客户端按 ANN_DATE 过滤**。
- 期次字段：income/balance_sheet/cash_flow 用 ``REPORTING_PERIOD``（YYYYMMDD，期末）；
  dividend 用 ``REPORT_PERIOD``。公告日字段统一为 ``ANN_DATE``（YYYYMMDD；
  ``ACTUAL_ANN_DATE`` 与之相同）。PIT 一律用 ANN_DATE，禁止按报告期期末对齐。
- 报表口径：``STATEMENT_TYPE=1 & IS_CALCULATION=0`` 为合并报表累计实际数；
  ``REPORT_TYPE`` 是**报告类型**（1=一季报 2=中报 3=三季报 4=年报），不是变体，
  必须保留全部四种，否则只剩每年 0331。ST∈{2,3,4,6,9,51} 与 IS_CALCULATION≠0 是
  单季/调整等重复变体，派生层全部过滤（实测 600519：ST=1&calc=0 → 104 个期次，
  2024 年 0331/0630/0930/1231 齐全且无重复）。
- 行自带 ``code``（6 位）与 ``MARKET_CODE``（``600519.SH``）。
- ``GET /v1/calendar?start&end`` → ``{days:[YYYYMMDD int], n, market}``。
- 股本口径实测自洽：``NET_PRO_EXCL_MIN_INT_INC / CAP_STOCK ≈ BASIC_EPS``
  （600519 2024Q1: 19.157 vs 19.16）→ BPS = 归母权益 / CAP_STOCK 同口径可用。
- 比率一律小数口径（0.519 = 51.9%），本层绝不乘 100。

- 字段映射（逻辑名 → 实测列候选，**逐行取第一个非空**；FIELD_MAP 是测试夹具固化对象）::

    income:        revenue=OPERA_REV|TOT_OPERA_REV  cogs=LESS_OPERA_COST|TOT_OPERA_COST
                   op_profit=OPERA_PROFIT  np_excl=NET_PRO_EXCL_MIN_INT_INC
                   np_incl=NET_PRO_INCL_MIN_INT_INC  np_ded_nr=NET_PRO_AFTER_DED_NR_GL
                   rd=RD_EXP  eps=BASIC_EPS
    balance_sheet: assets=TOTAL_ASSETS  liab=TOTAL_LIAB
                   cur_assets=TOTAL_CUR_ASSETS  cur_liab=TOTAL_CUR_LIAB  inventory=INV
                   receivables=ACC_RECEIVABLES|ACCOUNTS_RECEIVABLE|ACC_RECEIVABLE|ACCT_RECEIVABLE
                   equity=TOTAL_SHARE_EQUITY_EXCL_MIN_INT
                          |(TOTAL_SHARE_EQUITY_INCL_MIN_INT - MINORITY_EQUITY)|INCL
                   shares=CAP_STOCK
    cash_flow:     ocf=NET_CASH_FLOWS_OPERA_ACT
    dividend:      per_share=DVD_PER_SHARE_PRE_TAX_CASH  base_share=DIV_BASESHARE

存储布局（根同 fundamentals_xingyao.xingyao_root()，可 QUANTGPT_XINGYAO_DIR 重定向）::

    data/xingyao/financials/{table}.parquet          # 全量合并去重，保留原始字段
    data/xingyao/financials/{table}.state.json       # 断点：done/failed 批次（batch=code_list 批）
    data/xingyao/fundamentals_pit/panel.parquet      # 长表 code,trade_date,indicator,value,ann_date,report_period
    data/xingyao/fundamentals_pit/meta.json          # 每指标每报告期覆盖率（<60% usable=false）

T28 阶段 B 新增的绝对额与派生指标（见 :data:`INDICATORS`，公式在 derive_indicators）::

    revenue_ttm      = 近 4 季 OPERA_REV 之和（_ttm 的累计式，等价于四季差之和）
    net_profit_ttm   = 近 4 季 NET_PRO_EXCL_MIN_INT_INC 之和
    equity/assets/total_share = 本期资产负债表的期末值（不平均、不插值）
    nav              = equity（每股净资产另有 bps）
    equity_multiplier= assets / equity            零权益 → NaN
    dupont_roe       = net_profit_ttm / equity    零权益 → NaN；亏损保留负值
    dupont_asset_turn= revenue_ttm / assets       零资产 → NaN
    yoy_asset/yoy_equity = 本期 / 同季度上年同期 - 1（_prev_year_period）缺上期 → NaN


PIT 缺失值策略（T16，三个开关都只改**读取口径**，不改数据值、不需要重建面板）::

    QUANTGPT_PIT_COVERAGE_POLICY = lenient | strict   # 默认 lenient
        lenient：保留 NaN。只剔除 coverage < QUANTGPT_PIT_MIN_COVERAGE 或有效样本
                 < PIT_MIN_VALID_SAMPLES(5) 的报告期；meta 的 usable 只当覆盖度提示。
        strict：完全复现旧行为——按 meta.json 的 usable=false 整期剔除。
    QUANTGPT_PIT_MIN_COVERAGE    = 0.10               # lenient 的报告期覆盖率下限
    QUANTGPT_PIT_IMPUTE          = none | industry_median   # 默认 none（见 quantgpt/pit_impute.py）

默认 lenient 的理由：下游 ``rank / zscore / ts_* / IC`` 本来就跳过 NaN，整期剔除只会把
真实存在的值（例如 rd_ratio 披露率低的季度）一起丢掉，人为压缩因子覆盖。需要稠密矩阵时
再显式打开 ``QUANTGPT_PIT_IMPUTE=industry_median``（交易日 × 申万一级行业中位数，金融单独组，
填出来的格子带 imputed 标记）。

口径纪律（用户已确认的研究口径）：2014-01-01 起；ANN_DATE+1 交易日生效；缺失保留
NaN（不填 0/均值，零分母也 NaN）；同一报告期多次公告只取最早有效公告；金融行业
（申万 sw1 ∈ {银行, 非银金融}）结构性缺失单列（financial 标记，覆盖率分母剔除金融）；
比率小数口径。TTM 定义：TTM(t) = 累计(t) + 上年年报 - 上年同期累计（年报期即当年
累计）；周转率分母用本期与上一可得期均值；营收/净利同比用同季度累计（与公告口径一致）。

失败路径：UPSTREAM_BUSY/NETWORK/5xx 指数退避 2s→4s→8s→16s 最多 4 次重试；重试耗尽
该批次记入 state 并继续其它批次（部分批次失败不拖死全表）。行数与 n 不符、
truncated=true、缺必填列 → **抛错且拒绝落盘**（旧缓存原样保留）。公告日格式非法
的行逐行剔除（其余保留）。落盘一律原子写（临时文件 + os.replace）。
"""
from __future__ import annotations

import hashlib
import json
import logging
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

from .fundamentals_xingyao import (
    _atomic_write_json,
    _atomic_write_parquet,
    _read_parquet_or_none,
    base_url,
    xingyao_root,
)
from .xingyao_client import XingYao, XingYaoError

logger = logging.getLogger(__name__)

__all__ = [
    "FundamentalHistoryError",
    "INDICATORS",
    "FIELD_MAP",
    "REQUIRED_COLUMNS",
    "PANEL_COLUMNS",
    "STATEMENT_TABLES",
    "financials_dir",
    "financial_table_path",
    "table_state_path",
    "panel_path",
    "panel_meta_path",
    "default_client",
    "pull_statements",
    "load_statements",
    "derive_indicators",
    "build_pit_panel",
    "load_factor",
    "load_industry_map",
    "COVERAGE_POLICY_LENIENT",
    "COVERAGE_POLICY_STRICT",
    "USABLE_COVERAGE_THRESHOLD",
    "PIT_MIN_COVERAGE_DEFAULT",
    "PIT_MIN_VALID_SAMPLES",
    "coverage_policy",
    "pit_min_coverage",
    "min_valid_samples",
    "period_coverage_facts",
    "retain_period",
]

STATEMENT_TABLES: tuple[str, ...] = ("income", "balance_sheet", "cash_flow", "dividend")

#: 每张表响应必须包含的列（缺任何一列整批拒写）。
REQUIRED_COLUMNS: dict[str, set[str]] = {
    "income": {"REPORTING_PERIOD", "ANN_DATE"},
    "balance_sheet": {"REPORTING_PERIOD", "ANN_DATE"},
    "cash_flow": {"REPORTING_PERIOD", "ANN_DATE"},
    "dividend": {"REPORT_PERIOD", "ANN_DATE"},
}

#: 逻辑字段 → 实测列名候选（顺序即优先级）。与测试夹具互锁（schema 固化守卫）。
FIELD_MAP: dict[str, dict[str, tuple[str, ...]]] = {
    "income": {
        "revenue": ("OPERA_REV", "TOT_OPERA_REV"),
        "cogs": ("LESS_OPERA_COST", "TOT_OPERA_COST"),
        "op_profit": ("OPERA_PROFIT",),
        "np_excl": ("NET_PRO_EXCL_MIN_INT_INC",),
        "np_incl": ("NET_PRO_INCL_MIN_INT_INC",),
        "np_ded_nr": ("NET_PRO_AFTER_DED_NR_GL",),
        "rd": ("RD_EXP",),
        "eps": ("BASIC_EPS",),
    },
    "balance_sheet": {
        "assets": ("TOTAL_ASSETS",),
        "liab": ("TOTAL_LIAB",),
        "cur_assets": ("TOTAL_CUR_ASSETS",),
        "cur_liab": ("TOTAL_CUR_LIAB",),
        "inventory": ("INV",),
        "receivables": ("ACC_RECEIVABLES", "ACCOUNTS_RECEIVABLE", "ACC_RECEIVABLE", "ACCT_RECEIVABLE"),
        "equity_excl": ("TOT_SHARE_EQUITY_EXCL_MIN_INT", "TOTAL_SHARE_EQUITY_EXCL_MIN_INT"),
        "equity_incl": ("TOT_SHARE_EQUITY_INCL_MIN_INT", "TOTAL_SHARE_EQUITY_INCL_MIN_INT"),
        "minority": ("MINORITY_EQUITY",),
        "shares": ("CAP_STOCK",),
    },
    "cash_flow": {"ocf": ("NET_CASH_FLOWS_OPERA_ACT",)},
    "dividend": {"per_share": ("DVD_PER_SHARE_PRE_TAX_CASH",), "base_share": ("DIV_BASESHARE",)},
}

_PERIOD_FIELD: dict[str, str] = {
    "income": "REPORTING_PERIOD",
    "balance_sheet": "REPORTING_PERIOD",
    "cash_flow": "REPORTING_PERIOD",
    "dividend": "REPORT_PERIOD",
}

#: 申万一级里结构性缺流动比率/存货周转等的行业（覆盖率分母剔除，单列金融口径）。
FINANCIAL_SW1: frozenset[str] = frozenset({"银行", "非银金融"})
_FINANCIAL_KEYWORDS: tuple[str, ...] = ("银行", "证券", "保险", "金融")

_TRANSIENT_CODES: frozenset[str] = frozenset({"UPSTREAM_BUSY", "NETWORK", "INTERNAL", "HTTP_ERROR", "BAD_PAYLOAD"})
_MAX_RETRIES = 4
_BACKOFF_BASE_SECONDS = 2.0
_QUERY_TIMEOUT = 65.0

_YYYYMMDD_RE = re.compile(r"^\d{8}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

PANEL_COLUMNS: tuple[str, ...] = ("code", "trade_date", "indicator", "value", "ann_date", "report_period")

#: ─── PIT 缺失值策略（T16）──────────────────────────────────────────
#: meta.json 里 ``usable`` 的旧阈值：分母（非金融样本数）必须 >0 且 coverage >= 0.6。
#: T16 之后它只是**覆盖度提示**（健康页/诊断用）；只有 ``QUANTGPT_PIT_COVERAGE_POLICY=strict``
#: 时 load_factor 才按它剔期。
USABLE_COVERAGE_THRESHOLD = 0.6

COVERAGE_POLICY_LENIENT = "lenient"
COVERAGE_POLICY_STRICT = "strict"

#: lenient 策略下报告期的最低覆盖率（``QUANTGPT_PIT_MIN_COVERAGE`` 可覆盖）。
PIT_MIN_COVERAGE_DEFAULT = 0.10

#: lenient 策略下期次最少要有几个有效样本（低于它就剔期：整个季度只剩个位数样本没有统计意义）。
#: 测试里 monkeypatch 这个常量即可构造边界样本。
PIT_MIN_VALID_SAMPLES = 5

COVERAGE_RULE_TEXT = (
    "denominator 排除金融行业（结构性缺失单列）；"
    f"coverage < {USABLE_COVERAGE_THRESHOLD} ⇒ usable=false（仅作覆盖度提示）"
)


def coverage_policy(raw: str | None = None) -> str:
    """``QUANTGPT_PIT_COVERAGE_POLICY=lenient|strict``（默认 ``lenient``）。非法值按 lenient 并记日志。"""
    value = (raw if raw is not None else os.environ.get("QUANTGPT_PIT_COVERAGE_POLICY") or "").strip().lower()
    if not value:
        return COVERAGE_POLICY_LENIENT
    if value in (COVERAGE_POLICY_LENIENT, COVERAGE_POLICY_STRICT):
        return value
    logger.warning(
        "[fundamental_history] QUANTGPT_PIT_COVERAGE_POLICY=%r 不是 lenient|strict，按 lenient 处理", value
    )
    return COVERAGE_POLICY_LENIENT


def pit_min_coverage() -> float:
    """``QUANTGPT_PIT_MIN_COVERAGE``（默认 0.10，裁剪到 [0, 1]）。非法值用默认并记日志。"""
    raw = (os.environ.get("QUANTGPT_PIT_MIN_COVERAGE") or "").strip()
    if not raw:
        return PIT_MIN_COVERAGE_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        logger.warning("[fundamental_history] QUANTGPT_PIT_MIN_COVERAGE=%r 不是数字，用默认 %s", raw, PIT_MIN_COVERAGE_DEFAULT)
        return PIT_MIN_COVERAGE_DEFAULT
    return min(max(value, 0.0), 1.0)


def min_valid_samples() -> int:
    """lenient 策略下期次的最少有效样本数（常量 :data:`PIT_MIN_VALID_SAMPLES`，非负）。"""
    return max(0, int(PIT_MIN_VALID_SAMPLES))

#: 指标注册表：name → (分类, 来源表集合)。派生公式见 derive_indicators 内实现。
#: ``absolute`` 是 T28 阶段 B 新增的绝对额口径（元）：表达式里的 ``revenue``/``net_profit``/
#: ``equity``/``assets``/``total_share`` 以前在 PIT 别名表里是空元组，只能整批回退 baostock；
#: 现在它们有本地口径。``dupont_*``/``equity_multiplier``/``nav``/``yoy_asset``/``yoy_equity``
#: 由这些绝对额派生（与本层既有的 roe_ttm/asset_turnover_ttm 同源，但引擎字段名要能本地取到）。
INDICATORS: dict[str, tuple[str, frozenset[str]]] = {
    "gross_margin": ("profitability", frozenset({"income"})),
    "net_margin": ("profitability", frozenset({"income"})),
    "operating_margin": ("profitability", frozenset({"income"})),
    "roe_ttm": ("profitability", frozenset({"income", "balance_sheet"})),
    "roa_ttm": ("profitability", frozenset({"income", "balance_sheet"})),
    "eps_ttm": ("profitability", frozenset({"income", "balance_sheet"})),
    "bps": ("value", frozenset({"balance_sheet"})),
    "debt_ratio": ("safety", frozenset({"balance_sheet"})),
    "current_ratio": ("safety", frozenset({"balance_sheet"})),
    "quick_ratio": ("safety", frozenset({"balance_sheet"})),
    "receivables_turnover_ttm": ("efficiency", frozenset({"income", "balance_sheet"})),
    "inventory_turnover_ttm": ("efficiency", frozenset({"income", "balance_sheet"})),
    "asset_turnover_ttm": ("efficiency", frozenset({"income", "balance_sheet"})),
    "revenue_yoy": ("growth", frozenset({"income"})),
    "net_profit_yoy": ("growth", frozenset({"income"})),
    "ocf_to_netprofit": ("earnings_quality", frozenset({"income", "cash_flow"})),
    "accruals": ("earnings_quality", frozenset({"income", "balance_sheet", "cash_flow"})),
    "dividend_payout": ("governance", frozenset({"income", "dividend"})),
    "rd_ratio": ("growth", frozenset({"income"})),
    "non_recurring_ratio": ("earnings_quality", frozenset({"income"})),
    "dps_ttm": ("governance", frozenset({"dividend"})),
    # ── T28 阶段 B：绝对额（元）与由它派生的比率 ──────────────────────
    "revenue_ttm": ("absolute", frozenset({"income"})),          # 近 4 季 OPERA_REV 之和
    "net_profit_ttm": ("absolute", frozenset({"income"})),       # 近 4 季 NET_PRO_EXCL_MIN_INT_INC 之和
    "equity": ("absolute", frozenset({"balance_sheet"})),        # TOTAL_SHARE_EQUITY_EXCL_MIN_INT（期末）
    "assets": ("absolute", frozenset({"balance_sheet"})),        # TOTAL_ASSETS（期末）
    "total_share": ("absolute", frozenset({"balance_sheet"})),   # CAP_STOCK（期末）
    "nav": ("value", frozenset({"balance_sheet"})),              # = equity（净资产）
    "equity_multiplier": ("safety", frozenset({"balance_sheet"})),        # assets / equity
    "dupont_roe": ("profitability", frozenset({"income", "balance_sheet"})),        # net_profit_ttm / equity
    "dupont_asset_turn": ("efficiency", frozenset({"income", "balance_sheet"})),   # revenue_ttm / assets
    "yoy_asset": ("growth", frozenset({"balance_sheet"})),       # assets / 上年同期 assets - 1
    "yoy_equity": ("growth", frozenset({"balance_sheet"})),      # equity / 上年同期 equity - 1
}


DERIVED_COLUMNS: tuple[str, ...] = ("code", "report_period", "ann_date", "indicator", "value", "financial", "industry")


class FundamentalHistoryError(RuntimeError):
    """表校验失败（行数/必填列/truncated）、参数非法、日历不可用等硬错误。"""


# ─── 路径 / 客户端 ──────────────────────────────────────────────────

def financials_dir() -> Path:
    return xingyao_root() / "financials"


def financial_table_path(table: str) -> Path:
    slug = _slug(table, "table")
    return financials_dir() / f"{slug}.parquet"


def table_state_path(table: str) -> Path:
    slug = _slug(table, "table")
    return financials_dir() / f"{slug}.state.json"


def pit_dir() -> Path:
    return xingyao_root() / "fundamentals_pit"


def panel_path() -> Path:
    return pit_dir() / "panel.parquet"


def panel_meta_path() -> Path:
    return pit_dir() / "meta.json"


def _slug(value: Any, what: str) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", text):
        raise FundamentalHistoryError(f"{what} 非法: {value!r}")
    return text


def default_client(timeout: float = _QUERY_TIMEOUT) -> XingYao:
    """本层统一客户端：max_retries=0，退避重试由 _query_with_retry 独占。"""
    return XingYao(base_url(), timeout=timeout, max_retries=0)


# ─── 归一化与校验 ──────────────────────────────────────────────────

def _digits8(value: Any) -> str:
    return re.sub(r"\D", "", str(value if value is not None else ""))


def _norm_yyyymmdd(value: Any) -> str | None:
    """公告日/期次归一为 YYYYMMDD；只接受 8 位数字或 ISO 'YYYY-MM-DD'，且必须是真实日期。

    '2024/04/26' 这类格式**拒绝**（返回 None），不做宽容转换。
    """
    text = str(value if value is not None else "").strip()
    if _YYYYMMDD_RE.match(text):
        compact = text
    elif _ISO_DATE_RE.match(text):
        compact = text.replace("-", "")
    else:
        return None
    try:
        _date(int(compact[:4]), int(compact[4:6]), int(compact[6:8]))
    except ValueError:
        return None
    return compact


def _norm_code(value: Any) -> str | None:
    text = str(value if value is not None else "").strip()
    m = re.match(r"^(\d{6})", text)
    return m.group(1) if m else None


def _code_of_row(row: Mapping[str, Any]) -> str | None:
    code = _norm_code(row.get("code"))
    if code:
        return code
    return _norm_code(row.get("MARKET_CODE"))


def _valid_variant(row: Mapping[str, Any]) -> bool:
    """合并报表累计实际数：STATEMENT_TYPE=1 & IS_CALCULATION∈(0, None)。

    ``REPORT_TYPE`` 是报告类型（1=一季报 2=中报 3=三季报 4=年报），不是变体；
    过滤它会丢掉中报/三季报/年报（历史 bug：只剩每年 0331）。
    """
    try:
        st = int(float(row.get("STATEMENT_TYPE")))
    except (TypeError, ValueError):
        return False
    rt = row.get("REPORT_TYPE")
    if rt is not None:
        try:
            if int(float(rt)) not in (1, 2, 3, 4):
                return False
        except (TypeError, ValueError):
            return False
    calc = row.get("IS_CALCULATION")
    if calc is not None:
        try:
            if int(float(calc)) != 0:
                return False
        except (TypeError, ValueError):
            return False
    return st == 1


def _numeric(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return np.nan
    try:
        number = float(value)
    except (TypeError, ValueError):
        return np.nan
    return number if np.isfinite(number) else np.nan


def _pick_column(frame: pd.DataFrame, aliases: Iterable[str]) -> str | None:
    for alias in aliases:
        if alias in frame.columns:
            return alias
    return None


def _coalesce_numeric(frame: pd.DataFrame, aliases: Iterable[str]) -> pd.Series:
    """逐行取候选列的第一个非空数值（而不是只看第一个存在的列）。

    实测：应收字段 `ACC_RECEIVABLES` 仅 0.9% 非空、`ACC_RECEIVABLE` 97.1%；
    旧实现只取第一个存在的列，导致 receivables_turnover 全空。
    """
    present = [a for a in aliases if a in frame.columns]
    if not present:
        return pd.Series(np.nan, index=frame.index, dtype="float64")
    out = pd.to_numeric(frame[present[0]], errors="coerce")
    for alias in present[1:]:
        if out.notna().all():
            break
        out = out.fillna(pd.to_numeric(frame[alias], errors="coerce"))
    return out


def _require_yyyymmd(value: Any, what: str) -> int:
    compact = _norm_yyyymmdd(value)
    if compact is None:
        raise FundamentalHistoryError(f"{what} 非法日期: {value!r}")
    return int(compact)


def _compact_date(value: Any) -> int:
    if value is None:
        raise FundamentalHistoryError("日期参数为 None")
    digits = _digits8(value)
    if not _YYYYMMDD_RE.match(digits):
        raise FundamentalHistoryError(f"日期参数非法: {value!r}（需要 YYYYMMDD 或 YYYY-MM-DD）")
    return int(digits)


# ─── 重试（transient 指数退避；参数错误不重试） ────────────────────

def _call_with_retry(
    fn: Callable[[], Any],
    what: str,
    *,
    sleep: Callable[[float], None],
    max_retries: int = _MAX_RETRIES,
    backoff_base: float = _BACKOFF_BASE_SECONDS,
) -> Any:
    attempt = 0
    while True:
        try:
            return fn()
        except XingYaoError as exc:
            if exc.code == "NO_DATA":  # 区间无数据是合法空响应
                return {"rows": [], "n": 0, "truncated": False}
            transient = exc.code in _TRANSIENT_CODES or (500 <= int(exc.status or 0) < 600)
            if transient and attempt < max_retries:
                sleep(backoff_base * (2 ** attempt))  # 2s → 4s → 8s → 16s
                attempt += 1
                continue
            raise FundamentalHistoryError(f"{what} 失败: [{exc.code}] {exc.message}") from exc


def _query_with_retry(
    xingyao: Any,
    table: str,
    params: Mapping[str, Any],
    *,
    sleep: Callable[[float], None],
) -> Mapping[str, Any]:
    return _call_with_retry(lambda: xingyao.query(table, dict(params)), f"query {table}", sleep=sleep)


# ─── pull_statements ───────────────────────────────────────────────

def _fetch_codes(xingyao: Any) -> list[str]:
    """未显式给 codes 时取全市场代码表（GET /v1/code_list）。"""
    data = xingyao.code_list()
    raw: list[Any] = []
    if isinstance(data, Mapping):
        rows = data.get("rows") or data.get("codes") or []
        for item in rows:
            if isinstance(item, Mapping):
                raw.append(item.get("code") or item.get("security_code"))
            else:
                raw.append(item)
    elif isinstance(data, list):
        raw = list(data)
    codes: list[str] = []
    for item in raw:
        code = _norm_code(item)
        if code and code not in codes:
            codes.append(code)
    if not codes:
        raise FundamentalHistoryError("code_list 返回空，无法拉取报表")
    return codes


def _load_table_state(table: str) -> dict[str, Any]:
    path = table_state_path(table)
    if not path.exists():
        return {"version": 1, "done_batches": {}, "failed_batches": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("state 不是对象")
    except Exception as exc:
        logger.warning("[fundamental_history] %s 断点 state 不可读，从头开始: %s", table, exc)
        return {"version": 1, "done_batches": {}, "failed_batches": {}}
    state.setdefault("done_batches", {})
    state.setdefault("failed_batches", {})
    return state


def _validate_response(table: str, data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """响应 → 干净行列表。硬错误（行数不符 / truncated / 缺必填列）抛错拒写；
    公告日格式非法、变体不符的行逐行剔除。"""
    if not isinstance(data, Mapping):
        raise FundamentalHistoryError(f"query {table} 响应不是对象: {type(data).__name__}")
    if data.get("truncated"):
        raise FundamentalHistoryError(f"query {table} truncated=true，拒绝落盘半截表")
    rows = [row for row in (data.get("rows") or []) if isinstance(row, Mapping)]
    declared = data.get("n")
    if isinstance(declared, (int, float)) and not isinstance(declared, bool) and int(declared) != len(rows):
        raise FundamentalHistoryError(f"query {table} 行数与 n 不符: n={declared}, rows={len(rows)}")
    if not rows:
        return []
    present: set[str] = set()
    for row in rows:
        present.update(row.keys())
    missing = REQUIRED_COLUMNS[table] - present
    if missing:
        raise FundamentalHistoryError(f"query {table} 缺必填列: {sorted(missing)}")
    return rows


def _clean_table_rows(table: str, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """逐行归一：code / 期次 / ANN_DATE 非法 → 剔除（dropped_bad_rows）；变体过滤（filtered_variant）。"""
    period_field = _PERIOD_FIELD[table]
    kept: list[dict[str, Any]] = []
    dropped_bad = 0
    filtered_variant = 0
    for row in rows:
        if table != "dividend" and not _valid_variant(row):
            filtered_variant += 1
            continue
        code = _code_of_row(row)
        period = _norm_yyyymmdd(row.get(period_field))
        ann = _norm_yyyymmdd(row.get("ANN_DATE"))
        if not code or not period or not ann:
            dropped_bad += 1
            continue
        clean = dict(row)
        clean["code"] = code
        clean[period_field] = period
        clean["ANN_DATE"] = ann
        kept.append(clean)
    if dropped_bad or filtered_variant:
        logger.warning("[fundamental_history] %s 剔除 公告/期次非法行=%s 变体过滤行=%s",
                       table, dropped_bad, filtered_variant)
    return kept, {"dropped_bad_rows": dropped_bad, "filtered_variant": filtered_variant}


def _merge_frame_into_table_parquet(frame: pd.DataFrame, path: Path) -> int:
    """全量合并去重（保留原始字段）+ 原子写；返回合并后行数。写坏时旧文件原样保留。"""
    frames: list[pd.DataFrame] = []
    existing = _read_parquet_or_none(path)
    if existing is not None and len(existing) > 0:
        frames.append(existing)
    frames.append(frame)
    merged = pd.concat(frames, ignore_index=True)
    merged = merged.drop_duplicates(keep="last")
    key_cols = [c for c in ("code", "REPORTING_PERIOD", "REPORT_PERIOD", "ANN_DATE", "STATEMENT_TYPE", "REPORT_TYPE") if c in merged.columns]
    if key_cols:
        merged = merged.drop_duplicates(subset=key_cols, keep="last")
    _atomic_write_parquet(merged, path)
    return int(len(merged))


def pull_statements(
    tables: Iterable[str],
    start: str = "20140101",
    end: str | None = None,
    batch: int = 200,
    resume: bool = True,
    *,
    codes: Iterable[str] | None = None,
    client: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
    is_local: bool | None = None,
) -> dict[str, Any]:
    """按 code_list 批次拉取财报表，落 ``financials/{table}.parquet``（合并去重）。

    ⚠️ 关键口径（2026-12-05 实测）：SDK **本地读会忽略 code_list**——请求 1 只
    ``600519`` 时 income 实际返回 376 只股票 / 200,000 行并触发 truncated。
    因此默认走**服务器查询**（``is_local=False``）；只有在明确知道本地文件只含
    目标标的时才传 ``is_local=True``（建议永远不要）。
    可用环境变量 ``QUANTGPT_FUNDAMENTALS_LOCAL=1`` 覆盖默认（仅排障用）。

    - 请求只带 ``code_list``（实测 start_date/end_date 无服务端过滤；begin_date 禁传），
      ``[start, end]`` 窗口在客户端按 ANN_DATE 过滤后落盘（存窗口内的公告）。
    - 断点：``financials/{table}.state.json``（done/failed 批次）。``resume=True``
      跳过已完成批次；失败批次下次重拉。
    - transient 失败（busy/网络/5xx）退避重试耗尽 → 记 failed 批次并继续（部分批次
      失败不拖死全表）；**校验失败（行数/必填列/truncated）抛错且不落盘**，旧缓存保留。
    - 返回统计：{tables: {table: {batches_ok, batches_failed, resumed_skipped,
      rows_new, rows_total, dropped_bad_rows, filtered_variant, out_of_window}},
      batches_total}。
    """
    start_i = _compact_date(start)
    end_i = _compact_date(end) if end is not None else int(_date.today().strftime("%Y%m%d"))
    if start_i > end_i:
        raise FundamentalHistoryError(f"窗口倒置: start={start_i} > end={end_i}")
    table_list: list[str] = []
    for raw in tables:
        slug = _slug(raw, "table")
        if slug not in table_list:
            table_list.append(slug)
    if not table_list:
        raise FundamentalHistoryError("pull_statements: tables 不能为空")
    batch_size = max(1, int(batch))
    if is_local is None:
        is_local = os.environ.get("QUANTGPT_FUNDAMENTALS_LOCAL", "0").strip().lower() in ("1", "true", "yes")

    xingyao = client if client is not None else default_client()
    code_list: list[str] = []
    if codes is not None:
        for raw in codes:
            code = _norm_code(raw)
            if not code:
                raise FundamentalHistoryError(f"非法股票代码: {raw!r}")
            if code not in code_list:
                code_list.append(code)
        if not code_list:
            raise FundamentalHistoryError("pull_statements: codes 不能为空")
    else:
        code_list = _fetch_codes(xingyao)

    batches: list[list[str]] = [code_list[i:i + batch_size] for i in range(0, len(code_list), batch_size)]
    stats: dict[str, Any] = {"tables": {}, "batches_total": len(batches) * len(table_list)}
    logger.info("[fundamental_history] 拉取 tables=%s codes=%s batches=%s window=%s..%s",
                table_list, len(code_list), len(batches), start_i, end_i)

    for table in table_list:
        state_path = table_state_path(table)
        state = _load_table_state(table) if resume else {"version": 1, "done_batches": {}, "failed_batches": {}}
        t_stats = {"batches_ok": 0, "batches_failed": 0, "resumed_skipped": 0,
                   "rows_new": 0, "rows_total": 0, "dropped_bad_rows": 0,
                   "filtered_variant": 0, "out_of_window": 0}
        stats["tables"][table] = t_stats
        for batch_codes in batches:
            _process_batch(batch_codes, state, state_path, table, t_stats, xingyao,
                           start_i, end_i, sleep, is_local=is_local)
    return stats


def _process_batch(batch_codes, state, state_path, table, t_stats, xingyao,
                   start_i, end_i, sleep, depth: int = 0, is_local: bool = False) -> None:
    """拉取一个批次；truncated 时自适应对半拆分重拉，其他校验错误记 failed 并继续。"""
    batch_id = hashlib.sha1("|".join(batch_codes).encode("utf-8")).hexdigest()[:16]
    if batch_id in state["done_batches"]:
        t_stats["resumed_skipped"] += 1
        return
    try:
        data = _query_with_retry(
            xingyao, table,
            {"code_list": list(batch_codes), "is_local": bool(is_local)},
            sleep=sleep,
        )
    except FundamentalHistoryError as exc:
        t_stats["batches_failed"] += 1
        state["failed_batches"][batch_id] = str(exc)
        _atomic_write_json(state, state_path)
        logger.warning("[fundamental_history] %s 批次失败（继续下一批）: %s", table, exc)
        return

    try:
        raw_rows = _validate_response(table, data)
    except FundamentalHistoryError as exc:
        msg = str(exc)
        if "truncated" in msg and len(batch_codes) > 1 and depth < 8:
            mid = len(batch_codes) // 2
            logger.warning("[fundamental_history] %s 批次 %s 被截断，自适应拆分 %d+%d",
                           table, batch_id, mid, len(batch_codes) - mid)
            _process_batch(batch_codes[:mid], state, state_path, table, t_stats, xingyao,
                           start_i, end_i, sleep, depth + 1, is_local=is_local)
            _process_batch(batch_codes[mid:], state, state_path, table, t_stats, xingyao,
                           start_i, end_i, sleep, depth + 1, is_local=is_local)
            return
        # 非截断的校验失败（n 不符/缺列）：保持 fail-fast，旧缓存保留
        if "truncated" not in msg:
            state["failed_batches"][batch_id] = msg
            _atomic_write_json(state, state_path)
            raise
        # 单码仍截断：记录并继续（不整表中止），留待后续小窗口重拉
        t_stats["batches_failed"] += 1
        state["failed_batches"][batch_id] = msg
        _atomic_write_json(state, state_path)
        logger.warning("[fundamental_history] %s 单码批次仍截断（继续下一批）: %s", table, msg[:200])
        return

    cleaned, dropped = _clean_table_rows(table, raw_rows)
    t_stats["dropped_bad_rows"] += dropped["dropped_bad_rows"]
    t_stats["filtered_variant"] += dropped["filtered_variant"]
    period_ann = [row for row in cleaned if start_i <= int(row["ANN_DATE"]) <= end_i]
    t_stats["out_of_window"] += len(cleaned) - len(period_ann)
    if period_ann:
        frame = pd.DataFrame(period_ann)
        t_stats["rows_new"] += len(frame)
        try:
            t_stats["rows_total"] = _merge_frame_into_table_parquet(frame, financial_table_path(table))
        except FundamentalHistoryError:
            raise
    state["done_batches"][batch_id] = {
        "codes": len(batch_codes), "rows": len(period_ann),
        "window": [start_i, end_i], "done_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    state["failed_batches"].pop(batch_id, None)
    t_stats["batches_ok"] += 1
    _atomic_write_json(state, state_path)


def load_statements(tables: Iterable[str] | None = None) -> dict[str, pd.DataFrame]:
    """读本地报表 parquet；返回 {table: DataFrame}（缺文件的表不进字典）。"""
    wanted = [_slug(t, "table") for t in (tables or STATEMENT_TABLES)]
    out: dict[str, pd.DataFrame] = {}
    for table in wanted:
        frame = _read_parquet_or_none(financial_table_path(table))
        if frame is None or len(frame) == 0:
            continue
        out[table] = frame
    return out


# ─── 派生工作表（逻辑字段长表） ────────────────────────────────────

def _prepare_statement_frame(table: str, frame: pd.DataFrame) -> pd.DataFrame | None:
    """原始行 → 归一工作表：code, period, ann_date(str), 各逻辑数值列。
    同一 (code, period) 只保留最早公告（多次公告取最早有效公告）。"""
    period_field = _PERIOD_FIELD[table]
    if period_field not in frame.columns or "ANN_DATE" not in frame.columns:
        return None
    work = pd.DataFrame()
    code_col = "code" if "code" in frame.columns else None
    if code_col is None:
        work["code"] = frame.get("MARKET_CODE", "").map(_norm_code)
    else:
        work["code"] = frame["code"].map(_norm_code)
    work["period"] = frame[period_field].map(_norm_yyyymmdd)
    work["ann_date"] = frame["ANN_DATE"].map(_norm_yyyymmdd)
    if table != "dividend" and "STATEMENT_TYPE" in frame.columns:
        mask = frame.apply(_valid_variant, axis=1)
        work = work[mask.to_numpy()]
    for logical, aliases in FIELD_MAP[table].items():
        work[logical] = _coalesce_numeric(frame, aliases)
    if table == "balance_sheet":
        # 归母权益 fallback：EXCL → INCL - MINORITY → INCL（实测部分期 EXCL 为空）
        excl, incl, minority = work["equity_excl"], work["equity_incl"], work["minority"]
        derived = incl - minority.fillna(0.0)
        derived = derived.where(incl.notna(), np.nan)
        work["equity"] = excl.where(excl.notna(), derived)
    work = work[work["code"].notna() & work["period"].notna() & work["ann_date"].notna()]
    if table != "dividend":
        work = work.sort_values(["code", "period", "ann_date"]).drop_duplicates(
            subset=["code", "period"], keep="first")
    else:
        work = work.drop_duplicates()
    return work.reset_index(drop=True)


def _series_map(frame: pd.DataFrame, column: str) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for code, group in frame.groupby("code"):
        ordered = group.sort_values("period")
        values: dict[str, float] = {}
        for row in ordered.itertuples(index=False):
            period = getattr(row, "period")
            val = getattr(row, column)
            values[period] = float(val) if val is not None and np.isfinite(val) else np.nan
        out[str(code)] = values
    return out


def _ratio(numer: float | None, denom: float | None) -> float:
    """比率：分母缺失/0 → NaN（绝不填 0，也不 inf）；口径保持小数。"""
    try:
        n = float(numer)
        d = float(denom)
    except (TypeError, ValueError):
        return np.nan
    if not np.isfinite(n) or not np.isfinite(d) or d == 0.0:
        return np.nan
    return n / d


def _prev_year_period(period: str) -> str | None:
    """**同季度上年同期**的期次（20230331 → 20220331、20231231 → 20221231）。

    所有同比（``revenue_yoy``/``net_profit_yoy``/``yoy_asset``/``yoy_equity``）都用这一个口径：
    与上一**期**比是环比，不是同比。拿不到上年同期就是 NaN（调用方不许填 0）。
    """
    year, md = int(period[:4]), period[4:]
    if year <= 1990:
        return None
    return f"{year - 1}{md}"


def _prev_period(period: str) -> str | None:
    """历史名字，口径与 :func:`_prev_year_period` 完全相同（只有一处实现，别各算一套）。"""
    return _prev_year_period(period)



def _ttm(series: dict[str, float], period: str) -> float:
    """TTM(期) = 累计(期) + 上年年报累计 - 上年同期累计（年报期即当年累计）。任一缺失 → NaN。"""
    cur = series.get(period)
    if cur is None or not np.isfinite(cur):
        return np.nan
    if period.endswith("1231"):
        return cur
    prev_year = _prev_period(period)
    annual = series.get(f"{int(period[:4]) - 1}1231") if prev_year else None
    same_q = series.get(prev_year) if prev_year else None
    if annual is None or same_q is None or not np.isfinite(annual) or not np.isfinite(same_q):
        return np.nan
    return cur + annual - same_q


def _earlier_balance_value(series: dict[str, float], period: str) -> float:
    """上一可得期（任意更早期次）的值；无 → NaN。"""
    earlier = sorted(p for p in series if p < period)
    if not earlier:
        return np.nan
    return series[earlier[-1]]


def _is_financial_industry(name: Any) -> bool:
    text = str(name or "")
    if not text:
        return False
    if text in FINANCIAL_SW1:
        return True
    return any(k in text for k in _FINANCIAL_KEYWORDS)


def derive_indicators(stmt_dfs: Mapping[str, pd.DataFrame], industry_df: Any = None) -> pd.DataFrame:
    """四大报表 → 长表指标（code, report_period, ann_date, indicator, value, financial, industry）。

    - 只取合并报表实际数变体；同一报告期多次公告取最早公告（ann_date 即所取公告日）。
    - 指标行 ann_date = 该指标各来源表最早公告的**最大值**（所有来源都已公告才生效 → 无前视）。
    - 缺失保留 NaN（零分母、缺上年同期、缺现金流行均为 NaN，绝不填 0/均值/inf）。
    - 指标清单见 :data:`INDICATORS`；字段映射见模块 docstring 与 :data:`FIELD_MAP`。
    - 金融行业（industry_df 的 sw1/industry ∈ :data:`FINANCIAL_SW1`）打 financial 标记；
      其结构性缺失指标自然为 NaN。
    """
    prepared: dict[str, pd.DataFrame] = {}
    for table, frame in stmt_dfs.items():
        slug = _slug(table, "table")
        if slug not in STATEMENT_TABLES or frame is None or len(frame) == 0:
            continue
        work = _prepare_statement_frame(slug, frame)
        if work is not None and len(work) > 0:
            prepared[slug] = work
    if not prepared:
        return pd.DataFrame(columns=list(DERIVED_COLUMNS))

    series: dict[tuple[str, str], dict[str, float]] = {}  # (table, code) -> {period: value}
    income = prepared.get("income")
    balance = prepared.get("balance_sheet")
    cash = prepared.get("cash_flow")
    dividend = prepared.get("dividend")

    inc = {code: {row.period: row for row in group.sort_values("period").itertuples(index=False)}
           for code, group in income.groupby("code")} if income is not None else {}
    bsk = {code: {row.period: row for row in group.sort_values("period").itertuples(index=False)}
           for code, group in balance.groupby("code")} if balance is not None else {}
    cfl = _series_map(cash, "ocf") if cash is not None else {}
    div_rows: dict[str, list[Any]] = {}
    div_ann: dict[str, str] = {}
    if dividend is not None:
        for row in dividend.itertuples(index=False):
            key = (str(row.code), str(row.period))
            div_rows.setdefault(key, []).append(row)
            prev = div_ann.get(key)
            if prev is None or row.ann_date < prev:
                div_ann[key] = row.ann_date

    def num(obj: Any, attr: str) -> float:
        if obj is None:
            return np.nan
        val = getattr(obj, attr, None)
        return float(val) if val is not None and np.isfinite(val) else np.nan

    industry_map: dict[str, str] = {}
    if industry_df is not None and len(industry_df) > 0:
        idf = industry_df if isinstance(industry_df, pd.DataFrame) else pd.DataFrame(industry_df)
        code_col = "stock_code" if "stock_code" in idf.columns else ("code" if "code" in idf.columns else None)
        ind_col = next((c for c in ("sw1", "industry") if c in idf.columns), None)
        if code_col and ind_col:
            for row in idf.itertuples(index=False):
                code = _norm_code(getattr(row, code_col))
                if code:
                    industry_map[code] = str(getattr(row, ind_col))

    # 输出行键：income ∪ balance_sheet 覆盖的 (code, period)
    pairs: set[tuple[str, str]] = set()
    for table_map in (inc, bsk):
        for code, periods in table_map.items():
            for period in periods:
                pairs.add((str(code), str(period)))

    rows: list[dict[str, Any]] = []
    for code, period in sorted(pairs):
        inc_row_obj = inc.get(code, {}).get(period)
        bs_row_obj = bsk.get(code, {}).get(period)
        ann_of = {
            "income": str(min((r.ann_date for r in inc.get(code, {}).values() if r.period == period), default="")),
            "balance_sheet": str(min((r.ann_date for r in bsk.get(code, {}).values() if r.period == period), default="")),
        }
        cf_periods = cfl.get(code, {})
        cf_ann = _cash_ann(prepared.get("cash_flow"), code, period)
        div_key = (code, period)
        industry = industry_map.get(code, "")
        financial = _is_financial_industry(industry)

        inc_series = {p: num(inc.get(code, {}).get(p), "revenue") for p in (inc.get(code) or {})}
        cogs_series = {p: num(inc.get(code, {}).get(p), "cogs") for p in (inc.get(code) or {})}
        np_excl_series = {p: num(inc.get(code, {}).get(p), "np_excl") for p in (inc.get(code) or {})}
        values: dict[str, tuple[float, dict[str, str]]] = {}

        def add(name: str, value: float, source_anns: dict[str, str]) -> None:
            values[name] = (value, {t: a for t, a in source_anns.items() if a})

        rev = num(inc_row_obj, "revenue")
        cogs = num(inc_row_obj, "cogs")
        op_profit = num(inc_row_obj, "op_profit")
        np_excl = num(inc_row_obj, "np_excl")
        np_incl = num(inc_row_obj, "np_incl")
        np_ded_nr = num(inc_row_obj, "np_ded_nr")
        rd = num(inc_row_obj, "rd")
        assets = num(bs_row_obj, "assets")
        liab = num(bs_row_obj, "liab")
        cur_a = num(bs_row_obj, "cur_assets")
        cur_l = num(bs_row_obj, "cur_liab")
        inv_now = num(bs_row_obj, "inventory")
        rcv_now = num(bs_row_obj, "receivables")
        equity = num(bs_row_obj, "equity")
        shares = num(bs_row_obj, "shares")

        src_i = {"income": ann_of["income"]} if ann_of["income"] else {}
        src_b = {"balance_sheet": ann_of["balance_sheet"]} if ann_of["balance_sheet"] else {}

        add("gross_margin", _ratio(rev - cogs, rev) if np.isfinite(rev) and np.isfinite(cogs) else np.nan, src_i)
        add("net_margin", _ratio(np_excl, rev), src_i)
        add("operating_margin", _ratio(op_profit, rev), src_i)
        ttm_np_excl = _ttm(np_excl_series, period)
        ttm_np_incl = _ttm({p: num(inc.get(code, {}).get(p), "np_incl") for p in (inc.get(code) or {})}, period)
        ttm_rev = _ttm(inc_series, period)
        ttm_cogs = _ttm(cogs_series, period)
        add("roe_ttm", _ratio(ttm_np_excl, equity), {**src_i, **src_b})
        add("roa_ttm", _ratio(ttm_np_incl, assets), {**src_i, **src_b})
        add("eps_ttm", _ratio(ttm_np_excl, shares), {**src_i, **src_b})
        add("bps", _ratio(equity, shares), src_b)
        add("debt_ratio", _ratio(liab, assets), src_b)
        add("current_ratio", _ratio(cur_a, cur_l), src_b)
        quick = (cur_a - inv_now) if np.isfinite(cur_a) and np.isfinite(inv_now) else np.nan
        add("quick_ratio", _ratio(quick, cur_l), src_b)
        prev_rcv = _earlier_balance_value({p: num(bsk.get(code, {}).get(p), "receivables") for p in (bsk.get(code) or {})}, period)
        prev_inv = _earlier_balance_value({p: num(bsk.get(code, {}).get(p), "inventory") for p in (bsk.get(code) or {})}, period)
        avg_rcv = (rcv_now + prev_rcv) / 2.0 if np.isfinite(rcv_now) and np.isfinite(prev_rcv) else np.nan
        avg_inv = (inv_now + prev_inv) / 2.0 if np.isfinite(inv_now) and np.isfinite(prev_inv) else np.nan
        add("receivables_turnover_ttm", _ratio(ttm_rev, avg_rcv), {**src_i, **src_b})
        add("inventory_turnover_ttm", _ratio(ttm_cogs, avg_inv), {**src_i, **src_b})
        add("asset_turnover_ttm", _ratio(ttm_rev, assets), {**src_i, **src_b})
        prev_year_rev = inc_series.get(_prev_period(period) or "")
        prev_year_np = np_excl_series.get(_prev_period(period) or "")
        rev_yoy = _ratio(rev, prev_year_rev)
        np_yoy = _ratio(np_excl, prev_year_np)
        add("revenue_yoy", rev_yoy - 1.0 if np.isfinite(rev_yoy) else np.nan, src_i)
        add("net_profit_yoy", np_yoy - 1.0 if np.isfinite(np_yoy) else np.nan, src_i)
        ocf = cf_periods.get(period, np.nan)
        src_c = {"cash_flow": cf_ann} if cf_ann else {}
        add("ocf_to_netprofit", _ratio(ocf, np_incl), {**src_i, **src_c})
        accrual = (np_incl - ocf) if np.isfinite(np_incl) and np.isfinite(ocf) else np.nan
        add("accruals", _ratio(accrual, assets), {**src_i, **src_b, **src_c})
        add("rd_ratio", _ratio(rd, rev), src_i)
        nonrec = (np_excl - np_ded_nr) if np.isfinite(np_excl) and np.isfinite(np_ded_nr) else np.nan
        add("non_recurring_ratio", _ratio(nonrec, np_excl), src_i)
        payout = np.nan
        dps_ttm = np.nan
        if div_key in div_rows:
            cash_total = 0.0
            complete = True
            dps_total = 0.0
            for drow in div_rows[div_key]:
                per = num(drow, "per_share")
                base = num(drow, "base_share")
                if not np.isfinite(base):
                    # 分红表基数缺失（实测仅 40.5% 非空）→ 用同报告期资产负债表 CAP_STOCK 兜底
                    base = num(bsk.get(code, {}).get(str(getattr(drow, "period", "") or "")), "shares")
                if np.isfinite(per):
                    dps_total += per
                    if np.isfinite(base):
                        cash_total += per * base
                    else:
                        complete = False
                else:
                    complete = False
            payout = _ratio(cash_total, np_excl) if complete else np.nan
            dps_ttm = dps_total if complete and dps_total > 0 else np.nan
        div_src = {**src_i}
        if div_key in div_ann:
            div_src["dividend"] = div_ann[div_key]
        add("dividend_payout", payout, div_src)
        add("dps_ttm", dps_ttm, {"dividend": div_ann[div_key]} if div_key in div_ann else {})

        # ── T28 阶段 B：绝对额（元）与由它派生的比率 ─────────────────────
        # 绝对额是本层其它指标已经在用的同一份数（ttm_rev/ttm_np_excl/期末权益/期末资产/期末股本），
        # 只是把它们显式交付出去：表达式里的 revenue/net_profit/equity/assets/total_share 因此
        # 有本地口径，不再整批回退 baostock。
        eq_series = {p: num(bsk.get(code, {}).get(p), "equity") for p in (bsk.get(code) or {})}
        as_series = {p: num(bsk.get(code, {}).get(p), "assets") for p in (bsk.get(code) or {})}
        add("revenue_ttm", ttm_rev, src_i)
        add("net_profit_ttm", ttm_np_excl, src_i)
        # 期末值：取本期报表原值，不平均、不插值、不把上一期延下来
        add("equity", equity, src_b)
        add("assets", assets, src_b)
        add("total_share", shares, src_b)
        add("nav", equity, src_b)  # 净资产 = 归母权益（每股净资产另有 bps）
        add("equity_multiplier", _ratio(assets, equity), src_b)  # 零权益 → NaN
        # 杜邦两分量：分子一律 TTM（本层的 dupont 分解，与 baostock 的 dupontROE 不是同一个源）
        add("dupont_roe", _ratio(ttm_np_excl, equity), {**src_i, **src_b})
        add("dupont_asset_turn", _ratio(ttm_rev, assets), {**src_i, **src_b})
        # 同比一律对**同季度上年同期**（_prev_year_period）；缺上期 → NaN，不填 0、不退成环比
        prev_year_eq = eq_series.get(_prev_year_period(period) or "")
        prev_year_as = as_series.get(_prev_year_period(period) or "")
        eq_yoy = _ratio(equity, prev_year_eq)
        as_yoy = _ratio(assets, prev_year_as)
        add("yoy_equity", eq_yoy - 1.0 if np.isfinite(eq_yoy) else np.nan, src_b)
        add("yoy_asset", as_yoy - 1.0 if np.isfinite(as_yoy) else np.nan, src_b)

        for name, (value, src_anns) in values.items():
            # 来源表完全没数据（没有任何公告日）→ 跳过；否则公告日取来源表最早公告的最大值（无前视）
            effective_sources = {t: a for t, a in src_anns.items() if a}
            if not effective_sources:
                continue
            row_ann = max(effective_sources.values())
            rows.append({
                "code": code,
                "report_period": period,
                "ann_date": row_ann,
                "indicator": name,
                "value": float(value) if value is not None and np.isfinite(value) else np.nan,
                "financial": bool(financial),
                "industry": industry,
            })

    out = pd.DataFrame(rows, columns=list(DERIVED_COLUMNS))
    if len(out) == 0:
        return out
    out["value"] = pd.to_numeric(out["value"], errors="coerce")
    return out.sort_values(["code", "report_period", "indicator"]).reset_index(drop=True)


def _cash_ann(cash_frame: pd.DataFrame | None, code: str, period: str) -> str:
    if cash_frame is None:
        return ""
    sub = cash_frame[(cash_frame["code"] == code) & (cash_frame["period"] == period)]
    if len(sub) == 0:
        return ""
    return str(sorted(sub["ann_date"])[0])


# ─── PIT 面板 ──────────────────────────────────────────────────────

def _load_trading_days(client: Any | None, start_i: int, end_i: int, sleep: Callable[[float], None]) -> list[int]:
    xingyao = client if client is not None else default_client()
    try:
        data = _call_with_retry(lambda: xingyao.calendar(str(start_i), str(end_i)),
                                "calendar", sleep=sleep)
    except XingYaoError as exc:
        raise FundamentalHistoryError(f"交易日历不可用: [{exc.code}] {exc.message}") from exc
    days = data.get("days") if isinstance(data, Mapping) else None
    if not days:
        raise FundamentalHistoryError("交易日历返回空，PIT 生效日无法确定")
    return sorted({int(_compact_date(d)) for d in days})


def _effective_date(sorted_days: list[int], ann_i: int) -> int | None:
    """ANN_DATE+1 交易日：公告当日无效，取严格大于公告日的第一个交易日。"""
    idx = int(np.searchsorted(np.asarray(sorted_days, dtype=np.int64), ann_i, side="right"))
    if idx >= len(sorted_days):
        return None
    return int(sorted_days[idx])


def load_industry_map(path: str | Path | None = None) -> pd.DataFrame | None:
    """读申万行业映射（默认仓库 data/industry/industry_sw.parquet，可
    QUANTGPT_INDUSTRY_SW_PATH 覆盖）。不可读 → None（不标金融）。"""
    target = path or os.environ.get("QUANTGPT_INDUSTRY_SW_PATH")
    frame = None
    if target:
        frame = _read_parquet_or_none(Path(target))
    else:
        default_path = Path(__file__).resolve().parent.parent / "data" / "industry" / "industry_sw.parquet"
        frame = _read_parquet_or_none(default_path)
    if frame is None or len(frame) == 0:
        return None
    cols = [c for c in ("stock_code", "sw1") if c in frame.columns]
    if len(cols) < 2:
        return None
    return frame[cols].copy()


def build_pit_panel(
    start: str = "20140101",
    end: str | None = None,
    *,
    tables: Iterable[str] | None = None,
    trading_days: Iterable[int | str] | None = None,
    industry_df: Any = None,
    client: Any | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """从本地报表缓存构建 PIT 面板并落 parquet + meta（返回 {panel, meta, stats}）。

    生效规则：每个指标值在 ANN_DATE 的**下一交易日**生效（公告当日与之前无值）；
    指标公告日 = 其来源表最早公告的最大值；同一报告期多次公告只取最早有效公告
    （derive 层已做）。meta 记录每指标每报告期覆盖率（**分母剔除金融行业**，金融
    单列 financial_coverage），coverage < :data:`USABLE_COVERAGE_THRESHOLD` ⇒
    usable=false。**T16：usable 只是覆盖度提示**，默认（lenient）不再据此整期剔除，
    见 :func:`load_factor` 与模块 docstring 的三个环境变量。
    """
    start_i = _compact_date(start)
    end_i = _compact_date(end) if end is not None else int(_date.today().strftime("%Y%m%d"))
    if industry_df is None:
        industry_df = load_industry_map()
    stmts = load_statements(tables or STATEMENT_TABLES)
    windowed: dict[str, pd.DataFrame] = {}
    for table, frame in stmts.items():
        ann = frame["ANN_DATE"].map(_norm_yyyymmdd)
        keep = ann.notna() & ann.map(lambda a: a is not None and start_i <= int(a) <= end_i)
        windowed[table] = frame[keep.to_numpy()]
    derived_df = derive_indicators(windowed, industry_df)
    if len(derived_df) == 0:
        raise FundamentalHistoryError("派生指标为空：本地报表缓存无可用数据")
    # 报表原表（含全部原始列）到此不再需要：先释放再建面板，压住内存峰值
    # （阶段 B 之后派生长表 ~600 万行，机器可用内存常 <3GB，别让它和行情服务抢）
    del stmts, windowed

    days = ([int(_compact_date(d)) for d in trading_days] if trading_days is not None
            else _load_trading_days(client, start_i, min(end_i, int(_date.today().strftime("%Y%m%d"))), sleep))
    days = sorted(set(days))

    days_arr = np.asarray(days, dtype=np.int64)
    if days_arr.size == 0:
        raise FundamentalHistoryError(f"PIT 面板为空：交易日历为空（窗口 {start_i}..{end_i}）")

    # 向量化 PIT：ann_date → 严格晚于公告日的第一个交易日（searchsorted）
    ann_num = pd.to_numeric(derived_df["ann_date"], errors="coerce").to_numpy(dtype="float64")
    has_ann = np.isfinite(ann_num)
    ann_int = np.where(has_ann, ann_num, 0).astype(np.int64)
    idx = np.searchsorted(days_arr, ann_int, side="right")
    in_range = has_ann & (idx < days_arr.size)
    eff = np.zeros(derived_df.shape[0], dtype=np.int64)
    eff[in_range] = days_arr[idx[in_range]]
    keep_mask = in_range & (eff <= end_i)
    dropped_no_effective = int((~in_range & has_ann).sum())
    dropped_after_end = int((in_range & (eff > end_i)).sum())
    if not keep_mask.any():
        raise FundamentalHistoryError(
            f"PIT 面板为空：窗口 {start_i}..{end_i} 内没有可生效的公告")

    # 覆盖率 meta 先算（需要 derived 全量），随后再建面板，降低内存峰值
    meta: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "window": [start_i, end_i],
        "coverage_rule": COVERAGE_RULE_TEXT,
        "indicators": {},
    }
    grouped = derived_df.groupby(["indicator", "report_period"], sort=False)
    for (indicator, period), group in grouped:
        non_fin = group[~group["financial"]]
        fin = group[group["financial"]]
        denom = int(non_fin["code"].nunique())
        ok = int(non_fin["value"].notna().sum())
        fin_denom = int(fin["code"].nunique())
        fin_ok = int(fin["value"].notna().sum())
        coverage = (ok / denom) if denom else None
        entry = {
            "codes": denom,
            "values_ok": ok,
            "coverage": coverage,
            "financial_codes": fin_denom,
            "financial_coverage": (fin_ok / fin_denom) if fin_denom else None,
            "usable": bool(denom > 0 and coverage is not None and coverage >= USABLE_COVERAGE_THRESHOLD),
        }
        meta["indicators"].setdefault(str(indicator), {"periods": {}})["periods"][str(period)] = entry
    for indicator in INDICATORS:
        meta["indicators"].setdefault(indicator, {"periods": {}})
    del grouped

    # 只保留生效行后直接以 ndarray 构造 DataFrame（避免 500 万级 dict 的内存放大）
    sub = derived_df.loc[keep_mask]
    panel = pd.DataFrame({
        "code": sub["code"].astype(str).to_numpy(dtype=object),
        "trade_date": eff[keep_mask],
        "indicator": sub["indicator"].astype(str).to_numpy(dtype=object),
        "value": pd.to_numeric(sub["value"], errors="coerce").to_numpy(dtype="float64"),
        "ann_date": sub["ann_date"].to_numpy(dtype="int64"),
        "report_period": sub["report_period"].astype(str).to_numpy(dtype=object),
    })
    del sub, derived_df
    panel = panel.sort_values(["code", "indicator", "report_period", "ann_date"])
    panel = panel.drop_duplicates(subset=["code", "indicator", "trade_date"], keep="last")
    panel = panel[list(PANEL_COLUMNS)].sort_values(["code", "indicator", "trade_date"]).reset_index(drop=True)

    _atomic_write_parquet(panel, panel_path())
    _atomic_write_json(meta, panel_meta_path())
    stats = {"panel_rows": int(len(panel)), "codes": int(panel["code"].nunique()),
             "indicators": int(panel["indicator"].nunique()),
             "dropped_no_effective": dropped_no_effective, "dropped_after_end": dropped_after_end}
    logger.info("[fundamental_history] PIT 面板 %s 行 / %s 码 / %s 指标 → %s",
                stats["panel_rows"], stats["codes"], stats["indicators"], panel_path())
    return {"panel": panel, "meta": meta, "stats": stats}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def _meta_period_entries(meta: Mapping[str, Any] | None, indicator: str) -> dict[str, Mapping[str, Any]]:
    if not isinstance(meta, Mapping):
        return {}
    blob = (meta.get("indicators") or {}).get(indicator) or {}
    periods = blob.get("periods") or {}
    if not isinstance(periods, Mapping):
        return {}
    return {str(p): info for p, info in periods.items() if isinstance(info, Mapping)}


def period_coverage_facts(
    indicator: str,
    frame: pd.DataFrame | None,
    *,
    meta: Mapping[str, Any] | None = None,
    only_periods: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """每个报告期的覆盖率**事实**（只报数，不判断能不能用）。

    口径与 meta 一致：分母 = 该 (指标, 报告期) 在面板里出现过的全部代码，``values_ok`` = 其中
    至少有一个非 NaN 值的代码数，``coverage = values_ok / codes``。meta.json 里有该期记录时
    直接采信 meta（它的分母剔除了金融行业，面板现算复现不了），没有就按面板现算
    （``coverage_source`` 标明用了哪一边）。``usable_meta`` 是 meta 的 usable 原值（没有就 None）。
    给了 ``only_periods`` 就只报这些期次（调用方用它把范围限定在自己真正读到的行）。
    保留/剔除的判断在 :func:`retain_period`。
    """
    entries = _meta_period_entries(meta, indicator)
    observed: dict[str, dict[str, int]] = {}
    if frame is not None and len(frame) and {"report_period", "code"} <= set(frame.columns):
        work = frame.copy()
        work["report_period"] = work["report_period"].astype(str)
        values = (pd.to_numeric(work["value"], errors="coerce") if "value" in work.columns
                  else pd.Series(index=work.index, dtype="float64"))
        for period, group in work.groupby("report_period", sort=False):
            group_values = values.loc[group.index]
            observed[str(period)] = {
                "codes": int(group["code"].astype(str).nunique()),
                "values_ok": int(group.loc[group_values.notna(), "code"].astype(str).nunique()),
            }

    facts: dict[str, dict[str, Any]] = {}
    wanted_periods = {str(p) for p in only_periods} if only_periods is not None else None
    for period in sorted(set(entries) | set(observed)):
        if wanted_periods is not None and str(period) not in wanted_periods:
            continue
        entry = entries.get(period) or {}
        obs = observed.get(period) or {}
        if _is_number(entry.get("coverage")) and entry.get("values_ok") is not None:
            codes = int(entry.get("codes") or 0)
            values_ok = int(entry.get("values_ok") or 0)
            coverage: float | None = float(entry["coverage"])
            source = "meta"
        else:
            codes = int(obs.get("codes") or entry.get("codes") or 0)
            values_ok = int(obs.get("values_ok") or (entry.get("values_ok") or 0))
            coverage = (values_ok / codes) if codes else None
            source = "panel" if period in observed else "meta"
        usable = entry.get("usable")
        facts[str(period)] = {
            "period": str(period),
            "codes": codes,
            "values_ok": values_ok,
            "coverage": coverage,
            "usable_meta": usable if isinstance(usable, bool) else None,
            "coverage_source": source,
        }
    return facts


def retain_period(
    fact: Mapping[str, Any],
    *,
    policy: str | None = None,
    min_coverage: float | None = None,
    min_samples: int | None = None,
    strict_without_meta: str = "usable_true",
) -> tuple[bool, str | None]:
    """这个报告期保不保留 → ``(保留?, 剔除原因)``。

    - ``lenient``（默认）：只剔 coverage < :func:`pit_min_coverage` 或有效样本 < :func:`min_valid_samples`
      的期；其余**整期保留**，缺值就是 NaN（下游 rank/zscore/IC 自己跳过）。
    - ``strict``：复现旧行为——按 meta 的 ``usable`` 整期剔。meta 里没这个期次时按
      ``strict_without_meta``：``usable_true`` = load_factor 的旧语义（没记录就当可用），
      ``coverage_threshold`` = pit_fundamentals 的旧语义（现算 coverage < 0.6 即不可用）。
    """
    chosen = coverage_policy(policy)
    coverage = fact.get("coverage")
    if chosen == COVERAGE_POLICY_STRICT:
        usable = fact.get("usable_meta")
        if usable is None:
            if strict_without_meta == "coverage_threshold" and coverage is not None:
                if coverage >= USABLE_COVERAGE_THRESHOLD:
                    return True, None
                return False, "low_coverage"
            return True, None
        if bool(usable):
            return True, None
        return False, "low_coverage"
    if coverage is not None and coverage < (pit_min_coverage() if min_coverage is None else float(min_coverage)):
        return False, "coverage_below_floor"
    if int(fact.get("values_ok") or 0) < (min_valid_samples() if min_samples is None else int(min_samples)):
        return False, "too_few_valid_samples"
    return True, None


def load_factor(
    indicator: str,
    start: str | None = None,
    end: str | None = None,
    universe: Iterable[str] | None = None,
    *,
    policy: str | None = None,
) -> pd.DataFrame:
    """读 PIT 面板取某指标；无缓存/无该指标 → 空 DataFrame。

    缺失值策略（T16）：默认 **lenient** —— 保留 NaN（rank/zscore/ts_*/IC 本来就跳过 NaN），
    只剔除 coverage < ``QUANTGPT_PIT_MIN_COVERAGE``（默认 0.10）或有效样本 <
    :data:`PIT_MIN_VALID_SAMPLES`（5）的报告期；meta 的 ``usable`` 只当覆盖度提示。
    ``QUANTGPT_PIT_COVERAGE_POLICY=strict``（或参数 ``policy="strict"``）完全复现旧行为：
    按 meta.json 的 usable=false 整期剔除。覆盖率判定用全市场口径（不受 universe 影响）。
    """
    name = str(indicator)
    panel = _read_parquet_or_none(panel_path())
    if panel is None or len(panel) == 0 or "indicator" not in panel.columns:
        return pd.DataFrame(columns=list(PANEL_COLUMNS))
    meta = None
    if panel_meta_path().exists():
        try:
            meta = json.loads(panel_meta_path().read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("[fundamental_history] meta 不可读（覆盖率改用面板现算）: %s", exc)
    frame = panel[panel["indicator"] == name].copy()
    if len(frame) == 0:
        return pd.DataFrame(columns=list(PANEL_COLUMNS))

    facts = period_coverage_facts(name, frame, meta=meta,
                                  only_periods=frame["report_period"].astype(str).unique())
    chosen = coverage_policy(policy)
    dropped: dict[str, str] = {}
    for period, fact in facts.items():
        keep, reason = retain_period(fact, policy=chosen, strict_without_meta="usable_true")
        if not keep:
            dropped[str(period)] = str(reason or "unknown")
    if dropped:
        frame = frame[~frame["report_period"].astype(str).isin(set(dropped))]
        if len(frame) == 0:
            return pd.DataFrame(columns=list(PANEL_COLUMNS))
        kept_ok = sum(int(facts[p]["values_ok"]) for p in facts if p not in dropped)
        logger.info(
            "[fundamental_history] load_factor(%s) policy=%s 保留 %s/%s 期（有效样本 %s 个），剔除 %s 期: %s",
            name, chosen, len(facts) - len(dropped), len(facts), kept_ok, len(dropped),
            ", ".join(f"{p}:{r}" for p, r in sorted(dropped.items())[:10]),
        )
    frame["trade_date"] = pd.to_numeric(frame["trade_date"], errors="coerce")
    if start is not None:
        frame = frame[frame["trade_date"] >= _compact_date(start)]
    if end is not None:
        frame = frame[frame["trade_date"] <= _compact_date(end)]
    if universe is not None:
        wanted = {_norm_code(c) for c in universe}
        wanted.discard(None)
        frame = frame[frame["code"].astype(str).isin({str(w) for w in wanted})]
    return frame.sort_values(["code", "trade_date"]).reset_index(drop=True)
