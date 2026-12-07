"""Factor group backtest engine (long-only, A-share) — QuantGPT
Copyright (c) 2026 Miasyster. Licensed under the MIT License.
https://github.com/Miasyster/QuantGPT

Splits stocks into quantile groups by factor value on rebalance dates,
holds each group for holding_period days, and compounds equal-weight
portfolio returns within the holding window. The strategy return is the
top group's daily portfolio return.
"""

import logging
import threading

import numpy as np
import pandas as pd
from scipy import stats as sp_stats

from .expression_parser import parse_expression
from .wq_simulate import wq_simulate

logger = logging.getLogger(__name__)

_api_context = threading.local()


def _require_api_context():
    if not getattr(_api_context, "active", False):
        raise RuntimeError(
            "run_factor_backtest must be called through the API task system. "
            "Direct calls are forbidden. Submit via /api/v1/auto_backtest."
        )


def enable_api_context():
    _api_context.active = True


def disable_api_context():
    _api_context.active = False


from contextlib import contextmanager


@contextmanager
def api_context():
    enable_api_context()
    try:
        yield
    finally:
        disable_api_context()


def run_factor_backtest(
    market_df: pd.DataFrame,
    expression: str | None = None,
    n_groups: int = 5,
    holding_period: int = 5,
    cost_rate: float = 0.003,
    neutralize_industry: bool = True,
    neutralize_cap: bool = True,
    precomputed_factor: pd.Series | None = None,
    trading_days_per_year: int = 252,
    rebalance_anchor: str | None = None,
    benchmark_returns: pd.Series | None = None,
) -> dict:
    """Run quantile group backtest on a factor expression (long-only).

    IMPORTANT: Must be called through API task system. Direct calls raise RuntimeError.

    Strategy: on each rebalance date (every holding_period trading days),
    rank all stocks by factor value, split into n_groups quantile groups,
    hold each group until next rebalance. Report daily returns for each group.

    The "strategy" return series is the top group (highest factor values).

    Args:
        market_df: DataFrame with columns trade_date, stock_code, open, high,
                   low, close, volume, amount, pct_change.
        expression: Factor expression string. Can be None if precomputed_factor is provided.
        n_groups: Number of quantile groups.
        holding_period: Days between rebalances.
        cost_rate: Single rebalance cost rate (default 0.3% = commission + stamp tax + slippage).
        precomputed_factor: Pre-computed factor values (Series indexed like market_df).
                           If provided, expression is ignored.
        benchmark_returns: 可选基准日收益；给了就把它的**净值**附到结果里
                           （新键 benchmark_nav），供 report.compute_report_metrics 算超额回撤/IR。

    Returns:
        Dict with keys: strategy_returns (daily Series), group_returns,
        top_group_sharpe, monotonicity_score, spread, cost_adjusted, etc.

        T23(P3) 新增键（既有键一个不改、数值不变）：
        - ``ls_series``: 多空组合（Top 组 − Bottom 组）日收益，与旧键 ``ls_returns`` 同一序列，
          只是换成明确的名字 —— 三档回撤里的「多空回撤」用它算。
        - ``benchmark_nav``: 基准净值（由传入的 benchmark_returns 复利而来）；没传基准就是 None。
          这两个键只在内存里传给报告层，不落数据库。
    """
    _require_api_context()

    # 1. Compute factor values
    market_df = market_df.copy()
    market_df["trade_date"] = pd.to_datetime(market_df["trade_date"])
    market_df = market_df.sort_values(["stock_code", "trade_date"])

    if precomputed_factor is not None:
        market_df["factor_value"] = precomputed_factor.reindex(market_df.index) if hasattr(precomputed_factor, 'reindex') else precomputed_factor
    elif expression is not None:
        from .rust_bridge import RUST_ENABLED, eval_factor_expression
        if RUST_ENABLED:
            market_df["factor_value"] = eval_factor_expression(market_df, expression)
        else:
            factor_func = parse_expression(expression)
            market_df["factor_value"] = _safe_apply_factor(market_df, factor_func)
    else:
        raise ValueError("必须提供 expression 或 precomputed_factor")

    # Save raw factor values for IC computation (before neutralization).
    # IC should be computed on raw values (industry standard), while group
    # formation uses neutralized values to control sector/cap risk.
    raw_factor_for_ic = market_df["factor_value"].copy()

    # 1b. Neutralize factor values (optional)
    if neutralize_industry or neutralize_cap:
        from .neutralize import neutralize_factor
        market_df["factor_value"] = neutralize_factor(
            market_df["factor_value"],
            market_df,
            industry=neutralize_industry,
            market_cap=neutralize_cap,
        )

    # 3. Compute daily returns from close prices (T-1 close → T close)
    market_df["daily_ret"] = market_df.groupby("stock_code")["close"].pct_change()

    # 4. Identify rebalance dates
    all_dates = sorted(market_df["trade_date"].unique())
    if rebalance_anchor and holding_period > 1:
        anchor_ts = pd.Timestamp(rebalance_anchor)
        first_date = all_dates[0]
        if anchor_ts <= first_date:
            bdays_gap = len(pd.bdate_range(anchor_ts, first_date, inclusive="left"))
            offset = bdays_gap % holding_period
        else:
            offset = 0
        rebalance_dates = all_dates[offset::holding_period]
    else:
        rebalance_dates = all_dates[::holding_period]

    # 5. On each rebalance date, assign groups based on factor value
    #    Build a mapping: (trade_date, stock_code) -> group
    work = market_df[["trade_date", "stock_code", "factor_value", "daily_ret", "close"]].dropna(
        subset=["factor_value"]
    ).copy()

    # Rolling universe guard: rows with in_universe=False are fetched only to
    # provide factor history; they must not enter groups/IC/returns on that date.
    if "in_universe" in market_df.columns:
        active = market_df["in_universe"].fillna(False).astype(bool)
        work = work[active.reindex(work.index).fillna(False)]

    # Determine grouping strategy: rank-based by default (aligned with WQ BRAIN)
    effective_groups = n_groups
    use_value_grouping = False
    distinct_counts = work.groupby("trade_date")["factor_value"].nunique()
    median_distinct = int(distinct_counts.median()) if len(distinct_counts) > 0 else 0

    if median_distinct < n_groups and median_distinct >= 2:
        effective_groups = median_distinct
        use_value_grouping = True
        logger.warning(
            f"Factor has only ~{median_distinct} distinct values per date, "
            f"reducing groups from {n_groups} to {effective_groups}, using value-based grouping"
        )

    def _assign_group(vals: pd.Series) -> pd.Series:
        if use_value_grouping:
            sorted_uniques = sorted(vals.dropna().unique())
            if len(sorted_uniques) < 2:
                return pd.Series(np.nan, index=vals.index)
            mapping = {v: i for i, v in enumerate(sorted_uniques)}
            return vals.map(mapping)
        try:
            ranks = vals.rank(method="first")
            return pd.cut(ranks, bins=effective_groups, labels=False)
        except ValueError:
            return pd.Series(np.nan, index=vals.index)

    # Assign groups only on rebalance dates, then forward-fill to holding period
    rebal_data = work[work["trade_date"].isin(rebalance_dates)].copy()
    rebal_data["_group"] = rebal_data.groupby("trade_date")["factor_value"].transform(_assign_group)
    rebal_data = rebal_data.dropna(subset=["_group"])
    rebal_data["_group"] = rebal_data["_group"].astype(int)

    # Build stock->group assignment that persists from rebalance to next rebalance
    # Vectorized: build a lookup DataFrame indexed by (trade_date, stock_code)
    group_lookup = rebal_data.set_index(["trade_date", "stock_code"])["_group"]

    rebalance_dates_set = sorted(set(rebal_data["trade_date"].unique()))
    if len(rebalance_dates_set) < 2:
        raise ValueError("Not enough rebalance dates for backtest")

    # Build efficient lookup: for each date, find the most recent rebalance date
    # Use side="left" so that on the rebalance date T itself, the lookup returns
    # the *previous* rebalance date. This ensures the new grouping only takes
    # effect from T+1 onward, avoiding look-ahead bias (factor computed at T close
    # → position entered at T+1 open → T+1 return is the first attributed).
    rebal_arr = np.array(rebalance_dates_set, dtype="datetime64[ns]")

    # Vectorized searchsorted instead of per-row apply
    trade_dates = work["trade_date"].values.astype("datetime64[ns]")
    indices = np.searchsorted(rebal_arr, trade_dates, side="left") - 1
    valid_mask = indices >= 0
    work = work[valid_mask].copy()
    work["_rebal_date"] = rebal_arr[indices[valid_mask]]
    work = work.dropna(subset=["daily_ret"])

    # Vectorized merge instead of per-row dict lookup
    work = work.merge(
        group_lookup.rename("_group"),
        left_on=["_rebal_date", "stock_code"],
        right_index=True,
        how="left",
    )
    work = work.dropna(subset=["_group"])
    work["_group"] = work["_group"].astype(int)

    if work["_group"].nunique() < 2:
        raise ValueError("Could not form enough quantile groups")

    # 6. Daily buy-and-hold equal-weight group returns.
    # Each rebalance cohort is equal-weighted at the rebalance close; weights drift
    # inside the holding window; no free daily rebalancing. Missing/suspended
    # returns are treated as 0 and stay in the denominator.
    daily_group_ret = _calc_buy_and_hold_group_returns(
        work, group_lookup, rebalance_dates_set, all_dates
    )
    if daily_group_ret.empty:
        raise ValueError("Could not compute holding-period group returns")

    actual_groups = sorted(daily_group_ret.columns)

    # 6a. Transaction cost deduction
    # 记录**毛收益**，成本单独成表：多空组合的空头腿成本必须从多空收益里扣除，
    # 不能先减到 bottom 组再 `top - bottom`（那会把空头成本加回去）。
    gross_daily_group_ret = daily_group_ret.copy()
    cost_series = pd.DataFrame(
        0.0, index=daily_group_ret.index, columns=daily_group_ret.columns
    )
    cost_adjusted = False
    total_cost_drag = 0.0
    if cost_rate > 0:
        per_group_turnover = _calc_per_group_turnover(work, rebalance_dates_set, len(actual_groups))
        # For each group, on the first trading day after each rebalance, deduct turnover * cost_rate
        for g in actual_groups:
            if g not in per_group_turnover or per_group_turnover[g].empty:
                continue
            for rebal_date, turnover_val in per_group_turnover[g].items():
                if turnover_val <= 0:
                    continue
                cost = turnover_val * cost_rate
                # Find the first trading day AFTER rebal_date in daily_group_ret
                future_dates = daily_group_ret.index[daily_group_ret.index > rebal_date]
                if len(future_dates) > 0:
                    first_day = future_dates[0]
                    cost_series.loc[first_day, g] += cost
                    total_cost_drag += cost
        daily_group_ret = gross_daily_group_ret - cost_series
        cost_adjusted = True

    top_g = actual_groups[-1]
    bot_g = actual_groups[0]

    # FIXED(2026-12-05): 原实现用"全样本"分组收益均值决定因子方向（前视偏差），
    # 导致 X 与 -X 得到完全相同的 fitness/Sharpe。现固定方向：高因子值 = 多头。
    # 需要反向验证时，请在表达式中显式取负（如 -1 * ...）。
    flipped = False

    # 7. Strategy = best-performing group (long-only, A-share)
    strategy_series = daily_group_ret[top_g].copy()
    strategy_series.name = "strategy"
    strategy_series.index = pd.to_datetime(strategy_series.index)

    # Also compute long-short for metrics (informational only)
    # 多头腿用净收益；空头腿的成本是**额外扣除**，不是从 bottom 的净收益里再减一次。
    ls_series = (
        daily_group_ret[top_g]
        - gross_daily_group_ret[bot_g]
        - cost_series[bot_g]
    )

    # 8. Metrics
    annualize = np.sqrt(trading_days_per_year)
    strat_mean, strat_std = strategy_series.mean(), strategy_series.std()
    top_sharpe = float((strat_mean / strat_std * annualize) if strat_std > 0 else 0.0)

    ls_mean, ls_std = ls_series.mean(), ls_series.std()
    ls_sharpe = float((ls_mean / ls_std * annualize) if ls_std > 0 else 0.0)
    ls_annual = float((1 + ls_mean) ** trading_days_per_year - 1)

    group_means = [float(daily_group_ret[g].mean()) for g in actual_groups]
    mono = _calc_monotonicity(group_means)

    # If flipped, reverse group_means for spread calculation so spread is always positive
    spread = float(group_means[-1] - group_means[0])
    if flipped:
        spread = -spread

    # 9. IC / Rank IC / IR / IC win rate
    # Use raw (pre-neutralization) factor values for IC — industry standard.
    # Neutralization is for portfolio construction only, not IC measurement.
    # Primary IC metric is Rank IC (Spearman) — more robust to outliers,
    # consistent with industry convention (Barra, etc.).
    work_ic = work.copy()
    work_ic["factor_value"] = raw_factor_for_ic.reindex(work_ic.index)
    pearson_ic_series, rank_ic_series = _calc_ic_series(work_ic, holding_period)
    # Main IC metrics use Rank IC (Spearman)
    ic_mean = float(rank_ic_series.mean()) if len(rank_ic_series) > 0 else 0.0
    ic_std = float(rank_ic_series.std()) if len(rank_ic_series) > 0 else 0.0
    ic_ir = float(ic_mean / ic_std) if ic_std > 0 else 0.0
    ic_win_rate = float((rank_ic_series > 0).sum() / len(rank_ic_series)) if len(rank_ic_series) > 0 else 0.0
    rank_ic_mean = ic_mean  # same as ic_mean now (both Spearman)

    # 10. Turnover rate (daily, WQ BRAIN-aligned)
    turnover = _calc_turnover(work, top_g, rebalance_dates_set, holding_period)

    group_ret_summary = {}
    for g in actual_groups:
        s = daily_group_ret[g]
        std = s.std()
        group_ret_summary[int(g)] = {
            "group": f"G{int(g)+1}",
            "mean_return": float(s.mean()),
            "annual_return": float((1 + s.mean()) ** trading_days_per_year - 1),
            "sharpe": float((s.mean() / std * annualize) if std > 0 else 0.0),
            "max_drawdown": float(_calc_max_drawdown(s)),
        }

    # 11. Stock factor data — extract latest rebalance factor values + period returns
    stock_factor_data = None
    if len(rebalance_dates_set) > 0:
        last_rebal = rebalance_dates_set[-1]
        last_rebal_data = rebal_data[rebal_data["trade_date"] == last_rebal].copy()
        if not last_rebal_data.empty:
            # Percentile rank: high rank = stronger signal (direction-aware)
            last_rebal_data["factor_rank"] = last_rebal_data["factor_value"].rank(
                ascending=(not flipped), pct=True
            )
            # Per-stock cumulative return over the backtest period (vectorized)
            period_ret_by_stock = (
                work.groupby("stock_code")["daily_ret"]
                .agg(lambda s: float((1 + s).prod() - 1))
            )
            stocks_list = []
            for _, row in last_rebal_data.sort_values("factor_rank", ascending=False).iterrows():
                g_idx = int(row["_group"])
                sc = row["stock_code"]
                stocks_list.append({
                    "stock_code": sc,
                    "factor_value": round(float(row["factor_value"]), 6),
                    "factor_rank": round(float(row["factor_rank"]), 4),
                    "group": g_idx,
                    "group_label": f"G{g_idx + 1}",
                    "period_return": round(float(period_ret_by_stock.get(sc, 0.0)), 6),
                })
            stock_factor_data = {
                "rebalance_date": str(last_rebal.date()) if hasattr(last_rebal, 'date') else str(last_rebal)[:10],
                "flipped": flipped,
                "total_stock_count": len(last_rebal_data),
                "stocks": stocks_list,
            }

    # 12. WorldQuant Fitness (approx, based on group backtest metrics)
    wq_fitness = 0.0
    if ls_sharpe != 0 and turnover > 0:
        effective_turnover = max(turnover, 0.125)
        wq_fitness = float(ls_sharpe * np.sqrt(abs(ls_annual) / effective_turnover))

    # 13. WQ BRAIN dollar-neutral simulation (continuous weights, WQ-aligned metrics)
    wq_work = work[["trade_date", "stock_code", "factor_value", "daily_ret"]].copy()
    if flipped:
        wq_work["factor_value"] = -wq_work["factor_value"]
    wq_brain = wq_simulate(wq_work, rebalance_dates_set, trading_days_per_year)

    # T23(P3)：基准净值附到返回对象（只给报告层用，不落库）。report.py 拉 matplotlib/quantstats，
    # 所以延迟 import，别让回测内核为它付导入成本。
    benchmark_nav = None
    if benchmark_returns is not None:
        from .report import nav_from_returns

        benchmark_nav = nav_from_returns(pd.Series(benchmark_returns, dtype="float64"))

    return {
        "strategy_returns": strategy_series,
        "ls_returns": ls_series,  # kept for backward compat
        # T23(P3) 新增键（旧键与数值一个不改）
        "ls_series": ls_series,
        "benchmark_nav": benchmark_nav,
        "group_returns": group_ret_summary,
        "long_short_sharpe": ls_sharpe,
        "long_short_annual": ls_annual,
        "top_group_sharpe": top_sharpe,
        "monotonicity_score": float(mono),
        "spread": spread,
        "flipped": flipped,
        "ic_mean": ic_mean,
        "rank_ic_mean": rank_ic_mean,
        "ic_ir": ic_ir,
        "ic_win_rate": ic_win_rate,
        "turnover": turnover,
        "wq_fitness": round(wq_fitness, 4),
        "wq_brain": wq_brain,
        "cost_adjusted": cost_adjusted,
        "cost_rate": cost_rate,
        "total_cost_drag": round(total_cost_drag, 6),
        "_factor_df": work[["trade_date", "stock_code", "factor_value", "daily_ret"]].copy(),
        "_stock_factor_data": stock_factor_data,
    }


