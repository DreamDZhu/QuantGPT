"""Shared validation constants, Pydantic validators, and common data-fetching helpers.

Centralises universe / date / benchmark validation so route modules
can import instead of re-defining.

日期口径（T10）:
- 因子研究下限 :data:`FACTOR_RESEARCH_MIN_DATE` = 2014-01-01（星耀分钟/成分与本地
  60m 镜像都从 2014 起，早于它的区间没有数据可用）——**早于它就拒绝**。
- **没有区间上限**（旧的 10 年上限已取消）：长区间只给 :func:`date_range_hint`
  这类性能提示，不阻止提交。
- 默认结束日 = 本地最新行情交易日，一律从 stockdb 镜像元数据
  （``QUANTGPT_MIRROR_DIR/meta.json`` 的 ``codes[*].last``）读出，**不写死日期**。
"""

import json
import logging
import os
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ---- Constants ----

VALID_UNIVERSES = {"small_scale", "hs300", "sz50", "csi500", "zz500", "csi1000", "csi2000"}
VALID_BENCHMARKS = {"sh000001", "hs300", "zz500", "csi1000", "sz50"}
#: 基准字段里表示「随股票池配对解析」的取值（计划 v2 决策 1）。null / 缺省与它等价。
BENCHMARK_AUTO = "auto"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: 因子研究最早日期：早于它的开始日期一律拒绝（文案里必须出现这个日期本身）。
FACTOR_RESEARCH_MIN_DATE = "2014-01-01"

#: 超过这个年数只提示性能，不阻止提交。
LONG_RANGE_HINT_YEARS = 10

#: 镜像根目录（与 market_data / routes.data_health 同一口径）。
DEFAULT_MIRROR_DIR = r"G:/ptrade/data/mirror"


# ---- Reusable Pydantic validators ----
# Usage:  _validate_date = field_validator("start_date", "end_date")(validate_date_format)
#         _validate_universe = field_validator("universe")(validate_universe_value)

def validate_date_format(cls, v: str | None) -> str | None:  # noqa: N805 (Pydantic convention)
    """Ensure date matches YYYY-MM-DD and is a real calendar date."""
    if v is None:
        return v
    if not _DATE_RE.match(v):
        raise ValueError("日期格式必须为 YYYY-MM-DD")
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"无效日期: {v}")
    return v


def validate_universe_value(cls, v: str) -> str:  # noqa: N805
    if v not in VALID_UNIVERSES:
        raise ValueError(f"universe 必须是 {VALID_UNIVERSES} 之一")
    return v


def validate_benchmark_value(cls, v: str | None) -> str | None:  # noqa: N805
    """基准字段：显式基准名、``"auto"``（随股票池）或 null（等价于 auto）都合法。

    T23(P3)/决策 1：请求层不再写死默认基准。这里只做**名字**校验，
    「哪个基准真正生效」由 :func:`quantgpt.benchmark_policy.resolve_benchmark` 决定。
    """
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if not v or v == BENCHMARK_AUTO:
            return BENCHMARK_AUTO
    if v not in VALID_BENCHMARKS:
        raise ValueError(
            f"benchmark 必须是 {sorted(VALID_BENCHMARKS)} 之一，或用 {BENCHMARK_AUTO}/null 随股票池配对"
        )
    return v


def validate_lang(cls, v: str | None) -> str:  # noqa: N805 (Pydantic convention)
    """报告语言：只接受 zh / en（含常见区域写法），缺省 **zh**（界面默认语言）。

    未知语言直接 422，不静默回退：语言错了报告就错了，没人会事后发现。
    """
    from .report_i18n import normalize_lang

    try:
        return normalize_lang(v)
    except ValueError as exc:
        raise ValueError(str(exc)) from None


def validate_factor_research_start(cls, v: str) -> str:  # noqa: N805
    """开始日期不得早于 :data:`FACTOR_RESEARCH_MIN_DATE`（格式错误交给日期格式校验）。"""
    if v is None:
        return v
    try:
        parsed = datetime.strptime(str(v), "%Y-%m-%d").date()
    except ValueError:
        return v  # 交给 validate_date_format 报错，避免两条互斥的 422 文案
    if parsed < datetime.strptime(FACTOR_RESEARCH_MIN_DATE, "%Y-%m-%d").date():
        raise ValueError(
            f"因子研究最早 {FACTOR_RESEARCH_MIN_DATE}（开始日期 {v} 早于该日，无可用数据）"
        )
    return v


# ---- 日期口径（区间校验 / 性能提示 / 默认结束日）----

def today_iso() -> str:
    return date.today().strftime("%Y-%m-%d")


