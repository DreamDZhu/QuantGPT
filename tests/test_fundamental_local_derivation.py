"""T28 阶段 A 单测：pe/pb/total_share/float_share/dividend_yield 本地派生。

计划：``G:/ptrade/reports/计划_PIT字段补齐_v1.md`` §1 阶段 A + §5 测试 1/2/3/8/9。

这些字段不再进 PIT 请求，也不再触发 baostock：值来自 stockdb 镜像列
（``pe_ttm`` / ``pb`` / ``total_mv`` / ``float_mv`` / ``raw_close``）与 PIT 的 ``dps_ttm``。

全 mock（重定向星耀数据根 + 桩掉 rqdatac/baostock），不触网、不碰真实数据根。
真实面板对照见 tests/test_fundamental_local_derivation_real_probe.py（INTEGRATION=1 才跑）。
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from quantgpt import fundamental_data as fd
from quantgpt import fundamental_history as fh
from quantgpt import pit_fundamentals as pf
from quantgpt.expression_parser import parse_expression
from quantgpt.fundamental_data import enrich_market_data
from quantgpt.pit_fundamentals import LOCALLY_DERIVED_FIELDS, resolve_indicator

CODES = ("600000", "600001")
UNIVERSE = ["sh.600000", "600001.SH"]
START, END = "2023-01-01", "2023-06-30"
# (report_period, ann_date, 生效交易日 = ANN_DATE 的下一交易日)
P1 = ("20221231", "20230118", 20230119)
P2 = ("20230331", "20230428", 20230504)

# 行情侧常量：raw_close 与复权 close 故意不同（0.8），用来证明估值用的是 raw_close
RAW_CLOSE = {"600000": 10.0, "600001": 20.0}
ADJ = {"600000": 0.8, "600001": 1.0}
PE_TTM = {"600000": 6.66, "600001": 12.5}
PB = {"600000": 0.45, "600001": 1.5}
TOTAL_MV = {"600000": 3.3e10, "600001": 2.0e9}
FLOAT_MV = {"600000": 3.0e10, "600001": 1.0e9}
DPS_P1 = {"600000": 0.5, "600001": 0.8}
DPS_P2 = {"600000": 0.7, "600001": 1.2}
NET_PROFIT_TTM = {"600000": 4.95e9, "600001": 1.6e8}  # raw*total_share/pe_ttm
EQUITY = {"600000": 7.33e10, "600001": 1.33e9}  # raw*total_share/pb
# 阶段 B 的 PIT 绝对额（ps 的分母）：与上面的估值常量互洽（pe*revenue ≈ net_profit*市值）
REVENUE_TTM = {"600000": 8.0e9, "600001": 2.0e8}


# ─── 夹具 ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def xy_root(tmp_path, monkeypatch):
    """重定向星耀数据根到 tmp_path 并清面板缓存；这套夹具只有 2 只票，
    默认的「有效样本 <5 就剔期」会把每期都剔掉，所以把样本下限降到 1（真实面板每期几千只）。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    monkeypatch.delenv("QUANTGPT_FUNDAMENTALS_SOURCE", raising=False)
    monkeypatch.delenv("QUANTGPT_FUNDAMENTAL_SOURCE", raising=False)
    monkeypatch.delenv("QUANTGPT_PIT_COVERAGE_POLICY", raising=False)
    # 与真实部署 .env 一致：stockdb 镜像是唯一行情源，行情帧一定带 raw_close/pe_ttm/pb/total_mv/float_mv。
    # 提交前还没有行情帧，预检只能按这个配置判断能不能本地派生（legacy 情况另有用例）。
    monkeypatch.setattr(fd, "_mirror_valuation_columns_available", lambda: True)
    monkeypatch.setattr(fh, "PIT_MIN_VALID_SAMPLES", 1)
    pf.clear_panel_cache()
    yield tmp_path
    pf.clear_panel_cache()


def market_dates() -> list[str]:
    return [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2023-01-02", "2023-06-30")]


def mirror_frame(*, with_pe_pb_columns: bool = True, pe_ttm_nan: bool = False,
                 with_pit_absolutes: bool = False) -> pd.DataFrame:
    """形状与 ``market_data._fetch_stocks_mirror`` 一致：qfq 的 open/high/low/close +
    raw_close + stockdb 的 pe_ttm/pb/total_mv/float_mv。

    ``with_pe_pb_columns=False`` 只去掉现成的 pe_ttm/pb 两列（市值列留着）：那是「面板有市值、
    估值列缺失」的真实情形，派生要走 total_mv/raw_close 的路。
    """
    days = market_dates()
    rows = []
    for code in CODES:
        for d in days:
            raw = RAW_CLOSE[code]
            rows.append({
                "stock_code": code,
                "trade_date": pd.Timestamp(d),
                "open": raw * ADJ[code], "high": raw * ADJ[code],
                "low": raw * ADJ[code], "close": raw * ADJ[code],
                "volume": 1000, "amount": 10000.0, "pct_change": 0.0,
                "raw_close": raw,
            })
    frame = pd.DataFrame(rows)
    frame["total_mv"] = [TOTAL_MV[c] for c in frame["stock_code"]]
    frame["float_mv"] = [FLOAT_MV[c] for c in frame["stock_code"]]
    if with_pe_pb_columns:
        frame["pe_ttm"] = [np.nan if pe_ttm_nan else PE_TTM[c] for c in frame["stock_code"]]
        frame["pb"] = [PB[c] for c in frame["stock_code"]]
    if with_pit_absolutes:  # 阶段 B 才会真的供这两列；这里显式给列，验证回退公式
        frame["net_profit_ttm"] = [NET_PROFIT_TTM[c] for c in frame["stock_code"]]
        frame["equity"] = [EQUITY[c] for c in frame["stock_code"]]
    return frame


def write_panel(root, rows: list[dict]) -> None:
    pit = root / "fundamentals_pit"
    pit.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows, columns=list(pf.PANEL_COLUMNS)).to_parquet(pit / "panel.parquet", index=False)
    pf.clear_panel_cache()


