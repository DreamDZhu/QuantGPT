"""T11 因子分类器：从表达式里的算子/字段推断因子类型。

六类固定：动量 momentum / 反转 reversal / 波动率 volatility / 量价 volume_price /
基本面 fundamental / 自定义 custom。分类只是「建议」——用户可以手动覆盖，
API 把 category_source 标成 manual 后不会再被自动推断改动。

规则（纯字符串规则，不做语法校验，不联网）：

1. 取标识符 token：``[a-z][a-z0-9_]*``，下划线再拆一层（``pe_ratio`` → ``pe`` + ``ratio``）。
   整词命中规则时不再拆词，避免 ``ts_std`` 被同时计成 ``ts_std`` 和 ``std`` 两次证据。
2. 每个命中 token 有权重：决定信号性质的算子/字段 = 2；只做横截面归一化的
   rank/zscore 类算子 = 1（它们本身不构成某一类信号）；收益/涨跌输入字段 = 1。
   起始负号（``-x``）= 显式反转，单独计 3（``-X`` 与 ``X`` 必须落到不同类别）。
3. 各类别证据求和，取最高者；并列时按 CATEGORY_PRIORITY 决出——证据更具体的优先：
   基本面字段 > 波动率算子 > 量价字段 > 显式反转 > 动量（rank 这类通用算子垫底）。
4. 置信度 = 0.40 + 0.50 × (最高证据 / 全部证据)，四舍五入两位。
   推论：只有一族证据时恒为 0.90；混入外来证据必然更低；无任何命中 → custom 0.30。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

CATEGORIES: tuple[str, ...] = (
    "momentum",
    "reversal",
    "volatility",
    "volume_price",
    "fundamental",
    "custom",
)

#: 证据并列时的优先级（custom 不参与并列，它是「没有任何证据」的兜底）
CATEGORY_PRIORITY: tuple[str, ...] = (
    "fundamental",
    "volatility",
    "volume_price",
    "reversal",
    "momentum",
)

LEADING_NEGATION_WEIGHT = 3
NO_EVIDENCE_CONFIDENCE = 0.30
_MAX_CONFIDENCE = 0.90

_TOKEN_WEIGHTS: dict[str, dict[str, int]] = {
    "momentum": {
        # 信号算子
        "ts_delta": 2,
        "ts_returns": 2,
        "momentum": 2,
        "ts_rank": 2,
        "days_since_high": 2,
        "breakout": 2,
        # 横截面归一化算子：单独出现时才算动量，权重最低
        "rank": 1,
        "group_rank": 1,
        "zscore": 1,
        "normalize": 1,
        "quantile": 1,
        # 收益 / 涨跌输入
        "returns": 1,
        "return": 1,
        "pct_change": 1,
        "pctchg": 1,
        "chg": 1,
    },
    "reversal": {
        "negative": 2,
        "negate": 2,
        "neg": 2,
        "reverse": 2,
        "reversal": 2,
        "revert": 2,
        "mean_revert": 2,
        "overbought": 2,
        "oversold": 2,
        "rsi": 2,
        "反转": 2,
        "超买": 2,
    },
    "volatility": {
        "ts_std": 2,
        "std": 2,
        "stddev": 2,
        "stdev": 2,
        "volatility": 2,
        "variance": 2,
        "var": 2,
        "amplitude": 2,
        "vol": 1,
    },
    "volume_price": {
        "volume": 2,
        "amount": 2,
        "amt": 2,
        "turnover": 2,
        "vwap": 2,
        "vol_ratio": 2,
        "volume_ratio": 2,
        "avg_volume": 2,
        "avg_amount": 2,
        "money_flow": 2,
        "order_flow": 2,
        "vol_price": 2,
    },
    "fundamental": {
        "pe": 2,
        "pb": 2,
        "ps": 2,
        "pcf": 2,
        "roe": 2,
        "roa": 2,
        "eps": 2,
        "bps": 2,
        "assets": 2,
        "income": 2,
        "revenue": 2,
        "profit": 2,
        "net_profit": 2,
        "dividend": 2,
        "margin": 2,
        "equity": 2,
        "liabilities": 2,
        "cashflow": 2,
        "book_value": 2,
        "fundamental": 2,
        "market_cap": 2,
        "total_mv": 2,
        "float_mv": 2,
        "shares": 1,
        "mv": 1,
    },
}

_IDENTIFIER_RE = re.compile(r"[a-z][a-z0-9_]*|[一-鿿]+")


@dataclass(frozen=True)
class Classification:
    """一次自动推断的结果。``matched`` 是参与计分的 token，供 UI 解释归类理由。"""

    category: str
    confidence: float
    matched: tuple[str, ...] = ()
    evidence: dict[str, int] | None = None


def is_valid_category(value: object) -> bool:
    """严格校验：只接受 canonical key（大小写容错交给 normalize_category）。"""
    return isinstance(value, str) and value in CATEGORIES


def normalize_category(value: object) -> str | None:
    """把用户传来的分类规范化成 canonical key；非法返回 None。"""
    if not isinstance(value, str):
        return None
    candidate = value.strip().lower()
    return candidate if candidate in CATEGORIES else None


def classify_expression(expression: str) -> Classification:
    """按算子/字段规则推断因子类别，并给出置信度。"""
    text = (expression or "").strip().lower()
    evidence: dict[str, int] = {}
    matched: list[str] = []

    if text.lstrip().startswith("-"):
        evidence["reversal"] = evidence.get("reversal", 0) + LEADING_NEGATION_WEIGHT
        matched.append("leading_negative")

    for identifier in _IDENTIFIER_RE.findall(text):
        direct = _token_weight(identifier)
        if direct is not None:
            category, weight = direct
            evidence[category] = evidence.get(category, 0) + weight
            matched.append(identifier)
            continue
        # 整词没命中才拆下划线（pe_ratio → pe）
        for part in identifier.split("_"):
            if not part:
                continue
            part_hit = _token_weight(part)
            if part_hit is None:
                continue
            category, weight = part_hit
            evidence[category] = evidence.get(category, 0) + weight
            matched.append(part)

    if not evidence:
        return Classification(
            category="custom",
            confidence=NO_EVIDENCE_CONFIDENCE,
            matched=(),
            evidence={},
        )

    best = _pick_category(evidence)
    total = sum(evidence.values())
    confidence = round(0.40 + 0.50 * (evidence[best] / total), 2)
    return Classification(
        category=best,
        confidence=min(confidence, _MAX_CONFIDENCE),
        matched=tuple(matched),
        evidence=dict(evidence),
    )


def _token_weight(token: str) -> tuple[str, int] | None:
    for category in CATEGORY_PRIORITY:
        weight = _TOKEN_WEIGHTS[category].get(token)
        if weight is not None:
            return category, weight
    return None


def _pick_category(evidence: dict[str, int]) -> str:
    """取证据最高者；并列时按 CATEGORY_PRIORITY（更具体的证据优先）。"""
    best_weight = max(evidence.values())
    for category in CATEGORY_PRIORITY:
        if evidence.get(category) == best_weight:
            return category
    return "custom"
