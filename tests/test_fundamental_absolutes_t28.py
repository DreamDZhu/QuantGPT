"""T28 阶段 B 单测：PIT 绝对额指标（revenue_ttm/net_profit_ttm/equity/assets/total_share）
与 PIT 内生派生（nav/equity_multiplier/dupont_roe/dupont_asset_turn/yoy_asset/yoy_equity）。

计划：``G:/ptrade/reports/计划_PIT字段补齐_v1.md`` §2 阶段 B + §5 测试 4/5/6/7/8。

全 mock：合成四报表（列名照真实 schema）直接喂 ``derive_indicators``，
交易日历用 ``build_pit_panel(trading_days=...)`` 注入，不触网、不读真实数据根。

口径纪律（写死）：
- TTM 沿用既有 ``_ttm``：TTM(期) = 累计(期) + 上年年报 − 上年同期累计（等价于近 4 季之和）。
- 期末值（equity/assets/total_share/nav）取本期资产负债表原值，不平均、不插值。
- yoy_* 只与**同季度上年同期**比；缺上期 → NaN，绝不填 0。
- 零分母 → NaN；真实的负值（亏损）保留，不当缺失。
- 公告日 = 各来源表最早公告的最大值，面板生效日必须晚于公告日（无前视）。
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from quantgpt import fundamental_history as fh

# ─── 夹具：合成四报表 ───────────────────────────────────────────────

# 600101 制造业（全序列：两年完整四季，可算 TTM 与同期同比）
# 600102 制造业（只有 2023 年 → 没有上年同期，yoy_* 必须 NaN）
# 600103 制造业（亏损：真实的负净利必须保留，不能被当成缺失）
# 600104 制造业（零权益：以权益为分母的比率全 NaN，nav=0 这个事实保留）
# 600105 制造业（零资产：以资产为分母的比率 NaN）
CODES = ["600101", "600102", "600103", "600104", "600105"]

INDUSTRY_DF = pd.DataFrame({
    "stock_code": CODES,
    "sw1": ["电子", "电子", "电子", "电子", "电子"],
})

# 生效日判定用的交易日历（含公告日的下一个交易日）
CAL_DAYS = [
    20220425, 20220426, 20220825, 20220826, 20221025, 20221026,
    20230320, 20230321, 20230426, 20230427, 20230825, 20230828,
    20231026, 20231027, 20240320, 20240321,
]


@pytest.fixture(autouse=True)
def xy_cache_dir(tmp_path, monkeypatch):
    """所有 mock 测试重定向星耀数据根到 tmp_path，不碰真实数据根。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    return tmp_path


def market(code: str) -> str:
    return f"{code}.SH"


def inc_row(code, period, ann, rev, cost, op_profit, np_excl, np_incl, *, rt=1):
    return {
        "code": code, "MARKET_CODE": market(code),
        "STATEMENT_TYPE": 1, "REPORT_TYPE": rt, "IS_CALCULATION": 0,
        "REPORTING_PERIOD": period, "ANN_DATE": ann, "ACTUAL_ANN_DATE": ann,
        "OPERA_REV": rev, "TOT_OPERA_REV": rev,
        "LESS_OPERA_COST": cost, "TOT_OPERA_COST": cost,
        "OPERA_PROFIT": op_profit,
        "NET_PRO_EXCL_MIN_INT_INC": np_excl, "NET_PRO_INCL_MIN_INT_INC": np_incl,
        "NET_PRO_AFTER_DED_NR_GL": np_excl, "RD_EXP": None, "BASIC_EPS": None,
    }


