"""T16 单测：PIT 缺失值策略（lenient 默认 / strict 回退旧行为 / 覆盖率只作诊断）。

覆盖（全 mock，不触网，不碰真实数据根）：

- load_factor 默认 **lenient**：低覆盖季度保留有值行（NaN 交给下游算子跳过）；
  只剔除 coverage < QUANTGPT_PIT_MIN_COVERAGE 或有效样本 < PIT_MIN_VALID_SAMPLES 的期。
- load_factor **strict**：与旧实现**逐行一致**（按 meta usable=false 整期剔除；meta 没有就全保留）。
- retain_period 的每条分支与剔除原因；两个环境变量的解析与非法值兜底。
- period_coverage_facts：meta 优先、meta 缺失时按面板现算（codes / values_ok 的口径）。
- indicator_coverage_report：逐期 usable/retained + summary(periods/usable/retained) 诊断。
- pit_fundamentals：低覆盖字段不再报不可用（照旧给 NaN）；窗口内零有效值 → 中英双语错误；
  strict 下低覆盖照旧不可用（旧行为回归保护）。
- QUANTGPT_PIT_IMPUTE 默认 none（不填、无标记列）；industry_median 才填并给标记、不跨行业。
- PIT 独有口径（rd_ratio）能出现在表达式里并被 detect_fundamental_vars 认出。

真实数据验收在 tests/test_pit_fundamentals_real_probe.py（INTEGRATION=1 才跑）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from quantgpt import fundamental_data, pit_fundamentals as pf
from quantgpt import fundamental_history as fh
from quantgpt.expression_parser import parse_expression
from quantgpt.fundamental_data import detect_fundamental_vars
from quantgpt.pit_fundamentals import FundamentalDataUnavailable

INDICATOR = "rd_ratio"

# 100 只票：足够把「覆盖率下限」和「有效样本数下限」两条规则分开构造
ALL100 = [f"600{i:03d}" for i in range(100)]
FEW20 = [f"600{i:03d}" for i in range(20)]

# (report_period, 生效交易日)：面板行的 trade_date 本来就是生效日
P_KEEP = ("20231231", 20240321)      # 100 只里 20 只有值 → coverage 0.20（旧口径不可用，lenient 保留）
P_OK = ("20240331", 20240429)        # 100 只全有值 → 两种策略都保留
P_LOW_COV = ("20240630", 20240702)   # 100 只里 4 只有值 → coverage 0.04 < 0.10 → 剔
P_FEW = ("20240930", 20241009)       # 20 只里 3 只有值 → coverage 0.15 但样本 3 < 5 → 剔
ALL_PERIODS = (P_KEEP, P_OK, P_LOW_COV, P_FEW)
START, END = "2024-01-01", "2024-12-31"

# 每期的「有值股票」集合（确定性、可复算）
VALUES = {
    P_KEEP[0]: ALL100[:20],
    P_OK[0]: ALL100,
    P_LOW_COV[0]: ALL100[:4],
    P_FEW[0]: FEW20[:3],
}


@pytest.fixture(autouse=True)
def xy_root(tmp_path, monkeypatch):
    """重定向星耀数据根到 tmp_path：面板/meta 都不碰真实数据。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    for name in ("QUANTGPT_PIT_COVERAGE_POLICY", "QUANTGPT_PIT_MIN_COVERAGE", "QUANTGPT_PIT_IMPUTE",
                 "QUANTGPT_INDUSTRY_SW_PATH", "QUANTGPT_FUNDAMENTALS_SOURCE", "QUANTGPT_FUNDAMENTAL_SOURCE"):
        monkeypatch.delenv(name, raising=False)
    pf.clear_panel_cache()
    yield tmp_path
    pf.clear_panel_cache()


def value_for(code: str, period: str) -> float:
    """每只票每期一个确定值（0.1 递增）；不在 VALUES 集合里的没有值。"""
    if code not in VALUES[period]:
        return float("nan")
    return round(0.1 + ALL100.index(code) * 0.01, 6)


