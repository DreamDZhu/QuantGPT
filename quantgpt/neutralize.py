"""Factor neutralization — QuantGPT
Copyright (c) 2026 Miasyster. Licensed under the MIT License.
https://github.com/Miasyster/QuantGPT

Removes systematic exposures (industry, market-cap) from factor values
before backtesting, so that the factor captures alpha rather than beta/style tilts.
"""

import logging
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Global lock for baostock
_bs_lock = threading.Lock()


def industry_neutralize(
    factor_df: pd.DataFrame,
    industry_col: str = "industry",
) -> pd.Series:
    """Industry-neutralize factor values (cross-sectional within each date).

    Subtracts industry mean from factor values → within-industry relative ranking.

    Args:
        factor_df: DataFrame with columns [trade_date, stock_code, factor_value, industry].
        industry_col: Column name for industry classification.

    Returns:
        Neutralized factor values as Series.
    """
    # 向量化（P3）：整表一次 groupby([date, industry]) 求均值并相减
    fv = factor_df["factor_value"]
    ind = factor_df[industry_col]
    ind_mean = fv.groupby([factor_df["trade_date"], ind], sort=False).transform("mean")
    return fv - ind_mean


def cap_neutralize(
    factor_df: pd.DataFrame,
    cap_col: str = "market_cap",
) -> pd.Series:
    """Market-cap neutralize factor values (cross-sectional regression residual).

    Regresses factor values on log(market_cap) per date, returns residuals.

    Args:
        factor_df: DataFrame with columns [trade_date, stock_code, factor_value, market_cap].
        cap_col: Column name for market capitalization.

    Returns:
        Neutralized factor values as Series (regression residuals).
    """
    # 向量化（P3）：按日分组闭式 OLS 残差（等价逐日 lstsq；<5 有效样本的组返回原值）
    fv = pd.to_numeric(factor_df["factor_value"], errors="coerce")
    cap = pd.to_numeric(factor_df[cap_col], errors="coerce")
    with np.errstate(divide="ignore", invalid="ignore"):
        log_cap = np.log(np.where(cap.to_numpy() > 0, cap.to_numpy(), np.nan))
    log_cap = pd.Series(log_cap, index=factor_df.index)
    valid = ~(fv.isna() | log_cap.isna() | (log_cap == 0))
    res = fv.copy()
    if valid.any():
        dates_valid = factor_df.loc[valid, "trade_date"]
        codes = pd.factorize(dates_valid, sort=False)[0]
        n = np.bincount(codes).astype("float64")
        x = log_cap[valid].to_numpy(dtype="float64")
        y = fv[valid].to_numpy(dtype="float64")
        sx = np.bincount(codes, weights=x)
        sy = np.bincount(codes, weights=y)
        sxx = np.bincount(codes, weights=x * x)
        sxy = np.bincount(codes, weights=x * y)
        with np.errstate(invalid="ignore", divide="ignore"):
            mx = sx / n
            my = sy / n
            sxx_c = sxx - sx * mx
            sxy_c = sxy - sx * my
            beta = np.where(sxx_c > 1e-12, sxy_c / np.where(sxx_c > 1e-12, sxx_c, 1.0), 0.0)
            resid = y - (my[codes] + beta[codes] * (x - mx[codes]))
        resid = np.where(n[codes] < 5, y, resid)
        out = pd.Series(np.nan, index=factor_df.index, dtype=float)
        out[valid] = resid
        res = out
    return res


def _cap_residual(fv: np.ndarray, cap: np.ndarray, index) -> pd.Series:
    """对单日截面做 factor ~ log(cap) 回归，返回残差。"""
    log_cap = np.log(np.where(cap > 0, cap, np.nan))
    valid = ~(np.isnan(fv) | np.isnan(log_cap) | (log_cap == 0))
    if valid.sum() < 5:
        return pd.Series(fv, index=index)
    X = np.column_stack([np.ones(valid.sum()), log_cap[valid]])
    y = fv[valid]
    try:
        beta = np.linalg.lstsq(X, y, rcond=None)[0]
        residuals = np.full(len(fv), np.nan)
        residuals[valid] = y - X @ beta
        return pd.Series(residuals, index=index)
    except Exception:
        return pd.Series(fv, index=index)


def neutralize_factor(
    factor_values: pd.Series,
    market_df: pd.DataFrame,
    industry: bool = False,
    market_cap: bool = False,
) -> pd.Series:
    """Apply neutralization to factor values.

    Args:
        factor_values: Factor values (same index as market_df).
        market_df: Market data DataFrame.
        industry: Whether to apply industry neutralization.
        market_cap: Whether to apply market-cap neutralization.

    Returns:
        Neutralized factor values.
    """
    if not industry and not market_cap:
        return factor_values

    work = market_df[["trade_date", "stock_code"]].copy()
    work["factor_value"] = factor_values.values

    if industry:
        # Get industry data
        ind_data = get_industry_data(market_df["stock_code"].unique().tolist())
        if ind_data is not None and len(ind_data) > 0:
            work = work.merge(ind_data[["stock_code", "industry"]], on="stock_code", how="left")
            work["industry"] = work["industry"].fillna("其他")
            work["factor_value"] = industry_neutralize(work).values
            work = work.drop(columns=["industry"])
        else:
            logger.warning("Industry data not available, skipping industry neutralization")

    if market_cap:
        # FIX(2026-12-05): 原实现用 close * volume —— 那是成交额，不是市值。
        # 口径优先级（QUANTGPT_CAP_SOURCE）：
        #   auto(默认): 行情中的时变流通市值 float_mv → 行业表静态 nmc → 成交额兜底
        #   mirror:     仅时变 float_mv（缺失过半则兜底成交额）
        #   nmc / amount: 旧口径（A/B 对照用）
        import os
        src = os.environ.get("QUANTGPT_CAP_SOURCE", "auto").lower()
        caps = None
        src_used = None
        if src in ("auto", "mirror") and "float_mv" in market_df.columns:
            v = pd.to_numeric(market_df["float_mv"], errors="coerce")
            v = v.where(v > 0)
            if v.notna().mean() >= 0.5:
                caps = pd.Series(v.values, index=work.index)
                src_used = "float_mv(时变)"
        if caps is None and src in ("auto", "nmc"):
            caps = _load_nmc_caps(work["stock_code"])
            src_used = "nmc(静态表)"
        if caps is not None and caps.notna().mean() >= 0.5:
            fill = caps.median()
            work["market_cap"] = caps.fillna(fill).values
            logger.info("market_cap neutralization: %s (coverage %.0f%%)",
                        src_used, 100 * caps.notna().mean())
        else:
            work["market_cap"] = market_df["close"].values * market_df["volume"].values
            logger.warning("market_cap neutralization: FALLBACK to close*volume (=turnover) [src=%s]", src)
        work["factor_value"] = cap_neutralize(work).values
        work = work.drop(columns=["market_cap"])

    return pd.Series(work["factor_value"].values, index=factor_values.index)