def bs_row(code, period, ann, assets, liab, cur_assets, cur_liab, inv, recv, equity, shares, *, rt=1):
    return {
        "code": code, "MARKET_CODE": market(code),
        "STATEMENT_TYPE": 1, "REPORT_TYPE": rt, "IS_CALCULATION": 0,
        "REPORTING_PERIOD": period, "ANN_DATE": ann, "ACTUAL_ANN_DATE": ann,
        "TOTAL_ASSETS": assets, "TOTAL_LIAB": liab,
        "TOTAL_CUR_ASSETS": cur_assets, "TOTAL_CUR_LIAB": cur_liab,
        "INV": inv, "ACC_RECEIVABLES": recv,
        "TOT_SHARE_EQUITY_EXCL_MIN_INT": equity, "CAP_STOCK": shares,
    }


def income_rows() -> list[dict[str, Any]]:
    # 累计值（YTD），四季齐全才能验「近 4 季之和」
    return [
        inc_row("600101", "20220331", "20220425", 1000, 600, 200, 200, 210),
        inc_row("600101", "20220630", "20220825", 2000, 1200, 400, 400, 420, rt=2),
        inc_row("600101", "20220930", "20221025", 3000, 1800, 600, 600, 630, rt=3),
        inc_row("600101", "20221231", "20230320", 4000, 2400, 800, 800, 840, rt=4),
        inc_row("600101", "20230331", "20230426", 1200, 700, 240, 240, 252),
        inc_row("600101", "20230630", "20230825", 2500, 1450, 500, 500, 525, rt=2),
        inc_row("600101", "20230930", "20231026", 3800, 2200, 760, 760, 798, rt=3),
        inc_row("600101", "20231231", "20240320", 5000, 2900, 1000, 1000, 1050, rt=4),
        # 只有 2023 年：TTM 能算（同年内累计差），但上年同期不存在
        inc_row("600102", "20230331", "20230426", 800, 500, 100, 100, 105),
        inc_row("600102", "20231231", "20240320", 3000, 1900, 300, 300, 310, rt=4),
        # 亏损
        inc_row("600103", "20231231", "20240320", 1000, 1200, -300, -300, -300, rt=4),
        inc_row("600104", "20231231", "20240320", 900, 700, 100, 120, 120, rt=4),
        inc_row("600105", "20231231", "20240320", 400, 300, 50, 60, 60, rt=4),
    ]


def balance_rows() -> list[dict[str, Any]]:
    return [
        bs_row("600101", "20220331", "20220425", 10000, 6000, 4000, 2000, 1000, 800, 4000, 1000),
        bs_row("600101", "20221231", "20230320", 11000, 6500, 4400, 2200, 1100, 900, 4500, 1000, rt=4),
        bs_row("600101", "20230331", "20230426", 12000, 7200, 4800, 2400, 1200, 1000, 4800, 1200),
        bs_row("600101", "20231231", "20240320", 13000, 8000, 5200, 2600, 1300, 1100, 5000, 1200, rt=4),
        bs_row("600102", "20230331", "20230426", 6000, 3000, 2500, 1200, 700, 500, 3000, 600),
        bs_row("600102", "20231231", "20240320", 6500, 3200, 2700, 1300, 750, 550, 3300, 600, rt=4),
        bs_row("600103", "20231231", "20240320", 5000, 4000, 2000, 1000, 500, 400, 1000, 500, rt=4),
        bs_row("600104", "20231231", "20240320", 5000, 5000, 2000, 1000, 500, 400, 0, 0, rt=4),
        bs_row("600105", "20231231", "20240320", 0, 0, 0, 0, 0, 0, 0, 0, rt=4),
    ]


def statements() -> dict[str, pd.DataFrame]:
    return {
        "income": pd.DataFrame(income_rows()),
        "balance_sheet": pd.DataFrame(balance_rows()),
    }


def derived() -> pd.DataFrame:
    return fh.derive_indicators(statements(), INDUSTRY_DF)


def value(df: pd.DataFrame, code: str, period: str, name: str):
    m = df[(df["code"] == code) & (df["report_period"] == period) & (df["indicator"] == name)]
    assert len(m) == 1, f"{code}/{period}/{name} 行数={len(m)}（指标没派生出来）"
    return float(m.iloc[0]["value"])