def panel_rows(periods: tuple[tuple[str, int], ...] = ALL_PERIODS) -> list[dict]:
    rows: list[dict] = []
    for period, effective in periods:
        codes = FEW20 if period == P_FEW[0] else ALL100
        for code in codes:
            rows.append({
                "code": code,
                "trade_date": effective,
                "indicator": INDICATOR,
                "value": value_for(code, period),
                "ann_date": int(effective) - 1,
                "report_period": period,
            })
    return rows


def expected_meta(periods: tuple[tuple[str, int], ...] = ALL_PERIODS) -> dict:
    entries = {}
    for period, _ in periods:
        codes = FEW20 if period == P_FEW[0] else ALL100
        ok = len(VALUES[period])
        coverage = ok / len(codes)
        entries[period] = {
            "codes": len(codes),
            "values_ok": ok,
            "coverage": coverage,
            "financial_codes": 0,
            "financial_coverage": None,
            "usable": bool(coverage >= fh.USABLE_COVERAGE_THRESHOLD),
        }
    return {
        "generated_at": "2026-12-05T00:00:00",
        "window": [20240101, 20241231],
        "coverage_rule": "test fixture",
        "indicators": {INDICATOR: {"periods": entries}},
    }


def write_fixture(root: Path, *, meta: dict | None | str = "default",
                  rows: list[dict] | None = None, periods: tuple[tuple[str, int], ...] = ALL_PERIODS) -> Path:
    """写面板 + meta 到 tmp 数据根；meta=None 表示不落 meta（复现「没有覆盖率记录」）。"""
    pit = root / "fundamentals_pit"
    pit.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(rows if rows is not None else panel_rows(periods), columns=list(fh.PANEL_COLUMNS))
    path = pit / "panel.parquet"
    frame.to_parquet(path, index=False)
    payload = expected_meta(periods) if meta == "default" else meta
    if payload is not None:
        (pit / "meta.json").write_text(json.dumps(payload), encoding="utf-8")
    pf.clear_panel_cache()
    return path


def legacy_load_factor(panel_path: Path, name: str, start: str | None, end: str | None,
                      meta: dict | None, universe: list[str] | None = None) -> pd.DataFrame:
    """T16 之前 load_factor 的实现（逐行照抄旧代码）：按 meta 的 usable=false 整期剔除。"""
    panel = pd.read_parquet(panel_path)
    if isinstance(meta, dict):
        periods = ((meta.get("indicators") or {}).get(name) or {}).get("periods") or {}
        unusable = {str(p) for p, info in periods.items() if isinstance(info, dict) and not info.get("usable", True)}
        if unusable:
            panel = panel[~panel["report_period"].astype(str).isin(unusable)]
    frame = panel[panel["indicator"] == name].copy()
    if len(frame) == 0:
        return pd.DataFrame(columns=list(fh.PANEL_COLUMNS))
    frame["trade_date"] = pd.to_numeric(frame["trade_date"], errors="coerce")
    if start is not None:
        frame = frame[frame["trade_date"] >= int(start.replace("-", ""))]
    if end is not None:
        frame = frame[frame["trade_date"] <= int(end.replace("-", ""))]
    if universe is not None:
        frame = frame[frame["code"].astype(str).isin({u.replace(".SH", "") for u in universe})]
    return frame.sort_values(["code", "trade_date"]).reset_index(drop=True)


# ─── 1. lenient（默认）：保留有值行，只剔极低的期 ───────────────────


def test_default_policy_is_lenient() -> None:
    assert fh.coverage_policy() == fh.COVERAGE_POLICY_LENIENT
    assert fh.pit_min_coverage() == pytest.approx(0.10)
    assert fh.min_valid_samples() == 5