def dps_rows(indicator: str, period: tuple[str, str, int], values: dict[str, float]) -> list[dict]:
    _, ann_date, effective = period
    return [
        {"code": code, "trade_date": effective, "indicator": indicator,
         "value": float(values[code]), "ann_date": int(ann_date), "report_period": period[0]}
        for code in CODES
    ]


def row_for(out: pd.DataFrame, code: str, date: str) -> pd.Series:
    hit = out[(out["stock_code"] == code) & (out["trade_date"] == pd.Timestamp(date))]
    assert len(hit) == 1, f"{code}@{date} 行数={len(hit)}"
    return hit.iloc[0]


class _SourceStubs:
    """rqdatac / baostock 两条慢链路的调用计数（0 次就是「没有回退」）。"""

    def __init__(self, monkeypatch, quarterly: pd.DataFrame | None = None):
        self.calls: list[dict] = []
        self.quarterly = quarterly
        owner = self  # 被桩替换的方法里 self 是 fetcher 实例，计数只能闭包到这个对象

        def fake_rq(market_df, needed_vars, stock_codes, start_date, end_date):
            owner.calls.append({"source": "rqdatac", "vars": sorted(needed_vars)})
            return None

        def fake_fetch(fetcher, stock_codes, start_date, end_date, needed_vars):
            owner.calls.append({"source": "baostock", "vars": sorted(needed_vars)})
            return owner.quarterly

        def fake_dividends(fetcher, stock_codes, start_date, end_date):
            owner.calls.append({"source": "baostock_dividend", "vars": ["dividend_yield"]})
            return None

        monkeypatch.setattr(fd, "enrich_with_fundamentals_rq", fake_rq)
        monkeypatch.setattr(fd.FundamentalDataFetcher, "fetch_fundamentals", fake_fetch)
        monkeypatch.setattr(fd.FundamentalDataFetcher, "fetch_dividend_data", fake_dividends)

    def sources(self) -> list[str]:
        return [c["source"] for c in self.calls]

    def baostock(self) -> list[dict]:
        """只有 baostock 才是 50 分钟慢跑的那条链路（rqdatac 桩永远返回 None，等价于没装）。"""
        return [c for c in self.calls if c["source"].startswith("baostock")]


# ─── 1. pe/pb 优先面板列 ───────────────────────────────────────────


def test_pe_pb_take_the_panel_columns_verbatim(xy_root, monkeypatch) -> None:
    """pe/pb 与 stockdb 面板列逐值一致：不重算、不用复权价、不回退 baostock。"""
    stubs = _SourceStubs(monkeypatch)
    src = mirror_frame()
    out = enrich_market_data(src, {"pe", "pb"}, UNIVERSE, START, END)

    assert len(out) == len(src)
    assert stubs.calls == [], f"pe/pb 不该触发任何慢链路: {stubs.calls}"
    for code in CODES:
        got_pe = out.loc[out["stock_code"] == code, "pe"].to_numpy()
        got_pb = out.loc[out["stock_code"] == code, "pb"].to_numpy()
        np.testing.assert_array_equal(got_pe, np.full(len(got_pe), PE_TTM[code]))
        np.testing.assert_array_equal(got_pb, np.full(len(got_pb), PB[code]))
    # 估值绝不能用复权价重算（复权 close 与 raw_close 不同）
    assert out["pe"].dtype == "float64"
    assert not any(c.startswith("_protected__") for c in out.columns)