# ─── 0. 注册表：新指标必须登记，旧指标一个不能少 ───────────────────

LEGACY_INDICATORS = {
    "gross_margin", "net_margin", "operating_margin", "roe_ttm", "roa_ttm", "eps_ttm", "bps",
    "debt_ratio", "current_ratio", "quick_ratio", "receivables_turnover_ttm",
    "inventory_turnover_ttm", "asset_turnover_ttm", "revenue_yoy", "net_profit_yoy",
    "ocf_to_netprofit", "accruals", "dividend_payout", "rd_ratio", "non_recurring_ratio",
    "dps_ttm",
}
NEW_INDICATORS = {
    "revenue_ttm", "net_profit_ttm", "equity", "assets", "total_share",
    "nav", "equity_multiplier", "dupont_roe", "dupont_asset_turn", "yoy_asset", "yoy_equity",
}


def test_indicator_registry_extends_without_dropping_anything() -> None:
    assert LEGACY_INDICATORS <= set(fh.INDICATORS), "旧指标不得删除"
    assert NEW_INDICATORS <= set(fh.INDICATORS)
    for name in NEW_INDICATORS:
        category, tables = fh.INDICATORS[name]
        assert category in {"absolute", "value", "safety", "profitability", "efficiency", "growth"}
        assert tables <= {"income", "balance_sheet", "cash_flow", "dividend"} and tables


# ─── 1. _prev_year_period：上年同期期次 ────────────────────────────


def test_prev_year_period_is_same_quarter_previous_year() -> None:
    assert fh._prev_year_period("20230331") == "20220331"
    assert fh._prev_year_period("20230630") == "20220630"
    assert fh._prev_year_period("20231231") == "20221231"
    assert fh._prev_year_period("19901231") is None
    # 旧名必须是同一个口径（两处调用点不能各自算一套）
    assert fh._prev_period("20230930") == fh._prev_year_period("20230930") == "20220930"


# ─── 2. revenue_ttm / net_profit_ttm：近 4 季之和 ──────────────────


def test_revenue_and_net_profit_ttm_are_the_sum_of_the_last_four_quarters() -> None:
    out = derived()
    # 600101 2023Q1：四季累计差 = (2000-1000)+(3000-2000)+(4000-3000)+1200 = 4200
    assert value(out, "600101", "20230331", "revenue_ttm") == pytest.approx(4200.0)
    # 净利同理：200+200+200+240 = 840
    assert value(out, "600101", "20230331", "net_profit_ttm") == pytest.approx(840.0)
    # 年报期就是当年累计（不再叠加上一年）
    assert value(out, "600101", "20231231", "revenue_ttm") == pytest.approx(5000.0)
    assert value(out, "600101", "20231231", "net_profit_ttm") == pytest.approx(1000.0)
    # TTM 与既有 roe_ttm/eps_ttm 用的是同一个分子：逐值一致
    assert value(out, "600101", "20230331", "roe_ttm") == pytest.approx(
        value(out, "600101", "20230331", "net_profit_ttm") / value(out, "600101", "20230331", "equity"))
    # 亏损公司的 TTM 是真实负值，不是缺失
    assert value(out, "600103", "20231231", "net_profit_ttm") == pytest.approx(-300.0)


def test_ttm_without_prior_year_data_is_nan_not_zero() -> None:
    """600102 只有 2023 年：年报期本身可算（当年累计），非年报期缺上年年报 → NaN。"""
    out = derived()
    assert value(out, "600102", "20231231", "revenue_ttm") == pytest.approx(3000.0)
    assert np.isnan(value(out, "600102", "20230331", "revenue_ttm"))
    assert np.isnan(value(out, "600102", "20230331", "net_profit_ttm"))


# ─── 3. equity / assets / total_share：期末值 ──────────────────────