def test_lenient_keeps_low_coverage_period_rows(xy_root) -> None:
    write_fixture(xy_root)
    frame = fh.load_factor(INDICATOR, START, END)
    periods = set(frame["report_period"].astype(str))
    # 旧口径 usable=false 的季度（coverage 20%）现在保留；有值的行一个不少
    assert P_KEEP[0] in periods and P_OK[0] in periods
    kept = frame[frame["report_period"].astype(str) == P_KEEP[0]]
    assert kept["code"].nunique() == 100, "整期的行都要保留（缺值的行也在）"
    assert int(kept["value"].notna().sum()) == 20
    got = kept.dropna(subset=["value"]).set_index("code")["value"]
    expect = pd.Series({c: value_for(c, P_KEEP[0]) for c in VALUES[P_KEEP[0]]}, dtype="float64")
    pd.testing.assert_series_equal(got.sort_index(), expect.sort_index(), check_names=False)


def test_lenient_drops_period_below_coverage_floor_and_below_sample_floor(xy_root) -> None:
    write_fixture(xy_root)
    frame = fh.load_factor(INDICATOR, START, END)
    periods = set(frame["report_period"].astype(str))
    assert P_LOW_COV[0] not in periods, "coverage 0.04 < 0.10 的期必须剔"
    assert P_FEW[0] not in periods, "有效样本 3 < 5 的期必须剔"
    assert periods == {P_KEEP[0], P_OK[0]}


def test_lenient_uses_panel_coverage_when_meta_lacks_numbers(xy_root) -> None:
    """meta 没有 coverage/values_ok 时按面板现算（同一口径：有值代码数 / 出现过的代码数）。"""
    meta = {"indicators": {INDICATOR: {"periods": {P_KEEP[0]: {"usable": False}}}}}
    facts = fh.period_coverage_facts(INDICATOR, pd.DataFrame(panel_rows()), meta=meta)
    assert facts[P_KEEP[0]]["coverage"] == pytest.approx(0.20)
    assert facts[P_KEEP[0]]["values_ok"] == 20 and facts[P_KEEP[0]]["codes"] == 100
    assert facts[P_KEEP[0]]["coverage_source"] == "panel"
    assert facts[P_KEEP[0]]["usable_meta"] is False


def test_period_coverage_facts_prefers_meta(xy_root) -> None:
    meta = expected_meta()
    meta["indicators"][INDICATOR]["periods"][P_KEEP[0]] = {
        "codes": 500, "values_ok": 250, "coverage": 0.5, "usable": False,
    }
    facts = fh.period_coverage_facts(INDICATOR, pd.DataFrame(panel_rows()), meta=meta)
    assert facts[P_KEEP[0]]["coverage"] == pytest.approx(0.5)
    assert facts[P_KEEP[0]]["coverage_source"] == "meta"
    # only_periods 把结论限定在自己真正读到的行（不混进窗口外的期次）
    scoped = fh.period_coverage_facts(INDICATOR, pd.DataFrame(panel_rows()), meta=meta,
                                      only_periods=[P_OK[0]])
    assert set(scoped) == {P_OK[0]}


# ─── 2. strict：与旧行为逐行一致 ───────────────────────────────────


def test_strict_reproduces_legacy_load_factor_exactly(xy_root) -> None:
    path = write_fixture(xy_root)
    meta = expected_meta()
    expected = legacy_load_factor(path, INDICATOR, START, END, meta)
    strict = fh.load_factor(INDICATOR, START, END, policy=fh.COVERAGE_POLICY_STRICT)
    pd.testing.assert_frame_equal(strict, expected)
    lenient = fh.load_factor(INDICATOR, START, END)
    assert len(lenient) > len(strict)
    assert set(lenient["report_period"].astype(str)) - set(strict["report_period"].astype(str)) == {P_KEEP[0]}


def test_strict_without_meta_keeps_everything_like_before(xy_root) -> None:
    path = write_fixture(xy_root, meta=None)
    expected = legacy_load_factor(path, INDICATOR, START, END, None)
    strict = fh.load_factor(INDICATOR, START, END, policy=fh.COVERAGE_POLICY_STRICT)
    pd.testing.assert_frame_equal(strict, expected)


