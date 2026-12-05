"""T12 报告过滤：任务列表的报告摘要提取 + 服务端过滤谓词。

列表接口（GET /api/v1/tasks）与前端 ResearchDashboard 共用这一份口径，
避免「前端算一套、后端算一套」。

摘要字段（挂在每条任务对象上，不改动 result 原文）：
  ls_sharpe     多空组合夏普（无量纲）
  ls_annual     多空组合年化收益，小数（0.12 = 12%）
  ic_mean       IC 均值（无 ic_mean 时回退 rank_ic_mean）
  ic_ir         ICIR
  turnover      换手率，小数（0.5 = 50%）
  max_drawdown  最大回撤幅度，正数（0.2 = 20%；quantstats 存的是负数，这里取幅度）
  score / grade 综合评分与评级（评级优先取 interpretation.rating）
  status / created_at / expression

取值纪律：**缺失一律 None，绝不用 0 冒充**。
- 不存在、None、NaN/Inf、bool、字符串、非 0-100 之外的非法评级 → None；
- 真实存在的 0 保留为 0.0（0 是合法指标值）。
过滤语义：某条数值条件被启用时，该指标为 None 的任务直接排除（而不是当作 0 参与比较）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

# 报告指标（数值）与随摘要一起返回的任务字段
METRIC_FIELDS = ("ls_sharpe", "ls_annual", "ic_mean", "ic_ir", "turnover", "max_drawdown", "score")
CONTEXT_FIELDS = ("grade", "status", "created_at", "expression")
SUMMARY_FIELDS = METRIC_FIELDS + CONTEXT_FIELDS

VALID_METRIC_FIELDS = ("ls_sharpe", "ls_annual", "ic_mean", "ic_ir", "turnover", "max_drawdown")

# 服务端过滤参数 → (摘要字段, 边界方向)。只接受这些参数，其它参数不参与报告过滤。
NUMERIC_FILTER_PARAMS: dict[str, tuple[str, str]] = {
    "min_ls_sharpe": ("ls_sharpe", "min"),
    "max_ls_sharpe": ("ls_sharpe", "max"),
    "min_ls_annual": ("ls_annual", "min"),
    "max_ls_annual": ("ls_annual", "max"),
    "min_ic": ("ic_mean", "min"),
    "max_ic": ("ic_mean", "max"),
    "min_ic_ir": ("ic_ir", "min"),
    "max_ic_ir": ("ic_ir", "max"),
    "max_turnover": ("turnover", "max"),
    "max_drawdown": ("max_drawdown", "max"),
    "min_score": ("score", "min"),
}

# 这些参数的上限本身不能是负数（幅度类指标）
NON_NEGATIVE_LIMITS = ("max_turnover", "max_drawdown")

# 成对出现的区间，必须 min <= max
INTERVAL_PAIRS = (
    ("min_ls_sharpe", "max_ls_sharpe"),
    ("min_ls_annual", "max_ls_annual"),
    ("min_ic", "max_ic"),
    ("min_ic_ir", "max_ic_ir"),
)

GRADE_VALUES = ("A", "B", "C", "D")


def _num(value: Any) -> float | None:
    """只有真正的数值才可用；bool/字符串/NaN/Inf 都算缺失。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        return None
    else:
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _first_num(*values: Any) -> float | None:
    for value in values:
        number = _num(value)
        if number is not None:
            return number
    return None


def _sub_dict(task: dict, key: str) -> dict:
    value = task.get(key)
    return value if isinstance(value, dict) else {}


def _grade_value(*candidates: Any) -> str | None:
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        grade = candidate.strip().upper()
        if grade in GRADE_VALUES:
            return grade
    return None