def test_balance_absolutes_and_period_end_share_count() -> None:
    out = derived()
    assert value(out, "600101", "20230331", "equity") == pytest.approx(4800.0)
    assert value(out, "600101", "20230331", "assets") == pytest.approx(12000.0)
    # 期末股本 = CAP_STOCK（不是均价股数、也不是期初）
    assert value(out, "600101", "20230331", "total_share") == pytest.approx(1200.0)
    assert value(out, "600101", "20231231", "total_share") == pytest.approx(1200.0)
    # 期末值逐期跟着各自的报表走（不是把上一期延下来）
    assert value(out, "600101", "20221231", "equity") == pytest.approx(4500.0)
    assert value(out, "600101", "20220331", "total_share") == pytest.approx(1000.0)
    # 与既有 bps / debt_ratio 用的是同一份期末数（口径同源）
    assert value(out, "600101", "20230331", "bps") == pytest.approx(4800.0 / 1200.0)
    assert value(out, "600101", "20230331", "debt_ratio") == pytest.approx(7200.0 / 12000.0)


# ─── 4. nav / equity_multiplier / dupont_*：公式 ───────────────────


def test_nav_equity_multiplier_and_dupont_formulas() -> None:
    out = derived()
    period = "20230331"
    equity = value(out, "600101", period, "equity")
    assets = value(out, "600101", period, "assets")
    np_ttm = value(out, "600101", period, "net_profit_ttm")
    rev_ttm = value(out, "600101", period, "revenue_ttm")
    # nav = 净资产（权益的直接取值）
    assert value(out, "600101", period, "nav") == pytest.approx(equity)
    assert value(out, "600101", period, "nav") == pytest.approx(4800.0)
    # 权益乘数 = 资产 / 权益（= 1/(1-负债率) 的同一个事实，但不靠猜口径）
    assert value(out, "600101", period, "equity_multiplier") == pytest.approx(assets / equity)
    assert value(out, "600101", period, "equity_multiplier") == pytest.approx(2.5)
    # 杜邦两分量：净利率×周转 的分解，分子必须是 TTM
    assert value(out, "600101", period, "dupont_roe") == pytest.approx(np_ttm / equity)
    assert value(out, "600101", period, "dupont_roe") == pytest.approx(0.175)
    assert value(out, "600101", period, "dupont_asset_turn") == pytest.approx(rev_ttm / assets)
    assert value(out, "600101", period, "dupont_asset_turn") == pytest.approx(0.35)
    # 这三条与本层既有指标同源（dupont_roe≡roe_ttm、dupont_asset_turn≡asset_turnover_ttm）：
    # 引擎字段名要能本地取到，才不会再回退 baostock 的 dupont 接口
    assert value(out, "600101", period, "dupont_roe") == pytest.approx(value(out, "600101", period, "roe_ttm"))
    assert value(out, "600101", period, "dupont_asset_turn") == pytest.approx(
        value(out, "600101", period, "asset_turnover_ttm"))


# ─── 5. yoy_asset / yoy_equity：只与上年同期比 ─────────────────────


def test_yoy_asset_and_yoy_equity_compare_the_same_quarter_last_year() -> None:
    out = derived()
    # 2023Q1 比 2022Q1（12000/10000-1、4800/4000-1），不是比上一期
    assert value(out, "600101", "20230331", "yoy_asset") == pytest.approx(0.20)
    assert value(out, "600101", "20230331", "yoy_equity") == pytest.approx(0.20)
    # 2023 年报比 2022 年报
    assert value(out, "600101", "20231231", "yoy_asset") == pytest.approx(13000 / 11000 - 1)
    assert value(out, "600101", "20231231", "yoy_equity") == pytest.approx(5000 / 4500 - 1)
    # 没有上年同期就是 NaN，不填 0 也不退回「比上一期」
    assert np.isnan(value(out, "600102", "20230331", "yoy_asset"))
    assert np.isnan(value(out, "600102", "20230331", "yoy_equity"))
    assert np.isnan(value(out, "600102", "20231231", "yoy_asset"))
    assert np.isnan(value(out, "600102", "20231231", "yoy_equity"))