def test_strict_honours_usable_flag_even_with_high_coverage(xy_root) -> None:
    """meta 说 usable=false（哪怕 coverage 很高）→ strict 必须照样剔期（旧行为）。"""
    meta = expected_meta()
    meta["indicators"][INDICATOR]["periods"][P_OK[0]]["usable"] = False
    path = write_fixture(xy_root, meta=meta)
    expected = legacy_load_factor(path, INDICATOR, START, END, meta)
    strict = fh.load_factor(INDICATOR, START, END, policy=fh.COVERAGE_POLICY_STRICT)
    pd.testing.assert_frame_equal(strict, expected)
    assert P_OK[0] not in set(strict["report_period"].astype(str))
    # lenient 不理会 usable 标记（coverage 100%、样本 100 → 保留）
    assert P_OK[0] in set(fh.load_factor(INDICATOR, START, END)["report_period"].astype(str))


def test_universe_and_date_filters_still_work_after_policy(xy_root) -> None:
    write_fixture(xy_root)
    frame = fh.load_factor(INDICATOR, "2024-04-01", "2024-05-31", universe=["600001.SH", "600002"])
    assert set(frame["code"]) == {"600001", "600002"}
    assert int(frame["trade_date"].min()) >= 20240401 and int(frame["trade_date"].max()) <= 20240531
    assert fh.load_factor("no_such_indicator", START, END).empty


# ─── 3. 策略开关与阈值的解析 ───────────────────────────────────────


def test_retain_period_branches_and_reasons() -> None:
    high = {"coverage": 0.9, "values_ok": 900, "codes": 1000, "usable_meta": True}
    low_cov = {"coverage": 0.04, "values_ok": 4, "codes": 100, "usable_meta": False}
    few = {"coverage": 0.15, "values_ok": 3, "codes": 20, "usable_meta": False}
    mid = {"coverage": 0.2, "values_ok": 20, "codes": 100, "usable_meta": False}

    assert fh.retain_period(high) == (True, None)
    assert fh.retain_period(mid) == (True, None), "低覆盖但过下限 → 保留"
    assert fh.retain_period(low_cov)[1] == "coverage_below_floor"
    assert fh.retain_period(few)[1] == "too_few_valid_samples"

    # strict：照 meta 的 usable 剔期
    assert fh.retain_period(mid, policy="strict") == (False, "low_coverage")
    assert fh.retain_period(high, policy="strict") == (True, None)
    no_meta = {"coverage": 0.2, "values_ok": 20, "codes": 100, "usable_meta": None}
    assert fh.retain_period(no_meta, policy="strict") == (True, None)  # load_factor 的旧语义
    assert fh.retain_period(no_meta, policy="strict",
                           strict_without_meta="coverage_threshold") == (False, "low_coverage")  # pit 的旧语义
    no_rows = {"coverage": None, "values_ok": 0, "codes": 0, "usable_meta": None}
    assert fh.retain_period(no_rows)[1] == "too_few_valid_samples"


def test_policy_and_min_coverage_env_override(monkeypatch) -> None:
    assert fh.coverage_policy() == fh.COVERAGE_POLICY_LENIENT
    monkeypatch.setenv("QUANTGPT_PIT_COVERAGE_POLICY", "strict")
    assert fh.coverage_policy() == fh.COVERAGE_POLICY_STRICT
    monkeypatch.setenv("QUANTGPT_PIT_COVERAGE_POLICY", "whatever")
    assert fh.coverage_policy() == fh.COVERAGE_POLICY_LENIENT

    monkeypatch.setenv("QUANTGPT_PIT_MIN_COVERAGE", "0.30")
    assert fh.pit_min_coverage() == pytest.approx(0.30)
    mid = {"coverage": 0.2, "values_ok": 20, "codes": 100, "usable_meta": False}
    assert fh.retain_period(mid)[1] == "coverage_below_floor"
    monkeypatch.setenv("QUANTGPT_PIT_MIN_COVERAGE", "9")
    assert fh.pit_min_coverage() == pytest.approx(1.0)
    monkeypatch.setenv("QUANTGPT_PIT_MIN_COVERAGE", "abc")
    assert fh.pit_min_coverage() == pytest.approx(fh.PIT_MIN_COVERAGE_DEFAULT)


