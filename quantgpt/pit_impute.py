"""T16 可选的行业内中位数填充（默认关闭：``QUANTGPT_PIT_IMPUTE=none``）。

PIT 面板的缺失一律保留 NaN：``rank / zscore / ts_* / IC`` 本来就跳过 NaN，所以缺值不会
污染算子，只是该股票在该截面不参与。**只有**在确实需要稠密矩阵的路径（回归、需要每只票
都有值的模型）才打开本模块的填充。

口径（用户已确认，见 ``G:/ptrade/reports/计划_PIT缺失值策略_v1.md``）：

- 分组 = **(交易日 × 申万一级行业)**：同一行业同一天的股票互相填，**绝不跨行业**，也绝不
  跨日期；中位数取该组内**已有有效值**（NaN 不参与、也不被填掉）。
- 金融业单独一组：``sw1 ∈ {银行, 非银金融}``（:data:`quantgpt.fundamental_history.FINANCIAL_SW1`
  与派生层同一判定）合并成一个组，避免银行/券商互相之间再切小样本；它们不与任何非金融
  行业互相填。
- 没有行业映射的股票（映射表里没有这个 code）不填，保持 NaN——不做"全市场均值"兜底。
- 某个组当天没有任何有效值 ⇒ 仍然 NaN。
- 填充值必须**可识别**：函数同时返回 ``imputed_mask``（与输入帧同索引的 bool Series），
  调用方可以据此把填充样本从 IC/分组检验里排除（引擎的 IC 目前不自动排除，需要时按标记
  自行排除）。

环境变量：``QUANTGPT_PIT_IMPUTE=none``（默认）| ``industry_median``。默认策略下
:func:`apply_impute_policy` 原样返回，本模块不会被引擎调用。

本模块只读行业映射（:func:`quantgpt.fundamental_history.load_industry_map`），不改面板、
不改数据文件、不引入依赖。
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Iterable

import pandas as pd

from .fundamental_history import _is_financial_industry, _norm_code, load_industry_map

logger = logging.getLogger(__name__)

__all__ = [
    "IMPUTE_NONE",
    "IMPUTE_INDUSTRY_MEDIAN",
    "FINANCIAL_GROUP",
    "impute_policy",
    "industry_group",
    "impute_industry_median",
    "apply_impute_policy",
]

IMPUTE_NONE = "none"
IMPUTE_INDUSTRY_MEDIAN = "industry_median"

#: 金融类申万一级行业合并后的组名（与 FINANCIAL_SW1 同一判定）。
FINANCIAL_GROUP = "金融"

_CODE6_RE = re.compile(r"\d{6}")


def impute_policy() -> str:
    """``QUANTGPT_PIT_IMPUTE``（默认 ``none``）。非法值按 ``none`` 处理并记日志。"""
    raw = (os.environ.get("QUANTGPT_PIT_IMPUTE") or "").strip().lower()
    if not raw:
        return IMPUTE_NONE
    if raw in (IMPUTE_NONE, IMPUTE_INDUSTRY_MEDIAN):
        return raw
    logger.warning("[pit_impute] QUANTGPT_PIT_IMPUTE=%r 不是 none|industry_median，按 none 处理", raw)
    return IMPUTE_NONE


def industry_group(sw1: Any) -> str | None:
    """申万一级行业 → 填充分组名。金融类合并为 :data:`FINANCIAL_GROUP`；未知行业 → None（不填）。"""
    text = str(sw1 or "").strip()
    if not text or text.lower() in ("none", "nan", "unknown"):
        return None
    if _is_financial_industry(text):
        return FINANCIAL_GROUP
    return text


def _digits6(value: Any) -> str | None:
    match = _CODE6_RE.search(str(value if value is not None else ""))
    if match:
        return match.group(0)
    return _norm_code(value)


def _industry_lookup(industry_df: Any) -> dict[str, str]:
    """industry_df（或默认 :func:`load_industry_map`）→ {6 位裸码: 分组名}。"""
    if industry_df is None:
        industry_df = load_industry_map()
    if industry_df is None or len(industry_df) == 0:
        return {}
    frame = industry_df
    code_col = next((c for c in ("stock_code", "code") if c in frame.columns), None)
    industry_col = next((c for c in ("sw1", "industry") if c in frame.columns), None)
    if code_col is None or industry_col is None:
        logger.warning("[pit_impute] 行业映射缺少 stock_code/sw1 列，跳过填充：%s", list(frame.columns))
        return {}
    lookup: dict[str, str] = {}
    for code, sw1 in zip(frame[code_col], frame[industry_col]):
        key = _digits6(code)
        if not key:
            continue
        group = industry_group(sw1)
        if group:
            lookup[key] = group
    return lookup


def impute_industry_median(
    frame: pd.DataFrame,
    industry_df: Any = None,
    *,
    value_col: str = "value",
    code_col: str = "code",
    date_col: str = "trade_date",
    indicator_col: str | None = "indicator",
) -> tuple[pd.DataFrame, pd.Series]:
    """按 (交易日 × 申万一级行业，金融单独组) 的中位数填 NaN，返回 ``(filled_frame, imputed_mask)``。

    ``frame`` 是长表：必须含 ``code / trade_date / value``；带 ``indicator`` 列时按指标分别
    分组（不同指标互不混填）。``imputed_mask`` 与输入帧同索引，True=这一格是填出来的。
    输入帧不被修改（返回副本）；原有有效值一个都不动。
    """
    if frame is None or len(frame) == 0:
        empty = pd.DataFrame(columns=list(frame.columns) if frame is not None else [])
        return empty, pd.Series(dtype=bool, name="imputed")
    missing = [c for c in (code_col, date_col, value_col) if c not in frame.columns]
    if missing:
        raise ValueError(
            f"填充需要列 {missing}（required columns {missing}）；实际列 {list(frame.columns)}"
        )

    lookup = _industry_lookup(industry_df)
    work = frame.copy()
    work["_impute_code"] = work[code_col].map(_digits6)
    work["_impute_group"] = work["_impute_code"].map(lookup)

    group_keys: list[str] = [date_col, "_impute_group"]
    if indicator_col and indicator_col in work.columns:
        group_keys.insert(0, indicator_col)

    values = pd.to_numeric(work[value_col], errors="coerce")
    work[value_col] = values
    # transform('median') 天然跳过 NaN：组内没有任何有效值 → 中位数是 NaN → 不填
    medians = work.groupby(group_keys, dropna=False)[value_col].transform("median")
    mask = values.isna() & medians.notna() & work["_impute_group"].notna()
    work[value_col] = values.where(~mask, medians)

    filled = work.drop(columns=["_impute_code", "_impute_group"])
    imputed = pd.Series(mask.to_numpy(dtype=bool), index=frame.index, name="imputed")
    if int(imputed.sum()):
        logger.info("[pit_impute] industry_median：填了 %s/%s 格（分组 %s 个）",
                    int(imputed.sum()), len(imputed), int(work.loc[mask, "_impute_group"].nunique()))
    return filled, imputed


def apply_impute_policy(
    frame: pd.DataFrame,
    industry_df: Any = None,
    *,
    value_col: str = "value",
    code_col: str = "code",
    date_col: str = "trade_date",
    indicator_col: str | None = "indicator",
    policy: str | None = None,
) -> tuple[pd.DataFrame, pd.Series]:
    """按 :data:`QUANTGPT_PIT_IMPUTE` 决定是否填充。默认 ``none`` → 原样返回 + 全 False 标记。"""
    chosen = (policy or impute_policy())
    if frame is None or len(frame) == 0:
        empty = pd.DataFrame(columns=list(frame.columns) if frame is not None else [])
        return empty, pd.Series(dtype=bool, name="imputed")
    if chosen != IMPUTE_INDUSTRY_MEDIAN:
        untouched_mask = pd.Series(False, index=frame.index, name="imputed")
        return frame.copy(), untouched_mask
    return impute_industry_median(
        frame, industry_df,
        value_col=value_col, code_col=code_col, date_col=date_col, indicator_col=indicator_col,
    )