# ─── 6. 零分母 → NaN；真实的 0 与负值保留 ─────────────────────────


def test_zero_denominators_give_nan_and_real_values_are_kept() -> None:
    out = derived()
    # 600104 权益为 0：以权益为分母的比率全是 NaN（不填 0 也不 inf）
    assert np.isnan(value(out, "600104", "20231231", "equity_multiplier"))
    assert np.isnan(value(out, "600104", "20231231", "dupont_roe"))
    # 但零权益不毒化「分母是资产」的比率：那是另一个分母，有有效值就给数
    assert value(out, "600104", "20231231", "dupont_asset_turn") == pytest.approx(900.0 / 5000.0)
    # 「净资产为 0」是事实：nav 直接取权益，就是 0.0（不是缺失）
    assert value(out, "600104", "20231231", "nav") == pytest.approx(0.0)
    assert value(out, "600104", "20231231", "equity") == pytest.approx(0.0)
    # 600105 总资产为 0：以资产为分母的比率 NaN
    assert np.isnan(value(out, "600105", "20231231", "dupont_asset_turn"))
    assert np.isnan(value(out, "600105", "20231231", "equity_multiplier"))
    assert np.isnan(value(out, "600105", "20231231", "asset_turnover_ttm"))
    # 亏损公司：负杜邦 ROE 是真实值，不当缺失
    assert value(out, "600103", "20231231", "dupont_roe") == pytest.approx(-300.0 / 1000.0)
    assert value(out, "600103", "20231231", "equity_multiplier") == pytest.approx(5000.0 / 1000.0)



# ─── 7. 无前视：新指标也按 ANN_DATE 的下一交易日生效 ───────────────


def test_new_indicators_enter_the_panel_only_after_ann_date() -> None:
    # 先把报表缓存落到 tmp（build_pit_panel 读本地缓存，不触网）
    for table, frame in statements().items():
        fh._atomic_write_parquet(frame, fh.financial_table_path(table))
    built = fh.build_pit_panel(
        start="20220101", end="20240401",
        trading_days=CAL_DAYS, industry_df=INDUSTRY_DF,
        tables=("income", "balance_sheet"),
        client=None, sleep=lambda s: None,
    )
    panel = built["panel"]
    new_rows = panel[panel["indicator"].isin(NEW_INDICATORS)]
    assert len(new_rows) > 0, "新指标没有进面板"
    # 生效日必须严格晚于公告日（无前视）
    assert int((panel["trade_date"] <= panel["ann_date"]).sum()) == 0
    # 公告当天还没有值，下一交易日才有
    q1_ann = 20230426
    q1_eff = 20230427
    equity_on_ann = new_rows[(new_rows["code"] == "600101") & (new_rows["report_period"] == "20230331")
                             & (new_rows["trade_date"] == q1_ann)]
    assert len(equity_on_ann) == 0
    first = new_rows[(new_rows["code"] == "600101") & (new_rows["report_period"] == "20230331")
                     & (new_rows["trade_date"] == q1_eff)]
    got = {str(r["indicator"]): float(r["value"]) for _, r in first.iterrows()}
    assert got["equity"] == pytest.approx(4800.0)
    assert got["assets"] == pytest.approx(12000.0)
    assert got["total_share"] == pytest.approx(1200.0)
    assert got["revenue_ttm"] == pytest.approx(4200.0)
    assert got["net_profit_ttm"] == pytest.approx(840.0)
    assert got["yoy_asset"] == pytest.approx(0.2)
    assert q1_ann < q1_eff
    # meta 里每个新指标都有覆盖率条目（供健康页与覆盖率报告用）
    meta_indicators = built["meta"]["indicators"]
    for name in NEW_INDICATORS:
        assert name in meta_indicators, name
        assert meta_indicators[name]["periods"], name