def _safe_apply_factor(df: pd.DataFrame, factor_func) -> pd.Series:
    """Apply factor function to a DataFrame, returning NaN on error."""
    try:
        result = factor_func(df)
        if isinstance(result, pd.Series):
            result.index = df.index
        return result
    except Exception as e:
        logger.warning(f"Factor computation failed: {e}")
        return pd.Series(np.nan, index=df.index)


def _calc_buy_and_hold_group_returns(
    work: pd.DataFrame,
    group_lookup: pd.Series,
    rebalance_dates_set: list,
    all_dates: list,
) -> pd.DataFrame:
    """按调仓日建仓、持有期内权重漂移的等权组合日收益。

    旧实现用 ``daily_ret.mean()``，隐含“每天免费再平衡回等权”。这里改为：
    - 每个调仓 cohort 在调仓日收盘按等权建仓；
    - 持有窗口内权重随个股收益漂移，**不再每日重置**；
    - 下一调仓日收盘换仓；调仓日当天仍属于上一 cohort（与旧分组时序一致）。

    缺失/停牌收益按 0 处理（保留权重），避免把不可交易股票从分母里静默删掉。
    """
    if work.empty or len(group_lookup) == 0 or not rebalance_dates_set:
        return pd.DataFrame()

    returns_matrix = work.pivot(
        index="trade_date", columns="stock_code", values="daily_ret"
    )
    groups = sorted(pd.unique(group_lookup.to_numpy()))
    out = pd.DataFrame(index=pd.Index(all_dates), columns=groups, dtype=float)
    date_pos = {pd.Timestamp(d): i for i, d in enumerate(all_dates)}
    rebal_list = [pd.Timestamp(d) for d in rebalance_dates_set]

    for i, rebal_date in enumerate(rebal_list):
        start_pos = date_pos.get(rebal_date)
        if start_pos is None:
            continue
        next_date = rebal_list[i + 1] if i + 1 < len(rebal_list) else None
        end_pos = date_pos.get(next_date) if next_date is not None else len(all_dates) - 1
        if end_pos is None or end_pos <= start_pos:
            continue
        hold_dates = all_dates[start_pos + 1:end_pos + 1]
        if not hold_dates:
            continue
        try:
            row_groups = group_lookup.loc[rebal_date]
        except KeyError:
            continue

        for g in groups:
            stocks = row_groups.index[row_groups.to_numpy() == g].tolist()
            if not stocks:
                continue
            sub = returns_matrix.reindex(index=hold_dates, columns=stocks)
            if sub.empty:
                continue
            values = sub.to_numpy(dtype=float, na_value=0.0)
            weights = np.full(len(stocks), 1.0 / len(stocks), dtype=float)
            daily = []
            for row in values:
                row = np.nan_to_num(row, nan=0.0, posinf=0.0, neginf=0.0)
                port_ret = float(np.dot(weights, row))
                daily.append(port_ret)
                denom = 1.0 + port_ret
                if denom <= 1e-12:
                    # 组合价值归零；剩余日期保持 0，不再制造虚假收益。
                    daily.extend([0.0] * (len(values) - len(daily)))
                    break
                weights = weights * (1.0 + row) / denom
            out.loc[hold_dates[:len(daily)], g] = daily

    # 只保留至少有一个 cohort 覆盖的交易日；首日建仓前不进入收益序列。
    return out.dropna(how="all")