def test_min_valid_samples_constant_is_the_sample_floor(monkeypatch) -> None:
    few = {"coverage": 0.15, "values_ok": 3, "codes": 20, "usable_meta": False}
    assert fh.retain_period(few)[1] == "too_few_valid_samples"
    monkeypatch.setattr(fh, "PIT_MIN_VALID_SAMPLES", 2)
    assert fh.retain_period(few) == (True, None)


# ─── 4. 覆盖率诊断 + 引擎侧可用性 ──────────────────────────────────


CODES_HAS = ["600000", "600001"]      # 在 P_KEEP 有值
CODES_NONE = ["600020", "600030"]     # 在 P_KEEP 没有值（P_OK 全值期有值）
REQUEST_CODES = CODES_HAS + CODES_NONE


def market_frame(dates: list[str] | None = None, codes: list[str] | None = None) -> pd.DataFrame:
    days = dates or ["2024-03-25", "2024-04-01", "2024-05-06", "2024-08-01"]
    codes = codes or REQUEST_CODES
    return pd.DataFrame({
        "stock_code": codes * len(days),
        "trade_date": pd.to_datetime(sorted(days * len(codes))),
        "close": [10.0] * (len(codes) * len(days)),
    })


def test_coverage_report_exposes_usable_and_retained(xy_root) -> None:
    write_fixture(xy_root)
    report = pf.indicator_coverage_report(INDICATOR, START, END)
    assert report["reason"] is None, report["reason"]
    assert report["policy"] == fh.COVERAGE_POLICY_LENIENT
    assert report["min_coverage"] == pytest.approx(0.10) and report["min_valid_samples"] == 5
    assert report["summary"] == {
        "periods": 4,
        "usable": 1,          # 旧口径只有 P_OK 达标（0.6 阈值）
        "retained": 2,        # lenient 实际保留 P_KEEP + P_OK
        "valid_value_samples": 120,
    }
    assert report["usable_periods"] == [P_OK[0]]
    assert report["retained_periods"] == [P_KEEP[0], P_OK[0]]
    assert report["periods"][P_KEEP[0]]["usable"] is False
    assert report["periods"][P_KEEP[0]]["retained"] is True
    assert report["periods"][P_LOW_COV[0]]["retained"] is False
    assert report["periods"][P_LOW_COV[0]]["drop_reason"] == "coverage_below_floor"
    assert report["periods"][P_FEW[0]]["drop_reason"] == "too_few_valid_samples"
    assert {info["coverage_source"] for info in report["periods"].values()} == {"meta"}

    strict = pf.indicator_coverage_report(INDICATOR, START, END, policy=fh.COVERAGE_POLICY_STRICT)
    assert strict["summary"]["retained"] == strict["summary"]["usable"] == 1
    assert strict["retained_periods"] == [P_OK[0]]


def engine_value(out: pd.DataFrame, code: str, date: str) -> float:
    hit = out[(out["stock_code"] == code) & (out["trade_date"] == pd.Timestamp(date))]
    assert len(hit) == 1, f"{code}@{date} 行数={len(hit)}"
    return float(hit.iloc[0][INDICATOR])


ENGINE_DATES = ["2024-03-15", "2024-03-25", "2024-05-06"]  # 生效日前 / 低覆盖期内 / 全值期内


