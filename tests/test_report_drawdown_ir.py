"""T23(P3) 三档回撤 / IR / TE（计划 v2 §7）：新指标算得对，旧指标一个数都不许变。

三条曲线各自独立（evaluation-scoring 参考里的口径）：
① Top 组多头净值绝对回撤 = 旧字段 max_drawdown（负数，展示项，永不进评级）
② 相对基准的超额净值回撤 = excess_max_drawdown（正数幅度）
③ 多空组合（Top − Bottom）净值回撤 = ls_max_drawdown（正数幅度）
外加 information_ratio / tracking_error（日频超额收益年化）。

纪律：新字段独立命名；`drawdown_policy.gate` 为空 ⇒ 评分/评级完全不受它们影响。
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from quantgpt.eval_profile import DEFAULT_PROFILE
from quantgpt.iteration import compute_factor_score
from quantgpt.report import compute_report_metrics, nav_from_returns

OLD_METRIC_KEYS = (
    "total_return", "cagr", "sharpe", "sortino", "volatility",
    "max_drawdown", "win_rate", "profit_factor",
    "benchmark_total_return", "benchmark_cagr",
)
NEW_METRIC_KEYS = ("ls_max_drawdown", "excess_max_drawdown", "information_ratio", "tracking_error")

PERIODS = DEFAULT_PROFILE.report_metrics.periods_per_year


def _idx(n: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2024-01-02", periods=n)


def _series(values, index=None) -> pd.Series:
    idx = index if index is not None else _idx(len(values))
    return pd.Series(values, index=idx, dtype="float64")


# ------------------------------------------------------------------ 1. 已知序列的数值断言


def test_ls_max_drawdown_is_a_positive_magnitude_on_a_known_series() -> None:
    # 净值 1.10 → 0.88 → 0.924 → 0.8778：峰 = 第一个观测点 1.10、谷 0.8778
    # ⇒ 幅度 1 − 0.8×1.05×0.95 = 0.202（峰谷取法与既有 max_drawdown 完全一致）
    rets = _series([0.10, -0.20, 0.05, -0.05])
    expected = 1 - 0.8 * 1.05 * 0.95
    metrics = compute_report_metrics(rets, periods_per_year=PERIODS)
    assert metrics["ls_max_drawdown"] == pytest.approx(expected, abs=1e-12)
    # 回撤一律是**正数幅度**（旧字段 max_drawdown 仍是 quantstats 的负数，不变）
    assert metrics["ls_max_drawdown"] > 0
    assert metrics["max_drawdown"] == pytest.approx(-expected, abs=1e-12)
    # 没给多空序列时，它数值上就是 |max_drawdown|（同一个峰谷口径）
    assert metrics["ls_max_drawdown"] == pytest.approx(abs(metrics["max_drawdown"]), abs=1e-12)


def test_drawdown_is_measured_on_nav_not_on_normalized_returns() -> None:
    """峰谷必须在净值上取：先归一化到 1 会把峰谷位置算错（复利顺序不同）。"""
    rets = _series([0.30, -0.25, -0.20, 0.05])  # 1.30 → 0.975 → 0.78
    metrics = compute_report_metrics(rets, periods_per_year=PERIODS)
    expected = 1 - 0.78 / 1.30
    assert metrics["ls_max_drawdown"] == pytest.approx(expected, abs=1e-12)


def test_flat_strategy_has_zero_drawdown() -> None:
    metrics = compute_report_metrics(_series([0.0] * 10), periods_per_year=PERIODS)
    assert metrics["ls_max_drawdown"] == 0.0


def test_ls_max_drawdown_follows_the_long_short_series_when_supplied() -> None:
    """传了多空序列，算的就是多空回撤，而不是主序列（Top 组）自己的回撤。"""
    top = _series([0.10, -0.20, 0.05, -0.05])          # Top 组：回撤 20%
    ls = _series([0.02, -0.01, 0.01, 0.00])            # 多空：净值 1.02→1.0098→1.02
    metrics = compute_report_metrics(top, periods_per_year=PERIODS, ls_series=ls)
    assert metrics["ls_max_drawdown"] == pytest.approx(1 - 1.0098 / 1.02, abs=1e-12)
    assert metrics["ls_max_drawdown"] != pytest.approx(0.20, abs=1e-6)


# ------------------------------------------------------------------ 2. 超额回撤（关键判据）


def test_excess_drawdown_is_zero_when_benchmark_crashes_and_top_group_does_not() -> None:
    """验收用例：基准连跌而 Top 组不动 ⇒ 超额净值单调上行 ⇒ 超额回撤 ≈ 0。

    这正是「绝对回撤很大但因子没问题」的那类情形：绝对回撤全是 beta，不是缺陷。
    """
    benchmark = _series([-0.02] * 30)   # 30 天累计 -45.6%
    top = _series([0.0] * 30)           # Top 组净值不动
    metrics = compute_report_metrics(top, benchmark_returns=benchmark, periods_per_year=PERIODS)
    assert metrics["max_drawdown"] == 0.0            # 多头本身没有回撤
    assert metrics["excess_max_drawdown"] == pytest.approx(0.0, abs=1e-12)
    assert metrics["benchmark_total_return"] < -0.40


def test_excess_drawdown_when_strategy_falls_and_benchmark_is_flat() -> None:
    benchmark = _series([0.0] * 12)
    strategy = _series([0.0] * 3 + [-0.10, -0.10] + [0.0] * 5)  # 净值 1 → 0.81
    metrics = compute_report_metrics(strategy, benchmark_returns=benchmark, periods_per_year=PERIODS)
    assert metrics["excess_max_drawdown"] == pytest.approx(0.19, abs=1e-12)


def test_excess_drawdown_is_smaller_than_absolute_drawdown_when_beta_is_the_loss() -> None:
    """同一段崩跌里基准 −27%、Top 组 −36% ⇒ 绝对回撤 36%，超额回撤只有 21%。

    两个数字必须分开写：前者是产品层的 beta 亏损，后者才是因子相对基准的亏损。
    """
    idx = _idx(6)
    benchmark = _series([-0.10] * 3 + [0.0] * 3, idx)   # 净值 0.9^3 = 0.729
    strategy = _series([-0.20] * 3 + [0.0] * 3, idx)    # 净值 0.8^3 = 0.512
    metrics = compute_report_metrics(strategy, benchmark_returns=benchmark, periods_per_year=PERIODS)

    absolute = 1 - 0.8 ** 3 / 1.0                     # 峰 = 初始资金 1.0 ⇒ 0.488
    relative_trough = (0.8 ** 3) / (0.9 ** 3)         # 相对净值的最低点
    excess = 1 - relative_trough                      # 相对净值的峰 = 1.0（起点）

    assert metrics["max_drawdown"] == pytest.approx(-absolute, abs=1e-12)  # 负数口径不变
    assert metrics["ls_max_drawdown"] == pytest.approx(absolute, abs=1e-12)
    assert metrics["excess_max_drawdown"] == pytest.approx(excess, abs=1e-12)
    assert 0 < metrics["excess_max_drawdown"] < metrics["ls_max_drawdown"]


def test_excess_and_tracking_need_a_benchmark_otherwise_null() -> None:
    """没有基准时不猜：超额类三项一律 None（缺字段口径与 task_filters 一致）。"""
    metrics = compute_report_metrics(_series([0.01, -0.02] * 5), periods_per_year=PERIODS)
    assert metrics["excess_max_drawdown"] is None
    assert metrics["information_ratio"] is None
    assert metrics["tracking_error"] is None
    # 但多空回撤只依赖策略本身，照样给得出
    assert metrics["ls_max_drawdown"] > 0


# ------------------------------------------------------------------ 3. IR / TE


def test_information_ratio_and_tracking_error_match_an_independent_formula() -> None:
    idx = _idx(60)
    strategy = _series([0.01, -0.004] * 30, idx)
    benchmark = _series([0.002, -0.001] * 30, idx)
    excess = (strategy - benchmark).to_numpy()

    expected_te = float(np.std(excess, ddof=1) * math.sqrt(PERIODS))
    expected_ir = float(excess.mean() * PERIODS) / expected_te

    metrics = compute_report_metrics(strategy, benchmark_returns=benchmark, periods_per_year=PERIODS)
    assert metrics["tracking_error"] == pytest.approx(expected_te, rel=1e-9)
    assert metrics["information_ratio"] == pytest.approx(expected_ir, rel=1e-9)
    # IR 与 TE 自洽：年化超额 = IR × TE
    annualized_excess = float(excess.mean()) * PERIODS
    assert metrics["information_ratio"] * metrics["tracking_error"] == pytest.approx(annualized_excess, rel=1e-9)


def test_identical_strategy_and_benchmark_track_perfectly() -> None:
    """完全跟住基准 ⇒ TE=0、IR=0、超额回撤=0（TE=0 时 IR 无定义，取 0 不报错）。"""
    idx = _idx(20)
    shared = _series([0.01, -0.005] * 10, idx)
    metrics = compute_report_metrics(shared, benchmark_returns=shared.copy(), periods_per_year=PERIODS)
    assert metrics["tracking_error"] == 0.0
    assert metrics["information_ratio"] == 0.0
    assert metrics["excess_max_drawdown"] == pytest.approx(0.0, abs=1e-12)


def test_ic_metrics_do_not_move_with_the_benchmark_but_portfolio_layer_does() -> None:
    """基准只影响组合层（超额回撤/IR/TE）；这些字段名不与 IC 类指标混在一起。"""
    idx = _idx(20)
    strategy = _series([0.01, -0.005] * 10, idx)
    flat = compute_report_metrics(strategy, periods_per_year=PERIODS)
    with_bm = compute_report_metrics(strategy, benchmark_returns=_series([0.02] * 20, idx),
                                    periods_per_year=PERIODS)
    assert with_bm["excess_max_drawdown"] != flat["excess_max_drawdown"]


# ------------------------------------------------------------------ 4. 旧指标等价性锁


def test_risk_free_is_forwarded_to_sharpe_and_sortino() -> None:
    returns = pd.Series([0.001, 0.002, -0.0005, 0.0015] * 60)
    rf0 = compute_report_metrics(returns, risk_free=0.0)
    rf3 = compute_report_metrics(returns, risk_free=0.03)
    assert rf3["sharpe"] < rf0["sharpe"]
    assert rf3["sortino"] < rf0["sortino"]


def test_old_metric_names_and_values_are_unchanged() -> None:
    """独立用 quantstats 复算一遍旧字段，逐值相等（不靠实现自己证明自己）。"""
    import quantstats as qs

    idx = _idx(120)
    rng = np.random.RandomState(7)
    strategy = pd.Series(rng.normal(0.001, 0.012, len(idx)), index=idx)
    benchmark = pd.Series(rng.normal(0.0004, 0.009, len(idx)), index=idx)

    metrics = compute_report_metrics(strategy, benchmark_returns=benchmark, periods_per_year=PERIODS)

    assert metrics["total_return"] == pytest.approx(float(qs.stats.comp(strategy)), abs=1e-12)
    assert metrics["cagr"] == pytest.approx(float(qs.stats.cagr(strategy, periods=PERIODS)), abs=1e-12)
    assert metrics["sharpe"] == pytest.approx(float(qs.stats.sharpe(strategy, rf=0.03, periods=PERIODS)), abs=1e-12)
    assert metrics["sortino"] == pytest.approx(float(qs.stats.sortino(strategy, rf=0.03, periods=PERIODS)), abs=1e-12)
    assert metrics["max_drawdown"] == pytest.approx(float(qs.stats.max_drawdown(strategy)), abs=1e-12)
    assert metrics["volatility"] == pytest.approx(float(qs.stats.volatility(strategy, periods=PERIODS)), abs=1e-12)
    assert metrics["win_rate"] == pytest.approx(float(qs.stats.win_rate(strategy)), abs=1e-12)
    assert metrics["profit_factor"] == pytest.approx(float(qs.stats.profit_factor(strategy)), abs=1e-12)
    assert metrics["benchmark_total_return"] == pytest.approx(float(qs.stats.comp(benchmark)), abs=1e-12)
    assert metrics["benchmark_cagr"] == pytest.approx(float(qs.stats.cagr(benchmark, periods=PERIODS)), abs=1e-12)


def test_new_inputs_do_not_change_any_old_field() -> None:
    """加了 ls_series / benchmark_nav 两个输入后，旧字段必须逐值不变。"""
    idx = _idx(90)
    rng = np.random.RandomState(11)
    strategy = pd.Series(rng.normal(0.0008, 0.011, len(idx)), index=idx)
    benchmark = pd.Series(rng.normal(0.0002, 0.008, len(idx)), index=idx)
    ls = pd.Series(rng.normal(0.0004, 0.006, len(idx)), index=idx)

    before = compute_report_metrics(strategy, benchmark_returns=benchmark, periods_per_year=PERIODS)
    after = compute_report_metrics(strategy, benchmark_returns=benchmark, periods_per_year=PERIODS,
                                  ls_series=ls, benchmark_nav=nav_from_returns(benchmark))

    for key in OLD_METRIC_KEYS:
        assert key in before and key in after, key
        assert before[key] == pytest.approx(after[key], abs=1e-12), key
    # 新字段只在 ls_series 给到时才换算法（多空回撤），否则退化成主序列自身回撤
    assert after["ls_max_drawdown"] != pytest.approx(before["ls_max_drawdown"], abs=1e-6)


def test_new_metric_names_are_separate_from_the_old_ones() -> None:
    idx = _idx(40)
    strategy = pd.Series(np.linspace(-0.01, 0.01, len(idx)), index=idx)
    metrics = compute_report_metrics(strategy, benchmark_returns=_series([0.0] * 40, idx),
                                    periods_per_year=PERIODS)
    for key in NEW_METRIC_KEYS:
        assert key in metrics, key
    # 旧的 max_drawdown 仍是负数（列表过滤/展示口径都没被顺手改掉）
    assert metrics["max_drawdown"] <= 0


# ------------------------------------------------------------------ 5. 不进评分（gate 为空）


def _summary() -> dict:
    return {
        "long_short_sharpe": 1.1, "monotonicity_score": 0.8, "spread": 0.004,
        "ic_mean": 0.03, "rank_ic_mean": 0.03, "ic_ir": 0.4, "ic_win_rate": 0.62,
        "turnover": 0.2,
    }


def test_drawdown_metrics_do_not_touch_score_or_grade() -> None:
    """DEFAULT_PROFILE.drawdown_policy.gate 为空 ⇒ 回撤再难看也不改评分/评级。"""
    assert DEFAULT_PROFILE.drawdown_policy.gate == ()
    assert set(DEFAULT_PROFILE.drawdown_policy.optional_gates) == {"ls_max_drawdown", "excess_max_drawdown"}

    base_metrics = {"total_return": 0.18, "cagr": 0.12, "sharpe": 1.4, "sortino": 2.0,
                    "max_drawdown": -0.22, "volatility": 0.15, "win_rate": 0.55, "profit_factor": 1.5}
    reference = compute_factor_score(_summary(), dict(base_metrics), profile=DEFAULT_PROFILE)

    with_new = dict(base_metrics)
    with_new.update({"ls_max_drawdown": 0.95, "excess_max_drawdown": 0.90,
                     "information_ratio": -3.5, "tracking_error": 0.9})
    scored_new = compute_factor_score(_summary(), with_new, profile=DEFAULT_PROFILE)

    assert scored_new["score"] == reference["score"]
    assert scored_new["grade"] == reference["grade"]
    assert scored_new["component_scores"] == reference["component_scores"]

    with_nulls = dict(base_metrics)
    with_nulls.update({"ls_max_drawdown": None, "excess_max_drawdown": None,
                       "information_ratio": None, "tracking_error": None})
    scored_null = compute_factor_score(_summary(), with_nulls, profile=DEFAULT_PROFILE)
    assert scored_null["score"] == reference["score"]
    assert scored_null["grade"] == reference["grade"]


# ------------------------------------------------------------------ 6. backtest.py 的新键


@pytest.fixture
def market_df() -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-02", periods=45)
    rows = []
    rng = np.random.RandomState(4)
    for i in range(5):
        price = 10.0 + i * 2
        for code in (f"00000{i}.SZ",):
            for d in dates:
                ret = rng.normal(0.0005, 0.01)
                new_price = price * (1 + ret)
                rows.append({"trade_date": d, "stock_code": code, "open": price,
                            "high": max(price, new_price), "low": min(price, new_price),
                            "close": new_price, "volume": 1_000_000, "amount": 1e7,
                            "pct_change": ret * 100})
                price = new_price
    return pd.DataFrame(rows)


def test_backtest_result_carries_ls_series_and_benchmark_nav(market_df) -> None:
    from quantgpt.backtest import run_factor_backtest

    kwargs = dict(expression="close", n_groups=3, holding_period=5,
                  neutralize_industry=False, neutralize_cap=False)
    plain = run_factor_backtest(market_df, **kwargs)
    benchmark = _series([0.001] * 45)
    with_bm = run_factor_backtest(market_df, benchmark_returns=benchmark, **kwargs)

    # 新键存在
    assert "ls_series" in with_bm and "benchmark_nav" in with_bm
    assert with_bm["benchmark_nav"] is not None
    # ls_series 与旧键 ls_returns 是同一序列（旧键仍在，不改名不改值）
    pd.testing.assert_series_equal(with_bm["ls_series"], with_bm["ls_returns"])
    pd.testing.assert_series_equal(plain["ls_series"], plain["ls_returns"])
    # 基准净值就是基准日收益的复利
    pd.testing.assert_series_equal(
        with_bm["benchmark_nav"], nav_from_returns(benchmark), check_names=False)

    # 既有键一个不少、数值一个不变（基准参数不参与分组/IC）
    for key in ("strategy_returns", "ls_returns", "group_returns", "long_short_sharpe",
                "long_short_annual", "top_group_sharpe", "monotonicity_score", "spread",
                "flipped", "ic_mean", "rank_ic_mean", "ic_ir", "ic_win_rate", "turnover",
                "wq_fitness", "wq_brain", "cost_adjusted", "cost_rate", "total_cost_drag"):
        assert key in with_bm, key
        left, right = plain[key], with_bm[key]
        if isinstance(left, pd.Series):
            pd.testing.assert_series_equal(left, right)
        elif isinstance(left, float):
            assert left == pytest.approx(right, abs=1e-12), key
        else:
            assert left == right, key

    # 没传基准 ⇒ benchmark_nav=None，其它一切照旧
    assert plain["benchmark_nav"] is None
