"""Fundamental data fetcher with rqdatac (primary) + baostock (fallback) + Parquet caching.

rqdatac path: uses get_factor() for daily-frequency financial indicators (no alignment needed).
baostock path: fetches quarterly data from 6 APIs, aligns to daily via pubDate merge_asof.
"""

import logging
import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd

# T15：基本面不可用的异常类型只有一处定义（pit_fundamentals）；这里 re-export 让
# 路由/调用方可以 `from quantgpt.fundamental_data import FundamentalDataUnavailable`。
# T28 阶段 A：哪些字段属于「本地派生」也只有一处定义（LOCALLY_DERIVED_FIELDS）。
from .fundamental_history import INDICATORS
from .pit_fundamentals import FundamentalDataUnavailable, LOCALLY_DERIVED_FIELDS  # noqa: F401

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _fundamental_source() -> str:
    """数据源开关：QUANTGPT_FUNDAMENTAL_SOURCE（默认空 = 原 rqdatac/baostock 链路）。"""
    return (os.environ.get("QUANTGPT_FUNDAMENTAL_SOURCE") or "").strip().lower()


def _fundamentals_source() -> str:
    """基本面取源顺序：``QUANTGPT_FUNDAMENTALS_SOURCE=pit|baostock|auto``（默认 ``auto``）。

    - ``auto``：本地 PIT 面板可用即用 PIT，否则回退 rqdatac/baostock；
    - ``pit``：只用 PIT 面板，不可用直接报错，绝不联网；
    - ``baostock``：只用原链路（显式回退/对照用）。

    旧开关 ``QUANTGPT_FUNDAMENTAL_SOURCE`` 仍被尊重：``xingyao`` 保持原来的「星耀快照缓存
    优先」语义，其它取值按新开关解释；非法值按 ``auto`` 处理并记日志。
    """
    raw = (os.environ.get("QUANTGPT_FUNDAMENTALS_SOURCE") or "").strip().lower()
    legacy = _fundamental_source()
    if not raw:
        if legacy == "xingyao":
            return "xingyao"
        raw = legacy
    if raw in ("", "auto"):
        return "auto"
    if raw in ("pit", "baostock"):
        return raw
    logger.warning(
        "[fundamental] QUANTGPT_FUNDAMENTALS_SOURCE=%r 不是 pit|baostock|auto，按 auto 处理", raw
    )
    return "auto"


def _bi(zh: str, en: str) -> dict[str, str]:
    return {"reason": zh, "reason_en": en}

# ---------------------------------------------------------------------------
# Variable registry: user-facing name -> (api_name, baostock_field)
# ---------------------------------------------------------------------------

FUNDAMENTAL_VARIABLES: dict[str, tuple[str, str]] = {
    # profit API
    "roe":              ("profit", "roeAvg"),
    "np_margin":        ("profit", "npMargin"),
    "gp_margin":        ("profit", "gpMargin"),
    "net_profit":       ("profit", "netProfit"),
    "eps_ttm":          ("profit", "epsTTM"),
    "revenue":          ("profit", "MBRevenue"),
    "total_share":      ("profit", "totalShare"),
    "float_share":      ("profit", "liqaShare"),
    # growth API
    "yoy_ni":           ("growth", "YOYNI"),
    "yoy_equity":       ("growth", "YOYEquity"),
    "yoy_asset":        ("growth", "YOYAsset"),
    "yoy_pni":          ("growth", "YOYPNI"),
    # balance API
    "current_ratio":    ("balance", "currentRatio"),
    "debt_ratio":       ("balance", "liabilityToAsset"),
    "equity_multiplier": ("balance", "assetToEquity"),
    # operation API
    "asset_turnover":   ("operation", "AssetTurnRatio"),
    "inv_turnover":     ("operation", "INVTurnRatio"),
    # dupont API
    "dupont_roe":       ("dupont", "dupontROE"),
    "dupont_asset_turn": ("dupont", "dupontAssetTurn"),
    # cash_flow API
    "cfo_to_np":        ("cash_flow", "CFOToNP"),
}

# Derived variables computed from close + fundamental columns
DERIVED_VARIABLES: dict[str, list[str]] = {
    "pe": ["net_profit", "total_share"],         # close * total_share / net_profit
    "pb": ["net_profit", "total_share", "roe"],   # close * total_share / (net_profit / roe)
    "ps": ["revenue", "total_share"],             # close * total_share / revenue
    "roa": ["roe", "equity_multiplier"],          # roe / equity_multiplier
    "bps": ["net_profit", "total_share", "roe"],  # (net_profit / roe) / total_share
    "nav": ["net_profit", "roe"],                 # net_profit / roe (净资产)
}

ALL_FUNDAMENTAL_NAMES: frozenset = frozenset(FUNDAMENTAL_VARIABLES.keys()) | frozenset(DERIVED_VARIABLES.keys()) | frozenset(["dividend_yield"])

#: 本地 PIT 面板独有的口径（``rd_ratio``、``accruals``…）：T16 起它们也是**可请求字段**——
#: 表达式里写这些名字必须能解析，``detect_fundamental_vars`` 必须把它们交给增列层（走 PIT）。
#: 它们不在 baostock/rqdatac 的注册表里，所以 ``get_needed_apis`` 不会为它们去联网拉数。
PIT_FIELD_NAMES: frozenset = frozenset(INDICATORS.keys())

#: 引擎允许出现在表达式里、并会去取数的全部基本面字段名。
ALL_REQUESTABLE_FUNDAMENTAL_NAMES: frozenset = ALL_FUNDAMENTAL_NAMES | PIT_FIELD_NAMES

# Reverse map: baostock field -> user-facing name
_BS_TO_USER: dict[str, str] = {v[1]: k for k, v in FUNDAMENTAL_VARIABLES.items()}

# API name -> baostock function name
_API_FUNC_MAP = {
    "profit":    "query_profit_data",
    "growth":    "query_growth_data",
    "balance":   "query_balance_data",
    "operation": "query_operation_data",
    "dupont":    "query_dupont_data",
    "cash_flow": "query_cash_flow_data",
}

# Fields to request per API (only the ones we need + pub/stat dates)
_API_FIELDS: dict[str, list[str]] = {
    "profit":    ["code", "pubDate", "statDate", "roeAvg", "npMargin", "gpMargin",
                  "netProfit", "epsTTM", "MBRevenue", "totalShare", "liqaShare"],
    "growth":    ["code", "pubDate", "statDate", "YOYNI", "YOYEquity", "YOYAsset", "YOYPNI"],
    "balance":   ["code", "pubDate", "statDate", "currentRatio", "liabilityToAsset", "assetToEquity"],
    "operation": ["code", "pubDate", "statDate", "AssetTurnRatio", "INVTurnRatio"],
    "dupont":    ["code", "pubDate", "statDate", "dupontROE", "dupontAssetTurn"],
    "cash_flow": ["code", "pubDate", "statDate", "CFOToNP"],
}


def detect_fundamental_vars(expression: str) -> set[str]:
    """Scan expression for fundamental variable names. Returns set of matched names.

    含 PIT 独有口径（见 :data:`PIT_FIELD_NAMES`）：表达式写了 ``rd_ratio`` 就必须去问本地面板要数。
    """
    tokens = set(re.findall(r'\b[a-z_]+\b', expression.lower()))
    return tokens & ALL_REQUESTABLE_FUNDAMENTAL_NAMES


def get_needed_apis(var_names: set[str]) -> set[str]:
    """Given variable names, return the set of baostock API names to call."""
    # Expand derived variables to their dependencies
    expanded = set()
    for v in var_names:
        if v in DERIVED_VARIABLES:
            expanded.update(DERIVED_VARIABLES[v])
        elif v in FUNDAMENTAL_VARIABLES:
            expanded.add(v)
    # Map to API names
    apis = set()
    for v in expanded:
        if v in FUNDAMENTAL_VARIABLES:
            apis.add(FUNDAMENTAL_VARIABLES[v][0])
    return apis


def _quarter_range(start_date: str, end_date: str) -> list[tuple[int, int]]:
    """Generate (year, quarter) pairs covering the date range.

    Starts 1 year before start_date to ensure pubDate coverage
    (Q4 reports publish in Apr of next year).
    """
    from datetime import datetime as dt
    start = dt.strptime(start_date[:10], "%Y-%m-%d")
    end = dt.strptime(end_date[:10], "%Y-%m-%d")
    # Go back 1 year for publication lag
    first_year = start.year - 1
    last_year = end.year
    quarters = []
    for y in range(first_year, last_year + 1):
        for q in range(1, 5):
            quarters.append((y, q))
    return quarters


