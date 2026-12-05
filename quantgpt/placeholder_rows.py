"""停牌占位行（placeholder）的识别与标记 —— 方案A，全项目唯一口径实现。

背景（实测 2026-12-05，全量 mirror daily 8113 文件 / 18,791,095 行）：
2026 年有 37 行 ``open=high=low=0 且 volume=0``（close 保留前收，ETF 居多，另含少量股票），
另有 54 行 ``volume=0`` 但 ``open=high=low=close`` 冻结价（多为基金/货币ETF 停牌估值）。
这些行不是行情，而是停牌占位；它们会让 ``close > high`` 之类的 OHLC 校验报成"真异常"，
也会让 ``high-low``、振幅、日内区间类因子拿到 0 或错值。

口径（只有这一处实现，build_mirror / 面板重建 / 数据健康页共用）：
- ``ohl_zero``            : volume==0 且 open=high=low=0（close 可非零）。
                            已清洗过的 ``open/high/low=NaN 且 volume==0`` 同样算占位（保证重扫幂等）。
- ``zero_volume_frozen``  : volume==0 且 open=high=low=close>0（零成交的冻结价）。
- **正常一字板/涨跌停（open=high=low 且 volume>0）是合法交易，绝不标记**：全量实测这样的行有 83,607 行。
- ``volume==0`` 但价格既非全 0 也不是平坦冻结价的行 → 不标记，计入 ``unclassified_zero_volume`` 供人工核查。

标记动作（只标不改值）：
- 不删除任何行、不改变任何价格数值、不改变行序与列序；
- 仅对 ``ohl_zero`` 行把 open/high/low（含 q_open/q_high/q_low）置 NaN —— 因为 0 不是价格；
- close / q_close / raw_close 一律保留原值；``zero_volume_frozen`` 行的价格保留（冻结价本身就是上一交易日的延续）。
"""
from __future__ import annotations

from typing import Iterable, Sequence

import numpy as np
import pandas as pd

KIND_OHL_ZERO = "ohl_zero"
KIND_ZERO_VOLUME_FROZEN = "zero_volume_frozen"
PLACEHOLDER_KINDS: tuple[str, ...] = (KIND_OHL_ZERO, KIND_ZERO_VOLUME_FROZEN)

#: 标记为占位时置 NaN 的价格列（只对 ``ohl_zero`` 行；不存在的列自动跳过）。
NAN_PRICE_COLUMNS: tuple[str, ...] = ("open", "high", "low", "q_open", "q_high", "q_low")

#: 输出列名。
PLACEHOLDER_COLUMN = "is_placeholder"
KIND_COLUMN = "placeholder_kind"

#: 检测必需的价格/成交列（面板与镜像日线都满足：面板的 open/high/low/close 即 q_* 映射值）。
REQUIRED_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close", "volume")

#: 各 kind 的中文/英文说明（健康页与前端共用同一份文案来源）。
KIND_LABELS: dict[str, dict[str, str]] = {
    KIND_OHL_ZERO: {
        "zh": "停牌占位（开高低=0 且零成交，收盘保留）",
        "en": "Suspended placeholder (O=H=L=0 with zero volume, close kept)",
    },
    KIND_ZERO_VOLUME_FROZEN: {
        "zh": "零成交冻结价（开=高=低=收，无成交）",
        "en": "Zero-volume frozen price (O=H=L=C, no trades)",
    },
}
DEFINITION_ZH = ("停牌占位行：volume=0 且 (open=high=low=0 或 open=high=low=close 冻结价)；"
                 "一字板/涨跌停（volume>0）不算占位。占位行的开高低已置 NaN，收盘保留，不删除任何行。")


class PlaceholderSchemaError(ValueError):
    """输入帧缺少判定必需的列（不应该静默返回"没有占位"）。"""


def _numeric_column(df: pd.DataFrame, name: str) -> np.ndarray:
    if name not in df.columns:
        raise PlaceholderSchemaError(
            f"缺少列 {name!r}，占位判定需要 {', '.join(REQUIRED_COLUMNS)}")
    return pd.to_numeric(df[name], errors="coerce").to_numpy(dtype="float64")


def _columns(df: pd.DataFrame, overrides: dict) -> dict[str, str]:
    """允许调用方把判定映射到别的列名（例如用 raw_close 判定）。"""
    base = {name: name for name in REQUIRED_COLUMNS}
    base.update({k: v for k, v in overrides.items() if k in base and v})
    return base