def extract_report_summary(task: Any) -> dict:
    """从任务对象（内存任务或 DB 任务转换来的 dict）提取报告摘要。

    只读：不修改 task，也不修改 task["result"]。字段缺失就是 None。
    """
    empty = {field: None for field in SUMMARY_FIELDS}
    if not isinstance(task, dict):
        return empty

    result = _sub_dict(task, "result")
    backtest_summary = _sub_dict(result, "backtest_summary")
    metrics = _sub_dict(result, "metrics")
    scoring = _sub_dict(result, "scoring")
    interpretation = _sub_dict(result, "interpretation")
    params = _sub_dict(result, "params") or _sub_dict(task, "params")

    drawdown = _num(metrics.get("max_drawdown"))
    expression = task.get("expression")
    if not isinstance(expression, str) or not expression:
        nested = params.get("expression")
        expression = nested if isinstance(nested, str) and nested else None
    created_at = task.get("created_at")
    if not isinstance(created_at, (str, int, float)):
        created_at = None

    return {
        "ls_sharpe": _num(backtest_summary.get("long_short_sharpe")),
        "ls_annual": _num(backtest_summary.get("long_short_annual")),
        "ic_mean": _first_num(backtest_summary.get("ic_mean"), backtest_summary.get("rank_ic_mean")),
        "ic_ir": _num(backtest_summary.get("ic_ir")),
        "turnover": _num(backtest_summary.get("turnover")),
        # 回撤按幅度暴露：quantstats 给的是负数，过滤与展示都按「回撤多大」理解
        "max_drawdown": None if drawdown is None else abs(drawdown),
        "score": _num(scoring.get("score")),
        "grade": _grade_value(interpretation.get("rating"), scoring.get("grade"),
                              backtest_summary.get("wq_rating")),
        "status": task.get("status"),
        "created_at": created_at,
        "expression": expression,
    }


def attach_report_summary(task: dict) -> dict:
    """把摘要字段平铺到返回的 task 对象上（返回同一个 dict，便于链式使用）。"""
    summary = extract_report_summary(task)
    task.update(summary)
    return task


def parse_report_filters(raw: Mapping[str, Any]) -> dict[str, Any]:
    """把 query 参数解析成过滤条件；非法参数抛 ValueError（路由转成 422）。

    空值（None / 空串）= 不限制。全部非法项一次性报出来，便于前端定位。
    """
    errors: list[str] = []
    filters: dict[str, Any] = {}

    grade_raw = raw.get("grade")
    if grade_raw is not None and str(grade_raw).strip():
        grade = str(grade_raw).strip().upper()
        if grade in GRADE_VALUES:
            filters["grade"] = grade
        else:
            errors.append("grade 只接受 A/B/C/D")

    for param, (_field, _kind) in NUMERIC_FILTER_PARAMS.items():
        raw_value = raw.get(param)
        if raw_value is None:
            continue
        if isinstance(raw_value, str) and not raw_value.strip():
            continue
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            errors.append(f"{param} 必须是数字")
            continue
        if math.isnan(value) or math.isinf(value):
            errors.append(f"{param} 必须是有限数字")
            continue
        if param in NON_NEGATIVE_LIMITS and value < 0:
            errors.append(f"{param} 是幅度上限，不能为负数")
            continue
        filters[param] = value

    for lo, hi in INTERVAL_PAIRS:
        if lo in filters and hi in filters and filters[lo] > filters[hi]:
            errors.append(f"{lo} 不能大于 {hi}")

    if errors:
        raise ValueError("；".join(errors))
    return filters


def matches_report_filters(summary: Mapping[str, Any], filters: Mapping[str, Any]) -> bool:
    """一条任务是否命中全部已启用的条件（AND）。不修改入参。"""
    wanted_grade = filters.get("grade")
    if wanted_grade is not None:
        if summary.get("grade") != wanted_grade:
            return False
    for param, (field, kind) in NUMERIC_FILTER_PARAMS.items():
        if param not in filters:
            continue
        value = summary.get(field)
        if value is None:
            # 指标缺失不参与比较：启用了该条件就排除
            return False
        limit = filters[param]
        if kind == "min" and value < limit:
            return False
        if kind == "max" and value > limit:
            return False
    return True


def apply_report_filters(items: list[dict], filters: Mapping[str, Any]) -> list[dict]:
    """对已合并的任务列表应用报告过滤（在分页之前）。"""
    if not filters:
        return list(items)
    return [item for item in items if matches_report_filters(extract_report_summary(item), filters)]
