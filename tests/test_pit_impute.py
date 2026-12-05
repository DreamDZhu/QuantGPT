"""T16 单测：quantgpt.pit_impute（可选的行业中位数填充，默认关闭）。

覆盖：按 (交易日 × 申万一级行业) 分组、**绝不跨行业**；金融类（银行/非银金融）合并成一个
单独组；没有行业映射 / 组内没有任何有效值 ⇒ 保持 NaN；imputed 标记只标真被填的格子；
输入帧不被修改、原有有效值一个都不动；QUANTGPT_PIT_IMPUTE 默认 none 时
apply_impute_policy 原样返回（引擎默认不会调用填充）。
"""
from __future__ import annotations

import pandas as pd
import pytest

from quantgpt import pit_impute as pi

# 两只机械、两只医药、一家银行、一家非银金融
INDUSTRY = pd.DataFrame({
    "stock_code": ["600000", "600001", "600010", "600002", "600003", "600004", "600005"],
    "sw1": ["机械设备", "机械设备", "机械设备", "医药生物", "医药生物", "银行", "非银金融"],
})

DATE_A, DATE_B = 20240321, 20240429


def long_frame() -> pd.DataFrame:
    """两个交易日、六个代码的长表；机械/医药各留一个缺值格，金融两个都没有值。"""
    rows = [
        ("600000", DATE_A, 10.0), ("600001", DATE_A, float("nan")),
        ("600002", DATE_A, 5.0), ("600003", DATE_A, float("nan")),
        ("600004", DATE_A, float("nan")), ("600005", DATE_A, float("nan")),
        # 另一个交易日：机械组只有 40 这一个值；医药组这天一个值都没有
        ("600000", DATE_B, 40.0), ("600001", DATE_B, float("nan")),
        ("600002", DATE_B, float("nan")), ("600003", DATE_B, float("nan")),
    ]
    frame = pd.DataFrame(rows, columns=["code", "trade_date", "value"])
    frame["indicator"] = "rd_ratio"
    return frame[list(pi_cols())]


def pi_cols() -> tuple[str, ...]:
    return ("code", "trade_date", "indicator", "value")


def value_of(frame: pd.DataFrame, code: str, date: int) -> float:
    hit = frame[(frame["code"] == code) & (frame["trade_date"] == date)]
    assert len(hit) == 1, f"{code}@{date} 行数={len(hit)}"
    return float(hit.iloc[0]["value"])


# ─── 1. 分组口径：交易日 × 申万一级，不跨行业 ──────────────────────


def test_fill_uses_own_industry_median_on_the_same_day() -> None:
    src = long_frame()
    filled, mask = pi.impute_industry_median(src, INDUSTRY)
    assert value_of(filled, "600001", DATE_A) == pytest.approx(10.0), "机械组内互填"
    assert value_of(filled, "600003", DATE_A) == pytest.approx(5.0), "医药组内互填"
    # 绝不跨行业：机械的 10 没进医药组，医药的 5 没进机械组
    assert value_of(filled, "600001", DATE_A) != pytest.approx(5.0)
    assert value_of(filled, "600003", DATE_A) != pytest.approx(10.0)
    # 不同交易日各自独立：DATE_B 的 40 只影响 DATE_B
    assert value_of(filled, "600001", DATE_B) == pytest.approx(40.0)
    assert value_of(filled, "600000", DATE_A) == pytest.approx(10.0)


def test_group_without_any_valid_value_stays_nan() -> None:
    filled, mask = pi.impute_industry_median(long_frame(), INDUSTRY)
    # 金融组两个交易日都没有值 → 谁也别想被填（也不许拿别的行业中位数兜底）
    for code in ("600004", "600005"):
        assert pd.isna(value_of(filled, code, DATE_A))
    # 医药组在 DATE_B 没有任何有效值
    assert pd.isna(value_of(filled, "600002", DATE_B))
    assert pd.isna(value_of(filled, "600003", DATE_B))


# ─── 2. 金融单独一组（银行 + 非银金融互填，但不与非金融互填） ──────


