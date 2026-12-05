"""方案A 停牌占位行检测/标记的单测（含边界：正常一字板 V>0 不得标错）。"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quantgpt.placeholder_rows import (
    KIND_OHL_ZERO,
    KIND_ZERO_VOLUME_FROZEN,
    NAN_PRICE_COLUMNS,
    PLACEHOLDER_COLUMN,
    PlaceholderSchemaError,
    classify_frame,
    ensure_placeholder_column,
    mark_frame,
    placeholder_counts,
    placeholder_mask,
    unmarked_placeholder_rows,
)


def frame(rows: list[dict]) -> pd.DataFrame:
    base = {"date": 20260101, "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5,
            "pre_close": 10.4, "volume": 1000, "amount": 10500.0}
    df = pd.DataFrame([{**base, **r} for r in rows])
    for src in ("open", "high", "low", "close"):
        df[f"q_{src}"] = df[src] * 1.0
    return df


SUSPENDED = {"open": 0.0, "high": 0.0, "low": 0.0, "close": 3.57, "volume": 0, "amount": 0.0}
FROZEN = {"open": 1.464, "high": 1.464, "low": 1.464, "close": 1.464, "volume": 0, "amount": 0.0}
ONE_BOARD = {"open": 7.71, "high": 7.71, "low": 7.71, "close": 7.71, "volume": 52100, "amount": 401691.0}
LIMIT_UP_ZERO = {"open": 12.0, "high": 12.0, "low": 12.0, "close": 12.0, "volume": 1, "amount": 12.0}
NORMAL = {}
BROKEN_ZERO_VOL = {"open": 5.0, "high": 6.0, "low": 4.0, "close": 5.5, "volume": 0, "amount": 0.0}


def test_flags_and_kinds():
    df = frame([NORMAL, SUSPENDED, FROZEN, ONE_BOARD, LIMIT_UP_ZERO, BROKEN_ZERO_VOL])
    flags, counts = classify_frame(df)
    assert flags[PLACEHOLDER_COLUMN].tolist() == [False, True, True, False, False, False]
    assert flags["placeholder_kind"].tolist() == ["", KIND_OHL_ZERO, KIND_ZERO_VOLUME_FROZEN, "", "", ""]
    assert counts == {"total": 2, KIND_OHL_ZERO: 1, KIND_ZERO_VOLUME_FROZEN: 1,
                      "unclassified_zero_volume": 1}
    assert len(flags) == len(df)


def test_one_board_with_volume_is_never_placeholder():
    """一字板/涨跌停（O=H=L 且 V>0）是合法交易：8.3 万行这样的真实数据不能被标错。"""
    df = frame([ONE_BOARD, LIMIT_UP_ZERO, dict(ONE_BOARD, open=1.0, high=1.0, low=1.0, close=1.0)])
    assert int(placeholder_mask(df).sum()) == 0
    assert placeholder_counts(df)["total"] == 0
    marked, counts = mark_frame(df)
    assert counts["total"] == 0
    pd.testing.assert_frame_equal(marked[["open", "high", "low", "close", "q_open", "q_close"]],
                                 df[["open", "high", "low", "close", "q_open", "q_close"]])


def test_mark_nan_ohl_keeps_close_and_rows():
    df = frame([SUSPENDED, FROZEN, NORMAL, ONE_BOARD])
    original_close = df["close"].to_numpy().copy()
    original_q_close = df["q_close"].to_numpy().copy()
    marked, counts = mark_frame(df)
    assert len(marked) == len(df)                      # 不删除任何行
    assert counts == {"total": 2, KIND_OHL_ZERO: 1, KIND_ZERO_VOLUME_FROZEN: 1,
                      "unclassified_zero_volume": 0}
    assert marked[PLACEHOLDER_COLUMN].tolist() == [True, True, False, False]
    for col in NAN_PRICE_COLUMNS:
        assert np.isnan(marked[col].iloc[0])           # 占位行 OHL → NaN
        assert marked[col].iloc[1] == df[col].iloc[1]  # 冻结价行保留原值
        assert marked[col].iloc[3] == df[col].iloc[3]  # 正常行不动
    np.testing.assert_array_equal(marked["close"].to_numpy(), original_close)
    np.testing.assert_array_equal(marked["q_close"].to_numpy(), original_q_close)
    assert marked["volume"].tolist() == df["volume"].tolist()
    assert marked[PLACEHOLDER_COLUMN].dtype == bool


def test_marking_is_idempotent_and_rescan_clean():
    df = frame([SUSPENDED, FROZEN, NORMAL])
    marked, first = mark_frame(df)
    again, second = mark_frame(marked)
    assert first == second == placeholder_counts(marked)
    assert again[PLACEHOLDER_COLUMN].tolist() == marked[PLACEHOLDER_COLUMN].tolist()
    # 清洗后的数据重扫：被标记的行全部带 flag，未标记占位行 = 0
    assert unmarked_placeholder_rows(marked) == 0
    pd.testing.assert_frame_equal(again.drop(columns=[PLACEHOLDER_COLUMN]),
                                  marked.drop(columns=[PLACEHOLDER_COLUMN]))


def test_panel_shape_without_q_columns():
    """panel 只有映射后的 open/high/low/close(=q_*)：检测与置 NaN 都只作用于存在的列。"""
    panel = pd.DataFrame([
        {"trade_date": pd.Timestamp("2026-06-24"), "code": "600228", "open": 0.0, "high": 0.0,
         "low": 0.0, "close": 8.92, "volume": 0, "amount": 0.0, "raw_close": 8.92},
        {"trade_date": pd.Timestamp("2026-06-25"), "code": "600228", "open": 8.92, "high": 9.1,
         "low": 8.8, "close": 9.0, "volume": 1200, "amount": 10800.0, "raw_close": 9.0},
    ])
    marked, counts = mark_frame(panel)
    assert counts["total"] == 1 and counts[KIND_OHL_ZERO] == 1
    assert np.isnan(marked["open"].iloc[0]) and marked["close"].iloc[0] == 8.92
    assert marked["raw_close"].tolist() == panel["raw_close"].tolist()
    assert "q_open" not in marked.columns
    assert list(marked.columns) == list(panel.columns) + [PLACEHOLDER_COLUMN]


def test_no_placeholder_column_added_twice_and_missing_flag_tolerated():
    df = frame([NORMAL])
    marked, _ = mark_frame(df)
    assert marked[PLACEHOLDER_COLUMN].tolist() == [False]
    assert ensure_placeholder_column(marked) is marked
    plain = ensure_placeholder_column(df)
    assert plain[PLACEHOLDER_COLUMN].tolist() == [False]
    assert unmarked_placeholder_rows(plain) == 0


def test_unmarked_placeholder_rows_detects_cleaned_but_unflagged_source():
    """源数据里有占位行但没写 is_placeholder（旧镜像）→ 验收扫描必须报出来。"""
    df = frame([SUSPENDED, FROZEN, NORMAL])
    assert unmarked_placeholder_rows(df) == 2
    masked = df.assign(**{PLACEHOLDER_COLUMN: [False, False, False]})
    assert unmarked_placeholder_rows(masked) == 2
    marked, _ = mark_frame(df)
    assert unmarked_placeholder_rows(marked) == 0


def test_nan_volume_and_nan_price_rows_not_invented():
    df = frame([NORMAL, ONE_BOARD])
    df.loc[0, "volume"] = np.nan
    df.loc[1, "open"] = np.nan
    assert int(placeholder_mask(df).sum()) == 0


def test_missing_required_column_raises():
    """缺列必须报错，不能静默返回「没有占位」。"""
    with pytest.raises(PlaceholderSchemaError):
        placeholder_counts(frame([SUSPENDED]).drop(columns=["volume"]))
    with pytest.raises(PlaceholderSchemaError):
        placeholder_mask(frame([SUSPENDED]).drop(columns=["close"]))