def _calc_max_drawdown(returns: pd.Series) -> float:
    """Calculate max drawdown from a return series."""
    cumulative = (1 + returns).cumprod()
    peak = cumulative.cummax()
    drawdown = (cumulative - peak) / peak
    return float(drawdown.min()) if len(drawdown) > 0 else 0.0


def _calc_ic_series(
    work: pd.DataFrame, holding_period: int
) -> tuple:
    """Calculate per-period IC and Rank IC series.

    IC = Pearson correlation between factor value and forward N-day return
    Rank IC = Spearman rank correlation (more robust to outliers)

    Returns (ic_series, rank_ic_series) as pd.Series indexed by date.
    """
    work = work.copy()
    work = work.sort_values(["stock_code", "trade_date"]).reset_index(drop=True)

    # Calendar-based forward returns: map each trading date to T+N by calendar,
    # so all stocks use the same time window regardless of suspensions.
    all_dates = sorted(work["trade_date"].unique())
    date_fwd_map = {all_dates[i]: all_dates[i + holding_period]
                    for i in range(len(all_dates) - holding_period)}

    work["_fwd_date"] = work["trade_date"].map(date_fwd_map)
    future_close = work[["trade_date", "stock_code", "close"]].rename(
        columns={"trade_date": "_fwd_date", "close": "_fwd_close"})
    work = work.merge(future_close, on=["_fwd_date", "stock_code"], how="left")
    work["fwd_ret"] = np.where(
        work["close"] > 0, work["_fwd_close"] / work["close"] - 1, np.nan)
    work.drop(columns=["_fwd_date", "_fwd_close"], inplace=True)

    valid = work.dropna(subset=["factor_value", "fwd_ret"])
    if valid.empty:
        return pd.Series(dtype=float), pd.Series(dtype=float)

    # 向量化（P3）：与原 groupby.apply(_pearson/_spearman) 数值等价（min_n=10，常数收益丢弃）
    from .ic_utils import daily_pearson_ic, daily_spearman_ic
    ic_series = daily_pearson_ic(valid, "factor_value", "fwd_ret", min_n=10)
    rank_ic_series = daily_spearman_ic(valid, "factor_value", "fwd_ret", min_n=10,
                                       ret_const_zero=False)
    return ic_series, rank_ic_series