def test_industry_group_classification() -> None:
    assert pi.industry_group("银行") == pi.FINANCIAL_GROUP
    assert pi.industry_group("非银金融") == pi.FINANCIAL_GROUP
    assert pi.industry_group("证券") == pi.FINANCIAL_GROUP
    assert pi.industry_group("医药生物") == "医药生物"
    assert pi.industry_group("") is None and pi.industry_group(None) is None


def test_financial_industries_form_one_group() -> None:
    rows = pd.DataFrame({
        "code": ["600004", "600005", "600002", "600003"],
        "trade_date": [DATE_A] * 4,
        "value": [80.0, float("nan"), 4.0, float("nan")],
    })
    filled, mask = pi.impute_industry_median(rows, INDUSTRY)
    # 非银金融(600005) 由同属金融组的银行(600004) 填 → 金融单独成组
    assert value_of(filled, "600005", DATE_A) == pytest.approx(80.0)
    # 医药组只用自己的值，不许蹭金融组的 80
    assert value_of(filled, "600003", DATE_A) == pytest.approx(4.0)


# ─── 3. imputed 标记与「不改动原值」 ───────────────────────────────


def test_imputed_mask_marks_only_the_filled_cells() -> None:
    src = long_frame()
    filled, mask = pi.impute_industry_median(src, INDUSTRY)
    assert mask.dtype == bool and len(mask) == len(src) and list(mask.index) == list(src.index)
    assert mask.name == "imputed"
    filled_pairs = {(str(filled.iloc[int(i)]["code"]), int(filled.iloc[int(i)]["trade_date"]))
                    for i in mask.index[mask]}
    assert filled_pairs == {("600001", DATE_A), ("600003", DATE_A), ("600001", DATE_B)}
    # 原本有值的格子：值不变、不被标记
    for code, date, keep in [("600000", DATE_A, 10.0), ("600002", DATE_A, 5.0), ("600000", DATE_B, 40.0)]:
        assert value_of(filled, code, date) == pytest.approx(keep)
    had_value = [src.iloc[int(i)]["value"] == src.iloc[int(i)]["value"] for i in mask.index]
    assert not bool(mask[had_value].any())


def test_input_frame_is_not_mutated() -> None:
    src = long_frame()
    before = src.copy()
    filled, _ = pi.impute_industry_median(src, INDUSTRY)
    pd.testing.assert_frame_equal(src, before)
    assert filled is not src


def test_original_values_win_and_median_skips_nan() -> None:
    rows = pd.DataFrame({
        "code": ["600000", "600001", "600010"],
        "trade_date": [DATE_A] * 3,
        "value": [1.0, 3.0, float("nan")],
    })
    filled, mask = pi.impute_industry_median(rows, INDUSTRY)
    assert value_of(filled, "600000", DATE_A) == 1.0
    assert value_of(filled, "600001", DATE_A) == 3.0
    assert value_of(filled, "600010", DATE_A) == pytest.approx(2.0)  # 同组 median(1,3)=2，NaN 不参与
    assert int(mask.sum()) == 1


def test_group_that_is_not_the_same_industry_never_borrows() -> None:
    rows = pd.DataFrame({
        "code": ["600000", "600002", "600010"],
        "trade_date": [DATE_A] * 3,
        "value": [1.0, 9.0, float("nan")],
    })
    filled, mask = pi.impute_industry_median(rows, INDUSTRY)
    # 600010（机械）只能借机械组的 1.0，不能借医药组的 9.0
    assert value_of(filled, "600010", DATE_A) == pytest.approx(1.0)
    assert value_of(filled, "600002", DATE_A) == 9.0
    assert int(mask.sum()) == 1


def test_different_indicators_are_not_mixed() -> None:
    rows = pd.DataFrame({
        "code": ["600000", "600001", "600000", "600001"],
        "trade_date": [DATE_A] * 4,
        "indicator": ["rd_ratio", "rd_ratio", "roe_ttm", "roe_ttm"],
        "value": [10.0, float("nan"), float("nan"), float("nan")],
    })
    filled, mask = pi.impute_industry_median(rows, INDUSTRY)
    rd = filled[filled["indicator"] == "rd_ratio"]
    roe = filled[filled["indicator"] == "roe_ttm"]
    assert float(rd.iloc[1]["value"]) == pytest.approx(10.0)
    assert roe["value"].isna().all(), "rd_ratio 的值不许填进 roe_ttm"