def test_pe_pb_fallback_formula_uses_raw_close_and_pit_absolutes(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """面板列缺失时才用 raw_close*total_share/net_profit_ttm、raw_close*total_share/equity。"""
    stubs = _SourceStubs(monkeypatch)
    src = mirror_frame(with_pe_pb_columns=False, with_pit_absolutes=True)
    out = enrich_market_data(src, {"pe", "pb", "total_share"}, UNIVERSE, START, END)

    assert stubs.calls == []
    for code in CODES:
        shares = TOTAL_MV[code] / RAW_CLOSE[code]
        sub = out[out["stock_code"] == code]
        np.testing.assert_allclose(sub["pe"].to_numpy(),
                                  RAW_CLOSE[code] * shares / NET_PROFIT_TTM[code], rtol=1e-12)
        np.testing.assert_allclose(sub["pb"].to_numpy(),
                                  RAW_CLOSE[code] * shares / EQUITY[code], rtol=1e-12)


def test_negative_profit_and_zero_equity_give_nan_not_zero(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    stubs = _SourceStubs(monkeypatch)
    src = mirror_frame(with_pe_pb_columns=False, with_pit_absolutes=True)
    src.loc[src["stock_code"] == "600001", "net_profit_ttm"] = -1.0e8
    src.loc[src["stock_code"] == "600000", "equity"] = 0.0
    out = enrich_market_data(src, {"pe", "pb"}, UNIVERSE, START, END)
    assert stubs.calls == []
    assert out.loc[out["stock_code"] == "600001", "pe"].isna().all()
    assert out.loc[out["stock_code"] == "600000", "pb"].isna().all()
    # 另一只票不受影响
    assert out.loc[out["stock_code"] == "600000", "pe"].notna().all()


def test_pe_without_any_local_source_still_goes_to_baostock(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """没有面板列也没有 PIT 绝对额时不硬凑：照旧把 pe 交给备用源（旧行为不受影响）。"""
    stubs = _SourceStubs(monkeypatch, quarterly=pd.DataFrame({
        "stock_code": [CODES[0]] * 2 + [CODES[1]] * 2,
        "pub_date": pd.to_datetime(["2023-01-18"] * 4),
        "net_profit": [1e9] * 4,
        "total_share": [1e8] * 4,
    }))
    src = mirror_frame(with_pe_pb_columns=False)
    out = enrich_market_data(src, {"pe"}, UNIVERSE, START, END)
    assert stubs.baostock() and stubs.baostock()[0]["vars"] == ["pe"]
    assert "pe" in out.columns


def test_pe_column_all_nan_falls_back_to_baostock(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """面板列全空（该窗口没有有效值）时不交付一个全 NaN 的 pe，仍走备用源。"""
    stubs = _SourceStubs(monkeypatch, quarterly=pd.DataFrame({
        "stock_code": [CODES[0]] * 2,
        "pub_date": pd.to_datetime(["2023-01-18"] * 2),
        "net_profit": [1e9, 1e9],
        "total_share": [1e8, 1e8],
    }))
    src = mirror_frame(pe_ttm_nan=True)
    out = enrich_market_data(src, {"pe"}, UNIVERSE, START, END)
    assert "baostock" in stubs.sources()
    assert out["pe"].notna().any()


# ─── 2. total_share / float_share = 市值 / raw_close ───────────────


def test_total_share_and_float_share_are_market_cap_over_raw_close(xy_root, monkeypatch) -> None:
    stubs = _SourceStubs(monkeypatch)
    src = mirror_frame()
    out = enrich_market_data(src, {"total_share", "float_share"}, UNIVERSE, START, END)
    assert stubs.calls == []
    for code in CODES:
        sub = out[out["stock_code"] == code]
        np.testing.assert_allclose(sub["total_share"].to_numpy(),
                                  [TOTAL_MV[code] / RAW_CLOSE[code]] * len(sub), rtol=1e-12)
        np.testing.assert_allclose(sub["float_share"].to_numpy(),
                                  [FLOAT_MV[code] / RAW_CLOSE[code]] * len(sub), rtol=1e-12)
    # 除以的是 raw_close，不是复权 close：600000 的复权价是 0.8 倍，用错口径会多算 25% 股数
    six = out[out["stock_code"] == CODES[0]]["total_share"].iloc[0]
    assert six == pytest.approx(TOTAL_MV[CODES[0]] / RAW_CLOSE[CODES[0]])
    assert six != pytest.approx(TOTAL_MV[CODES[0]] / (RAW_CLOSE[CODES[0]] * ADJ[CODES[0]]))


def test_no_raw_close_column_means_no_share_derivation(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """raw_close 不存在时不猜价格口径：total_share 交回备用源（旧链路语义）。"""
    stubs = _SourceStubs(monkeypatch, quarterly=pd.DataFrame({
        "stock_code": [CODES[0]] * 2,
        "pub_date": pd.to_datetime(["2023-01-18"] * 2),
        "total_share": [1e8, 1e8],
    }))
    src = mirror_frame()
    src = src.drop(columns=["raw_close"])
    out = enrich_market_data(src, {"total_share"}, UNIVERSE, START, END)
    assert [c["vars"] for c in stubs.baostock()] == [["total_share"]]
    assert "total_share" in out.columns


# ─── 3. dividend_yield = dps_ttm / raw_close（dps_ttm 来自 PIT）────


def test_dividend_yield_is_dps_ttm_over_raw_close(xy_root, monkeypatch) -> None:
    write_panel(xy_root, dps_rows("dps_ttm", P1, DPS_P1) + dps_rows("dps_ttm", P2, DPS_P2))
    stubs = _SourceStubs(monkeypatch)
    src = mirror_frame()
    out = enrich_market_data(src, {"dividend_yield"}, UNIVERSE, START, END)

    assert stubs.calls == [], f"dividend_yield 不该触发 baostock 分红取数: {stubs.calls}"
    # 公告生效前没有值（无未来函数）
    assert pd.isna(row_for(out, CODES[0], "2023-01-18")["dividend_yield"])
    # 生效后按 dps_ttm / raw_close
    assert row_for(out, CODES[0], "2023-01-19")["dividend_yield"] == pytest.approx(0.05)
    assert row_for(out, CODES[1], "2023-01-19")["dividend_yield"] == pytest.approx(0.04)
    # 换期次后跟着新的 dps_ttm
    assert row_for(out, CODES[0], "2023-05-04")["dividend_yield"] == pytest.approx(0.07)
    assert row_for(out, CODES[0], "2023-05-03")["dividend_yield"] == pytest.approx(0.05)


def test_dividend_yield_without_pit_dps_falls_back_to_baostock(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """面板里没有 dps_ttm 时不硬凑 0，仍走原来的 baostock 分红链路。"""
    stubs = _SourceStubs(monkeypatch)
    src = mirror_frame()
    enrich_market_data(src, {"dividend_yield"}, UNIVERSE, START, END)
    assert [c["source"] for c in stubs.baostock()] == ["baostock_dividend"]


# ─── 4. 取源路由：pe/pb 不进 PIT missing，也不进 baostock ──────────


def test_local_fields_are_split_out_of_pit_and_baostock(xy_root, monkeypatch) -> None:
    """混合请求：roe/revenue 走 PIT，pe/pb/total_share/float_share 本地派生，一个字段都不进备用源。

    T28 阶段 B 之后 ``revenue`` 有本地口径（面板 ``revenue_ttm``），不再进 fields_baostock；
    pe/pb 的面板列在，就不必为用不上的绝对额多借一次 PIT（pit_inputs 只给真用得上的）。
    """
    write_panel(xy_root, dps_rows("roe_ttm", P1, {"600000": 0.11, "600001": 0.12})
                + dps_rows("revenue_ttm", P1, REVENUE_TTM))
    stubs = _SourceStubs(monkeypatch, quarterly=pd.DataFrame({
        "stock_code": [CODES[0]] * 2,
        "pub_date": pd.to_datetime(["2023-01-18"] * 2),
        "net_profit": [1e9, 1e9],
    }))
    src = mirror_frame()
    plan = fd.plan_fundamental_fields({"roe", "pe", "pb", "total_share", "float_share", "revenue"},
                                      market_df=src)
    assert plan["fields_local_derived"] == ["float_share", "pb", "pe", "total_share"]
    assert plan["fields_pit"] == ["revenue", "roe"]
    assert plan["fields_baostock"] == [], "阶段 B 之后 revenue 有本地口径，不该再进备用源"
    assert plan["pit_inputs"] == []

    out = enrich_market_data(src, {"roe", "pe", "pb", "total_share", "float_share", "revenue"},
                             UNIVERSE, START, END)
    assert stubs.calls == [], f"没有任何字段该触发慢链路: {stubs.calls}"
    assert row_for(out, CODES[0], "2023-01-19")["roe"] == pytest.approx(0.11)
    # revenue 是面板指标按公告生效的（公告前没有值）
    assert pd.isna(row_for(out, CODES[0], "2023-01-18")["revenue"])
    assert row_for(out, CODES[0], "2023-01-19")["revenue"] == pytest.approx(REVENUE_TTM["600000"])
    np.testing.assert_array_equal(out["pe"].to_numpy(),
                                  np.array([PE_TTM[c] for c in out["stock_code"]]))
    assert out["total_share"].notna().all()


def test_pit_supplied_field_survives_the_baostock_fallback(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """回退源不许顶掉本地派生列：pe 是面板口径，baostock 的 pe 不得覆盖它。"""
    stubs = _SourceStubs(monkeypatch, quarterly=pd.DataFrame({
        "stock_code": [CODES[0]] * 2 + [CODES[1]] * 2,
        "pub_date": pd.to_datetime(["2023-01-18"] * 4),
        "net_profit": [1e6] * 4,
        "total_share": [1e8] * 4,
        "roe": [0.05] * 4,
    }))
    src = mirror_frame()
    out = enrich_market_data(src, {"pe", "revenue"}, UNIVERSE, START, END)
    assert stubs.baostock()
    np.testing.assert_array_equal(out["pe"].to_numpy(),
                                  np.array([PE_TTM[c] for c in out["stock_code"]]))


def test_expression_parser_still_accepts_these_fields() -> None:
    """别名/白名单：这些字段在表达式里照旧放行（求值用的是本地派生出来的列）。"""
    frame = mirror_frame()
    frame["pe"] = [PE_TTM[c] for c in frame["stock_code"]]
    frame["pb"] = [PB[c] for c in frame["stock_code"]]
    frame["total_share"] = [TOTAL_MV[c] / RAW_CLOSE[c] for c in frame["stock_code"]]
    frame["float_share"] = [FLOAT_MV[c] / RAW_CLOSE[c] for c in frame["stock_code"]]
    frame["dividend_yield"] = 0.05
    for expr in ("rank(pe)", "rank(pb)", "rank(dividend_yield)",
                 "rank(total_share) / rank(float_share)", "rank(-1*pb)", "rank(pe_ttm)"):
        values = parse_expression(expr)(frame)
        assert isinstance(values, pd.Series) and len(values) == len(frame)
    # pe_ttm 这个别名仍然指向 pe 列（同一个算子、同一列）
    assert (parse_expression("rank(pe_ttm)")(frame) == parse_expression("rank(pe)")(frame)).all()
    assert (parse_expression("pb")(frame) == frame["pb"]).all()


def test_local_derived_fields_and_stage_b_aliases(xy_root) -> None:
    """T28 阶段 A/C 之后的字段归属：本地派生的仍是「本地派生」，阶段 B 的口径都有真映射。

    - ``pe``/``pb``/``float_share``/``dividend_yield``/``ps``：合并层派生，不向面板要口径；
    - ``total_share``：两条路都有 —— **优先**面板 total_mv/raw_close（当日真实股数），
      面板列缺失才落 PIT 的期末 CAP_STOCK（所以它既有派生标记，也有真别名）；
    - ``revenue``/``net_profit``/``equity``/``assets``/杜邦/同比/``nav``：映射到面板指标。
    """
    for name in ("pe", "pb", "float_share", "dividend_yield", "ps"):
        assert name in LOCALLY_DERIVED_FIELDS
        assert name not in pf.PIT_INDICATOR_ALIASES, f"{name} 是合并层派生，不该留在 PIT 别名表里"
        resolved = resolve_indicator(name)
        assert resolved["indicator"] is None
        assert resolved["reason_code"] == "local_derived"
        assert "本地派生" in resolved["reason"] or "派生" in resolved["reason"]
        assert resolved["reason_en"]

    # total_share 有 PIT 兜底口径（期末 CAP_STOCK），但取源计划仍优先本地派生
    assert "total_share" in LOCALLY_DERIVED_FIELDS
    assert resolve_indicator("total_share")["indicator"] == "total_share"
    plan = fd.plan_fundamental_fields({"total_share"}, market_df=mirror_frame())
    assert plan["fields_local_derived"] == ["total_share"]
    assert plan["fields_pit"] == []

    # 阶段 B/C：曾经的空元组全部换成真映射
    for field, indicator in (("revenue", "revenue_ttm"), ("net_profit", "net_profit_ttm"),
                            ("equity", "equity"), ("assets", "assets"), ("nav", "nav"),
                            ("equity_multiplier", "equity_multiplier"), ("dupont_roe", "dupont_roe"),
                            ("dupont_asset_turn", "dupont_asset_turn"), ("yoy_asset", "yoy_asset"),
                            ("yoy_equity", "yoy_equity")):
        assert field not in LOCALLY_DERIVED_FIELDS
        resolved = resolve_indicator(field)
        assert resolved["indicator"] == indicator, resolved
        plan = fd.plan_fundamental_fields({field}, market_df=mirror_frame())
        assert plan["fields_pit"] == [field], plan
        assert plan["fields_baostock"] == [], plan
    # 其余 PIT 映射不受影响
    assert resolve_indicator("roe")["indicator"] == "roe_ttm"
    assert resolve_indicator("eps_ttm")["indicator"] == "eps_ttm"


def test_enrich_market_data_pit_never_derives_these_fields(xy_root) -> None:
    """PIT 层自己不派生这些字段：请求它们只会进 missing（本地派生在合并层做）。"""
    write_panel(xy_root, dps_rows("dps_ttm", P1, DPS_P1))
    out, missing = pf.enrich_market_data_pit(mirror_frame(), {"pe", "dividend_yield"},
                                             UNIVERSE, START, END)
    assert {m["field"] for m in missing} == {"dividend_yield", "pe"}
    assert "pe" not in out.columns and "dividend_yield" not in out.columns


# ─── 5. 预检：字段清单 + 预计耗时 + 严格模式 422 ───────────────────


def test_preflight_reports_the_three_groups_and_eta(monkeypatch, caplog) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """三分组 + 预计耗时 + 日志留痕。阶段 B 之后 revenue 已经不进 baostock 了。"""
    caplog.set_level("INFO")
    # 行情源不是镜像：帧里没有 raw_close/pe_ttm，pe/pb 仍然是真缺口（这条路径必须照实报）
    monkeypatch.setattr(fd, "_mirror_valuation_columns_available", lambda: False)
    plan = fd.preflight_fundamental_fields("rank(pe) / rank(pb) + rank(revenue)", task_id="t28")
    assert plan["fields_local_derived"] == []
    assert plan["fields_pit"] == ["revenue"]
    assert plan["fields_baostock"] == ["pb", "pe"]
    assert plan["estimated_baostock_seconds_per_code"] == fd.BAOSTOCK_SECONDS_PER_CODE
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    joined = "\n".join(warnings)
    assert "字段 ['pb', 'pe']" in joined, joined  # 被点名的只有 pe/pb，revenue 已不在缺口里
    assert "baostock" in joined.lower()
    assert "预计" in joined or "分钟" in joined
    infos = "\n".join(r.getMessage() for r in caplog.records)
    assert "fields_local_derived" in infos and "fields_pit" in infos and "fields_baostock" in infos


def test_preflight_stays_quiet_when_nothing_needs_baostock(monkeypatch, caplog) -> None:
    """镜像行情 + 本地可派生/可取的字段：一条 warning 都不许有（这就是 T28 要打通的路径）。

    pit_inputs 只借真用得上的：dividend_yield 要 dps_ttm、ps 要 revenue_ttm；
    pe/pb 的面板列在，就不会为用不上的绝对额多读一遍面板。
    """
    plan = fd.preflight_fundamental_fields(
        "rank(pe) / rank(pb) - rank(dividend_yield) + rank(ps) + rank(revenue)", task_id="t28")
    assert plan["fields_baostock"] == []
    assert plan["fields_local_derived"] == ["dividend_yield", "pb", "pe", "ps"]
    assert plan["fields_pit"] == ["revenue"]
    assert plan["pit_inputs"] == ["dps_ttm", "revenue_ttm"]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert not any("baostock" in w.lower() for w in warnings)


def test_preflight_makes_no_promise_for_legacy_market_source(monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """行情源不是镜像（帧里没有 raw_close）：不承诺本地派生，pe/pb 仍是缺口。

    total_share 例外——阶段 B 后面板有期末 CAP_STOCK，它可以走 PIT 而不是 baostock。
    """
    monkeypatch.setattr(fd, "_mirror_valuation_columns_available", lambda: False)
    plan = fd.preflight_fundamental_fields("rank(pe) / rank(pb) + rank(total_share)", task_id="t28")
    assert plan["fields_local_derived"] == []
    assert plan["fields_baostock"] == ["pb", "pe"]
    assert plan["fields_pit"] == ["total_share"]
    assert plan["pit_inputs"] == []


def test_explicit_baostock_source_keeps_the_baostock_calibre(monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """QUANTGPT_FUNDAMENTALS_SOURCE=baostock 是「旧口径逃生口」：这些字段照旧交给 baostock，
    不在本地派生 —— 否则一次声称是纯旧口径的回测里会混进面板口径的 pe/pb。"""
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "baostock")
    plan = fd.preflight_fundamental_fields("rank(pe) / rank(pb) / rank(total_share)", task_id="t28")
    assert plan["source"] == "baostock"
    assert plan["fields_local_derived"] == []
    assert plan["fields_baostock"] == ["pb", "pe", "total_share"]
    assert plan["estimated_baostock_seconds_per_code"] == fd.BAOSTOCK_SECONDS_PER_CODE

    # 桩必须照 baostock 真实返回的形状给列：DERIVED_VARIABLES["pb"] 需要 net_profit/total_share/roe
    stubs = _SourceStubs(monkeypatch, quarterly=pd.DataFrame({
        "stock_code": [CODES[0]] * 2 + [CODES[1]] * 2,
        "pub_date": pd.to_datetime(["2023-01-18"] * 4),
        "net_profit": [1e9] * 4,
        "total_share": [1e8] * 4,
        "roe": [0.1] * 4,
    }))
    out = enrich_market_data(mirror_frame(), {"pe", "pb"}, UNIVERSE, START, END)
    assert [c["vars"] for c in stubs.baostock()] == [["pb", "pe"]]
    assert "pe" in out.columns and "pb" in out.columns


def test_strict_pit_mode_preflight_names_the_gap_fields(monkeypatch) -> None:
    """严格 PIT 模式（不许慢跑）：只有真没有本地口径的字段才是缺口。

    阶段 B/C 之后 net_profit/revenue/equity/assets/杜邦/同比/ps 都有本地来源，
    不再是缺口 —— 这正是本次改造要拿掉的 422。剩下的真缺口只在「行情帧没有 raw_close/pe_ttm」
    的非镜像源上（pe/pb），那种情况必须照实点名并双语报错。
    """
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "pit")
    monkeypatch.setattr(fd, "_mirror_valuation_columns_available", lambda: False)
    with pytest.raises(pf.FundamentalDataUnavailable) as exc:
        fd.preflight_fundamental_fields("rank(pe) / rank(pb) + rank(net_profit)", task_id="t28")
    assert exc.value.fields == ("pb", "pe")
    text = str(exc.value)
    assert "pb" in text and "pe" in text and "基本面字段不可用" in text
    assert "[EN]" in text and "Fundamental data unavailable" in text
    assert "net_profit" not in str(exc.value.fields)  # 阶段 B 给了它 PIT 口径

    # 镜像行情列 + 阶段 B/C：这些字段在严格模式下全部可受理，且照实登记借用的 PIT 输入
    monkeypatch.setattr(fd, "_mirror_valuation_columns_available", lambda: True)
    plan = fd.preflight_fundamental_fields(
        "rank(net_profit) / rank(revenue) + rank(equity_multiplier) + rank(ps) - rank(dividend_yield)",
        task_id="t28")
    assert plan["fields_pit"] == ["equity_multiplier", "net_profit", "revenue"]
    assert plan["fields_local_derived"] == ["dividend_yield", "ps"]
    assert plan["pit_inputs"] == ["dps_ttm", "revenue_ttm"]
    assert plan["fields_baostock"] == []
    assert plan["strict_gap_fields"] == []


def test_baostock_eta_is_the_measured_rate(monkeypatch) -> None:
    assert fd.baostock_eta_seconds(1000) == pytest.approx(
        fd.BAOSTOCK_SECONDS_PER_CODE * 1000, rel=0.01)
    assert fd.baostock_eta_seconds(None) is None


# ─── 6. 提交面：严格模式 422 / 非严格模式照常受理 ──────────────────


@pytest.mark.asyncio
async def test_submit_rejects_gap_fields_only_in_strict_mode(client, monkeypatch):
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    from types import SimpleNamespace

    from quantgpt.routes import backtest_tasks
    from quantgpt.task_store import tasks

    real_worker = backtest_tasks._run_backtest_task

    def checked_thread(*, target, args, daemon):
        assert target is not real_worker, "Preflight unit test must not launch a real backtest"
        return SimpleNamespace(start=lambda: target(*args))

    queued = []

    def record_worker(task_id, req, user_id):
        queued.append(task_id)

    monkeypatch.setattr(backtest_tasks, "threading", SimpleNamespace(Thread=checked_thread))
    monkeypatch.setattr(backtest_tasks, "_run_backtest_task", record_worker)

    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "pit")
    monkeypatch.setattr(fd, "_mirror_valuation_columns_available", lambda: False)  # 帧里没有 raw_close/pe_ttm：pe 是真缺口
    resp = await client.post("/api/v1/auto_backtest", json={
        "prompt": "rank(pe)", "universe": "hs300",
        "start_date": "2023-01-01", "end_date": "2023-06-30",
    })
    assert resp.status_code == 422
    body = resp.json()
    assert body["error_code"] == "fundamental_data_unavailable"
    assert body["fields"] == ["pe"]
    assert "基本面字段不可用" in body["message"] and "[EN]" in body["message"]
    assert tasks == {}, "严格模式缺口不创建任务，也不进慢跑"
    assert queued == []

    # 镜像列 + 阶段 B/C 的口径：严格模式照常受理，且计划里一个备用源字段都没有
    monkeypatch.setattr(fd, "_mirror_valuation_columns_available", lambda: True)
    resp2 = await client.post("/api/v1/auto_backtest", json={
        "prompt": "rank(net_profit) / rank(revenue) + rank(pe)", "universe": "hs300",
        "start_date": "2023-01-01", "end_date": "2023-06-30",
    })
    assert resp2.status_code == 202
    assert resp2.json()["task_id"] in tasks
    plan = tasks[resp2.json()["task_id"]]["params"]["fundamentals_plan"]
    assert plan["fields_pit"] == ["net_profit", "revenue"]
    assert plan["fields_local_derived"] == ["pe"]
    assert plan["fields_baostock"] == []
    tasks.clear()

    # auto 模式有真缺口仍然受理（只是 warning），不改旧行为
    monkeypatch.setattr(fd, "_mirror_valuation_columns_available", lambda: False)
    monkeypatch.delenv("QUANTGPT_FUNDAMENTALS_SOURCE", raising=False)
    resp3 = await client.post("/api/v1/auto_backtest", json={
        "prompt": "rank(pe)", "universe": "hs300",
        "start_date": "2023-01-01", "end_date": "2023-06-30",
    })
    assert resp3.status_code == 202
    plan3 = tasks[resp3.json()["task_id"]]["params"]["fundamentals_plan"]
    assert plan3["fields_baostock"] == ["pe"]
    assert queued == [resp2.json()["task_id"], resp3.json()["task_id"]]
    tasks.clear()



def test_field_plan_is_logged_on_the_runtime_path(xy_root, monkeypatch, caplog) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """enrich_market_data 也记录三分组（H1 那种「整批回退」以前只有一行 Fetching fundamentals）。"""
    caplog.set_level("INFO")
    _SourceStubs(monkeypatch)
    enrich_market_data(mirror_frame(), {"pe", "pb", "dividend_yield"}, UNIVERSE, START, END)
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "fields_local_derived=['dividend_yield', 'pb', 'pe']" in joined
    assert "fields_baostock=[]" in joined
    assert "Fetching fundamentals" not in joined


# ─── 7. 阶段 C：ps 与「PIT 供估值输入」的真实路径 ──────────────────


def test_ps_is_panel_market_cap_over_pit_revenue_ttm(xy_root, monkeypatch) -> None:
    """ps = 面板市值 total_mv / PIT 的 revenue_ttm：不取数，且只在公告之后有值。"""
    write_panel(xy_root, dps_rows("revenue_ttm", P1, REVENUE_TTM))
    stubs = _SourceStubs(monkeypatch)
    out = enrich_market_data(mirror_frame(), {"ps"}, UNIVERSE, START, END)
    assert stubs.calls == [], f"ps 有本地口径，不该回退备用源: {stubs.calls}"
    assert pd.isna(row_for(out, CODES[0], "2023-01-18")["ps"]), "公告日前不许用未公告的营收"
    for code in CODES:
        expect = TOTAL_MV[code] / REVENUE_TTM[code]
        assert row_for(out, code, "2023-01-19")["ps"] == pytest.approx(expect)
        assert row_for(out, code, "2023-06-30")["ps"] == pytest.approx(expect)


def test_ps_negative_or_zero_revenue_gives_nan_not_zero(xy_root, monkeypatch) -> None:
    monkeypatch.setattr(fd, "_fundamentals_source", fd._legacy_fundamentals_source)
    """亏损（负营收）与零营收的公司 ps 是 NaN，不是 0，也不是「接近 0 的大数」。"""
    write_panel(xy_root, dps_rows("revenue_ttm", P1, {"600000": -8.0e9, "600001": 0.0}))
    stubs = _SourceStubs(monkeypatch, quarterly=pd.DataFrame({
        "stock_code": [CODES[0]] * 2 + [CODES[1]] * 2,
        "pub_date": pd.to_datetime(["2023-01-18"] * 4),
        "revenue": [1e9] * 4,
    }))
    out = enrich_market_data(mirror_frame(), {"ps"}, UNIVERSE, START, END)
    assert out["ps"].isna().all(), "整列都没有有效值时不交付一个假列"
    assert [c["vars"] for c in stubs.baostock()] == [["ps"]], "全 NaN 的派生结果仍交给备用源"


def test_ps_keeps_other_codes_when_only_one_revenue_is_negative(xy_root, monkeypatch) -> None:
    write_panel(xy_root, dps_rows("revenue_ttm", P1, {"600000": -8.0e9, "600001": 2.0e8}))
    stubs = _SourceStubs(monkeypatch)
    out = enrich_market_data(mirror_frame(), {"ps"}, UNIVERSE, START, END)
    assert stubs.calls == []
    assert out.loc[out["stock_code"] == CODES[0], "ps"].isna().all()
    assert row_for(out, CODES[1], "2023-01-19")["ps"] == pytest.approx(TOTAL_MV["600001"] / 2.0e8)


def test_pe_pb_absolutes_can_be_supplied_by_the_pit_panel(xy_root, monkeypatch) -> None:
    """阶段 C 的真实路径：面板没有 pe_ttm/pb 列，但 PIT 供 net_profit_ttm/equity → 估值可派生。

    估值口径必须是 raw_close（这里 close = raw_close * 0.8，用 qfq 会系统性低估 PE）。
    """
    write_panel(xy_root, dps_rows("net_profit_ttm", P1, NET_PROFIT_TTM)
                + dps_rows("equity", P1, EQUITY))
    stubs = _SourceStubs(monkeypatch)
    out = enrich_market_data(mirror_frame(with_pe_pb_columns=False), {"pe", "pb"}, UNIVERSE, START, END)
    assert stubs.calls == [], f"net_profit_ttm/equity 已由 PIT 供，不该回退备用源: {stubs.calls}"
    for code in CODES:
        shares = TOTAL_MV[code] / RAW_CLOSE[code]
        assert pd.isna(row_for(out, code, "2023-01-18")["pe"]), "公告日前没有净利可用"
        assert row_for(out, code, "2023-01-19")["pe"] == pytest.approx(
            RAW_CLOSE[code] * shares / NET_PROFIT_TTM[code], rel=1e-9)
        assert row_for(out, code, "2023-01-19")["pb"] == pytest.approx(
            RAW_CLOSE[code] * shares / EQUITY[code], rel=1e-9)
        # 用的是 raw_close 而不是 qfq close（600001 的复权因子是 1，只有 600000 能区分）
        if ADJ[code] != 1.0:
            assert row_for(out, code, "2023-01-19")["pe"] != pytest.approx(
                RAW_CLOSE[code] * ADJ[code] * shares / NET_PROFIT_TTM[code], rel=1e-3)


def test_total_share_column_from_pit_is_the_fallback_input(xy_root) -> None:
    """面板市值列缺失时用 PIT 的期末股本列（CAP_STOCK）继续算 pb，不硬凑也不填 0。"""
    frame = mirror_frame(with_pe_pb_columns=False).drop(columns=["total_mv", "float_mv"])
    frame["total_share"] = [1.0e8 if c == CODES[0] else 2.0e7 for c in frame["stock_code"]]
    frame["equity"] = [EQUITY[c] for c in frame["stock_code"]]
    out, derived, unresolved = fd.derive_valuation_fields(frame, {"total_share", "pb"})
    assert derived == ["pb", "total_share"], (derived, unresolved)
    assert not unresolved
    sub = out[out["stock_code"] == CODES[0]]
    assert sub["total_share"].iloc[0] == pytest.approx(1.0e8)
    np.testing.assert_allclose(sub["pb"].to_numpy(),
                               RAW_CLOSE[CODES[0]] * 1.0e8 / EQUITY[CODES[0]], rtol=1e-12)


def test_no_requestable_fundamental_field_is_a_baostock_gap_anymore(xy_root) -> None:
    """计划 §6 的验收：表达式能请求的基本面字段全部有本地来源（派生或 PIT），没有整批回退。"""
    fields = sorted(fd.ALL_REQUESTABLE_FUNDAMENTAL_NAMES)
    plan = fd.plan_fundamental_fields(fields, market_df=None)
    assert plan["fields_baostock"] == [], plan["field_reasons"]
    assert plan["strict_gap_fields"] == []
    served = set(plan["fields_local_derived"]) | set(plan["fields_pit"])
    required = {"pe", "pb", "ps", "net_profit", "revenue", "total_share", "float_share",
                "dividend_yield", "equity_multiplier", "dupont_roe", "dupont_asset_turn",
                "yoy_asset", "yoy_equity", "nav"}
    assert required <= served, sorted(required - served)
