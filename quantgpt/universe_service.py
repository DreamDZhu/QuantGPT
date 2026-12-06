"""星耀时点成分服务（T2）——指数成分的**历史时点**查询。

为什么需要它：旧链路（``market_data._fetch_index_constituents``）按**月份文件**缓存
成分，只能给出「某月的名单」，无法回答「2024-06-28 那天这指数里是谁」。星耀
``index_constituent`` 表给的是每条成分的 **INDATE / OUTDATE**（入池日、出池日），
一次拉全历史即可本地复现任一时点的成分，顺带消除 baostock 拉黑与限流。

数据事实（实测 2026-12-05，`POST /v1/query {"table":"index_constituent",
"params":{"code_list":["000300.SH"]}}`）：

- 行字段：``INDEX_CODE / CON_CODE / INDATE / OUTDATE / INDEX_NAME / code / date``；
  ``CON_CODE`` 带交易所后缀（``688981.SH``），``INDATE/OUTDATE`` 是 ``YYYYMMDD``
  字符串，**在册成分的 OUTDATE 为 null**；hs300 全历史 n=1227、``truncated=false``。
- 时点规则：``INDATE <= date`` 且（``OUTDATE`` 为空 或 ``date < OUTDATE``）——
  入池当日算入，出池当日**不**算。

纪律：

1. 只走 HTTP（:class:`quantgpt.xingyao_client.XingYao`），绝不 import 上游 SDK。
2. 落盘原子写（临时文件 + ``os.replace``）：写坏了不覆盖旧缓存，也不留临时文件。
3. ``truncated=true`` 或行数与 ``n`` 不符 ⇒ **不落盘**（半截的成分表比没有更危险）。
4. 缓存缺失/不可读/为空 ⇒ :func:`members` 返回 ``None``，由调用方回退旧数据源。
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from collections.abc import Iterable, Mapping
from datetime import date as _date
from pathlib import Path
from typing import Any

import pandas as pd

from .xingyao_client import XingYao

logger = logging.getLogger(__name__)

__all__ = [
    "INDEX_CODES",
    "UniverseServiceError",
    "base_url",
    "cache_dir",
    "cache_path",
    "format_code",
    "load_constituent_table",
    "members",
    "normalize_date",
    "refresh",
]

DEFAULT_BASE_URL = "http://localhost:8686"
QUERY_TABLE = "index_constituent"

#: 已实测验证过的指数（csi2000 未验证 → 不纳入，见 get_universe 回退）。
#: T10 新增 ``sz50``（上证50 = 000016.SH）：实测 index_constituent 返回 289 行、
#: INDEX_CODE 全为 000016.SH、当前在册正好 50 只（INDATE 起点 20040102）。
INDEX_CODES: dict[str, str] = {
    "hs300": "000300.SH",
    "zz500": "000905.SH",
    "csi500": "000905.SH",
    "csi1000": "000852.SH",
    "sz50": "000016.SH",
    # T26(P6) 明确**不加** full_market（中证全指 000985.SH）：本任务不新增超大股票池，
    # 且 index_constituent 对 000985 的成分口径未实测（星耀对 000985 的日K 只到 2016-06-13）。
    # benchmark_policy.pairing 里已声明 full_market→full_market（基准侧已就绪，见 benchmark_service），
    # 池真正支持时要同时改：本表、schemas.VALID_UNIVERSES、schemas.VALID_BENCHMARKS，
    # 以及 tests/test_benchmark_policy.py::test_full_market_pairing_is_declared_but_the_pool_does_not_exist_yet。
}

#: 缓存 parquet 的固定列（stock6=6 位裸码，indate/outdate=yyyymmdd 整数，outdate 可为空）。
CACHE_COLUMNS: tuple[str, ...] = ("stock6", "indate", "outdate", "index_name")

#: 代码归一：首字符 → 交易所前缀（与 market_data 的镜像前缀口径一致）。
_EXCHANGE_BY_PREFIX: dict[str, str] = {"6": "sh", "0": "sz", "3": "sz", "9": "bj"}

_DATE_COMPACT_RE = re.compile(r"^\d{8}$")
_DATE_DASH_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_EMPTY_TOKENS: frozenset[str] = frozenset({"", "0", "none", "null", "nan", "nat", "<na>", "-"})
_SENTINEL_YEAR = 9999  # 99991231 这类「永不出池」的哨兵按在册（None）处理


class UniverseServiceError(RuntimeError):
    """不支持的指数、被截断/行数不符的响应、空成分表——都不落盘，调用方应回退。"""


# ─── 路径与映射 ────────────────────────────────────────────────────

def base_url() -> str:
    return (os.environ.get("XINGYAO_BASE_URL") or DEFAULT_BASE_URL).strip()


def cache_dir() -> Path:
    """成分缓存目录：默认 ``G:/ptrade/data/xingyao/index_constituent``（与 60m 数据同根）。

    覆盖顺序：QUANTGPT_XINGYAO_DIR（测试重定向）> XINGYAO_DATA_DIR/index_constituent > 默认根。
    """
    override = os.environ.get("QUANTGPT_XINGYAO_DIR")
    if override:
        return Path(override)
    root_override = os.environ.get("XINGYAO_DATA_DIR")
    if root_override:
        return Path(root_override) / "index_constituent"
    default_root = Path(r"G:/ptrade/data/xingyao")
    if not default_root.parent.exists():
        default_root = Path(__file__).resolve().parent.parent / "data" / "xingyao"
    return default_root / "index_constituent"


def _require_index(name: str) -> str:
    index_code = INDEX_CODES.get(str(name))
    if not index_code:
        raise UniverseServiceError(
            f"星耀成分服务不支持的指数: {name}"
            f"（可用: {sorted(INDEX_CODES)}；csi2000 未验证，走旧推导逻辑）"
        )
    return index_code


def cache_path(name: str) -> Path:
    _require_index(name)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(name))
    return cache_dir() / f"{safe}.parquet"


# ─── 归一化助手 ────────────────────────────────────────────────────

def normalize_date(value: Any) -> int:
    """'YYYY-MM-DD' / 'YYYYMMDD' / date → yyyymmdd 整数；None → 今天。"""
    if value is None:
        return int(_date.today().strftime("%Y%m%d"))
    if isinstance(value, _date):  # datetime 是 date 子类，同样适用
        return int(value.strftime("%Y%m%d"))

    text = str(value).strip()
    if _DATE_COMPACT_RE.match(text):
        year, month, day = int(text[:4]), int(text[4:6]), int(text[6:8])
    else:
        matched = _DATE_DASH_RE.match(text)
        if not matched:
            raise ValueError(f"无法解析日期: {value!r}（支持 'YYYY-MM-DD' / 'YYYYMMDD'）")
        year, month, day = (int(part) for part in matched.groups())

    try:
        _date(year, month, day)
    except ValueError as exc:  # 2024-13-99 这类
        raise ValueError(f"无法解析日期: {value!r}（不是有效日历日期）") from exc
    return year * 10000 + month * 100 + day


def format_code(stock6: str) -> str:
    """6 位裸码（或 '600000.SH'）→ 'sh.600000' / 'sz.000001' / 'bj.920002'。"""
    digits = re.sub(r"\D", "", str(stock6 or ""))
    if len(digits) != 6:
        raise ValueError(f"非法股票代码: {stock6!r}（需要 6 位数字）")
    exchange = _EXCHANGE_BY_PREFIX.get(digits[0])
    if exchange is None:
        raise ValueError(f"未知代码前缀: {stock6!r}（只支持 6→sh, 0/3→sz, 9→bj）")
    return f"{exchange}.{digits}"


def _to_int_date(value: Any) -> int | None:
    """INDATE/OUTDATE → yyyymmdd 整数；空/null/NaT/0/9999… 哨兵 → None（在册）。"""
    if value is None or (isinstance(value, float) and value != value):
        return None
    text = str(value).strip()
    if text.lower() in _EMPTY_TOKENS:
        return None
    digits = re.sub(r"\D", "", text)[:8]  # '2005-04-08' / '2005-04-08 00:00:00' → 20050408
    if len(digits) != 8 or not digits.isdigit():
        return None
    parsed = int(digits)
    return None if parsed // 10000 >= _SENTINEL_YEAR else parsed


def _pick(row: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if row.get(key) is not None:
            return row[key]
    return None


def _normalize_rows(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """星耀行 → 缓存记录。非 6 位数字的 CON_CODE（如 'T00018.SH'）与缺 INDATE 的行丢弃。"""
    records: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int | None]] = set()
    dropped_con = dropped_indate = 0

    for raw in rows:
        if not isinstance(raw, Mapping):
            dropped_con += 1
            continue
        digits = re.sub(r"\D", "", str(_pick(raw, "CON_CODE", "con_code") or ""))
        if len(digits) != 6:
            dropped_con += 1
            continue
        indate = _to_int_date(_pick(raw, "INDATE", "indate"))
        if indate is None:
            dropped_indate += 1
            continue
        outdate = _to_int_date(_pick(raw, "OUTDATE", "outdate"))
        key = (digits, indate, outdate)
        if key in seen:  # 上游重复行
            continue
        seen.add(key)
        records.append(
            {
                "stock6": digits,
                "indate": indate,
                "outdate": outdate,
                "index_name": str(_pick(raw, "INDEX_NAME", "index_name") or ""),
            }
        )

    if dropped_con or dropped_indate:
        logger.warning(
            "[xingyao] 成分行归一丢弃: CON_CODE 非法=%s, 缺 INDATE=%s", dropped_con, dropped_indate
        )
    records.sort(key=lambda rec: (rec["indate"], rec["stock6"], rec["outdate"] or 0))
    return records


def _frame(records: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(records, columns=list(CACHE_COLUMNS))
    df["stock6"] = df["stock6"].astype(str)
    df["index_name"] = df["index_name"].astype(str)
    # Int64（可空）：在册成分的 outdate 必须是「空」，不能是 0
    df["indate"] = pd.array(df["indate"].tolist(), dtype="Int64")
    df["outdate"] = pd.array([rec["outdate"] for rec in records], dtype="Int64")
    return df


# ─── refresh：拉全历史成分并原子落盘 ───────────────────────────────

def refresh(name: str, client: Any | None = None) -> int:
    """拉取 ``index_constituent`` 全历史成分，写入 ``data/xingyao/index_constituent/{name}.parquet``。

    返回落盘行数。被截断 / 行数与 ``n`` 不符 / 无有效行 ⇒ 抛 :class:`UniverseServiceError`
    且**不覆盖**已有缓存。
    """
    index_code = _require_index(name)
    xingyao = client if client is not None else XingYao(base_url())
    data = xingyao.query(QUERY_TABLE, {"code_list": [index_code]})

    if not isinstance(data, Mapping):
        raise UniverseServiceError(f"{name} 响应不是对象: {type(data).__name__}")
    rows = list(data.get("rows") or [])
    if data.get("truncated"):
        raise UniverseServiceError(f"{name}({index_code}) 成分响应 truncated=true，拒绝落盘半截成分表")
    declared = data.get("n")
    if isinstance(declared, (int, float)) and not isinstance(declared, bool) and int(declared) != len(rows):
        raise UniverseServiceError(f"{name}({index_code}) 行数与 n 不符: n={declared}, rows={len(rows)}")

    # 实测发现：星耀 index_constituent 对 000905.SH/000852.SH 也返回 000300.SH 的成分（串数据）。
    # 必须校验返回的 INDEX_CODE 与请求一致，否则拒绝落盘，绝不让错误指数静默进入股票池。
    seen_codes = {str(r.get("INDEX_CODE") or "").strip() for r in rows if isinstance(r, Mapping)}
    mismatched = sorted(code for code in seen_codes if code and code != index_code)
    if mismatched:
        raise UniverseServiceError(
            f"{name}({index_code}) 星耀返回的指数不匹配: 实际 {mismatched}（上游 index_constituent 疑似串数据），拒绝落盘"
        )

    records = _normalize_rows(rows)
    if not records:
        raise UniverseServiceError(f"{name}({index_code}) 无有效成分行（rows={len(rows)}）")

    _atomic_write_parquet(_frame(records), cache_path(name))
    logger.info("[xingyao] %s(%s) 成分历史已落盘: %s 行", name, index_code, len(records))
    return len(records)


def _write_parquet_frame(df: pd.DataFrame, path: Path | str) -> None:
    df.to_parquet(path)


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


# ─── members：任一时点的成分 ───────────────────────────────────────

def load_constituent_table(name: str) -> pd.DataFrame | None:
    """读缓存成分历史表；缺失/不可读/为空/列不符 ⇒ None（调用方回退旧数据源）。"""
    path = cache_path(name)
    if not path.exists():
        return None
    try:
        df = pd.read_parquet(path)
    except Exception as exc:
        logger.warning("[xingyao] 成分缓存不可读 %s: %s", path, exc)
        return None
    if df is None or len(df) == 0:
        logger.warning("[xingyao] 成分缓存为空: %s", path)
        return None
    missing = [col for col in CACHE_COLUMNS if col not in getattr(df, "columns", [])]
    if missing:
        logger.warning("[xingyao] 成分缓存缺少列 %s: %s", missing, path)
        return None
    return df


def members(name: str, date: Any = None) -> list[str] | None:
    """``name`` 指数在 ``date`` 当日的成分，'sh.600000' 风格、去重、排序。

    规则：``indate <= date`` 且（``outdate`` 为空 或 ``date < outdate``）——
    入池当日算入，出池当日不算。``date`` 支持 'YYYY-MM-DD' / 'YYYYMMDD' / None(今天)。
    缓存缺失或为空返回 **None**（不是空列表），由调用方回退。
    """
    table = load_constituent_table(name)
    if table is None:
        return None
    target = normalize_date(date)

    indate = pd.to_numeric(table["indate"], errors="coerce")
    outdate = pd.to_numeric(table["outdate"], errors="coerce")
    active = (indate <= target) & (outdate.isna() | (target < outdate))

    codes: set[str] = set()
    unknown = 0
    for raw in table.loc[active, "stock6"]:
        try:
            codes.add(format_code(str(raw)))
        except ValueError:
            unknown += 1
    if unknown:
        logger.warning("[xingyao] %s@%s 有 %s 个代码前缀无法归一，已跳过", name, target, unknown)
    return sorted(codes)