def _calc_turnover(
    work: pd.DataFrame, top_group: int, rebalance_dates: list,
    holding_period: int = 1,
) -> float:
    """Calculate average daily turnover for the top group (WQ BRAIN-aligned).

    Per-rebalance turnover = (entering + exiting) / avg_portfolio_size.
    Daily turnover = per_rebalance / holding_period.
    """
    if len(rebalance_dates) < 2:
        return 0.0

    top_holdings = {}
    for d in rebalance_dates:
        day_data = work[(work["_rebal_date"] == d) & (work["_group"] == top_group)]
        top_holdings[d] = set(day_data["stock_code"].unique())

    turnovers = []
    sorted_dates = sorted(top_holdings.keys())
    for i in range(1, len(sorted_dates)):
        prev = top_holdings[sorted_dates[i - 1]]
        curr = top_holdings[sorted_dates[i]]
        avg_size = (len(prev) + len(curr)) / 2
        if avg_size == 0:
            continue
        entering = len(curr - prev)
        exiting = len(prev - curr)
        turnovers.append((entering + exiting) / avg_size)

    per_rebal = float(np.mean(turnovers)) if turnovers else 0.0
    return per_rebal / holding_period


def _calc_monotonicity(group_means: list[float]) -> float:
    """Spearman rank correlation between group index and mean return."""
    if len(group_means) < 3:
        return 0.0
    ranks = list(range(len(group_means)))
    corr, _ = sp_stats.spearmanr(ranks, group_means)
    return abs(corr) if not np.isnan(corr) else 0.0


