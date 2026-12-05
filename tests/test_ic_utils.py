"""ic_utils 向量化 IC 与旧 groupby.apply(spearmanr) 的数值等价单测。"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from scipy import stats as sp_stats

from quantgpt.ic_utils import daily_spearman_ic


def _old_ic(df, factor_col="factor_value", ret_col="fwd_ret", date_col="trade_date", min_n=5):
    valid = df[[date_col, factor_col, ret_col]].dropna()
    if valid.empty:
        return pd.Series(dtype=float)

    def _sp(g):
        if len(g) < min_n or g[factor_col].nunique() < 2:
            return np.nan
        corr, _ = sp_stats.spearmanr(g[factor_col], g[ret_col])
        return corr if not np.isnan(corr) else 0.0

    return valid.groupby(date_col, group_keys=False).apply(_sp).dropna()


def _panel(n_dates=60, n_stocks=120, seed=7):
    rng = np.random.RandomState(seed)
    dates = pd.bdate_range("2024-01-01", periods=n_dates)
    rows = []
    for d in dates:
        codes = [f"s{i:05d}" for i in range(n_stocks)]
        f = rng.normal(size=n_stocks)
        r = 0.15 * f + rng.normal(size=n_stocks)
        rows.append(pd.DataFrame({"trade_date": d, "stock_code": codes, "factor_value": f, "fwd_ret": r}))
    return pd.concat(rows, ignore_index=True)


def test_matches_scipy_reference():
    df = _panel()
    old = _old_ic(df)
    new = daily_spearman_ic(df)
    pd.testing.assert_index_equal(old.index, new.index)
    np.testing.assert_allclose(old.to_numpy(), new.to_numpy(), atol=1e-10)


def test_ties_and_nans_and_constants():
    df = _panel(seed=11)
    rng = np.random.RandomState(3)
    # 引入 ties
    df.loc[rng.choice(df.index, 500, replace=False), "factor_value"] = 1.0
    # NaN
    df.loc[rng.choice(df.index, 300, replace=False), "fwd_ret"] = np.nan
    df.loc[rng.choice(df.index, 200, replace=False), "factor_value"] = np.nan
    # 某日因子全常数、某日收益全常数、某日仅 3 只股票（<min_n）
    dates = sorted(df["trade_date"].unique())
    df.loc[df["trade_date"] == dates[5], "factor_value"] = 2.0
    df.loc[df["trade_date"] == dates[6], "fwd_ret"] = 0.0
    small = df["trade_date"] == dates[7]
    drop_idx = df[small].index[3:]
    df = df.drop(index=drop_idx)
    old = _old_ic(df)
    new = daily_spearman_ic(df)
    assert dates[5] not in new.index          # 因子常数 → 丢弃
    assert dates[6] in new.index and new.loc[dates[6]] == 0.0  # 收益常数 → 0
    assert dates[7] not in new.index          # 样本不足 → 丢弃
    pd.testing.assert_index_equal(old.index, new.index)
    np.testing.assert_allclose(old.to_numpy(), new.to_numpy(), atol=1e-10)


def test_empty_and_small_inputs():
    assert daily_spearman_ic(pd.DataFrame(columns=["trade_date", "factor_value", "fwd_ret"])).empty
    one = pd.DataFrame({"trade_date": ["2024-01-01"], "factor_value": [1.0], "fwd_ret": [0.1]})
    assert daily_spearman_ic(one).empty


def test_speed_better_than_apply():
    import time
    df = _panel(n_dates=100, n_stocks=150)
    t = time.time(); old = _old_ic(df); t_old = time.time() - t
    t = time.time(); new = daily_spearman_ic(df); t_new = time.time() - t
    assert t_new < max(t_old / 5, 0.05), f"向量化未达 5x 提速: old={t_old:.3f}s new={t_new:.3f}s"
    np.testing.assert_allclose(old.to_numpy(), new.to_numpy(), atol=1e-10)


def test_group_rank_matches_pandas():
    from quantgpt.ic_utils import group_rank
    rng = np.random.RandomState(21)
    codes = rng.randint(0, 12, size=2000)
    vals = rng.normal(size=2000)
    vals[rng.choice(len(vals), 100, replace=False)] = 1.5  # ties
    vals[rng.choice(len(vals), 50, replace=False)] = np.nan
    expect = pd.Series(vals).groupby(codes).rank(method="average").to_numpy()
    got = group_rank(vals, codes)
    np.testing.assert_allclose(got, expect, atol=1e-9, equal_nan=True)


def _old_fwd(df, h):
    d = df.sort_values(["stock_code", "trade_date"])
    return d.groupby("stock_code")["daily_ret"].transform(
        lambda s: s.shift(-1).rolling(h, min_periods=h).sum().shift(-(h - 1)))


def test_forward_return_equivalence():
    from quantgpt.ic_utils import forward_return_by_group
    df = _panel(n_dates=80, n_stocks=60, seed=5)
    rng = np.random.RandomState(9)
    df["daily_ret"] = rng.normal(0, 0.02, len(df))
    # 制造 NaN 与缺日（某股票缺几天 → 窗口不足）
    df.loc[rng.choice(df.index, 100, replace=False), "daily_ret"] = np.nan
    drop_stock = df["stock_code"] == "s00003"
    df = df.drop(index=df[drop_stock].index[10:15])
    for h in (1, 5, 20):
        old = _old_fwd(df, h)
        new = forward_return_by_group(df.sort_values(["stock_code", "trade_date"]), "daily_ret", "stock_code", h)
        np.testing.assert_allclose(old.to_numpy(), new.to_numpy(), atol=1e-12, equal_nan=True)


def test_pearson_equivalence_with_backtest_semantics():
    from quantgpt.ic_utils import daily_pearson_ic
    df = _panel(n_dates=50, n_stocks=40, seed=13)

    def _old_p(dfi, min_n=10):
        valid = dfi[["trade_date", "factor_value", "fwd_ret"]].dropna()

        def _p(g):
            if len(g) < min_n:
                return np.nan
            fv, fr = g["factor_value"], g["fwd_ret"]
            if fv.nunique() < 2 or fr.nunique() < 2:
                return np.nan
            return fv.corr(fr)

        return valid.groupby("trade_date", group_keys=False).apply(_p).dropna()

    old = _old_p(df)
    new = daily_pearson_ic(df, min_n=10)
    pd.testing.assert_index_equal(old.index, new.index)
    np.testing.assert_allclose(old.to_numpy(), new.to_numpy(), atol=1e-10)