def test_low_coverage_period_values_reach_the_engine_lenient_vs_strict(xy_root, monkeypatch) -> None:
    """低覆盖期（coverage 20%）里真实存在的值：默认能进因子；strict 照旧整期丢掉（旧行为）。"""
    codes = ["600000", "600099"]  # 600000 在低覆盖期有值；600099 只有全值期有值
    write_fixture(xy_root)
    out, missing = pf.enrich_market_data_pit(
        market_frame(codes=codes, dates=ENGINE_DATES), {INDICATOR}, codes, START, END)
    assert missing == [], [m["reason"] for m in missing]
    # 生效日（20240321）之前不可见（无前视）
    assert pd.isna(engine_value(out, "600000", "2024-03-15"))
    # 低覆盖期里真实存在的值现在能用（旧实现整期剔除 → 这里只会是 NaN）
    assert engine_value(out, "600000", "2024-03-25") == pytest.approx(0.1)
    # 没有任何可得值的格子保持 NaN（不填 0、不填均值、不借别的票）
    assert pd.isna(engine_value(out, "600099", "2024-03-25"))
    assert engine_value(out, "600099", "2024-05-06") == pytest.approx(value_for("600099", P_OK[0]))

    monkeypatch.setenv("QUANTGPT_PIT_COVERAGE_POLICY", fh.COVERAGE_POLICY_STRICT)
    strict_out, _ = pf.enrich_market_data_pit(
        market_frame(codes=codes, dates=ENGINE_DATES), {INDICATOR}, codes, START, END)
    assert pd.isna(engine_value(strict_out, "600000", "2024-03-25")), "strict 必须复现旧行为：低覆盖期整期不用"
    assert engine_value(strict_out, "600099", "2024-05-06") == pytest.approx(value_for("600099", P_OK[0]))


def test_zero_valid_values_in_window_is_a_readable_error(xy_root, monkeypatch) -> None:
    rows = [{**r, "value": float("nan")} for r in panel_rows()]
    write_fixture(xy_root, rows=rows)
    wide, missing = pf.build_wide_frame({INDICATOR}, REQUEST_CODES, START, END)
    assert wide is None
    entry = next(m for m in missing if m["field"] == INDICATOR)
    assert entry["reason_code"] == "no_valid_values"
    assert "没有任何有效值" in entry["reason"] and "no valid value" in entry["reason_en"]
    assert entry["coverage"]["summary"]["periods"] == 4

    # 引擎侧：只用 PIT 时这条必须是可读的双语错误，不是「内部错误」
    monkeypatch.setenv("QUANTGPT_FUNDAMENTALS_SOURCE", "pit")
    with pytest.raises(FundamentalDataUnavailable) as exc:
        fundamental_data.enrich_market_data(market_frame(), {INDICATOR}, REQUEST_CODES, START, END)
    text = str(exc.value)
    assert "基本面字段不可用" in text and INDICATOR in text
    assert "没有任何有效值" in text
    assert "[EN]" in text and "no valid value" in text
    assert "内部错误" not in text
    assert exc.value.fields == (INDICATOR,)


def test_strict_keeps_the_old_low_coverage_rejection(xy_root, monkeypatch) -> None:
    """整个窗口只有低覆盖期有值：lenient 供这些真实值，strict 照旧报 low_coverage（旧行为）。"""
    periods = (P_KEEP,)
    meta = expected_meta(periods)
    write_fixture(xy_root, meta=meta, rows=panel_rows(periods), periods=periods)

    lenient, lenient_missing = pf.build_wide_frame({INDICATOR}, REQUEST_CODES, START, END)
    assert lenient_missing == [] and lenient is not None
    expected_values = sum(1 for c in REQUEST_CODES if c in VALUES[P_KEEP[0]])
    assert expected_values > 0
    assert int(lenient[INDICATOR].notna().sum()) == expected_values

    monkeypatch.setenv("QUANTGPT_PIT_COVERAGE_POLICY", fh.COVERAGE_POLICY_STRICT)
    wide, missing = pf.build_wide_frame({INDICATOR}, REQUEST_CODES, START, END)
    assert wide is None
    entry = next(m for m in missing if m["field"] == INDICATOR)
    assert entry["reason_code"] == "low_coverage"
    assert "覆盖率" in entry["reason"] and "60%" in entry["reason"]
    assert "coverage" in entry["reason_en"]
    assert entry["coverage"]["policy"] == fh.COVERAGE_POLICY_STRICT
    assert entry["coverage"]["summary"] == {"periods": 1, "usable": 0, "retained": 0, "valid_value_samples": 0}


