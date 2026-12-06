"""基准解析 —— QuantGPT
Copyright (c) 2026 Miasyster. Licensed under the MIT License.
https://github.com/Miasyster/QuantGPT

计划 v2 §4 / 决策 1：**基准只在这里解析**（routes/backtest_tasks.py、
routes/iteration_routes.py、mcp_server.py 三个入口都调它），解析结果写进任务 params，
再由 `market_data.fetch_benchmark_returns(benchmark=...)` 显式取数 —— 底层不再有默认基准，
「请求层默认 sh000001 / 底层默认 hs300」的双默认就此消除。

规则（按序，与计划 §4 逐条对应）：
1. `requested` 非空且 != ``auto`` ⇒ 直接使用（显式选择优先），source="explicit"；
   名字必须落在 profile 的 pairing.values ∪ reference_only 内，否则抛错（不静默换基准）。
2. 否则 `universe` 在 `benchmark_policy.pairing` 内 ⇒ 用配对值，source="paired"。
3. 否则 ⇒ `fallback_when_unpaired`，source="fallback"，并 logger.warning。
4. `sh000001`（上证指数）只在 reference_only 里：它**永不因缺省生效**，只有显式传才用。

历史任务的 params.benchmark 不追溯：已写死的值就是它的显式选择，照原值跑。
"""

from __future__ import annotations

import logging
from typing import Any

from .eval_profile import DEFAULT_PROFILE, EvalProfile

logger = logging.getLogger(__name__)

__all__ = [
    "AUTO",
    "SOURCE_EXPLICIT",
    "SOURCE_PAIRED",
    "SOURCE_FALLBACK",
    "allowed_benchmarks",
    "describe_benchmark_source",
    "resolve_benchmark",
]

#: 请求里表示「随股票池解析」的取值（界面「自动（随股票池）」、MCP 默认）。
AUTO = "auto"

SOURCE_EXPLICIT = "explicit"
SOURCE_PAIRED = "paired"
SOURCE_FALLBACK = "fallback"

_SOURCE_LABELS: dict[str, str] = {
    SOURCE_EXPLICIT: "显式选择",
    SOURCE_PAIRED: "随股票池配对",
    SOURCE_FALLBACK: "未配对回退",
}


def _as_name(value: Any, field: str) -> str:
    """None/空串 → ""（表示未指定）；其它非字符串直接抛错（不猜）。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串或 null / must be a string or null: {value!r}")
    return value.strip()


def allowed_benchmarks(profile: EvalProfile | None = None) -> set[str]:
    """这个口径允许出现的基准名（不含 ``auto``）。"""
    bp = (profile or DEFAULT_PROFILE).benchmark_policy
    return set(bp.pairing.values()) | set(bp.reference_only)


def resolve_benchmark(
    universe: str | None,
    requested: str | None,
    profile: EvalProfile | None = None,
) -> tuple[str, str]:
    """解析这条任务真正使用的基准 → ``(benchmark_name, source)``。

    Args:
        universe: 股票池名（hs300/zz500/csi500/csi1000/sz50/…）。
        requested: 用户显式传的基准；None / 空串 / ``"auto"`` 都算「没指定」。
        profile: 这条任务冻结的评价口径（读它的 benchmark_policy）；None 用内置默认。

    Returns:
        (基准名, 来源) —— 来源 ∈ {explicit, paired, fallback}，落进 params.benchmark_source，
        让每条结果都能说明「这个基准是哪来的」。

    Raises:
        ValueError: 显式指定的基准名不在该口径允许的基准里（中英双语）。
    """
    profile = profile or DEFAULT_PROFILE
    bp = profile.benchmark_policy

    requested_name = _as_name(requested, "benchmark")
    if requested_name and requested_name != AUTO:
        allowed = allowed_benchmarks(profile)
        if requested_name not in allowed:
            raise ValueError(
                f"基准 {requested_name!r} 不在本口径允许的基准里（{sorted(allowed)}）；"
                f"要随股票池请用 {AUTO!r}"
                f" / benchmark {requested_name!r} is not allowed by this profile {sorted(allowed)};"
                f" use {AUTO!r} to follow the universe"
            )
        return requested_name, SOURCE_EXPLICIT

    universe_name = _as_name(universe, "universe")
    paired = bp.pairing.get(universe_name)
    if paired:
        return paired, SOURCE_PAIRED

    fallback = bp.fallback_when_unpaired
    logger.warning(
        "股票池 %s 没有配对的基准，按 benchmark_policy.fallback_when_unpaired 回退到 %s"
        "（sh000001 只在显式选择时生效）",
        universe_name or "(未指定)", fallback,
    )
    return fallback, SOURCE_FALLBACK


def describe_benchmark_source(source: str) -> str:
    """来源的中文说明（日志/界面用；未知来源原样返回，不抛错）。"""
    return _SOURCE_LABELS.get(source, source)
