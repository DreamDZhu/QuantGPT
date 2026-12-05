"""T11 因子分类器单测（纯离线，无 IO）。

约定（见 quantgpt/factor_classify.py 的模块文档）：
- 六类：momentum / reversal / volatility / volume_price / fundamental / custom
- 证据加权：算子与字段各有权重，rank/zscore 这类「只做横截面归一化」的算子权重最低；
  起始负号 = 显式反转，权重最高。
- 置信度 = 0.4 + 0.5 * (最高证据 / 全部证据)，无命中 → custom 0.30。
  推论：纯单类命中恒为 0.90；混合表达式必然 < 0.90（下面的断言就是这条）。
"""

import pytest

from quantgpt.factor_classify import (
    CATEGORIES,
    classify_expression,
    is_valid_category,
)


# (表达式, 期望类别) —— 每类都有正例，另有混合表达式验证优先级
CASES = [
    # 动量：rank / ts_delta / returns
    ("rank(ts_delta(close, 20))", "momentum"),
    ("rank(returns)", "momentum"),
    ("ts_rank(close, 5)", "momentum"),
    ("group_rank(pct_change(close, 10), industry)", "momentum"),
    # 反转：显式 negative / 负号 / 超买
    ("-rank(ts_delta(close, 20))", "reversal"),
    ("negative(ts_rank(close, 10))", "reversal"),
    ("overbought(ts_max(close, 20) / close)", "reversal"),
    ("reverse(rank(returns))", "reversal"),
    # 波动率：std / volatility / amplitude
    ("ts_std(returns, 20)", "volatility"),
    ("rank(ts_std(returns, 20))", "volatility"),
    ("1 / ts_std(returns, 60)", "volatility"),
    ("amplitude(ts_max(high, 10) - ts_min(low, 10))", "volatility"),
    # 量价：volume / amount / turnover / vwap
    ("rank(amount)", "volume_price"),
    ("ts_mean(volume, 20) / volume", "volume_price"),
    ("rank(vwap / close)", "volume_price"),
    ("ts_delta(amount, 5)", "volume_price"),
    ("rank(vol_ratio)", "volume_price"),
    # 基本面：pe / pb / roe / assets / income
    ("rank(1 / pe)", "fundamental"),
    ("ts_delta(roe, 4)", "fundamental"),
    ("rank(pb)", "fundamental"),
    ("rank(net_profit / assets)", "fundamental"),
    ("ts_rank(income, 8)", "fundamental"),
    # 自定义：没有任何已登记算子/字段
    ("close / ts_mean(close, 20)", "custom"),
    ("(high - low) / close", "custom"),
    ("", "custom"),
]


@pytest.mark.parametrize("expression, expected", CASES)
def test_classify_expression(expression, expected):
    result = classify_expression(expression)
    assert result.category == expected
    assert result.category in CATEGORIES
    assert 0.0 <= result.confidence <= 1.0


def test_category_set_is_exactly_the_six_allowed():
    assert set(CATEGORIES) == {
        "momentum", "reversal", "volatility", "volume_price", "fundamental", "custom",
    }


def test_confidence_is_maximal_for_single_evidence_expression():
    """纯单类表达式：只有一族证据 → 置信度 0.90（上限）。"""
    pure = classify_expression("rank(ts_delta(close, 20))")
    assert pure.category == "momentum"
    assert pure.confidence == pytest.approx(0.90)
    assert set(pure.matched) == {"rank", "ts_delta"}

    custom = classify_expression("close / ts_mean(close, 20)")
    assert custom.category == "custom"
    assert custom.confidence == pytest.approx(0.30)


def test_mixed_expression_keeps_priority_but_lowers_confidence():
    """混合表达式：加入外来证据后类别不变（优先级生效），但置信度必须下降。"""
    pure_vol = classify_expression("ts_std(close, 20)")
    mixed = classify_expression("rank(ts_std(close, 20))")
    assert pure_vol.category == "volatility"
    assert pure_vol.confidence == pytest.approx(0.90)
    assert mixed.category == "volatility"
    assert mixed.confidence < pure_vol.confidence
    assert "rank" in mixed.matched and "ts_std" in mixed.matched
    assert mixed.confidence >= 0.5

    # 量价字段胜过动量算子
    pure_vp = classify_expression("ts_mean(amount, 20)")
    mixed_vp = classify_expression("rank(amount)")
    assert pure_vp.category == "volume_price"
    assert mixed_vp.category == "volume_price"
    assert mixed_vp.confidence < pure_vp.confidence

    # 基本面字段胜过动量算子
    pure_fund = classify_expression("net_profit / assets")
    mixed_fund = classify_expression("rank(1 / pe)")
    assert pure_fund.category == "fundamental"
    assert mixed_fund.category == "fundamental"
    assert mixed_fund.confidence < pure_fund.confidence


def test_leading_negative_beats_momentum_operators():
    """起始负号是显式反转：X 与 -X 必须落到不同类别。"""
    forward = classify_expression("rank(ts_delta(close, 20))")
    flipped = classify_expression("-rank(ts_delta(close, 20))")
    assert forward.category == "momentum"
    assert flipped.category == "reversal"
    assert flipped.confidence > 0.5


def test_classification_is_case_insensitive_and_whitespace_tolerant():
    lower = classify_expression("RANK(TS_DELTA( Close , 20 ))")
    assert lower.category == "momentum"
    assert lower.confidence == 0.90


def test_is_valid_category_accepts_only_registered_categories():
    for category in CATEGORIES:
        assert is_valid_category(category) is True
    for bad in ("动量", "Momentum", "mom", "", None, "价格", "custom_2"):
        assert is_valid_category(bad) is False