def _calc_per_group_turnover(
    work: pd.DataFrame,
    rebalance_dates: list,
    n_groups: int,
) -> dict[int, pd.Series]:
    """Calculate turnover per group on each rebalance date.

    Returns:
        Dict mapping group_id -> Series indexed by rebalance_date with turnover values.
    """
    # Build holdings per (rebal_date, group)（一次分组，避免对每个日期做全表布尔扫描）
    holdings: dict[tuple, set] = {}
    for (d, g), gdf in work.groupby(["_rebal_date", "_group"], sort=False):
        holdings[(d, int(g))] = set(gdf["stock_code"].unique())

    sorted_dates = sorted(set(d for d, _ in holdings))
    result = {}
    for g in range(n_groups):
        turnovers = {}
        for i in range(1, len(sorted_dates)):
            prev = holdings.get((sorted_dates[i - 1], g), set())
            curr = holdings.get((sorted_dates[i], g), set())
            if len(prev) == 0 and len(curr) == 0:
                turnovers[sorted_dates[i]] = 0.0
                continue
            union = prev | curr
            changed = len(prev.symmetric_difference(curr))
            turnovers[sorted_dates[i]] = changed / len(union) if len(union) > 0 else 0.0
        result[g] = pd.Series(turnovers, dtype=float)
    return result