def classify_frame(
    df: pd.DataFrame,
    *,
    open_col: str | None = None,
    high_col: str | None = None,
    low_col: str | None = None,
    close_col: str | None = None,
    volume_col: str | None = None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """逐行判定占位。返回 ``(flags, counts)``：

    - ``flags``：与 df 同索引的 DataFrame，含 ``is_placeholder``(bool) 与 ``placeholder_kind``(str, "" 表示非占位)；
    - ``counts``：``{"total", KIND_OHL_ZERO, KIND_ZERO_VOLUME_FROZEN, "unclassified_zero_volume"}``。
    """
    names = _columns(df, {"open_col": open_col, "high_col": high_col, "low_col": low_col,
                          "close_col": close_col, "volume_col": volume_col})
    missing = [name for name in REQUIRED_COLUMNS if name not in df.columns]
    if missing:
        raise PlaceholderSchemaError(
            f"缺少列 {', '.join(missing)}，占位判定需要 {', '.join(REQUIRED_COLUMNS)}")
    o = _numeric_column(df, names["open"])
    h = _numeric_column(df, names["high"])
    l = _numeric_column(df, names["low"])
    c = _numeric_column(df, names["close"])
    v = _numeric_column(df, names["volume"])

    zero_ohl = (o == 0) & (h == 0) & (l == 0)
    # 已被本工具清洗过的行（OHL=NaN 且零成交）仍然是占位行 —— 重扫必须幂等。
    nan_ohl = np.isnan(o) & np.isnan(h) & np.isnan(l)
    vol_zero = (v == 0) & ~np.isnan(v)
    kind_ohl_zero = vol_zero & (zero_ohl | nan_ohl)
    frozen_flat = (o == h) & (h == l) & (l == c) & (c > 0) & ~np.isnan(c)
    kind_frozen = vol_zero & ~kind_ohl_zero & frozen_flat
    is_placeholder = kind_ohl_zero | kind_frozen

    kinds = np.where(kind_ohl_zero, KIND_OHL_ZERO,
                     np.where(kind_frozen, KIND_ZERO_VOLUME_FROZEN, ""))
    flags = pd.DataFrame({PLACEHOLDER_COLUMN: is_placeholder,
                          KIND_COLUMN: kinds.astype(object)}, index=df.index)
    counts = {
        "total": int(is_placeholder.sum()),
        KIND_OHL_ZERO: int(kind_ohl_zero.sum()),
        KIND_ZERO_VOLUME_FROZEN: int(kind_frozen.sum()),
        "unclassified_zero_volume": int((vol_zero & ~is_placeholder).sum()),
    }
    return flags, counts


def placeholder_mask(df: pd.DataFrame, **column_overrides) -> pd.Series:
    """只要布尔掩码时的便捷入口。"""
    flags, _ = classify_frame(df, **column_overrides)
    return flags[PLACEHOLDER_COLUMN]


def placeholder_counts(df: pd.DataFrame, **column_overrides) -> dict[str, int]:
    _, counts = classify_frame(df, **column_overrides)
    return counts


def ensure_placeholder_column(df: pd.DataFrame) -> pd.DataFrame:
    """缺少 ``is_placeholder`` 的帧补一列全 False（已有列原样返回，不改值）。"""
    if PLACEHOLDER_COLUMN in df.columns:
        return df
    out = df.copy()
    out[PLACEHOLDER_COLUMN] = False
    return out


def mark_frame(
    df: pd.DataFrame,
    *,
    nan_columns: Sequence[str] = NAN_PRICE_COLUMNS,
    add_kind_column: bool = False,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """给帧加上 ``is_placeholder``，并把 ``ohl_zero`` 行的开高低置 NaN。

    不改行数、行序、close 与任何其它列的值；返回 ``(marked_frame, counts)``。
    """
    flags, counts = classify_frame(df)
    out = df.copy()
    out[PLACEHOLDER_COLUMN] = flags[PLACEHOLDER_COLUMN].to_numpy()
    if add_kind_column:
        out[KIND_COLUMN] = flags[KIND_COLUMN].to_numpy()
    ohl_zero_rows = (flags[KIND_COLUMN] == KIND_OHL_ZERO).to_numpy()
    if ohl_zero_rows.any():
        for col in nan_columns:
            if col in out.columns:
                arr = pd.to_numeric(out[col], errors="coerce").to_numpy(dtype="float64")
                arr[ohl_zero_rows] = np.nan
                out[col] = arr
    return out, counts


def unmarked_placeholder_rows(df: pd.DataFrame) -> int:
    """验收用：按口径应为占位、但 ``is_placeholder`` 不为 True 的行数（0 才算清洗完成）。"""
    flags, _ = classify_frame(df)
    if PLACEHOLDER_COLUMN not in df.columns:
        stored = pd.Series(False, index=df.index)
    else:
        stored = df[PLACEHOLDER_COLUMN].fillna(False).astype(bool)
    return int((flags[PLACEHOLDER_COLUMN] & ~stored).sum())


def summarize_frame(df: pd.DataFrame, *, sample_limit: int = 0) -> dict:
    """单帧的占位摘要（健康页/审计脚本可直接落 JSON）。"""
    flags, counts = classify_frame(df)
    out: dict = {
        "rows": int(len(df)),
        "placeholder_rows": counts["total"],
        "by_kind": {kind: counts[kind] for kind in PLACEHOLDER_KINDS},
        "unclassified_zero_volume": counts["unclassified_zero_volume"],
        "unmarked_placeholder_rows": unmarked_placeholder_rows(df),
    }
    if sample_limit and counts["total"]:
        picked = df.loc[flags[PLACEHOLDER_COLUMN].to_numpy()].head(sample_limit)
        out["samples"] = [
            {k: (None if pd.isna(val) else val) for k, val in row.items()}
            for row in picked.to_dict("records")
        ]
    return out


def iter_placeholder_flags(df: pd.DataFrame) -> Iterable[tuple[int, str]]:
    flags, _ = classify_frame(df)
    return iter(zip(flags.index, flags[KIND_COLUMN].tolist()))