def test_impute_is_off_by_default_and_marks_filled_cells(xy_root, monkeypatch) -> None:
    """默认不填也不许多出标记列；QUANTGPT_PIT_IMPUTE=industry_median 才按行业填并打标记。"""
    codes = ["600000", "600030", "600032"]  # 600000 在低覆盖期有值；另两只那时没有值
    write_fixture(xy_root)
    out, _ = pf.enrich_market_data_pit(
        market_frame(codes=codes, dates=ENGINE_DATES), {INDICATOR}, codes, START, END)
    assert f"{INDICATOR}_imputed" not in out.columns, "默认策略不许填，也不许多出标记列"
    assert pd.isna(engine_value(out, "600030", "2024-03-25"))

    industry = pd.DataFrame({
        "stock_code": ["600000", "600030", "600032"],
        "sw1": ["机械设备", "机械设备", "银行"],
    })
    industry_path = xy_root / "industry_sw.parquet"
    industry.to_parquet(industry_path, index=False)
    monkeypatch.setenv("QUANTGPT_INDUSTRY_SW_PATH", str(industry_path))
    monkeypatch.setenv("QUANTGPT_PIT_IMPUTE", "industry_median")

    filled, _ = pf.enrich_market_data_pit(
        market_frame(codes=codes, dates=ENGINE_DATES), {INDICATOR}, codes, START, END)
    assert f"{INDICATOR}_imputed" in filled.columns

    def flag(code: str, date: str) -> bool:
        hit = filled[(filled["stock_code"] == code) & (filled["trade_date"] == pd.Timestamp(date))]
        assert len(hit) == 1
        return bool(hit.iloc[0][f"{INDICATOR}_imputed"])

    # 同行业同日互填：600030 用 600000 的中位数，并带 imputed 标记
    assert engine_value(filled, "600030", "2024-03-25") == pytest.approx(0.1)
    assert flag("600030", "2024-03-25") is True
    # 原本有值的格子不被标记、不被改
    assert engine_value(filled, "600000", "2024-03-25") == pytest.approx(0.1)
    assert flag("600000", "2024-03-25") is False
    # 不跨行业：银行组那时没有任何有效值 → 保持 NaN
    assert pd.isna(engine_value(filled, "600032", "2024-03-25"))
    assert flag("600032", "2024-03-25") is False
    # 全值期自己有值就不该被标记
    assert engine_value(filled, "600030", "2024-05-06") == pytest.approx(value_for("600030", P_OK[0]))
    assert flag("600030", "2024-05-06") is False


# ─── 5. PIT 独有口径必须是可请求字段 ───────────────────────────────


def test_pit_indicator_names_are_requestable_engine_fields() -> None:
    fn = parse_expression("rank(ts_delta(rd_ratio, 20))")
    assert callable(fn)
    assert detect_fundamental_vars("rank(ts_delta(rd_ratio, 20))") == {"rd_ratio"}
    assert "rd_ratio" in fundamental_data.PIT_FIELD_NAMES
    assert "rd_ratio" not in fundamental_data.ALL_FUNDAMENTAL_NAMES
    assert "rd_ratio" in fundamental_data.ALL_REQUESTABLE_FUNDAMENTAL_NAMES
    # 未知字段仍然报错（不是把任意 token 都放开）
    with pytest.raises(ValueError, match="Unknown column"):
        parse_expression("rank(ts_delta(made_up_field, 20))")


def test_legacy_engine_fields_still_resolve() -> None:
    assert parse_expression("rank(ts_delta(roe, 60))") is not None
    assert detect_fundamental_vars("rank(ts_delta(roe, 60))") == {"roe"}
