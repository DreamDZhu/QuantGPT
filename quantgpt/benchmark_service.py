"""星耀基准指数服务（T3）——基准指数日K 与日收益的**权威拉取 + 本地增量缓存**。

为什么需要它：旧链路（``market_data.fetch_benchmark_returns``）依赖 baostock / rqdatac，
baostock 已被拉黑冻结、rqdatac 多数部署没有许可，基准收益序列经常取不到。
星耀 ``/v1/kline`` 对指数日K 已实测可用且**三指数不串数据**（2026-12-04 收盘
000300.SH=4005.79、000905.SH=6415.04、000852.SH=6070.00），指数本身无复权口径
（服务端只支持 ``adjust=bfq``，指数不需要复权）。

实测事实（2026-12-05，``POST /v1/kline {codes:["000300.SH"],period:"day",source:"sdk"}``）：

- 行字段 ``{code, open, high, low, close, volume, amount, date, is_final}``；
  ``code`` 是 **6 位裸码**（``000300``），``date`` 是 ``"YYYY-MM-DD"``（周期起点=该交易日）。
- ``source="sdk"`` 可取 **2023 年之前**的日线（实测 2014 年 n=245）；``source="db"`` 只到 2023-01-03。
  ⇒ 基准服务固定用 ``source="sdk"``，才拿得到长历史。
- 单次区间上限 **366 个自然日**（日K 宽松些，实测 518 天可返回），本服务保守地按
  :data:`MAX_WINDOW_DAYS` = 360 天分段。

设计约定（调用方需要知道的语义）：

1. **失败一律抛 :class:`BenchmarkServiceError`**（不返回 None）：网络/超时/``ok:false``、
   ``truncated=true``、``n`` 与行数不符、返回的 ``code`` 与请求不一致（防串数据）、
   全区间无有效行 —— 都抛错且不落盘，由调用方（``market_data``）回退旧链路。
2. **缓存**：``data/benchmark_xingyao/{canonical}.parquet``，列 ``(trade_date, close, ret)``
   （与旧 ``data/benchmark/benchmark_*.parquet`` 的 ``daily_return`` 同义，仅列名换成 ``ret``）。
   增量合并：只补**未被缓存覆盖**的窗口；同一天重复 ⇒ **后到的新值覆盖旧值**（上游修订）；
   每次合并后**全量重算 ret**，然后原子写（临时文件 + ``os.replace``），写坏了旧缓存原样保留。
3. **ret 口径**：``ret = close.pct_change()`` 在**完整连续序列**上计算。
   首行策略：只有当该行是缓存里**整条序列真正的第一根**（前面没有任何已缓存交易日）时
   ``ret`` 保留 NaN；否则首行 ret 是真实值——因此每个拉取窗口都会向前多要
   :data:`FETCH_OVERLAP_DAYS` 天，保证请求区间首行可算。
4. **别名**：``csi500`` 与 ``zz500`` 是同一指数（000905.SH），共用同一份缓存文件
   ``zz500.parquet``，不产生两份可能不一致的数据。
5. **基准口径（T10 落地、T23 收紧）**：``sh000001``（上证指数，**对照基准**：只有显式
   选择才生效，不再是任何入口的缺省）与 ``sz50``（上证50）已纳入并各自
   独占一份缓存（``sh000001.parquet`` / ``sz50.parquet``）。未纳入的基准（``csi2000``）
   直接抛错 ⇒ 调用方走旧链路，旧行为不变。
6. **中证全指（T26/P6）**：``full_market`` → ``000985.SH``，别名 ``csi_all`` 同指，共用同一份
   缓存 ``full_market.parquet``。**实测覆盖只有 2013-01-04..2016-06-13**：``source="sdk"`` 对
   000985 从 2016-06-14 起一律返回 ``missing=["000985"]``（day/week/month 三种 period 一致），
   ``source="db"`` 则把它**解析成 000985.SZ 个股**（实测 close 14~24）。所以这条基准目前只能
   支撑 2013–2016 的窗口；``full_market`` 股票池尚未存在（配对见 ``benchmark_policy``，
   待 universe 支持）。
7. **点位下界校验（防裸码串指）**：星耀日K 的 ``code`` 只有 6 位裸码，而
   ``000985.SH``（中证全指）与 ``000985.SZ``（南京熊猫）、``000001.SH``（上证指数）与
   ``000001.SZ``（平安银行）裸码相同 —— 实测 ``source="db"`` 对 ``000001.SH`` 直接返回平安银行
   （2024-01 收盘 9.21）。因此除了**请求码与返回码一致**，还要校验收盘点位量级
   （:data:`MIN_PLAUSIBLE_INDEX_CLOSE`）：过半行低于下界 ⇒ 判定取到的是同名个股，抛错不落盘。

用法::

    from quantgpt import benchmark_service

    df = benchmark_service.get_benchmark("hs300", "2024-01-01", "2024-12-31")   # 缓存优先
    series = df.set_index("trade_date")["ret"].dropna()
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from datetime import date as _date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import pandas as pd

from .xingyao_client import XingYao, XingYaoError

logger = logging.getLogger(__name__)

__all__ = [
    "INDEX_CODES",
    "MAX_WINDOW_DAYS",
    "MIN_PLAUSIBLE_INDEX_CLOSE",
    "BenchmarkServiceError",
    "base_url",
    "cache_dir",
    "cache_path",
    "canonical_name",
    "get_benchmark",
    "load_cache",
    "normalize_date",
    "trim",
    "windows",
]

DEFAULT_BASE_URL = "http://localhost:8686"

#: 已实测验证过的指数（csi2000 未验证 → 不纳入，调用方回退旧链路）。
#: T10 新增两个基准：``sh000001`` = 上证指数 000001.SH（T23 起为对照基准，实测 2026-12-04 收盘
#: 3618.689）、``sz50`` = 上证50 000016.SH（实测同日 2822.697）。
#: ⚠ 裸码冲突：000001.SH（上证指数）与 000001.SZ（平安银行）去掉后缀后都是 ``000001``，
#: 星耀日K 的 ``code`` 字段只给裸码 ⇒ 只能靠**请求侧带交易所后缀**保证取到指数；
#: 实测星耀对 ``000001.SH`` 返回的是点位 3000+ 的指数序列，不是个股价格。
INDEX_CODES: dict[str, str] = {
    "hs300": "000300.SH",
    "zz500": "000905.SH",
    "csi500": "000905.SH",
    "csi1000": "000852.SH",
    "sh000001": "000001.SH",
    "sz50": "000016.SH",
    # T26(P6)：中证全指 = 全市场基准。别名 csi_all 同指、共用同一份缓存。
    # ⚠ 裸码冲突：000985.SH（指数）与 000985.SZ（南京熊猫，个股）去掉后缀都是 000985，
    #   星耀 code_list 里确有 000985.SZ ⇒ 请求必须带 .SH，并且落盘前还要点位量级校验
    #   （见 :data:`MIN_PLAUSIBLE_INDEX_CLOSE` 与模块 docstring 第 7 条）。
    "full_market": "000985.SH",
    "csi_all": "000985.SH",
}

#: 别名 → 缓存文件名（同一指数只留一份缓存）。
_CANONICAL_BY_NAME: dict[str, str] = {
    "hs300": "hs300",
    "zz500": "zz500",
    "csi500": "zz500",
    "csi1000": "csi1000",
    "sh000001": "sh000001",
    "sz50": "sz50",
    "full_market": "full_market",
    "csi_all": "full_market",
}

#: 缓存 parquet 的固定列。
CACHE_COLUMNS: tuple[str, ...] = ("trade_date", "close", "ret")

#: 已纳入指数的**收盘点位下界**（防裸码串到同名个股，模块 docstring 第 7 条）。
#: 实测各指数在缓存区间内的最低收盘：sz50 1407、sh000001 1952、hs300 2087、zz500 3219、
#: csi1000 4149、full_market(000985) 2531；而同名个股的价格量级只有几元到几十元
#: （000001.SZ 平安银行 9.21、000985.SZ 南京熊猫 10~18）⇒ 500 这条下界只可能由「取错标的」触发。
MIN_PLAUSIBLE_INDEX_CLOSE = 500.0

#: 单次 kline 请求的最大自然日跨度（服务端硬上限 366，这里保守取 360）。
MAX_WINDOW_DAYS = 360

#: 向前多要几天，保证请求区间首行的 ret 能用前一根 close 计算。
FETCH_OVERLAP_DAYS = 10

#: start=None 时的默认回溯长度（与旧 fetch_benchmark_returns 的 5 年口径一致）。
DEFAULT_LOOKBACK_DAYS = 365 * 5

_DATE_COMPACT_RE = re.compile(r"^\d{8}$")
_DATE_DASH_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


class BenchmarkServiceError(RuntimeError):
    """星耀基准不可用：不支持的指数、网络/超时、被截断、行数不符、串数据、无有效行。

    **语义**：本服务一律抛错（不返回 None）。调用方（``market_data.fetch_benchmark_returns``）
    捕获后回退旧链路（本地缓存 → rqdatac → baostock）。抛错时缓存一定没有被改写。
    """


# ─── 路径与映射 ────────────────────────────────────────────────────

def base_url() -> str:
    return (os.environ.get("XINGYAO_BASE_URL") or DEFAULT_BASE_URL).strip()


def cache_dir() -> Path:
    """基准缓存目录：默认 ``G:/ptrade/data/benchmark_xingyao``（统一数据根）。

    覆盖顺序：QUANTGPT_BENCHMARK_XINGYAO_DIR（测试重定向）> 默认根；
    默认根不存在时回落 ``<repo>/data/benchmark_xingyao``（旧行为）。
    """
    override = os.environ.get("QUANTGPT_BENCHMARK_XINGYAO_DIR")
    if override:
        return Path(override)
    default_root = Path(r"G:/ptrade/data/benchmark_xingyao")
    if default_root.parent.parent.exists():
        return default_root
    return Path(__file__).resolve().parent.parent / "data" / "benchmark_xingyao"


def canonical_name(name: str) -> str:
    """基准名 → 规范名（csi500 与 zz500 共用一份缓存）。不支持的名字抛错。"""
    key = str(name).strip().lower()
    canonical = _CANONICAL_BY_NAME.get(key)
    if not canonical or key not in INDEX_CODES:
        raise BenchmarkServiceError(
            f"星耀基准服务不支持的指数: {name}（可用: {sorted(INDEX_CODES)}；csi2000 未验证，请走旧链路）"
        )
    return canonical


def index_code(name: str) -> str:
    canonical_name(name)  # 先校验名字（不支持的指数在这里抛错，不发请求）
    return INDEX_CODES[str(name).strip().lower()]


def cache_path(name: str) -> Path:
    return cache_dir() / f"{canonical_name(name)}.parquet"


# ─── 日期与分段 ────────────────────────────────────────────────────

def normalize_date(value: Any) -> _date:
    """'YYYY-MM-DD' / 'YYYYMMDD' / date → date；None → 今天。无法解析抛 ValueError。"""
    if value is None:
        return _date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, _date):
        return value
    if isinstance(value, pd.Timestamp):
        return value.date()

    text = str(value).strip()
    if _DATE_COMPACT_RE.match(text):
        year, month, day = int(text[:4]), int(text[4:6]), int(text[6:8])
    else:
        matched = _DATE_DASH_RE.match(text)
        if not matched:
            raise ValueError(f"无法解析日期: {value!r}（支持 'YYYY-MM-DD' / 'YYYYMMDD'）")
        year, month, day = (int(part) for part in matched.groups())

    try:
        return _date(year, month, day)
    except ValueError as exc:  # 2024-13-99 这类
        raise ValueError(f"无法解析日期: {value!r}（不是有效日历日期）") from exc


def _compact(value: _date) -> str:
    return value.strftime("%Y%m%d")


def windows(start: Any, end: Any, max_days: int = MAX_WINDOW_DAYS) -> list[tuple[_date, _date]]:
    """把 [start, end] 切成**连续无空洞**、每段跨度 ≤ max_days 自然日的窗口。

    星耀单次区间上限 366 自然日 ⇒ max_days 默认 360，留安全边界。
    """
    first, last = normalize_date(start), normalize_date(end)
    if last < first:
        raise ValueError(f"区间倒置: start={first} > end={last}")
    if max_days < 1:
        raise ValueError(f"max_days 必须 ≥ 1，收到 {max_days}")

    out: list[tuple[_date, _date]] = []
    cursor = first
    while cursor <= last:
        stop = min(cursor + timedelta(days=max_days - 1), last)
        out.append((cursor, stop))
        cursor = stop + timedelta(days=1)
    return out


def _covered(window: tuple[_date, _date], frame: pd.DataFrame | None) -> bool:
    """缓存已经覆盖这个窗口 ⇒ 不必再请求（容差 = FETCH_OVERLAP_DAYS，容忍 overlap 尾巴）。"""
    if frame is None or frame.empty:
        return False
    cached_min = pd.to_datetime(frame["trade_date"]).min()
    cached_max = pd.to_datetime(frame["trade_date"]).max()
    start, end = window
    tolerance = start + timedelta(days=FETCH_OVERLAP_DAYS)
    return cached_min.normalize() <= pd.Timestamp(tolerance) and cached_max.normalize() >= pd.Timestamp(end)


# ─── 缓存读写 ──────────────────────────────────────────────────────

def _write_parquet_frame(df: pd.DataFrame, path: Path | str) -> None:
    df.to_parquet(path, index=False)


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    """临时文件 + ``os.replace``：失败时旧缓存原样保留，目录里不留残留文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".parquet.tmp", dir=str(path.parent))
    os.close(handle)
    tmp = Path(tmp_name)
    try:
        _write_parquet_frame(df, tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def load_cache(name: str) -> pd.DataFrame | None:
    """读基准缓存帧（trade_date/close/ret，按日期升序）。缺失/不可读/为空/列不符 ⇒ None。"""
    path = cache_path(name)
    if not path.exists():
        return None
    try:
        df = pd.read_parquet(path)
    except Exception as exc:
        logger.warning("[xingyao] 基准缓存不可读 %s: %s", path, exc)
        return None
    if df is None or len(df) == 0:
        logger.warning("[xingyao] 基准缓存为空: %s", path)
        return None
    missing = [col for col in CACHE_COLUMNS if col not in getattr(df, "columns", [])]
    if missing:
        logger.warning("[xingyao] 基准缓存缺少列 %s: %s", missing, path)
        return None

    df = df.copy()
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.normalize()
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df["ret"] = pd.to_numeric(df["ret"], errors="coerce")
    df = df.dropna(subset=["close"])
    df = df[df["close"] > 0]
    df = df.sort_values("trade_date", kind="mergesort").drop_duplicates("trade_date", keep="last")
    return df[[*CACHE_COLUMNS]].reset_index(drop=True)


def trim(frame: pd.DataFrame, start: Any = None, end: Any = None) -> pd.DataFrame:
    """按 [start, end] 裁剪（ret 保留按完整序列算出的值，不重算）。"""
    if frame is None or frame.empty:
        return frame
    out = frame
    if start is not None:
        out = out[out["trade_date"] >= pd.Timestamp(normalize_date(start))]
    if end is not None:
        out = out[out["trade_date"] <= pd.Timestamp(normalize_date(end))]
    return out.reset_index(drop=True)


# ─── 行归一与校验 ──────────────────────────────────────────────────

def _row_date(row: Mapping[str, Any]) -> _date | None:
    for key in ("date", "trade_date", "datetime"):
        if row.get(key) is None:
            continue
        try:
            return normalize_date(row[key])
        except ValueError:
            continue
    return None


def _normalize_rows(rows: Iterable[Any], index_code: str, name: str) -> list[dict[str, Any]]:
    """星耀日K 行 → 记录。非正/非数的 close 丢弃；``code`` 与请求指数不符 ⇒ 抛错（防串数据）。"""
    expected = re.sub(r"\D", "", index_code)
    records: list[dict[str, Any]] = []
    dropped = 0

    for raw in rows:
        if not isinstance(raw, Mapping):
            dropped += 1
            continue
        code = re.sub(r"\D", "", str(raw.get("code") or ""))
        if code and code != expected:
            raise BenchmarkServiceError(
                f"{name}({index_code}) 星耀返回的代码不匹配: 实际 {code}（上游疑似串数据），拒绝落盘"
            )
        when = _row_date(raw)
        if when is None:
            dropped += 1
            continue
        close = pd.to_numeric(pd.Series([raw.get("close")]), errors="coerce").iloc[0]
        if close is None or close != close or close <= 0:
            dropped += 1
            continue
        records.append({"trade_date": when, "close": float(close)})

    if dropped:
        logger.warning("[xingyao] %s(%s) 日K 行归一丢弃: %s 行（缺日期/close 非正）", name, index_code, dropped)

    # 防裸码串指（docstring 第 7 条）：返回码与请求码一致只保证「不是另一个代码」，
    # 不保证「不是同一个裸码的个股」。点位量级是个独立判据。
    low = [rec for rec in records if rec["close"] < MIN_PLAUSIBLE_INDEX_CLOSE]
    if records and len(low) * 2 >= len(records):
        raise BenchmarkServiceError(
            f"{name}({index_code}) 收盘价低于指数点位下界 {MIN_PLAUSIBLE_INDEX_CLOSE}: "
            f"{len(low)}/{len(records)} 行（疑似串到同名个股，如 000985.SZ / 000001.SZ），拒绝落盘"
        )
    if low:
        logger.warning(
            "[xingyao] %s(%s) 丢弃 %s/%s 行低于指数点位下界 %s（个别异常行，不判为串数据）",
            name, index_code, len(low), len(records), MIN_PLAUSIBLE_INDEX_CLOSE,
        )
        records = [rec for rec in records if rec["close"] >= MIN_PLAUSIBLE_INDEX_CLOSE]

    records.sort(key=lambda rec: rec["trade_date"])
    return records


def _fetch_window(
    xingyao: Any,
    index_code: str,
    name: str,
    start: _date,
    end: _date,
) -> list[dict[str, Any]]:
    """拉一个窗口的日K（source=sdk：唯一能取到 2023 年前的日线），校验后返回记录。"""
    assert (end - start).days + 1 <= 366, "单次区间不得超过 366 自然日"
    try:
        data = xingyao.kline([index_code], "day", _compact(start), _compact(end), source="sdk")
    except XingYaoError as exc:
        raise BenchmarkServiceError(f"{name}({index_code}) 星耀日K 请求失败 [{start}..{end}]: {exc}") from exc

    if not isinstance(data, Mapping):
        raise BenchmarkServiceError(f"{name}({index_code}) 响应不是对象: {type(data).__name__}")
    rows = list(data.get("rows") or [])
    if data.get("truncated"):
        raise BenchmarkServiceError(f"{name}({index_code}) 日K 响应 truncated=true（[{start}..{end}]），拒绝落盘半截序列")
    declared = data.get("n")
    if isinstance(declared, (int, float)) and not isinstance(declared, bool) and int(declared) != len(rows):
        raise BenchmarkServiceError(f"{name}({index_code}) 行数与 n 不符: n={declared}, rows={len(rows)}")

    return _normalize_rows(rows, index_code, name)


# ─── 合并 ─────────────────────────────────────────────────────────

def _merge_frames(cached: pd.DataFrame | None, new_rows: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    """缓存帧 + 新行 ⇒ 去重（同日**后到的新值覆盖旧值**）、按日期升序、全量重算 ret。"""
    new_df = pd.DataFrame(list(new_rows), columns=["trade_date", "close"])
    frames: list[pd.DataFrame] = []
    if cached is not None and not cached.empty:
        old = cached[["trade_date", "close"]].copy()
        old["_src"] = 0  # 缓存先，新数据后 ⇒ keep="last" 让新值胜出
        frames.append(old)
    if not new_df.empty:
        new_df = new_df.copy()
        new_df["_src"] = 1
        frames.append(new_df)
    if not frames:
        return pd.DataFrame(columns=list(CACHE_COLUMNS))

    merged = pd.concat(frames, ignore_index=True)
    merged["trade_date"] = pd.to_datetime(merged["trade_date"]).dt.normalize()
    merged["close"] = pd.to_numeric(merged["close"], errors="coerce")
    merged = merged.dropna(subset=["close"])
    merged = merged[merged["close"] > 0]
    merged = merged.sort_values(["trade_date", "_src"], kind="mergesort").drop_duplicates("trade_date", keep="last")
    merged = merged.drop(columns=["_src"]).sort_values("trade_date", kind="mergesort").reset_index(drop=True)

    merged["ret"] = merged["close"].pct_change()  # 真正的第一根保留 NaN（见模块 docstring）
    return merged[list(CACHE_COLUMNS)]


# ─── 主入口 ────────────────────────────────────────────────────────

def get_benchmark(
    name: str,
    start: Any = None,
    end: Any = None,
    *,
    client: Any | None = None,
) -> pd.DataFrame:
    """基准指数日线帧：``trade_date``(datetime64) / ``close``(float64) / ``ret``(float64)。

    参数:
        name: ``sh000001``(上证指数) / ``sz50``(上证50) / ``hs300`` /
              ``zz500`` / ``csi500``(=zz500) / ``csi1000`` /
              ``full_market``(中证全指 000985.SH) / ``csi_all``(=full_market)。
        start / end: 'YYYY-MM-DD' 或 'YYYYMMDD'；缺省 = 最近 :data:`DEFAULT_LOOKBACK_DAYS` 天。
        client: 注入的 XingYao 客户端（测试注入假客户端）；缺省按 ``XINGYAO_BASE_URL`` 新建。

    返回: 落在 [start, end] 内的帧（升序、日期唯一）；``ret`` 按**完整缓存序列**计算。

    缓存: ``data/benchmark_xingyao/{canonical}.parquet``。已覆盖的窗口不再联网；
    缺口的窗口按 ≤:data:`MAX_WINDOW_DAYS` 天分段（每段再向前多要 :data:`FETCH_OVERLAP_DAYS` 天）。

    抛错: 任何星耀失败（网络/超时/``ok:false``/truncated/行数不符/串数据）或不支持的指数
    ⇒ :class:`BenchmarkServiceError`，且**不改写**已有缓存；调用方据此回退旧数据源。
    """
    canonical = canonical_name(name)
    code = index_code(name)

    req_end = normalize_date(end) if end is not None else _date.today()
    req_start = normalize_date(start) if start is not None else req_end - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    if req_end < req_start:
        raise BenchmarkServiceError(f"{name} 区间倒置: start={req_start} > end={req_end}")

    cached = load_cache(canonical)

    # 每个请求窗口向前多要 overlap 天（保证首行 ret 可算），按 ≤MAX_WINDOW_DAYS 天分段，
    # 再剔除已被缓存覆盖的窗口（命中就不联网）。
    fetch_start = req_start - timedelta(days=FETCH_OVERLAP_DAYS)
    plan = [
        (window_start, window_end)
        for window_start, window_end in windows(fetch_start, req_end)
        if not _covered((window_start, window_end), cached)
    ]

    if not plan:
        logger.info("[xingyao] %s(%s) %s..%s 全部命中本地缓存，不联网", canonical, code, req_start, req_end)
        if cached is None:
            raise BenchmarkServiceError(f"{name}({code}) 无数据：缓存为空且无需联网补齐")
        return trim(cached, req_start, req_end)

    xingyao = client if client is not None else XingYao(base_url())
    new_rows: list[dict[str, Any]] = []
    for window_start, window_end in plan:
        rows = _fetch_window(xingyao, code, canonical, window_start, window_end)
        new_rows.extend(rows)
        logger.info("[xingyao] %s(%s) %s..%s 拉取 %s 根", canonical, code, window_start, window_end, len(rows))

    if not new_rows:
        raise BenchmarkServiceError(f"{name}({code}) {req_start}..{req_end} 星耀无有效日线（空响应）")

    merged = _merge_frames(cached, new_rows)
    if merged.empty:
        raise BenchmarkServiceError(f"{name}({code}) 合并后无有效行（空数据）")

    _atomic_write_parquet(merged, cache_path(canonical))
    logger.info("[xingyao] %s(%s) 基准缓存已合并落盘: %s 行（新增窗口 %s 个）", canonical, code, len(merged), len(plan))

    frame = trim(merged, req_start, req_end)
    if frame.empty:
        raise BenchmarkServiceError(f"{name}({code}) {req_start}..{req_end} 区间内无交易日数据")
    return frame
