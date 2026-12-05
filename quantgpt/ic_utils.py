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
    """组内秩（向量化；等价 pandas groupby(codes).rank(method='average')）。

    通过 (codes, values) 复合排序 + 等值游程求平均位次实现，避免逐组 scipy.rankdata。
    """
    values = np.asarray(values, dtype="float64")
    codes = np.asarray(codes)
    n = len(values)
    out = np.full(n, np.nan, dtype="float64")
    if n == 0:
        return out
    nan_mask = np.isnan(values)
    order = np.lexsort((values, codes))  # 主键 codes，次键 values
    cs = codes[order]
    vs = values[order]
    starts = np.concatenate(([0], np.flatnonzero(np.diff(cs)) + 1))
    ends = np.concatenate((starts[1:], [n]))
    pos = np.arange(n) - np.repeat(starts, ends - starts)

    same_val = np.zeros(n, dtype=bool)
    if n > 1:
        same_val[1:] = (vs[1:] == vs[:-1]) & (cs[1:] == cs[:-1])
    run_start = np.flatnonzero(~same_val)
    run_len = np.diff(np.append(run_start, n))
    run_avg = pos[run_start] + (run_len - 1) / 2.0  # 0-based 平均位次
    ranked = np.repeat(run_avg + 1.0, run_len)
    out[order] = ranked
    out[nan_mask] = np.nan
    return out


def ranked_spearman(codes: np.ndarray, fr: np.ndarray, rr: np.ndarray,
                    dates: np.ndarray, min_n: int = 5,
                    ret_const_zero: bool = True) -> pd.Series:
    """已预计算组内秩的快速 IC 聚合（codes 为 0..G-1）。"""
    n, cov, vf, vr = _moments(np.asarray(codes), np.asarray(fr, dtype="float64"),
                              np.asarray(rr, dtype="float64"))
    return _assemble(n, cov, vf, vr, dates, min_n, ret_const_zero)


def forward_return_numpy(dr: np.ndarray, groups_sorted: np.ndarray, h: int) -> np.ndarray:
    """组内 h 日前向收益（纯 numpy；groups_sorted 为已按组连续排列的组标签）。

    等价 forward_return_by_group 的 pandas 实现（含 NaN 窗口规则）。
    """
    dr = np.asarray(dr, dtype="float64")
    n = len(dr)
    if n == 0:
        return dr.copy()
    nan = np.isnan(dr)
    c = np.cumsum(np.where(nan, 0.0, dr))
    cnt = np.cumsum((~nan).astype(np.int64))
    gs = np.asarray(groups_sorted)
    starts = np.concatenate(([0], np.flatnonzero(np.diff(gs)) + 1))
    ends = np.concatenate((starts[1:], [n]))
    sizes = ends - starts
    size_rep = np.repeat(sizes, sizes)
    pos = np.arange(n) - np.repeat(starts, sizes)
    tgt_pos = pos + h
    valid = tgt_pos < size_rep
    tgt = np.arange(n) + h
    tgt_c = np.clip(tgt, 0, n - 1)
    total = np.where(valid, c[tgt_c] - c, np.nan)
    cnt_diff = np.where(valid, cnt[tgt_c] - cnt, -10 ** 9)
    return np.where(valid & (cnt_diff == h), total, np.nan)


def spearman_ic_from_arrays(codes: np.ndarray, fv: np.ndarray, rv: np.ndarray,
                            dates: np.ndarray, min_n: int = 5,
                            ret_const_zero: bool = True,
                            fr: np.ndarray | None = None,
                            rr: np.ndarray | None = None) -> pd.Series:
    """从裸数组直接算日度 Spearman IC（codes 可为稀疏/无序标签）。

    fr/rr 可传入已按“组内秩(平均,NaN剔除)”预算好的秩数组以复用（行序须与 fv/rv 一致）。
    """
    codes = np.asarray(codes)
    fv = np.asarray(fv, dtype="float64")
    rv = np.asarray(rv, dtype="float64")
    mask = ~(np.isnan(fv) | np.isnan(rv))
    c = codes[mask]
    if len(c) == 0:
        return pd.Series(dtype=float)
    uc, inv = np.unique(c, return_inverse=True)
    fr_arr = group_rank(fv[mask], inv) if fr is None else np.asarray(fr, dtype="float64")[mask]
    rr_arr = group_rank(rv[mask], inv) if rr is None else np.asarray(rr, dtype="float64")[mask]
    return ranked_spearman(inv, fr_arr, rr_arr, np.asarray(dates)[uc], min_n=min_n,
                           ret_const_zero=ret_const_zero)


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