class FundamentalDataFetcher:
    """Quarterly financial data fetcher with per-stock Parquet caching."""

    def __init__(self):
        self.cache_dir = _PROJECT_ROOT / "data" / "fundamentals"
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _cache_path(self, stock_code: str) -> Path:
        normalized = stock_code.replace(".", "_")
        return self.cache_dir / f"{normalized}.parquet"

    def _load_cache(self, stock_code: str) -> pd.DataFrame | None:
        path = self._cache_path(stock_code)
        if not path.exists():
            return None
        try:
            df = pd.read_parquet(path)
            if "pub_date" in df.columns:
                df["pub_date"] = pd.to_datetime(df["pub_date"])
            if "stat_date" in df.columns:
                df["stat_date"] = pd.to_datetime(df["stat_date"])
            return df
        except Exception:
            return None

    def _save_cache(self, stock_code: str, df: pd.DataFrame):
        if df is None or len(df) == 0:
            return
        path = self._cache_path(stock_code)
        try:
            df.to_parquet(path, index=False)
        except Exception as e:
            logger.warning(f"Failed to save fundamental cache for {stock_code}: {e}")

    def _fetch_single_api(self, code: str, year: int, quarter: int, api_name: str) -> pd.DataFrame | None:
        """Fetch one baostock financial API for one stock-quarter."""
        try:
            import baostock as bs
        except ImportError:
            return None

        func = getattr(bs, _API_FUNC_MAP[api_name])
        rs = func(code=code, year=year, quarter=quarter)
        if rs.error_code != "0":
            return None

        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        if not rows:
            return None

        df = pd.DataFrame(rows, columns=rs.fields)
        return df

    def _fetch_stock(
        self,
        stock_code: str,
        start_date: str,
        end_date: str,
        needed_apis: set[str],
    ) -> pd.DataFrame | None:
        """Fetch all quarterly data for one stock, merge across APIs by statDate."""
        quarters = _quarter_range(start_date, end_date)

        # Fetch each API
        api_dfs: dict[str, list[pd.DataFrame]] = {api: [] for api in needed_apis}
        for year, quarter in quarters:
            for api_name in needed_apis:
                result = self._fetch_single_api(stock_code, year, quarter, api_name)
                if result is not None and len(result) > 0:
                    api_dfs[api_name].append(result)

        # Concat per API
        merged_parts = []
        for api_name, dfs in api_dfs.items():
            if not dfs:
                continue
            api_df = pd.concat(dfs, ignore_index=True)
            # Keep only our needed fields
            keep_cols = [c for c in _API_FIELDS[api_name] if c in api_df.columns]
            api_df = api_df[keep_cols].copy()
            merged_parts.append(api_df)

        if not merged_parts:
            return None

        # Merge all API results on (code, pubDate, statDate)
        result = merged_parts[0]
        for part in merged_parts[1:]:
            # Avoid duplicate columns in merge
            merge_on = ["code", "pubDate", "statDate"]
            extra_cols = [c for c in part.columns if c not in result.columns]
            if extra_cols:
                result = result.merge(part[merge_on + extra_cols], on=merge_on, how="outer")

        # Rename columns to user-facing names
        rename_map = {"pubDate": "pub_date", "statDate": "stat_date", "code": "stock_code"}
        for bs_field, user_name in _BS_TO_USER.items():
            if bs_field in result.columns:
                rename_map[bs_field] = user_name
        result = result.rename(columns=rename_map)

        # Convert numeric columns
        for col in result.columns:
            if col in ("stock_code", "pub_date", "stat_date"):
                continue
            result[col] = pd.to_numeric(result[col], errors="coerce")

        # Parse dates
        result["pub_date"] = pd.to_datetime(result["pub_date"], errors="coerce")
        result["stat_date"] = pd.to_datetime(result["stat_date"], errors="coerce")

        # Drop rows with no pub_date (unusable)
        result = result.dropna(subset=["pub_date"])

        # Deduplicate on (stock_code, stat_date), keep latest pub_date
        result = result.sort_values("pub_date").drop_duplicates(
            subset=["stock_code", "stat_date"], keep="last"
        )

        return result if len(result) > 0 else None

    def fetch_fundamentals(
        self,
        stock_codes: list[str],
        start_date: str,
        end_date: str,
        needed_vars: set[str],
    ) -> pd.DataFrame | None:
        """Fetch fundamental data for multiple stocks with caching."""
        needed_apis = get_needed_apis(needed_vars)
        if not needed_apis:
            return None

        from .market_data import CACHE_ONLY, _baostock_login, _baostock_logout, _bs_lock

        all_dfs = []

        # First pass: load all cached data
        to_fetch = []
        for code in stock_codes:
            cached = self._load_cache(code)
            if cached is not None:
                raw_vars = set()
                for v in needed_vars:
                    if v in DERIVED_VARIABLES:
                        raw_vars.update(DERIVED_VARIABLES[v])
                    elif v in FUNDAMENTAL_VARIABLES:
                        raw_vars.add(v)
                has_all_cols = all(v in cached.columns for v in raw_vars)

                if has_all_cols:
                    cache_min = cached["stat_date"].min()
                    cache_max = cached["stat_date"].max()
                    req_start = pd.Timestamp(start_date) - pd.Timedelta(days=365)
                    req_end = pd.Timestamp(end_date)
                    if cache_min <= req_start + pd.Timedelta(days=100) and cache_max >= req_end - pd.Timedelta(days=100):
                        all_dfs.append(cached)
                        continue
            to_fetch.append((code, cached))

        # Second pass: fetch uncached from baostock (unless cache-only)
        if to_fetch:
            if CACHE_ONLY:
                logger.warning(f"Cache-only mode: {len(to_fetch)} stocks fundamentals not cached, skipping fetch")
            else:
                with _bs_lock:
                    _baostock_login()
                    try:
                        for i, (code, cached) in enumerate(to_fetch):
                            if (i + 1) % 50 == 0:
                                logger.info(f"Fetching fundamentals: {i+1}/{len(to_fetch)}")
                            try:
                                stock_df = self._fetch_stock(code, start_date, end_date, needed_apis)
                                if stock_df is not None and len(stock_df) > 0:
                                    if cached is not None:
                                        combined = pd.concat([cached, stock_df], ignore_index=True)
                                        combined = combined.sort_values("pub_date").drop_duplicates(
                                            subset=["stock_code", "stat_date"], keep="last"
                                        )
                                        stock_df = combined
                                    self._save_cache(code, stock_df)
                                    all_dfs.append(stock_df)
                            except Exception as e:
                                logger.warning(f"Failed to fetch fundamentals for {code}: {e}")
                    finally:
                        _baostock_logout()

        if not all_dfs:
            return None

        result = pd.concat(all_dfs, ignore_index=True)
        return result if len(result) > 0 else None

    def align_to_daily(
        self,
        quarterly_df: pd.DataFrame,
        market_df: pd.DataFrame,
        needed_vars: set[str],
    ) -> pd.DataFrame:
        """Align quarterly data to daily using pubDate (point-in-time, no look-ahead).

        Uses pd.merge_asof with direction='backward': for each trading day T,
        use the most recent quarterly data where pubDate <= T.
        Then compute derived variables (pe, pb, ps).
        """
        # Determine which raw columns we need from quarterly_df
        raw_cols = set()
        for v in needed_vars:
            if v in DERIVED_VARIABLES:
                raw_cols.update(DERIVED_VARIABLES[v])
            elif v in FUNDAMENTAL_VARIABLES:
                raw_cols.add(v)

        # Filter quarterly_df to needed columns
        keep_cols = ["stock_code", "pub_date"] + [c for c in raw_cols if c in quarterly_df.columns]
        qdf = quarterly_df[keep_cols].copy()
        qdf = qdf.dropna(subset=["pub_date"])

        # merge_asof requires the key column to be sorted.
        # Since we merge by stock_code, do it per-stock to avoid cross-stock sorting issues.
        market_df = market_df.copy()
        # merge_asof also rejects keys of different datetime precision (ns vs us)
        market_df["trade_date"] = pd.to_datetime(market_df["trade_date"]).astype("datetime64[ns]")
        qdf["pub_date"] = pd.to_datetime(qdf["pub_date"]).astype("datetime64[ns]")
        result_parts = []
        for code, mkt_group in market_df.groupby("stock_code", sort=False):
            fund_group = qdf[qdf["stock_code"] == code].sort_values("pub_date")
            if len(fund_group) == 0:
                result_parts.append(mkt_group)
                continue
            mkt_sorted = mkt_group.sort_values("trade_date")
            merged_group = pd.merge_asof(
                mkt_sorted,
                fund_group.drop(columns=["stock_code"]),
                left_on="trade_date",
                right_on="pub_date",
                direction="backward",
            )
            result_parts.append(merged_group)

        if not result_parts:
            return market_df
        merged = pd.concat(result_parts, ignore_index=True)

        # Compute derived variables
        if "pe" in needed_vars:
            with np.errstate(divide="ignore", invalid="ignore"):
                merged["pe"] = np.where(
                    (merged.get("net_profit", 0) != 0) & merged.get("net_profit", pd.Series(dtype=float)).notna(),
                    merged["close"] * merged.get("total_share", np.nan) / merged.get("net_profit", np.nan),
                    np.nan,
                )
        if "pb" in needed_vars:
            with np.errstate(divide="ignore", invalid="ignore"):
                roe_val = merged.get("roe", pd.Series(dtype=float))
                net_profit_val = merged.get("net_profit", pd.Series(dtype=float))
                total_share_val = merged.get("total_share", pd.Series(dtype=float))
                # book value = net_profit / roe (annualized equity approximation)
                book_value = np.where(
                    (roe_val != 0) & roe_val.notna(),
                    net_profit_val / roe_val,
                    np.nan,
                )
                merged["pb"] = np.where(
                    (book_value != 0) & pd.notna(book_value),
                    merged["close"] * total_share_val / book_value,
                    np.nan,
                )
        if "ps" in needed_vars:
            with np.errstate(divide="ignore", invalid="ignore"):
                merged["ps"] = np.where(
                    (merged.get("revenue", 0) != 0) & merged.get("revenue", pd.Series(dtype=float)).notna(),
                    merged["close"] * merged.get("total_share", np.nan) / merged.get("revenue", np.nan),
                    np.nan,
                )
        if "roa" in needed_vars:
            with np.errstate(divide="ignore", invalid="ignore"):
                eq_mult = merged.get("equity_multiplier", pd.Series(dtype=float))
                merged["roa"] = np.where(
                    (eq_mult != 0) & eq_mult.notna(),
                    merged.get("roe", np.nan) / eq_mult,
                    np.nan,
                )
        if "bps" in needed_vars:
            with np.errstate(divide="ignore", invalid="ignore"):
                roe_val = merged.get("roe", pd.Series(dtype=float))
                net_profit_val = merged.get("net_profit", pd.Series(dtype=float))
                total_share_val = merged.get("total_share", pd.Series(dtype=float))
                book_value = np.where(
                    (roe_val != 0) & roe_val.notna(),
                    net_profit_val / roe_val,
                    np.nan,
                )
                merged["bps"] = np.where(
                    (total_share_val != 0) & pd.notna(total_share_val) & pd.notna(book_value),
                    book_value / total_share_val,
                    np.nan,
                )
        if "nav" in needed_vars:
            with np.errstate(divide="ignore", invalid="ignore"):
                roe_val = merged.get("roe", pd.Series(dtype=float))
                net_profit_val = merged.get("net_profit", pd.Series(dtype=float))
                merged["nav"] = np.where(
                    (roe_val != 0) & roe_val.notna(),
                    net_profit_val / roe_val,
                    np.nan,
                )

        # Drop the pub_date column (no longer needed)
        if "pub_date" in merged.columns:
            merged = merged.drop(columns=["pub_date"])

        return merged

    # ------------------------------------------------------------------
    # Dividend data (event-based, separate from quarterly financials)
    # ------------------------------------------------------------------

    def _dividend_cache_dir(self) -> Path:
        d = _PROJECT_ROOT / "data" / "dividends"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _dividend_cache_path(self, stock_code: str) -> Path:
        normalized = stock_code.replace(".", "_")
        return self._dividend_cache_dir() / f"{normalized}.parquet"

    def _load_dividend_cache(self, stock_code: str) -> pd.DataFrame | None:
        path = self._dividend_cache_path(stock_code)
        if not path.exists():
            return None
        try:
            df = pd.read_parquet(path)
            if "ex_date" in df.columns:
                df["ex_date"] = pd.to_datetime(df["ex_date"])
            return df
        except Exception:
            return None

    def _save_dividend_cache(self, stock_code: str, df: pd.DataFrame):
        if df is None or len(df) == 0:
            return
        try:
            df.to_parquet(self._dividend_cache_path(stock_code), index=False)
        except Exception as e:
            logger.warning(f"Failed to save dividend cache for {stock_code}: {e}")

    def _fetch_stock_dividends(self, code: str, start_date: str, end_date: str) -> pd.DataFrame | None:
        """Fetch dividend events for one stock across years."""
        try:
            import baostock as bs
        except ImportError:
            return None
        from datetime import datetime as dt
        start_year = dt.strptime(start_date[:10], "%Y-%m-%d").year - 1
        end_year = dt.strptime(end_date[:10], "%Y-%m-%d").year

        rows = []
        for year in range(start_year, end_year + 1):
            rs = bs.query_dividend_data(code=code, year=str(year), yearType="report")
            if rs.error_code != "0":
                continue
            while rs.next():
                row = rs.get_row_data()
                ex_date_str = row[6]  # dividOperateDate
                cash_ps_str = row[9]  # dividCashPsBeforeTax
                if not ex_date_str or not cash_ps_str:
                    continue
                try:
                    cash_ps = float(cash_ps_str)
                except (ValueError, TypeError):
                    continue
                if cash_ps <= 0:
                    continue
                rows.append({
                    "stock_code": code,
                    "ex_date": pd.Timestamp(ex_date_str),
                    "cash_per_share": cash_ps,
                })

        if not rows:
            return None
        df = pd.DataFrame(rows)
        df = df.drop_duplicates(subset=["stock_code", "ex_date", "cash_per_share"])
        # Same ex_date may appear from different report years; keep one with highest amount
        df = df.sort_values("cash_per_share", ascending=False).drop_duplicates(
            subset=["stock_code", "ex_date"], keep="first"
        )
        return df

    def fetch_dividend_data(
        self,
        stock_codes: list[str],
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame | None:
        """Fetch dividend data for multiple stocks with caching."""
        from .market_data import CACHE_ONLY, _baostock_login, _baostock_logout, _bs_lock

        all_dfs = []
        to_fetch_codes = []

        for code in stock_codes:
            cached = self._load_dividend_cache(code)
            if cached is not None and len(cached) > 0:
                all_dfs.append(cached)
            else:
                to_fetch_codes.append(code)

        if to_fetch_codes:
            if CACHE_ONLY:
                logger.warning(f"Cache-only mode: {len(to_fetch_codes)} stocks dividends not cached, skipping fetch")
            else:
                with _bs_lock:
                    _baostock_login()
                    try:
                        for i, code in enumerate(to_fetch_codes):
                            if (i + 1) % 50 == 0:
                                logger.info(f"Fetching dividends: {i+1}/{len(to_fetch_codes)}")
                            try:
                                div_df = self._fetch_stock_dividends(code, start_date, end_date)
                                if div_df is not None and len(div_df) > 0:
                                    self._save_dividend_cache(code, div_df)
                                    all_dfs.append(div_df)
                            except Exception as e:
                                logger.warning(f"Failed to fetch dividends for {code}: {e}")
                    finally:
                        _baostock_logout()

        if not all_dfs:
            return None
        return pd.concat(all_dfs, ignore_index=True)

    def align_dividends_to_daily(
        self,
        div_df: pd.DataFrame,
        market_df: pd.DataFrame,
    ) -> pd.DataFrame:
        """Align dividend events to daily, compute TTM dividend yield.

        For each trading day, sum all dividends with ex_date in the past 365 days,
        then dividend_yield = ttm_cash_per_share / close.
        """
        market_df = market_df.copy()

        result_parts = []
        for code, mkt_group in market_df.groupby("stock_code", sort=False):
            stock_divs = div_df[div_df["stock_code"] == code].sort_values("ex_date")
            if len(stock_divs) == 0:
                mkt_group = mkt_group.copy()
                mkt_group["dividend_yield"] = np.nan
                result_parts.append(mkt_group)
                continue

            mkt_sorted = mkt_group.sort_values("trade_date").copy()
            # For each trade_date, compute TTM dividend (sum of cash_per_share
            # where ex_date is within [trade_date - 365d, trade_date])
            ttm_divs = []
            div_dates = stock_divs["ex_date"].values
            div_cash = stock_divs["cash_per_share"].values
            for td in mkt_sorted["trade_date"].values:
                td_ts = pd.Timestamp(td)
                cutoff = td_ts - pd.Timedelta(days=365)
                mask = (div_dates >= cutoff.to_numpy()) & (div_dates <= td_ts.to_numpy())
                ttm_divs.append(div_cash[mask].sum() if mask.any() else np.nan)

            mkt_sorted["_ttm_div"] = ttm_divs
            with np.errstate(divide="ignore", invalid="ignore"):
                mkt_sorted["dividend_yield"] = np.where(
                    (mkt_sorted["close"] != 0) & mkt_sorted["_ttm_div"].notna(),
                    mkt_sorted["_ttm_div"] / mkt_sorted["close"],
                    np.nan,
                )
            mkt_sorted.drop(columns=["_ttm_div"], inplace=True)
            result_parts.append(mkt_sorted)

        if not result_parts:
            return market_df
        return pd.concat(result_parts, ignore_index=True)


# ─── rqdatac daily factor enrichment + Parquet caching ─────────────

# Map project variable names → rqdatac factor names
_RQ_FACTOR_MAP: dict[str, str] = {
    # Profitability
    "roe":              "return_on_equity",
    "np_margin":        "net_profit_margin",
    "gp_margin":        "gross_profit_margin",
    "eps_ttm":          "earnings_per_share",
    # Growth
    "yoy_ni":           "inc_net_profit",
    "yoy_equity":       "inc_earnings_per_share",   # no direct equity growth; EPS growth as proxy
    "yoy_asset":        "inc_operating_revenue",     # no direct asset growth; revenue growth as proxy
    "yoy_pni":          "inc_net_profit",
    # Balance
    "current_ratio":    "current_ratio",
    "debt_ratio":       "debt_to_asset_ratio",
    "equity_multiplier": "equity_multiplier",
    # Operation
    "asset_turnover":   "total_asset_turnover",
    "inv_turnover":     "inventory_turnover",
    # Dupont (rqdatac has no DuPont-specific factors; use standard ROE / turnover)
    "dupont_roe":       "return_on_equity",
    "dupont_asset_turn": "total_asset_turnover",
    # Cash flow
    "cfo_to_np":        "operating_cash_flow_per_share",  # closest available
    # Valuation (rqdatac computes these directly as daily factors)
    "pe":               "pe_ratio",
    "pb":               "pb_ratio",
    "ps":               "ps_ratio",
    # Dividend
    "dividend_yield":   "dividend_yield",
    # Raw financials (for derived calculations)
    "net_profit":       "net_profit",
    "revenue":          "revenue",
    "total_share":      "total_equity",          # total_shares unavailable; total_equity as proxy
    "float_share":      "a_share_market_val",    # circulation_a_shares unavailable
}

# All unique rqdatac factor names (for prewarming)
ALL_RQ_FACTORS: list[str] = sorted(set(_RQ_FACTOR_MAP.values()))

# Reverse map: rqdatac name → project name(s). One rqdatac factor can map to multiple project vars.
_RQ_TO_VARS: dict[str, list[str]] = {}
for _var, _rq in _RQ_FACTOR_MAP.items():
    _RQ_TO_VARS.setdefault(_rq, []).append(_var)

# Single reverse map (first only) for backward compat
_RQ_TO_VAR: dict[str, str] = {rq: vars[0] for rq, vars in _RQ_TO_VARS.items()}

# Factor cache directory
_FACTOR_CACHE_DIR = _PROJECT_ROOT / "data" / "factors"


def _factor_cache_path(stock_code: str) -> Path:
    """Per-stock factor cache file path."""
    normalized = stock_code.replace(".", "_")
    return _FACTOR_CACHE_DIR / f"{normalized}.parquet"


def _load_factor_cache(stock_code: str, start_date: str, end_date: str) -> pd.DataFrame | None:
    """Load cached factor data for a stock if it covers the requested range."""
    path = _factor_cache_path(stock_code)
    if not path.exists():
        return None
    try:
        df = pd.read_parquet(path)
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        cache_min = df["trade_date"].min()
        cache_max = df["trade_date"].max()
        req_start = pd.Timestamp(start_date)
        req_end = pd.Timestamp(end_date)
        if cache_min <= req_start + pd.Timedelta(days=5) and cache_max >= req_end - pd.Timedelta(days=5):
            filtered = df[(df["trade_date"] >= req_start) & (df["trade_date"] <= req_end)]
            if len(filtered) > 0:
                return filtered
    except Exception as e:
        logger.warning(f"Factor cache load failed for {stock_code}: {e}")
    return None


def _save_factor_cache(stock_code: str, df: pd.DataFrame):
    """Save factor data to per-stock Parquet cache, merging with existing data."""
    if df is None or len(df) == 0:
        return
    _FACTOR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = _factor_cache_path(stock_code)
    try:
        if path.exists():
            existing = pd.read_parquet(path)
            existing["trade_date"] = pd.to_datetime(existing["trade_date"])
            # Merge: new data takes precedence
            df = pd.concat([existing, df]).drop_duplicates("trade_date", keep="last").sort_values("trade_date")
        df.to_parquet(path, index=False)
    except Exception as e:
        logger.warning(f"Factor cache save failed for {stock_code}: {e}")


def _fetch_factors_rq(
    stock_codes: list[str],
    start_date: str,
    end_date: str,
    rq_factors: list[str] | None = None,
) -> pd.DataFrame | None:
    """Fetch daily factor data from rqdatac for multiple stocks. Returns DataFrame with stock_code, trade_date, + factor columns."""
    from .market_data import _from_rq_code, _rqdatac_init, _to_rq_code

    if not _rqdatac_init():
        return None

    import rqdatac

    rq_factors = rq_factors or ALL_RQ_FACTORS
    rq_codes = [_to_rq_code(c) for c in stock_codes]

    try:
        raw = rqdatac.get_factor(
            order_book_ids=rq_codes,
            factor=rq_factors,
            start_date=start_date,
            end_date=end_date,
        )
        if raw is None or len(raw) == 0:
            return None
    except Exception as e:
        logger.warning(f"rqdatac get_factor failed: {e}")
        return None

    df = raw.reset_index()
    df["stock_code"] = df["order_book_id"].apply(_from_rq_code)
    df["trade_date"] = pd.to_datetime(df["date"])

    # Rename rqdatac columns → project variable names (handle one-to-many)
    for rq_name, var_names in _RQ_TO_VARS.items():
        if rq_name in df.columns:
            # First var gets the rename, extras get a copy
            df = df.rename(columns={rq_name: var_names[0]})
            for extra_var in var_names[1:]:
                df[extra_var] = df[var_names[0]]

    # Keep only stock_code, trade_date, + variable columns
    var_cols = [c for c in df.columns if c not in ("order_book_id", "date")]
    return df[var_cols]


def prewarm_factors_rq(
    stock_codes: list[str],
    start_date: str = "2015-01-01",
    end_date: str = "2025-12-31",
    batch_size: int = 200,
):
    """Pre-warm factor cache: fetch all factors from rqdatac and save per-stock Parquet files.

    Called by scripts/prewarm.py. Skips stocks already cached for the full date range.
    """
    from .market_data import CACHE_ONLY

    if CACHE_ONLY:
        logger.warning("Cache-only mode: skipping factor prewarm")
        return

    _FACTOR_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # Filter out already-cached stocks
    to_fetch = []
    for code in stock_codes:
        cached = _load_factor_cache(code, start_date, end_date)
        if cached is not None and len(cached) > 10:
            continue
        to_fetch.append(code)

    if not to_fetch:
        logger.info(f"Factor prewarm: all {len(stock_codes)} stocks already cached")
        return

    logger.info(f"Factor prewarm: {len(to_fetch)} stocks to fetch ({len(stock_codes) - len(to_fetch)} cached)")

    for i in range(0, len(to_fetch), batch_size):
        batch = to_fetch[i:i + batch_size]
        df = _fetch_factors_rq(batch, start_date, end_date)
        if df is not None and len(df) > 0:
            for code, group in df.groupby("stock_code"):
                _save_factor_cache(code, group)
            logger.info(f"Factor batch {i // batch_size + 1}: {df['stock_code'].nunique()}/{len(batch)} stocks ({i + len(batch)}/{len(to_fetch)} total)")
        else:
            logger.warning(f"Factor batch {i // batch_size + 1}: no data returned")


def enrich_with_fundamentals_rq(
    market_df: pd.DataFrame,
    needed_vars: set[str],
    stock_codes: list[str],
    start_date: str,
    end_date: str,
) -> pd.DataFrame | None:
    """Enrich market_df with fundamental data: local cache → rqdatac → None.

    Returns enriched market_df with fundamental columns added, or None if unavailable.
    """
    from .market_data import _rqdatac_init

    # Determine which rqdatac factors we need
    rq_factors = []
    var_to_rq = {}
    for var in needed_vars:
        rq_name = _RQ_FACTOR_MAP.get(var)
        if rq_name:
            if rq_name not in rq_factors:
                rq_factors.append(rq_name)
            var_to_rq[var] = rq_name  # keep ALL vars, even if rq_name is duplicated

    if not rq_factors:
        return None

    # Step 1: Try loading from per-stock Parquet cache
    cached_parts = []
    uncached_codes = []
    for code in stock_codes:
        cached = _load_factor_cache(code, start_date, end_date)
        if cached is not None:
            # Check if cache has the needed variable columns
            needed_cols = set(var_to_rq.keys()) & set(cached.columns)
            if needed_cols:
                cached_parts.append(cached)
                continue
        uncached_codes.append(code)

    # Step 2: Fetch uncached stocks from rqdatac
    if uncached_codes:
        if _rqdatac_init():
            for i in range(0, len(uncached_codes), 200):
                batch = uncached_codes[i:i + 200]
                fetched = _fetch_factors_rq(batch, start_date, end_date, rq_factors)
                if fetched is not None and len(fetched) > 0:
                    for code, group in fetched.groupby("stock_code"):
                        _save_factor_cache(code, group)
                    cached_parts.append(fetched)
                    logger.info(f"[rqdatac] Fetched factors for {fetched['stock_code'].nunique()} stocks, cached")
        else:
            logger.warning("rqdatac unavailable and factor cache miss, fundamental data will be incomplete")

    if not cached_parts:
        return None

    factor_df = pd.concat(cached_parts, ignore_index=True)

    # Rename any remaining rqdatac column names → project variable names
    rename_map = {rq_name: var_name for var_name, rq_name in var_to_rq.items() if rq_name in factor_df.columns}
    factor_df = factor_df.rename(columns=rename_map)

    # Fill alias columns: if a needed var shares the same rqdatac source as an existing column, copy it
    for var in needed_vars:
        if var not in factor_df.columns:
            rq_name = _RQ_FACTOR_MAP.get(var)
            if rq_name:
                # Find a sibling var that maps to the same rqdatac factor and already exists
                for sibling_var in _RQ_TO_VARS.get(rq_name, []):
                    if sibling_var in factor_df.columns:
                        factor_df[var] = factor_df[sibling_var]
                        break

    # Select only the columns we need
    keep_cols = ["stock_code", "trade_date"] + [v for v in var_to_rq if v in factor_df.columns]
    factor_df = factor_df[keep_cols]

    # Compute derived variables
    if "roa" in needed_vars and "roa" not in factor_df.columns:
        if "roe" in factor_df.columns and "equity_multiplier" in factor_df.columns:
            with np.errstate(divide="ignore", invalid="ignore"):
                factor_df["roa"] = np.where(
                    factor_df["equity_multiplier"] != 0,
                    factor_df["roe"] / factor_df["equity_multiplier"],
                    np.nan,
                )
    if "bps" in needed_vars and "bps" not in factor_df.columns:
        if "net_profit" in factor_df.columns and "roe" in factor_df.columns and "total_share" in factor_df.columns:
            with np.errstate(divide="ignore", invalid="ignore"):
                book = np.where(factor_df["roe"] != 0, factor_df["net_profit"] / factor_df["roe"], np.nan)
                factor_df["bps"] = np.where(factor_df["total_share"] != 0, book / factor_df["total_share"], np.nan)
    if "nav" in needed_vars and "nav" not in factor_df.columns:
        if "net_profit" in factor_df.columns and "roe" in factor_df.columns:
            with np.errstate(divide="ignore", invalid="ignore"):
                factor_df["nav"] = np.where(factor_df["roe"] != 0, factor_df["net_profit"] / factor_df["roe"], np.nan)

    # Merge into market_df
    market_df = market_df.copy()
    merge_cols = [c for c in factor_df.columns if c not in ("stock_code", "trade_date")]
    for col in merge_cols:
        if col in market_df.columns:
            market_df = market_df.drop(columns=[col])

    merged = market_df.merge(
        factor_df,
        on=["stock_code", "trade_date"],
        how="left",
    )

    logger.info(f"[rqdatac] Enriched market_df with {len(merge_cols)} fundamental factors ({len(cached_parts)} sources)")
    return merged


# ─── T28 阶段 A/C：本地派生的估值/规模字段（不取数）─────────────────
#
# 计划：``G:/ptrade/reports/计划_PIT字段补齐_v1.md`` §1 阶段 A + §3 阶段 C。这些字段以前在
# ``PIT_INDICATOR_ALIASES`` 里是空元组 ⇒ 整批静默回退 baostock（实测 1000 码约 50 分钟，
# 日志 ``Fetching fundamentals: 100/1000``）。它们其实不需要任何取数：stockdb 镜像已经带
# ``pe_ttm`` / ``pb`` / ``total_mv`` / ``float_mv`` / ``raw_close``，PIT 已经带 ``dps_ttm``，
# 阶段 B 之后还带 ``revenue_ttm`` / ``net_profit_ttm`` / ``equity``（ps 与 pe/pb 的回退公式）。
#
# 口径纪律（写死，别改）：
# - 估值一律用 **raw_close**（不复权）：用复权价会系统性低估 PE/PB；帧里没有 raw_close 就不派生。
# - ``pe``/``pb`` 优先面板列，面板列没有才用绝对额公式（阶段 B 落库后这条回退第一次能触发）。
# - ``ps = total_mv / revenue_ttm``（面板市值 / PIT 的 TTM 营收），负营收 → NaN。
# - 负净利 / 零权益 / 零资产 → NaN，不填 0、不猜均值。
# - 派生结果在窗口内一个有效值都没有 ⇒ 不算「已供」，照旧交给备用源（不交付一条全 NaN 的因子）。


#: 由合并层派生、不向任何数据源要数的字段（唯一定义在 :mod:`quantgpt.pit_fundamentals`）。
LOCAL_DERIVED_FIELDS: frozenset[str] = LOCALLY_DERIVED_FIELDS

#: 实测 baostock 逐码 6 张报表 ≈3 秒/只（1000 码约 50 分钟）——提交前的耗时预告用它。
BAOSTOCK_SECONDS_PER_CODE: float = 3.0

#: 面板列直供（优先级最高）。
_PANEL_VALUE_COLUMNS: dict[str, tuple[str, ...]] = {
    "pe": ("pe_ttm",),
    "pb": ("pb",),
}

#: 派生还要向 PIT 借的输入。阶段 B 之后 ``net_profit_ttm``/``equity``/``revenue_ttm`` 真的落库了，
#: 所以这些回退公式第一次可以触发（不在面板指标清单里的仍然不会被请求）。
_PIT_DERIVATION_INPUTS: dict[str, tuple[str, ...]] = {
    "pe": ("net_profit_ttm",),
    "pb": ("equity",),
    "total_share": ("total_share",),
    "dividend_yield": ("dps_ttm",),
    "ps": ("revenue_ttm",),
}

#: 派生需要的行情侧列（估值分母一律 raw_close 且 > 0；ps 用的是面板市值 total_mv）。
_MARKET_DERIVATION_INPUTS: dict[str, tuple[str, ...]] = {
    "pe": ("raw_close", "total_mv", "net_profit_ttm"),
    "pb": ("raw_close", "total_mv", "equity"),
    "total_share": ("raw_close", "total_mv"),
    "float_share": ("raw_close", "float_mv"),
    "dividend_yield": ("raw_close", "dps_ttm"),
    "ps": ("total_mv", "revenue_ttm"),
}

#: 不向 PIT 借任何输入也能算出这一列的「本地输入组合」（``_derivable_locally`` 允许借 PIT，
#: 但请求时要分清到底要不要借）：现成的 pe_ttm/pb 列就是完整替代（不必再借绝对额）；
#: total_share 的替代是 raw_close+total_mv（市值列本来就是当日真实股数的来源）。
#: ``ps`` 没有替代组合（营收只能来自 PIT 的 revenue_ttm）。
_DERIVATION_SUBSTITUTES: dict[str, tuple[tuple[str, ...], ...]] = {
    # pe 的「完整替代」只有现成的 pe_ttm 列：raw_close+total_mv 只给得出总股数，给不出净利
    "pe": (("pe_ttm",),),
    "pb": (("pb",),),
    "total_share": (("raw_close", "total_mv"),),
}

#: ``QUANTGPT_DATA_SOURCE=mirror`` 的行情帧一定带的列（提交前还没有帧，只能按配置判断）。
_MIRROR_GUARANTEED_COLUMNS: frozenset[str] = frozenset(
    {"raw_close", "pe_ttm", "pb", "total_mv", "float_mv"}
)



def baostock_eta_seconds(n_codes: int | None) -> int | None:
    """备用源的预计秒数（按实测 3 秒/只）。码数未知时返回 None，不编一个数。"""
    if not n_codes or int(n_codes) <= 0:
        return None
    return int(round(int(n_codes) * BAOSTOCK_SECONDS_PER_CODE))


def baostock_eta_text() -> str:
    """预计耗时的中英双语文案（慢链路只有 baostock 一条）。"""
    return (
        f"预计约 {BAOSTOCK_SECONDS_PER_CODE:.0f} 秒/只（实测 1000 只约 50 分钟）"
        f" [EN] estimated ~{BAOSTOCK_SECONDS_PER_CODE:.0f}s per stock (measured ~50 min for 1000 stocks)"
    )


def _numeric_series(df: pd.DataFrame, name: str) -> pd.Series | None:
    """该列存在**且至少有一个有效值**时返回 float64 Series，否则 None（不猜口径也不填 0）。"""
    if name not in df.columns:
        return None
    try:
        values = pd.to_numeric(df[name], errors="coerce").astype("float64")
    except Exception:
        return None
    return values if bool(values.notna().any()) else None


def _raw_close_values(df: pd.DataFrame) -> pd.Series | None:
    """不复权收盘价（估值分母）；没有 raw_close 列就返回 None——legacy 帧的价格口径不确定。"""
    raw = _numeric_series(df, "raw_close")
    if raw is None:
        return None
    return raw.where(raw > 0)


def _ratio(numerator: pd.Series, denominator: pd.Series) -> pd.Series | None:
    """逐值相除：分母 0/非有限 → NaN；整列都没有有效值时返回 None（交给调用方判「未派生」）。"""
    with np.errstate(divide="ignore", invalid="ignore"):
        values = np.where(
            (denominator != 0) & np.isfinite(denominator.to_numpy(dtype="float64")),
            numerator.to_numpy(dtype="float64") / denominator.to_numpy(dtype="float64"),
            np.nan,
        )
    series = pd.Series(values, index=numerator.index, dtype="float64")
    return series if bool(series.notna().any()) else None


def _positive(series: pd.Series) -> pd.Series:
    """只保留严格为正的分母（负净利 / 零权益 → NaN，不填 0）。"""
    return series.where(series > 0)


def _derivation_gap_reason(field: str, missing: Iterable[str]) -> dict[str, str]:
    cols = ", ".join(sorted({str(m) for m in missing})) or "未知列"
    return _bi(
        f"本地派生 {field} 缺少输入列（{cols}）：PIT 面板不供这个口径，行情帧里也没有这些列",
        f"cannot derive {field} locally: missing inputs ({cols}) from the PIT panel / market frame",
    )


def derive_valuation_fields(
    market_df: pd.DataFrame,
    fields: Iterable[str],
) -> tuple[pd.DataFrame, list[str], dict[str, dict[str, str]]]:
    """阶段 A/C 的合并层派生（**只算不取数**）。返回 ``(增列后的帧, 已派生字段, 未派生字段→原因)``。

    取值优先级见模块顶部的口径纪律：``pe``/``pb`` 面板列优先、缺了才用 ``raw_close`` × 股数 /
    绝对额；``ps`` = 面板市值 / PIT 的 ``revenue_ttm``；``dividend_yield`` = PIT ``dps_ttm`` /
    ``raw_close``。负净利 / 零权益 / 零营收 → NaN。已派生出的列与 PIT 已供列一样受口径保护
    （回退源不许顶掉它们）。
    """
    wanted = sorted({str(f).strip().lower() for f in fields if str(f).strip()} & LOCAL_DERIVED_FIELDS)
    out = market_df.copy()
    unresolved: dict[str, dict[str, str]] = {}
    if not wanted:
        return out, [], unresolved

    raw_close = _raw_close_values(out)
    total_share = float_share = None
    derived: list[str] = []

    def _missing(field: str) -> dict[str, str]:
        return _derivation_gap_reason(field, [
            c for c in _MARKET_DERIVATION_INPUTS.get(field, ())
            if _numeric_series(out, c) is None
        ])

    # 1) 总股数先算：它既是一个可请求字段，也是 pe/pb 回退公式的输入（没请求也要有）。
    #    优先面板 total_mv/raw_close（当日真实股数），面板没有才用 PIT 的期末 CAP_STOCK 列。
    total_mv = _numeric_series(out, "total_mv")
    if total_mv is not None and raw_close is not None:
        total_share = _ratio(total_mv, raw_close)
    if total_share is None:
        total_share = _numeric_series(out, "total_share")

    if "total_share" in wanted:
        if total_share is None:
            unresolved["total_share"] = _missing("total_share")
        else:
            out["total_share"] = total_share
            derived.append("total_share")

    if "float_share" in wanted:
        float_mv = _numeric_series(out, "float_mv")
        if float_mv is not None and raw_close is not None:
            float_share = _ratio(float_mv, raw_close)
        if float_share is None:
            float_share = _numeric_series(out, "float_share")
        if float_share is None:
            unresolved["float_share"] = _missing("float_share")
        else:
            out["float_share"] = float_share
            derived.append("float_share")

    # 3) 估值：面板列优先，缺了才用绝对额公式（raw_close × 股数 / 净利或权益；负净利/零权益 → NaN）
    for field, pit_input in (("pe", "net_profit_ttm"), ("pb", "equity")):
        if field not in wanted:
            continue
        values: pd.Series | None = None
        for column in _PANEL_VALUE_COLUMNS[field]:
            values = _numeric_series(out, column)
            if values is not None:
                break
        if values is None and total_share is not None and raw_close is not None:
            absolutes = _numeric_series(out, pit_input)
            if absolutes is not None:
                values = _ratio(raw_close * total_share, _positive(absolutes))
        if values is None:
            unresolved[field] = _missing(field)
        else:
            out[field] = values
            derived.append(field)

    # 4) 股息率：PIT 的 dps_ttm / raw_close
    if "dividend_yield" in wanted:
        dps = _numeric_series(out, "dps_ttm")
        values = _ratio(dps, raw_close) if (dps is not None and raw_close is not None) else None
        if values is None:
            unresolved["dividend_yield"] = _missing("dividend_yield")
        else:
            out["dividend_yield"] = values
            derived.append("dividend_yield")

    # 5) 市销率：面板市值 total_mv / PIT 的 revenue_ttm（阶段 C 新增，不取数）
    #    分母是 TTM 营收：负营收 → NaN；这条口径与 baostock 的 close*total_share/revenue 不同源。
    if "ps" in wanted:
        revenue_ttm = _numeric_series(out, "revenue_ttm")
        values = (_ratio(total_mv, _positive(revenue_ttm))
                  if (total_mv is not None and revenue_ttm is not None) else None)
        if values is None:
            unresolved["ps"] = _missing("ps")
        else:
            out["ps"] = values
            derived.append("ps")

    if derived:
        logger.info(
            "[fundamental] 本地派生（不取数）：%s（raw_close=%s 总股数=%s）",
            derived,
            "有" if raw_close is not None else "无",
            "有" if total_share is not None else "无",
        )
    return out, sorted(derived), unresolved


def _pit_can_supply(field: str) -> bool:
    """这个字段能不能只靠本地 PIT 面板口径取到（只看指标清单，不看窗口覆盖率）。"""
    from . import pit_fundamentals as _pf

    return _pf.resolve_indicator(str(field).strip().lower()).get("indicator") is not None


def _mirror_valuation_columns_available() -> bool:
    """提交前（还没有行情帧）按配置判断：``QUANTGPT_DATA_SOURCE=mirror`` 的行情帧一定带
    ``raw_close`` / ``pe_ttm`` / ``pb`` / ``total_mv`` / ``float_mv``（stockdb 镜像列）。"""
    return (os.environ.get("QUANTGPT_DATA_SOURCE") or "legacy").strip().lower() == "mirror"


def _derivable_locally(field: str, market_df: pd.DataFrame | None) -> bool:
    """能不能只靠「已有列 + 本地 PIT 能供的输入」派生这个字段（不向备用源取数）。"""
    if market_df is None:
        return _mirror_valuation_columns_available()
    if any(c in market_df.columns for c in _PANEL_VALUE_COLUMNS.get(field, ())):
        return True
    if field in market_df.columns:
        return True
    return all(
        (c in market_df.columns) or _pit_can_supply(c)
        for c in _MARKET_DERIVATION_INPUTS.get(field, ())
    )


def _pit_inputs_for_local_field(field: str, market_df: pd.DataFrame | None) -> set[str]:
    """派生这个字段**到底要不要**向 PIT 借指标。

    ``_derivable_locally`` 允许「行情帧有列 或 PIT 能供」两种来源；请求时必须分清：
    面板列或 raw_close+市值列已经能给这一列时，就不必为用不上的绝对额多读一遍面板。
    没有替代组合的（``ps`` 的营收、``dividend_yield`` 的 dps_ttm）照旧借。
    """
    inputs = _PIT_DERIVATION_INPUTS.get(field, ())
    if not inputs:
        return set()
    for substitute in _DERIVATION_SUBSTITUTES.get(field, ()):
        if market_df is None:
            if _mirror_valuation_columns_available() and all(
                c in _MIRROR_GUARANTEED_COLUMNS for c in substitute
            ):
                return set()
        elif all(c in market_df.columns for c in substitute):
            return set()
    return {i for i in inputs if _pit_can_supply(i)}



def plan_fundamental_fields(
    fund_vars: Iterable[str],
    *,
    market_df: pd.DataFrame | None = None,
    source: str | None = None,
    n_codes: int | None = None,
) -> dict[str, Any]:
    """把请求字段分成三组：本地可派生 / 走本地 PIT / 仍需备用源 baostock。

    提交前的预检与 ``enrich_market_data`` 用**同一份判定**，避免「预检说没问题、跑起来仍慢跑」。
    ``market_df=None``（提交前还没有行情帧）时按 ``QUANTGPT_DATA_SOURCE`` 判断镜像列是否可得。
    """
    from typing import Any  # 局部 import：本函数的返回形状是给日志/任务 meta 用的纯数据

    src = source or _fundamentals_source()
    requested = sorted({str(f).strip().lower() for f in fund_vars if str(f).strip()})
    plan: dict[str, Any] = {
        "source": src,
        "fields_local_derived": [],
        "fields_pit": [],
        "fields_baostock": [],
        "pit_inputs": [],
        "field_reasons": {},
        "strict_gap_fields": [],
        "estimated_baostock_seconds": None,
        "estimated_baostock_seconds_per_code": BAOSTOCK_SECONDS_PER_CODE,
    }
    if not requested:
        return plan
    if src == "baostock":
        # 显式对照模式：一切走原链路（不派生、不读 PIT），与改造前逐值一致
        plan["fields_baostock"] = requested
        plan["estimated_baostock_seconds"] = baostock_eta_seconds(n_codes)
        return plan

    local: list[str] = []
    pit: list[str] = []
    slow: list[str] = []
    pit_inputs: set[str] = set()
    for field in requested:
        if field in LOCAL_DERIVED_FIELDS and _derivable_locally(field, market_df):
            local.append(field)
            pit_inputs |= _pit_inputs_for_local_field(field, market_df)
            continue
        if _pit_can_supply(field):
            pit.append(field)
            continue
        slow.append(field)
        plan["field_reasons"][field] = _bi(
            f"本地没有这个口径（PIT 面板不供，行情帧里也不能派生），需要备用源 baostock：{field}",
            f"no local source for {field} (neither the PIT panel nor the market frame can produce it); "
            "the baostock fallback would be required",
        )

    plan["fields_local_derived"] = sorted(local)
    plan["fields_pit"] = sorted(pit)
    plan["fields_baostock"] = sorted(slow)
    plan["pit_inputs"] = sorted(pit_inputs)
    plan["estimated_baostock_seconds"] = baostock_eta_seconds(n_codes)
    if src == "pit":
        # 严格模式：任何只能靠 baostock 的字段都是缺口，绝不进慢跑
        plan["strict_gap_fields"] = sorted(slow)
    return plan


def fundamental_plan_task_meta(plan: Mapping[str, Any]) -> dict[str, Any]:
    """取源计划 → 可进任务 params 的纯数据（JSON 安全，不含 DataFrame/原因长文本）。"""
    return {
        "source": str(plan.get("source") or ""),
        "fields_local_derived": list(plan.get("fields_local_derived") or []),
        "fields_pit": list(plan.get("fields_pit") or []),
        "fields_baostock": list(plan.get("fields_baostock") or []),
        "pit_inputs": list(plan.get("pit_inputs") or []),
        "strict_gap_fields": list(plan.get("strict_gap_fields") or []),
        "estimated_baostock_seconds": plan.get("estimated_baostock_seconds"),
        "estimated_baostock_seconds_per_code": plan.get("estimated_baostock_seconds_per_code"),
    }


def log_fundamental_field_plan(plan: Mapping[str, Any], *, task_id: str | None = None) -> None:
    """把三分组写进日志：以前只有一行 ``Fetching fundamentals: 100/1000``，看不出为什么要慢跑。"""
    prefix = f"[fundamental] 取源预检{(' ' + str(task_id)) if task_id else ''}"
    logger.info(
        "%s: source=%s fields_local_derived=%s fields_pit=%s fields_baostock=%s pit_inputs=%s",
        prefix, plan.get("source"), list(plan.get("fields_local_derived") or []),
        list(plan.get("fields_pit") or []), list(plan.get("fields_baostock") or []),
        list(plan.get("pit_inputs") or []),
    )
    slow = list(plan.get("fields_baostock") or [])
    if slow and str(plan.get("source")) != "pit":
        eta = plan.get("estimated_baostock_seconds")
        eta_text = f"预计约 {eta} 秒" if eta else baostock_eta_text()
        logger.warning(
            "%s: 仍需备用源 baostock 的字段 %s，%s；本地派生 %s 与 PIT 供 %s 不会触发慢链路",
            prefix, slow, eta_text,
            list(plan.get("fields_local_derived") or []), list(plan.get("fields_pit") or []),
        )


def preflight_fundamental_fields(
    expression: str,
    *,
    task_id: str | None = None,
    strict: bool = True,
    n_codes: int | None = None,
) -> dict[str, Any]:
    """提交任务前的取源预检：记录三分组，必要时警告，``QUANTGPT_FUNDAMENTALS_SOURCE=pit`` 有缺口直接抛错。

    抛的是 :class:`FundamentalDataUnavailable`（中英双语、点名字段）——同步路由面它就是 422。
    ``strict=False`` 只记录不拒绝（自然语言 prompt 会被 LLM 改写，不能拿原话判定缺口）。
    """
    from . import pit_fundamentals as _pf

    plan = plan_fundamental_fields(detect_fundamental_vars(str(expression or "")), n_codes=n_codes)
    log_fundamental_field_plan(plan, task_id=task_id)
    gap = list(plan.get("strict_gap_fields") or [])
    if gap and strict:
        message = _pf.unavailable_message(
            gap,
            pit=_bi(
                "QUANTGPT_FUNDAMENTALS_SOURCE=pit 严格模式：只用本地 PIT 面板与本地派生，不联网取数",
                "QUANTGPT_FUNDAMENTALS_SOURCE=pit strict mode: only the local PIT panel and local "
                "derivation are used, no network fetch",
            ),
            field_reasons=plan.get("field_reasons"),
        )
        raise FundamentalDataUnavailable(
            message,
            fields=gap,
            details={
                "kind": "pit_strict_field_gap",
                "field_reasons": dict(plan.get("field_reasons") or {}),
                "fundamentals_plan": fundamental_plan_task_meta(plan),
            },
        )
    return plan


def enrich_market_data(
    market_df: pd.DataFrame,
    fund_vars: set[str],
    stock_codes: list,
    start_date: str,
    end_date: str,
) -> pd.DataFrame:
    """给 market_df 增列基本面字段。取源顺序见 :func:`_fundamentals_source`（默认 auto = 本地 PIT 优先）。

    口径纪律：

    - **T28 阶段 A（先分源，再取数）**：``pe``/``pb``/``total_share``/``float_share``/
      ``dividend_yield`` 由 :func:`derive_valuation_fields` 用行情帧自带的 stockdb 镜像列
      （``pe_ttm``/``pb``/``total_mv``/``float_mv``/``raw_close``）与 PIT 的 ``dps_ttm`` 派生，
      **不取数**：既不进 PIT 请求，也不触发 baostock 慢链路。取源三分组写进日志
      （``fields_local_derived`` / ``fields_pit`` / ``fields_baostock``）。
    - PIT 面板给的是 TTM / 公告时点口径，baostock 给的是报告期口径（roeAvg 等）。混合请求
      （PIT 供 roe、baostock 补 pb）时，PIT 已供字段与本地派生字段不会被 baostock 的值覆盖。
    - 字段取不到不会被吞成「内部错误」：源被拒（PIT 面板未就绪、baostock 被本地守卫冻结）
      一律抛 ``FundamentalDataUnavailable``（中英双语、点名字段与原因）。源已经试过、只是
      这只票本来没有数据，则沿用原语义（不补列，因子值为 NaN）。

    ``QUANTGPT_FUNDAMENTAL_SOURCE=xingyao``（旧开关）保持原「星耀快照缓存优先」行为不变。
    """
    if not fund_vars:
        return market_df

    from . import pit_fundamentals
    from .baostock_guard import BaostockBlocked, BaostockBudgetExceeded

    source = _fundamentals_source()

    if source == "xingyao":
        try:
            from . import fundamentals_xingyao

            xy_result = fundamentals_xingyao.enrich_with_fundamentals_xingyao(market_df, fund_vars)
        except Exception as e:
            logger.warning(f"[fundamental] xingyao 缓存读取失败: {e}")
            xy_result = None
        if xy_result is not None:
            logger.info("[fundamental] QUANTGPT_FUNDAMENTAL_SOURCE=xingyao: 使用星耀基本面缓存增列")
            return xy_result
        logger.warning("[fundamental] 星耀缓存无可用数据，回退 rqdatac/baostock 原链路")

    # T28 阶段 A：先把请求字段分源。本地可派生的（pe/pb/total_share/float_share/dividend_yield）
    # 既不向 PIT 要口径、也不触发 baostock；剩下的才是要向源要数的字段。
    plan = plan_fundamental_fields(
        {str(f).strip().lower() for f in fund_vars if str(f).strip()},
        market_df=market_df, source=source,
    )
    log_fundamental_field_plan(plan)

    remaining: set[str] = set(plan["fields_baostock"])
    pit_block: dict[str, str] | None = None
    field_reasons: dict[str, dict[str, str]] = dict(plan["field_reasons"])
    supplied_pit: list[str] = []
    pit_missing: set[str] = set()

    # ── 1) 本地 PIT：直供字段 + 派生要借的输入（dps_ttm 这类），一次取回
    if source in ("auto", "pit"):
        pit_ask = sorted(set(plan["fields_pit"]) | set(plan["pit_inputs"]))
        if pit_ask:
            try:
                market_df, missing = pit_fundamentals.enrich_market_data_pit(
                    market_df, pit_ask, stock_codes, start_date, end_date
                )
            except pit_fundamentals.FundamentalDataUnavailable as exc:
                status = exc.details.get("pit_status") or {}
                pit_block = _bi(str(status.get("reason") or exc), str(status.get("reason_en") or ""))
                if source == "pit":
                    raise
                logger.info("[fundamental] 本地 PIT 面板不可用（%s）→ 回退 rqdatac/baostock", pit_block["reason"])
                missing = [
                    {"field": field, "reason": pit_block["reason"], "reason_en": pit_block["reason_en"]}
                    for field in pit_ask
                ]
            pit_missing = {str(m["field"]) for m in missing}
            supplied_pit = sorted(set(plan["fields_pit"]) - pit_missing)
            field_reasons.update({
                str(m["field"]): {"reason": str(m["reason"]), "reason_en": str(m.get("reason_en") or "")}
                for m in missing
            })
            remaining |= pit_missing & set(plan["fields_pit"])

    # ── 2) 阶段 A 本地派生（只算不取数）：面板列优先，缺了才用绝对额公式
    market_df, derived_supplied, derive_unresolved = derive_valuation_fields(
        market_df, plan["fields_local_derived"]
    )
    for field, reason in derive_unresolved.items():
        field_reasons.setdefault(field, reason)
    remaining |= set(derive_unresolved)

    if not remaining:
        # 全部字段都由本地派生 / 本地 PIT 供给：绝不进慢链路
        return market_df
    if source == "pit":
        raise pit_fundamentals.FundamentalDataUnavailable(
            pit_fundamentals.unavailable_message(
                remaining,
                pit=pit_block or _bi(
                    "本地 PIT 面板没有这些字段的口径",
                    "the local PIT panel has no counterpart for these fields",
                ),
                field_reasons=field_reasons,
            ),
            fields=remaining,
            details={
                "field_reasons": field_reasons,
                "pit_supplied": supplied_pit,
                "locally_derived": derived_supplied,
                "kind": "pit_field_gap",
            },
        )

    # 回退源不许改口径：PIT 已供列与本地派生列先摘掉（值存在 supply_frame 里），
    # 回退链只补 remaining 的字段，最后由 _keep_pit_caliber 贴回去。
    pit_supplied = sorted(set(supplied_pit) | set(derived_supplied))
    pit_supply: pd.DataFrame | None = None
    legacy_market_df = market_df
    if pit_supplied:
        dropped = [c for c in pit_supplied if c in legacy_market_df.columns]
        if dropped:
            pit_supply = market_df[["stock_code", "trade_date", *dropped]].copy()
            legacy_market_df = legacy_market_df.drop(columns=dropped)

    def _keep_pit_caliber(frame: pd.DataFrame) -> pd.DataFrame:
        """按 (stock_code, trade_date) 把 PIT 已供字段与本地派生字段贴回去：回退源不许改这些列。"""
        if pit_supply is None or not pit_supplied:
            return frame
        base = frame.copy()
        base["trade_date"] = pd.to_datetime(base["trade_date"]).astype("datetime64[ns]")
        supply = pit_supply.copy()
        supply["trade_date"] = pd.to_datetime(supply["trade_date"]).astype("datetime64[ns]")
        supply = supply.drop_duplicates(subset=["stock_code", "trade_date"], keep="last")
        for column in pit_supplied:
            if column in base.columns:
                base = base.drop(columns=[column])
        merged = base.merge(supply, on=["stock_code", "trade_date"], how="left")
        if len(merged) != len(base):
            logger.warning("[fundamental] 口径回填时 (stock_code, trade_date) 不唯一，跳过口径保护")
            return frame
        return merged

    if remaining:
        rq_result = enrich_with_fundamentals_rq(legacy_market_df, remaining, stock_codes, start_date, end_date)
        if rq_result is not None:
            return _keep_pit_caliber(rq_result)

        fetcher = FundamentalDataFetcher()
        non_div_vars = remaining - {"dividend_yield"}
        baostock_block: dict[str, str] | None = None
        if non_div_vars:
            try:
                qdf = fetcher.fetch_fundamentals(stock_codes, start_date, end_date, non_div_vars)
            except (BaostockBlocked, BaostockBudgetExceeded, RuntimeError) as e:
                # 守卫拒绝/预算耗尽/登录失败都是「备用源不可用」，不是内部错误
                baostock_block = _bi(str(e), f"rejected by the local baostock guard: {e}")
                logger.warning("[fundamental] baostock 取数被拒: %s", e)
                qdf = None
            if qdf is not None and len(qdf) > 0:
                legacy_market_df = fetcher.align_to_daily(qdf, legacy_market_df, non_div_vars)
        if "dividend_yield" in remaining:
            try:
                div_df = fetcher.fetch_dividend_data(stock_codes, start_date, end_date)
            except (BaostockBlocked, BaostockBudgetExceeded, RuntimeError) as e:
                baostock_block = _bi(str(e), f"rejected by the local baostock guard: {e}")
                logger.warning("[fundamental] baostock 分红取数被拒: %s", e)
                div_df = None
            if div_df is not None and len(div_df) > 0:
                legacy_market_df = fetcher.align_dividends_to_daily(div_df, legacy_market_df)
        if baostock_block is not None:
            raise pit_fundamentals.FundamentalDataUnavailable(
                pit_fundamentals.unavailable_message(
                    remaining, pit=pit_block, baostock=baostock_block, field_reasons=field_reasons
                ),
                fields=remaining,
                details={
                    "pit": pit_block,
                    "baostock": baostock_block,
                    "field_reasons": field_reasons,
                    "pit_supplied": pit_supplied,
                    "kind": "no_source_available",
                },
            )
    return _keep_pit_caliber(legacy_market_df)