def mirror_root() -> Path:
    """镜像根目录：每次调用都读环境变量（测试可重定向，不缓存进程启动时的值）。"""
    return Path(os.environ.get("QUANTGPT_MIRROR_DIR") or DEFAULT_MIRROR_DIR)


def iso_date(value: Any) -> str | None:
    """``20261204`` / ``'20261204'`` / ``'2026-12-04'`` → ``'YYYY-MM-DD'``；无法解析 → None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    digits = re.sub(r"\D", "", str(value))
    if len(digits) != 8:
        return None
    try:
        return datetime.strptime(digits, "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def latest_data_date(mirror_dir: Any | None = None) -> str | None:
    """本地最新行情交易日 ``'YYYY-MM-DD'`：读 stockdb 镜像 ``meta.json`` 的 ``codes[*].last``。

    镜像缺失 / meta 读不出 / 没有任何 ``last`` ⇒ **None**（调用方自行决定回退），
    本函数绝不猜一个写死的日期。
    """
    root = Path(mirror_dir) if mirror_dir is not None else mirror_root()
    meta_path = root / "meta.json"
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("镜像 meta.json 不可读 %s: %s", meta_path, exc)
        return None
    if not isinstance(meta, dict):
        return None

    latest: date | None = None
    codes = meta.get("codes")
    if not isinstance(codes, dict):
        return None
    for info in codes.values():
        if not isinstance(info, dict):
            continue
        iso = iso_date(info.get("last"))
        if iso is None:
            continue
        when = datetime.strptime(iso, "%Y-%m-%d").date()
        if latest is None or when > latest:
            latest = when
    return latest.strftime("%Y-%m-%d") if latest else None


def default_end_date() -> str:
    """默认结束日 = 本地最新数据日；镜像不可用时退回今天（明确回退，不是写死的历史日期）。"""
    return latest_data_date() or today_iso()


def _parse_range(start: str | None, end: str | None) -> tuple[date, date] | None:
    if not start or not end:
        return None
    try:
        d_start = datetime.strptime(str(start), "%Y-%m-%d").date()
        d_end = datetime.strptime(str(end), "%Y-%m-%d").date()
    except ValueError:
        return None
    return d_start, d_end


def date_range_error(start: str | None, end: str | None) -> str | None:
    """回测区间的**硬**校验：返回失败文案，``None`` 表示通过。

    保留：格式必须是 YYYY-MM-DD、``start < end``、``start >= FACTOR_RESEARCH_MIN_DATE``。
    取消：旧的 10 年上限（长区间只走 :func:`date_range_hint`，不阻止提交）。
    """
    if not start or not end:
        return None
    parsed = _parse_range(start, end)
    if parsed is None:
        return "日期格式必须为 YYYY-MM-DD"
    d_start, d_end = parsed
    if d_start >= d_end:
        return "开始日期必须早于结束日期"
    minimum = datetime.strptime(FACTOR_RESEARCH_MIN_DATE, "%Y-%m-%d").date()
    if d_start < minimum:
        return f"因子研究最早 {FACTOR_RESEARCH_MIN_DATE}（开始日期 {start} 早于该日，无可用数据）"
    return None


def date_range_hint(start: str | None, end: str | None) -> str | None:
    """长区间的性能提示文案：**只提示，不阻止提交**（返回 ``None`` = 无需提示）。"""
    parsed = _parse_range(start, end)
    if parsed is None:
        return None
    d_start, d_end = parsed
    if d_start >= d_end:
        return None
    years = (d_end - d_start).days / 365.25
    if years < LONG_RANGE_HINT_YEARS:
        return None
    return (
        f"区间 {d_start:%Y-%m-%d} → {d_end:%Y-%m-%d}（约 {years:.1f} 年）：数据量较大，"
        "单因子回测耗时随区间线性增长（全区间约 12 年，分钟级取数与验证层都会变慢）；"
        "可先用 2-3 年短区间验证因子方向，再跑全区间。"
    )


# ---- Common data-fetching helper ----

def fetch_market_data(universe: str, start_date: str, end_date: str):
    """Fetch market data for the given universe and date range.

    Uses the rolling monthly point-in-time universe by default; inactive rows
    carry ``in_universe=False`` and are filtered by the backtest engine.

    Returns:
        (market_df, stock_codes) tuple.

    Raises:
        ValueError: If no data is fetched.
    """
    from .market_data import fetch_universe_market_data
    market_df, stock_codes = fetch_universe_market_data(
        universe, start_date, end_date, rolling=True
    )

    if market_df is None or len(market_df) == 0:
        raise ValueError("未获取到行情数据")
    return market_df, stock_codes
