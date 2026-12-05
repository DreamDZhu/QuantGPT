"""向量化截面统计（P3 提速核心）

原实现: df.groupby("trade_date").apply(scipy.spearmanr) / apply(pearson) ——
逐日 Python 循环，在置换/分块/子样本试验中被重复调用数十次。

本模块提供与旧实现数值等价的向量化版本:
- daily_spearman_ic: 组内平均秩 + 矩聚合（等价 groupby.apply(spearmanr)）
- daily_pearson_ic:  组内原始值矩聚合（等价 groupby.apply(corr)）
- group_rank:        组内平均秩（等价 groupby().rank("average")）
- ranked_spearman:   已算好秩的情况直接聚合（置换检验复用不变侧的秩）
- forward_return_by_group: 组内 h 日前向收益（等价 rolling 实现）
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from scipy.stats import rankdata

_EPS = 1e-15


def _moments(codes: np.ndarray, f: np.ndarray, r: np.ndarray):
    """按 codes(int, 0..G-1) 聚合: n, cov, var_f, var_r."""
    codes = np.asarray(codes)
    n = np.bincount(codes)
    sf = np.bincount(codes, weights=f)
    sr = np.bincount(codes, weights=r)
    sff = np.bincount(codes, weights=f * f)
    srr = np.bincount(codes, weights=r * r)
    sfr = np.bincount(codes, weights=f * r)
    nf = n.astype("float64")
    with np.errstate(invalid="ignore", divide="ignore"):
        mf = sf / nf
        mr = sr / nf
        cov = sfr / nf - mf * mr
        vf = sff / nf - mf * mf
        vr = srr / nf - mr * mr
    return n, cov, vf, vr


def _assemble(n, cov, vf, vr, index, min_n, ret_const_zero, factor_const_drop=True):
    nn = n.astype("float64")
    with np.errstate(invalid="ignore", divide="ignore"):
        denom = np.sqrt(np.clip(vf, 0, None) * np.clip(vr, 0, None))
        corr = np.where(denom > _EPS, cov / denom, np.nan)
    elig = nn >= min_n
    if factor_const_drop:
        elig = elig & (np.clip(vf, 0, None) > _EPS)
    corr = np.where(elig, corr, np.nan)
    if ret_const_zero:
        corr = np.where(elig & (np.clip(vr, 0, None) <= _EPS), 0.0, corr)
    out = pd.Series(corr, index=index, dtype="float64").dropna()
    return out


def daily_spearman_ic(
    df: pd.DataFrame,
    factor_col: str = "factor_value",
    ret_col: str = "fwd_ret",
    date_col: str = "trade_date",
    min_n: int = 5,
    ret_const_zero: bool = True,
) -> pd.Series:
    """日度 Spearman IC（向量化，数值等价 groupby.apply(spearmanr)）。"""
    if df is None or len(df) == 0:
        return pd.Series(dtype=float)
    sub = df[[date_col, factor_col, ret_col]].dropna()
    if len(sub) == 0:
        return pd.Series(dtype=float)
    fr = sub.groupby(date_col)[factor_col].rank(method="average")
    rr = sub.groupby(date_col)[ret_col].rank(method="average")
    dates, codes = np.unique(sub[date_col].to_numpy(), return_inverse=True)
    n, cov, vf, vr = _moments(codes, fr.to_numpy(dtype="float64"), rr.to_numpy(dtype="float64"))
    out = _assemble(n, cov, vf, vr, dates, min_n, ret_const_zero)
    out.index.name = date_col
    return out.sort_index()


def daily_pearson_ic(
    df: pd.DataFrame,
    factor_col: str = "factor_value",
    ret_col: str = "fwd_ret",
    date_col: str = "trade_date",
    min_n: int = 10,
) -> pd.Series:
    """日度 Pearson IC（向量化，等价 groupby.apply(lambda g: g.a.corr(g.b))）。"""
    if df is None or len(df) == 0:
        return pd.Series(dtype=float)
    sub = df[[date_col, factor_col, ret_col]].dropna()
    if len(sub) == 0:
        return pd.Series(dtype=float)
    dates, codes = np.unique(sub[date_col].to_numpy(), return_inverse=True)
    n, cov, vf, vr = _moments(codes, sub[factor_col].to_numpy(dtype="float64"),
                              sub[ret_col].to_numpy(dtype="float64"))
    out = _assemble(n, cov, vf, vr, dates, min_n, ret_const_zero=False)
    out.index.name = date_col
    return out.sort_index()


def group_rank(values: np.ndarray, codes: np.ndarray, method: str = "average") -> np.ndarray:
    """组内秩（codes 需预先按组连续排列；等价 groupby(codes).rank(method)）。"""
    values = np.asarray(values, dtype="float64")
    codes = np.asarray(codes)
    out = np.full(len(values), np.nan, dtype="float64")
    order = np.argsort(codes, kind="stable")
    cs = codes[order]
    bounds = np.flatnonzero(np.diff(cs)) + 1
    starts = np.concatenate(([0], bounds))
    ends = np.concatenate((bounds, [len(cs)]))
    for s, e in zip(starts, ends):
        idx = order[s:e]
        out[idx] = rankdata(values[idx], method=method)
    return out


def ranked_spearman(codes: np.ndarray, fr: np.ndarray, rr: np.ndarray,
                    dates: np.ndarray, min_n: int = 5,
                    ret_const_zero: bool = True) -> pd.Series:
    """已预计算组内秩的快速 IC 聚合（codes 为 0..G-1）。"""
    n, cov, vf, vr = _moments(np.asarray(codes), np.asarray(fr, dtype="float64"),
                              np.asarray(rr, dtype="float64"))
    return _assemble(n, cov, vf, vr, dates, min_n, ret_const_zero)


def forward_return_by_group(
    df: pd.DataFrame,
    ret_col: str = "daily_ret",
    group_col: str = "stock_code",
    holding_period: int = 5,
    out_col: str = "fwd_ret",
) -> pd.Series:
    """组内 h 日前向收益，等价
    groupby(group)[ret].transform(lambda s: s.shift(-1).rolling(h, min_periods=h).sum().shift(-(h-1)))
    """
    h = int(holding_period)
    r = pd.to_numeric(df[ret_col], errors="coerce")
    g = df[group_col]
    nan_flag = r.isna()
    cs = r.fillna(0.0).groupby(g).cumsum()
    cnt = (~nan_flag).astype("int64").groupby(g).cumsum()
    cs_next = cs.groupby(g).shift(-h)
    cnt_next = cnt.groupby(g).shift(-h)
    total = cs_next - cs
    valid = (cnt_next - cnt) == h
    return total.where(valid).rename(out_col)