def _load_nmc_caps(stock_codes: pd.Series) -> pd.Series | None:
    """从行业表读取流通市值 nmc，按 stock_code 匹配。

    nmc 为快照值（非时变），仅用作规模暴露的横截面控制变量；
    因 cap_neutralize 取 log，单位（元/万元）不影响结果。
    返回与输入等长的 Series（缺失为 NaN），失败返回 None。
    """
    cache_dir = _PROJECT_ROOT / "data" / "industry"
    if not cache_dir.exists():
        return None
    files = sorted(cache_dir.glob("industry_*.parquet"))
    if not files:
        return None
    for path in reversed(files):
        try:
            df = pd.read_parquet(path)
        except Exception:
            continue
        if "nmc" not in df.columns or "stock_code" not in df.columns:
            continue
        codes = df["stock_code"].astype(str).str.replace(".", "", regex=False)
        vals = pd.to_numeric(df["nmc"], errors="coerce")
        vals = vals.where(vals > 0)          # nmc=0 视为缺失（否则 log 后变成极端负值）
        mapping = pd.Series(vals.values, index=codes.values)
        mapping = mapping[~mapping.index.duplicated(keep="last")]
        want = stock_codes.astype(str).str.replace(".", "", regex=False)
        return pd.Series(want.map(mapping).values, index=stock_codes.index)
    return None


def get_industry_data(stock_codes: list) -> pd.DataFrame | None:
    """Industry classification for stocks.

    优先使用 stockdb 申万映射（data/industry/industry_sw.parquet，
    export_industry.py 生成；QUANTGPT_INDUSTRY_SW=sw1|sw2|sw3，默认 sw1），
    不再读取旧供应商的月度缓存或访问 Baostock。
    """
    import os

    cache_dir = _PROJECT_ROOT / "data" / "industry"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # 1) stockdb 申万行业（全市场覆盖，含三级）
    sw_path = cache_dir / "industry_sw.parquet"
    if sw_path.exists():
        try:
            sw = pd.read_parquet(sw_path)
            level = os.environ.get("QUANTGPT_INDUSTRY_SW", "sw1").lower()
            col = level if level in ("sw1", "sw2", "sw3") else "sw1"
            if col in sw.columns and len(sw) > 100:
                sw = sw[["stock_code", col]].rename(columns={col: "industry"}).copy()
                sw["_k"] = sw["stock_code"].astype(str).str.replace(".", "", regex=False)
                raw_map = {str(c).replace(".", ""): str(c) for c in stock_codes}
                sw["stock_code"] = sw["_k"].map(raw_map)
                out = sw.dropna(subset=["stock_code"])[["stock_code", "industry"]].reset_index(drop=True)
                if len(out) > 0:
                    return out
        except Exception as e:
            logger.warning(f"industry_sw 读取失败，回退月度表: {e}")

    logger.warning("stockdb 行业映射不可用；不回退 Baostock。")
    return None


def _get_industry_data_legacy(stock_codes: list) -> pd.DataFrame | None:
    """Archived monthly/vendor path; not used by research."""
    cache_dir = _PROJECT_ROOT / "data" / "industry"
    # 2) 月度缓存
    month_key = time.strftime("%Y-%m")
    cache_path = cache_dir / f"industry_{month_key}.parquet"

    if cache_path.exists():
        try:
            df = pd.read_parquet(cache_path)
            if len(df) > 100:
                return df
        except Exception:
            pass

    # Fetch from baostock
    try:
        import baostock as bs
    except ImportError:
        logger.warning("baostock not installed, cannot fetch industry data")
        return None

    results = []
    with _bs_lock:
        try:
            lg = bs.login()
            if lg.error_code != "0":
                return None

            for code in stock_codes:
                try:
                    rs = bs.query_stock_industry(code=code)
                    while rs.error_code == "0" and rs.next():
                        row = rs.get_row_data()
                        if len(row) >= 4:
                            results.append({
                                "stock_code": row[1],
                                "industry": row[3],  # industry name
                                "industry_code": row[2] if len(row) > 2 else "",
                            })
                        break  # Only need one row per stock
                except Exception:
                    continue
        finally:
            try:
                bs.logout()
            except Exception:
                pass

    if not results:
        return None

    df = pd.DataFrame(results)
    try:
        df.to_parquet(cache_path, index=False)
    except Exception:
        pass

    logger.info(f"Fetched industry data for {len(df)} stocks")
    return df