# ─── 4. 策略开关（默认不调用） ─────────────────────────────────────


def test_default_policy_does_nothing(monkeypatch) -> None:
    monkeypatch.delenv("QUANTGPT_PIT_IMPUTE", raising=False)
    assert pi.impute_policy() == pi.IMPUTE_NONE
    src = long_frame()
    out, mask = pi.apply_impute_policy(src, INDUSTRY)
    pd.testing.assert_frame_equal(out, src)
    assert not bool(mask.any())

    monkeypatch.setenv("QUANTGPT_PIT_IMPUTE", "whatever")
    assert pi.impute_policy() == pi.IMPUTE_NONE
    out, mask = pi.apply_impute_policy(src, INDUSTRY)
    assert not bool(mask.any())


def test_industry_median_policy_is_opt_in(monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_PIT_IMPUTE", "industry_median")
    assert pi.impute_policy() == pi.IMPUTE_INDUSTRY_MEDIAN
    out, mask = pi.apply_impute_policy(long_frame(), INDUSTRY)
    assert value_of(out, "600001", DATE_A) == pytest.approx(10.0)
    assert int(mask.sum()) == 3


# ─── 5. 参数与边界 ─────────────────────────────────────────────────


def test_value_col_name_is_configurable_and_missing_columns_are_reported() -> None:
    wide = pd.DataFrame({"code": ["600000", "600001"], "trade_date": [DATE_A] * 2,
                        "rd_ratio": [7.0, float("nan")]})
    filled, mask = pi.impute_industry_median(wide, INDUSTRY, value_col="rd_ratio")
    filled["rd_ratio"] = pd.to_numeric(filled["rd_ratio"], errors="coerce")
    assert float(filled.loc[filled["code"] == "600001", "rd_ratio"].iloc[0]) == pytest.approx(7.0)
    assert int(mask.sum()) == 1
    # 列名换掉了就不该再去动一个叫 value 的列
    assert "value" not in filled.columns

    bad = pd.DataFrame({"code": ["600000"], "rd_ratio": [1.0]})
    with pytest.raises(ValueError, match="trade_date"):
        pi.impute_industry_median(bad, INDUSTRY, value_col="rd_ratio")


def test_industry_map_defaults_to_load_industry_map(monkeypatch, tmp_path) -> None:
    industry = pd.DataFrame({"stock_code": ["600000", "600001"], "sw1": ["机械设备", "机械设备"]})
    industry.to_parquet(tmp_path / "industry_sw.parquet", index=False)
    monkeypatch.setenv("QUANTGPT_INDUSTRY_SW_PATH", str(tmp_path / "industry_sw.parquet"))
    rows = pd.DataFrame({"code": ["600000", "600001"], "trade_date": [DATE_A] * 2,
                        "value": [9.0, float("nan")]})
    filled, mask = pi.impute_industry_median(rows)  # 不传 industry_df → 走 load_industry_map()
    assert value_of(filled, "600001", DATE_A) == pytest.approx(9.0)
    assert int(mask.sum()) == 1


def test_no_industry_map_means_no_fill(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("QUANTGPT_INDUSTRY_SW_PATH", str(tmp_path / "does_not_exist.parquet"))
    src = long_frame()
    filled, mask = pi.impute_industry_median(src)
    pd.testing.assert_frame_equal(filled, src)
    assert not bool(mask.any())


def test_unmapped_code_is_never_filled(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("QUANTGPT_INDUSTRY_SW_PATH", str(tmp_path / "does_not_exist.parquet"))
    rows = pd.DataFrame({"code": ["900001", "900002"], "trade_date": [DATE_A] * 2,
                        "value": [3.0, float("nan")]})
    filled, mask = pi.impute_industry_median(rows, INDUSTRY)
    assert pd.isna(value_of(filled, "900002", DATE_A))
    assert int(mask.sum()) == 0
