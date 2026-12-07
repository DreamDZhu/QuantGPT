"""Market data fetcher — QuantGPT
Copyright (c) 2026 Miasyster. Licensed under the MIT License.
https://github.com/Miasyster/QuantGPT

Daily quotes use the stockdb mirror; index membership and benchmarks use XingYao.
"""

import logging
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from . import adata_backend

logger = logging.getLogger(__name__)

# ─── 镜像数据源（stockdb → parquet mirror，P1）───
_MIRROR_DIR = Path(os.environ.get("QUANTGPT_MIRROR_DIR", r"G:/ptrade/data/mirror"))
_PREFIX_EXCHANGE = {"6": "sh", "0": "sz", "3": "sz", "9": "bj", "1": "sz", "5": "sh"}


def _mirror_file_path(stock_code: str) -> Path | None:
    """'sh.600000' / '600000' → <mirror>/daily/sh_600000.parquet"""
    code = str(stock_code).strip()
    if "." in code:
        ex, num = code.split(".", 1)
    else:
        num = code
        ex = _PREFIX_EXCHANGE.get(num[:1], "sh")
    num = num.zfill(6)
    return _MIRROR_DIR / "daily" / f"{ex}_{num}.parquet"

# Global lock for baostock — it only supports one session per process
_bs_lock = threading.Lock()
# baostock 跨进程会话锁（官方禁止并发连接，见 baostock_guard.py）
_bs_session_cm = None

try:
    import baostock as bs
    HAS_BAOSTOCK = True
except ImportError:
    HAS_BAOSTOCK = False

try:
    import rqdatac
    HAS_RQDATAC = True
except ImportError:
    HAS_RQDATAC = False

# rqdatac lazy initialization
_rq_lock = threading.Lock()
_rq_initialized = False
_rq_disabled = True

# Project root for default paths
_PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Cache-only mode: when set, never fetch from remote, only use cached data
CACHE_ONLY = os.environ.get("QUANTGPT_CACHE_ONLY", "").lower() in ("1", "true", "yes")

BENCHMARK_CODES = {
    "hs300":  {"baostock": "sh.000300", "rqdatac": "000300.XSHG", "name": "沪深300"},
    "zz500":  {"baostock": "sh.000905", "rqdatac": "000905.XSHG", "name": "中证500"},
    "csi500": {"baostock": "sh.000905", "rqdatac": "000905.XSHG", "name": "中证500"},  # alias
    "csi1000": {"baostock": "sh.000852", "rqdatac": "000852.XSHG", "name": "中证1000"},
    "sz50":   {"baostock": "sh.000016", "rqdatac": "000016.XSHG", "name": "上证50"},
    # T10 默认基准：上证指数（000001.SH）。裸码 000001 与平安银行 000001.SZ 相同，
    # 交易所后缀决定了它是指数还是个股 —— 星耀请求必须带 ".SH"。
    "sh000001": {"baostock": "sh.000001", "rqdatac": "000001.XSHG", "name": "上证指数"},
}

# rqdatac index codes for universe fetching
_RQ_INDEX_CODES = {
    "hs300": "000300.XSHG",
    "csi500": "000905.XSHG",
    "zz500": "000905.XSHG",
    "csi1000": "000852.XSHG",
    "sz50": "000016.XSHG",
    # csi2000: no direct rqdatac index, derived from exclusion
}

# Pre-defined stock universes
UNIVERSES = {
    "small_scale": [
        "sh.600519", "sh.601318", "sz.000858", "sz.000333", "sh.600036",
    ],
}

# --- PLACEHOLDER_MARKET_DATA ---


# ─── Code conversion helpers ───────────────────────────────────────

def _to_rq_code(bs_code: str) -> str:
    """Convert baostock code to rqdatac code: sh.600519 → 600519.XSHG"""
    prefix, num = bs_code.split(".")
    suffix = "XSHG" if prefix == "sh" else "XSHE"
    return f"{num}.{suffix}"


def _from_rq_code(rq_code: str) -> str:
    """Convert rqdatac code to baostock code: 600519.XSHG → sh.600519"""
    num, suffix = rq_code.split(".")
    prefix = "sh" if suffix == "XSHG" else "sz"
    return f"{prefix}.{num}"


# ─── rqdatac initialization ────────────────────────────────────────

def _rqdatac_init() -> bool:
    """Lazy-init rqdatac session. Returns True if ready to use.

    Blocked by _rq_disabled (True by default). Only unblocked inside
    the ``enable_rqdatac()`` context manager (manual admin triggers).
    """
    global _rq_initialized
    if _rq_disabled:
        return False
    if not HAS_RQDATAC:
        return False
    if _rq_initialized:
        return True

    username = os.environ.get("RQDATAC_USERNAME", "")
    password = os.environ.get("RQDATAC_PASSWORD", "")
    if not username or not password:
        return False

    with _rq_lock:
        if _rq_initialized:
            return True
        try:
            rqdatac.init(username, password)
            _rq_initialized = True
            logger.info("rqdatac initialized successfully")
            return True
        except Exception as e:
            logger.warning(f"rqdatac init failed: {e}")
            return False


from contextlib import contextmanager


@contextmanager
def enable_rqdatac():
    """Temporarily allow rqdatac calls. For manual admin triggers only."""
    global _rq_disabled
    _rq_disabled = False
    try:
        yield
    finally:
        _rq_disabled = True


# ─── baostock helpers (unchanged) ──────────────────────────────────

def _baostock_login():
    raise RuntimeError("Baostock 已停用；请使用 stockdb 镜像和星耀/PIT。")


def _baostock_login_legacy():
    """Login to baostock, return True on success.

    官方限流规则已在本地守卫中强制执行（见 quantgpt/baostock_guard.py）：
    每日 ≤50000 次（本地默认 45000）、禁止并发连接（跨进程会话锁）、
    黑名单触发按 12h×本年累计次数 本地冻结。
    """
    global _bs_session_cm
    if not HAS_BAOSTOCK:
        raise RuntimeError("baostock is not installed")
    from .baostock_guard import acquire as _guard_acquire, session as _guard_session, mark_blacklisted as _guard_block, BaostockBlocked

    if _bs_session_cm is None:
        _bs_session_cm = _guard_session()
        _bs_session_cm.__enter__()
    try:
        for attempt in range(3):
            _guard_acquire()  # 每次登录尝试计一次请求；超预算/冻结期在此直接拒绝，不发起连接
            try:
                lg = bs.login()
            except Exception as e:
                if attempt < 2:
                    logger.warning(f"baostock login attempt {attempt+1} error: {e}, retrying...")
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f"baostock login error: {e}")
            if lg.error_code == "0":
                return True
            msg = str(lg.error_msg)
            if "黑名单" in msg or "blacklist" in msg.lower():
                hours = _guard_block(msg)
                raise BaostockBlocked(f"baostock 黑名单：{msg}（本地守卫已冻结 {hours} 小时）")
            if attempt < 2:
                logger.warning(f"baostock login attempt {attempt+1} failed: {msg}, retrying...")
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(f"baostock login failed: {msg}")
        return True
    except Exception:
        # 登录失败时调用方不会执行 logout，这里负责释放跨进程会话锁
        if _bs_session_cm is not None:
            _bs_session_cm.__exit__(None, None, None)
            _bs_session_cm = None
        raise


def _baostock_logout():
    global _bs_session_cm
    try:
        bs.logout()
    except Exception:
        pass
    finally:
        if _bs_session_cm is not None:
            _bs_session_cm.__exit__(None, None, None)
            _bs_session_cm = None


def _bs_query_count():
    """计入一次 baostock 查询请求（守卫超预算/冻结期抛异常，拦住真实请求）。"""
    try:
        from .baostock_guard import acquire
        acquire()
    except ImportError:
        pass


# ─── Universe functions ────────────────────────────────────────────

def get_universe(name: str, date: str | None = None) -> list[str]:
    """Return stock code list for a named universe.

    Supports: small_scale (static), hs300, sz50 (上证50, T10), csi500/zz500, csi1000, csi2000.
    指数成分只取星耀时点数据；不使用旧月份缓存或替代供应商。
    """
    if name in UNIVERSES:
        return UNIVERSES[name]

    if name in ("hs300", "sz50", "csi500", "zz500", "csi1000", "csi2000"):
        codes = _try_xingyao_universe(name, date)
        if codes:
            return codes
        raise ValueError(f"星耀 (XingYao) 缺少 {name} 在 {date or '今天'} 的时点成分。")

    raise ValueError(
        "Unknown universe: "
        f"{name}. Available: {list(UNIVERSES.keys()) + ['hs300', 'sz50', 'csi500', 'zz500', 'csi1000', 'csi2000']}"
    )


def _try_xingyao_universe(name: str, date: str | None) -> list[str] | None:
    """星耀时点成分；失败时返回 None，由入口报告数据缺失。

    缓存表缺失时先 refresh 一次（联网一次、落 parquet、之后纯本地）。
    CACHE_ONLY / QUANTGPT_OFFLINE 下不联网，只读已有缓存。
    """
    try:
        from . import universe_service  # 延迟 import：不依赖星耀可用
    except Exception as e:  # pragma: no cover - 模块缺失/依赖异常
        logger.warning(f"[xingyao] universe_service 不可用，回退旧数据源: {e}")
        return None

    try:
        codes = universe_service.members(name, date)
        if codes:
            logger.info(f"[xingyao] {name}@{date or 'today'} 时点成分: {len(codes)} 只")
            return codes

        if CACHE_ONLY or os.environ.get("QUANTGPT_OFFLINE", "").lower() in ("1", "true", "yes"):
            return None
        if universe_service.refresh(name):
            codes = universe_service.members(name, date)
            if codes:
                logger.info(f"[xingyao] {name}@{date or 'today'} 时点成分(refresh 后): {len(codes)} 只")
                return codes
        return None
    except Exception as e:
        logger.warning(f"[xingyao] {name}@{date or 'today'} 成分获取失败，回退旧数据源: {e}")
        return None



def _fetch_index_constituents(name: str, date: str | None = None) -> list[str]:
    """Fetch index constituents: cache → rqdatac → baostock."""
    date = date or datetime.now().strftime("%Y-%m-%d")

    # Monthly file cache
    cache_dir = _PROJECT_ROOT / "data" / "universe"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{name}_{date[:7]}.txt"

    if cache_path.exists():
        codes = cache_path.read_text().strip().split("\n")
        if len(codes) > 10:
            logger.info(f"{name} loaded from cache: {len(codes)} stocks")
            return codes

    if CACHE_ONLY:
        logger.warning(f"Cache-only mode: {name} constituents not cached for {date[:7]}, returning empty list")
        return []

    # Try rqdatac
    rq_index = _RQ_INDEX_CODES.get(name)
    if rq_index and _rqdatac_init():
        try:
            rq_codes = rqdatac.index_components(rq_index, date=date)
            if rq_codes and len(rq_codes) > 10:
                codes = [_from_rq_code(c) for c in rq_codes]
                cache_path.write_text("\n".join(codes))
                logger.info(f"[rqdatac] Fetched {len(codes)} constituents for {name}")
                return codes
        except Exception as e:
            logger.warning(f"rqdatac index_components({name}) failed: {e}, falling back to baostock")

    # Fallback: baostock（支持 hs300 / csi500 / zz500 / sz50 四个官方成分接口）
    if name in ("hs300", "csi500", "zz500", "sz50"):
        return _fetch_index_constituents_bs(name, date, cache_path)

    # For csi1000/csi2000 without rqdatac, use derivation
    if name == "csi1000":
        return _derive_csi1000(date, cache_path)
    if name == "csi2000":
        return _derive_csi2000(date, cache_path)

    return []


def _fetch_index_constituents_bs(name: str, date: str, cache_path: Path) -> list[str]:
    """Fetch index constituents from baostock."""
    with _bs_lock:
        _baostock_login()
        try:
            if name == "hs300":
                _bs_query_count()
                rs = bs.query_hs300_stocks(date)
            elif name == "sz50":  # 上证50（T10）
                _bs_query_count()
                rs = bs.query_sz50_stocks(date)
            else:  # csi500 / zz500
                _bs_query_count()
                rs = bs.query_zz500_stocks(date)

            codes = []
            while rs.error_code == "0" and rs.next():
                row = rs.get_row_data()
                codes.append(row[1])  # code column
            logger.info(f"[baostock] Fetched {len(codes)} constituents for {name}")
            if codes:
                cache_path.write_text("\n".join(codes))
            return codes
        finally:
            _baostock_logout()


def _derive_csi1000(date: str, cache_path: Path) -> list[str]:
    """Derive CSI 1000 = all A - HS300 - CSI500 (baostock fallback)."""
    hs300 = set(_fetch_index_constituents("hs300", date))
    csi500 = set(_fetch_index_constituents("csi500", date))
    exclude = hs300 | csi500

    all_stocks = _fetch_all_stock_codes(date)
    remaining = [c for c in all_stocks if c not in exclude]
    result = remaining[:1000]
    logger.info(f"CSI1000 derived: {len(result)} stocks (all_a={len(all_stocks)}, excluded={len(exclude)})")

    if len(result) > 100:
        cache_path.write_text("\n".join(result))
    return result


def _derive_csi2000(date: str, cache_path: Path) -> list[str]:
    """Derive CSI 2000 = all A - HS300 - CSI500 - CSI1000 (baostock fallback)."""
    csi1000 = set(_fetch_index_constituents("csi1000", date))
    hs300 = set(_fetch_index_constituents("hs300", date))
    csi500 = set(_fetch_index_constituents("csi500", date))
    exclude = hs300 | csi500 | csi1000

    all_stocks = _fetch_all_stock_codes(date)
    remaining = [c for c in all_stocks if c not in exclude]
    result = remaining[:2000]
    logger.info(f"CSI2000 derived: {len(result)} stocks (all_a={len(all_stocks)}, excluded={len(exclude)})")

    if len(result) > 100:
        cache_path.write_text("\n".join(result))
    return result


def _fetch_all_stock_codes(date: str | None = None) -> list[str]:
    """Fetch all A-share stock codes: rqdatac → baostock."""
    date = date or datetime.now().strftime("%Y-%m-%d")

    # Monthly cache
    cache_dir = _PROJECT_ROOT / "data" / "universe"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"all_a_{date[:7]}.txt"

    if cache_path.exists():
        codes = cache_path.read_text().strip().split("\n")
        if len(codes) > 100:
            return codes

    if CACHE_ONLY:
        logger.warning("Cache-only mode: all_a stocks not cached, returning empty")
        return []

    # Try rqdatac
    if _rqdatac_init():
        try:
            df = rqdatac.all_instruments(type='CS', date=date)
            if df is not None and len(df) > 100:
                rq_codes = df['order_book_id'].tolist()
                codes = [_from_rq_code(c) for c in rq_codes
                         if c.endswith('.XSHG') or c.endswith('.XSHE')]
                # Exclude index-like codes (sh.000xxx)
                codes = [c for c in codes if not c.startswith("sh.000")]
                if len(codes) > 100:
                    logger.info(f"[rqdatac] All A-share stocks: {len(codes)}")
                    cache_path.write_text("\n".join(codes))
                    return codes
        except Exception as e:
            logger.warning(f"rqdatac all_instruments failed: {e}, falling back to baostock")

    # Fallback: baostock
    with _bs_lock:
        _baostock_login()
        try:
            for offset in range(0, 10):
                try_date = (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=offset)).strftime("%Y-%m-%d")
                _bs_query_count()
                rs = bs.query_all_stock(day=try_date)
                codes = []
                while rs.error_code == "0" and rs.next():
                    row = rs.get_row_data()
                    code = row[0]
                    if not (code.startswith("sh.") or code.startswith("sz.")):
                        continue
                    if code.startswith("sh.000"):
                        continue
                    if code.startswith("bj."):
                        continue
                    codes.append(code)
                if len(codes) > 100:
                    logger.info(f"[baostock] All A-share stocks on {try_date}: {len(codes)}")
                    break

            if len(codes) > 100:
                cache_path.write_text("\n".join(codes))
            else:
                logger.warning(f"Failed to get all_a stocks near {date}, got {len(codes)}")
            return codes
        finally:
            _baostock_logout()


# --- PLACEHOLDER_FETCHER ---


def _transform_rq_to_schema(rq_df: pd.DataFrame, bs_code: str) -> pd.DataFrame:
    """Transform a single-stock rqdatac DataFrame to the standard schema.

    Input: rqdatac get_price output (MultiIndex or single-index) for ONE stock.
    Output: DataFrame with columns: trade_date, stock_code, open, high, low, close,
            volume, amount, pct_change.
    """
    df = rq_df.reset_index()

    # Handle MultiIndex (order_book_id, date) or single-index (date)
    if "date" in df.columns:
        df = df.rename(columns={"date": "trade_date"})
    elif "index" in df.columns:
        df = df.rename(columns={"index": "trade_date"})

    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df["stock_code"] = bs_code

    # Map rqdatac columns → standard schema
    if "total_turnover" in df.columns:
        df["amount"] = df["total_turnover"]
    elif "amount" not in df.columns:
        df["amount"] = 0.0

    # Compute pct_change from prev_close if available, else from close
    if "prev_close" in df.columns:
        df["pct_change"] = ((df["close"] / df["prev_close"]) - 1) * 100
        df.loc[df["prev_close"].isna() | (df["prev_close"] == 0), "pct_change"] = np.nan
    else:
        df["pct_change"] = df["close"].pct_change() * 100

    for col in ("open", "high", "low", "close", "volume", "amount", "pct_change"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    result = df[["trade_date", "stock_code", "open", "high", "low", "close", "volume", "amount", "pct_change"]].copy()
    return result.sort_values("trade_date")


class MarketDataFetcher:
    """A-share market data fetcher with per-stock Parquet caching."""

    def __init__(self, cache_dir: str | None = None):
        self.cache_dir = cache_dir or str(_PROJECT_ROOT / "data")
        self.stock_cache_dir = os.path.join(self.cache_dir, "stocks")
        os.makedirs(self.stock_cache_dir, exist_ok=True)

    @staticmethod
    def _normalize_stock_code(stock_code: str) -> str:
        """Normalize to baostock format: sh.600519 / sz.000001."""
        stock_code = stock_code.strip()
        if "." in stock_code:
            parts = stock_code.split(".")
            if len(parts) == 2:
                if parts[1].upper() in ("SH", "SZ"):
                    return f"{parts[1].lower()}.{parts[0]}"
                if parts[0].lower() in ("sh", "sz"):
                    return f"{parts[0].lower()}.{parts[1]}"
        if stock_code[:2].lower() in ("sh", "sz"):
            return f"{stock_code[:2].lower()}.{stock_code[2:]}"
        return stock_code

    def _cache_path(self, stock_code: str) -> str:
        safe = self._normalize_stock_code(stock_code).replace(".", "_")
        return os.path.join(self.stock_cache_dir, f"{safe}.parquet")

    def _load_cache(self, stock_code: str) -> pd.DataFrame | None:
        path = self._cache_path(stock_code)
        if os.path.exists(path):
            try:
                df = pd.read_parquet(path)
                df["trade_date"] = pd.to_datetime(df["trade_date"])
                return df
            except Exception as e:
                logger.warning(f"Cache load failed for {stock_code}: {e}")
        return None

    def _save_cache(self, stock_code: str, df: pd.DataFrame):
        if df is None or len(df) == 0:
            return
        df.to_parquet(self._cache_path(stock_code), index=False)

    # --- PLACEHOLDER_FETCH_REMOTE ---

    def _fetch_remote_rq(self, stock_codes: list[str], start_date: str, end_date: str) -> dict[str, pd.DataFrame]:
        """Batch fetch stocks from rqdatac. Returns {bs_code: DataFrame} dict."""
        if not _rqdatac_init():
            return {}

        rq_codes = [_to_rq_code(c) for c in stock_codes]
        try:
            rq_df = rqdatac.get_price(
                rq_codes,
                start_date=start_date,
                end_date=end_date,
                frequency='1d',
                adjust_type='pre',
                expect_df=True,
            )
            if rq_df is None or len(rq_df) == 0:
                return {}

            results = {}
            for rq_code, group in rq_df.groupby(level=0):
                bs_code = _from_rq_code(rq_code)
                results[bs_code] = _transform_rq_to_schema(group, bs_code)
            logger.info(f"[rqdatac] Batch fetched {len(results)} stocks")
            return results
        except Exception as e:
            logger.warning(f"rqdatac batch fetch failed: {e}")
            return {}

    def _fetch_remote_bs(self, stock_code: str, start_date: str, end_date: str, already_logged_in: bool = False) -> pd.DataFrame | None:
        """Fetch single stock daily data from baostock."""
        code = self._normalize_stock_code(stock_code)
        logged_in = False
        try:
            if not already_logged_in:
                _baostock_login()
                logged_in = True
            _bs_query_count()
            rs = bs.query_history_k_data_plus(
                code,
                "date,code,open,high,low,close,volume,amount,pctChg",
                start_date=start_date,
                end_date=end_date,
                frequency="d",
                adjustflag="2",
            )
            rows = []
            while rs.error_code == "0" and rs.next():
                rows.append(rs.get_row_data())
            if not rows:
                return None
            df = pd.DataFrame(rows, columns=rs.fields)
            df = df.rename(columns={"date": "trade_date", "code": "stock_code", "pctChg": "pct_change"})
            df["trade_date"] = pd.to_datetime(df["trade_date"])
            for col in ("open", "high", "low", "close", "volume", "amount", "pct_change"):
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
            df = df.sort_values("trade_date")
            if "pct_change" not in df.columns or df["pct_change"].isna().all():
                df["pct_change"] = df["close"].pct_change() * 100
            return df
        except Exception as e:
            logger.error(f"Fetch failed for {stock_code}: {e}")
            return None
        finally:
            if logged_in:
                _baostock_logout()

    def _fetch_remote(self, stock_code: str, start_date: str, end_date: str, already_logged_in: bool = False) -> pd.DataFrame | None:
        """Fetch single stock: baostock (free) → rqdatac (optional)."""
        result = self._fetch_remote_bs(stock_code, start_date, end_date, already_logged_in)
        if result is not None:
            return result
        rq_result = self._fetch_remote_rq([stock_code], start_date, end_date)
        if rq_result:
            return rq_result.get(self._normalize_stock_code(stock_code))
        return None

    # --- PLACEHOLDER_FETCH_STOCKS ---

    def fetch_stocks(
        self,
        stock_codes: list[str],
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame | None:
        """Read daily A-share quotes from the stockdb mirror only."""
        return self._fetch_stocks_mirror(stock_codes, start_date, end_date)

    # ---- mirror（stockdb 镜像）数据源 ----

    def _fetch_stocks_mirror(self, stock_codes: list[str], start_date: str, end_date: str) -> pd.DataFrame | None:
        """从 data/mirror/daily/*.parquet 读取；qfq 列按 QUANTGPT_PRICE_ADJ（默认 qfq）供因子使用。

        缺失行情只报告，不调用外部替代数据源。
        """
        adj = os.environ.get("QUANTGPT_PRICE_ADJ", "qfq").strip().lower()
        s_int = int(pd.Timestamp(start_date).strftime("%Y%m%d"))
        e_int = int(pd.Timestamp(end_date).strftime("%Y%m%d"))
        frames: list[pd.DataFrame] = []
        missing: list[str] = []
        for code in stock_codes:
            p = _mirror_file_path(code)
            if p is None or not p.exists():
                missing.append(code)
                continue
            try:
                df = pd.read_parquet(p)
            except Exception as e:
                logger.warning(f"[mirror] 读取失败 {code}: {e}")
                missing.append(code)
                continue
            df = df[(df["date"] >= s_int) & (df["date"] <= e_int)]
            if len(df) == 0:
                continue
            out = pd.DataFrame({
                "trade_date": pd.to_datetime(df["date"].astype(str), format="%Y%m%d"),
                "stock_code": code,
                "open": df["q_open"] if adj == "qfq" and "q_open" in df.columns else df["open"],
                "high": df["q_high"] if adj == "qfq" and "q_high" in df.columns else df["high"],
                "low": df["q_low"] if adj == "qfq" and "q_low" in df.columns else df["low"],
                "close": df["q_close"] if adj == "qfq" and "q_close" in df.columns else df["close"],
                "volume": df["volume"],
                "amount": df["amount"],
                "vwap": df["amount"] / df["volume"].replace(0, np.nan),
                "pct_change": df["pct_chg"],
                # 不复权收盘价：估值派生（pe/pb/total_share/float_share/dividend_yield）的分母
                # 必须是原始价（复权价会系统性低估 PE/PB）。见 fundamental_data.derive_valuation_fields。
                "raw_close": df["close"],
            })
            for extra in ("turnover", "float_mv", "total_mv", "pe_ttm", "pb", "is_st"):
                if extra in df.columns:
                    out[extra] = df[extra].values
            frames.append(out)
        if missing:
            logger.warning(f"[mirror] 缺码 {len(missing)} 只: {missing[:10]}{'...' if len(missing) > 10 else ''}")
        if not frames:
            return None
        result = pd.concat(frames, ignore_index=True)
        return result.sort_values(["stock_code", "trade_date"]).reset_index(drop=True)

    def _fetch_stocks_legacy(
        self,
        stock_codes: list[str],
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame | None:
        """Fetch multiple stocks with caching. rqdatac batch → baostock fallback."""
        if adata_backend.is_enabled() and not CACHE_ONLY:
            return adata_backend.fetch_stocks(stock_codes, start_date, end_date)

        all_data: list[pd.DataFrame] = []
        to_fetch: list[str] = []

        req_start, req_end = pd.Timestamp(start_date), pd.Timestamp(end_date)

        for code in stock_codes:
            cached = self._load_cache(code)
            if cached is not None and len(cached) > 0:
                cache_min = cached["trade_date"].min()
                cache_max = cached["trade_date"].max()
                # Only use cache if it covers the full requested range
                # Allow 5-day tolerance for weekends/holidays at boundaries
                if cache_min <= req_start + pd.Timedelta(days=5) and cache_max >= req_end - pd.Timedelta(days=5):
                    filtered = cached[(cached["trade_date"] >= req_start) & (cached["trade_date"] <= req_end)]
                    if len(filtered) > 0:
                        all_data.append(filtered)
                        continue
            to_fetch.append(code)

        if to_fetch:
            if CACHE_ONLY:
                logger.warning(f"Cache-only mode: {len(to_fetch)} stocks not cached, skipping fetch")
            else:
                # Primary: baostock batch (free, no account needed)
                bs_fetched = set()
                if HAS_BAOSTOCK:
                    logger.info(f"[baostock] Fetching {len(to_fetch)} stocks...")
                    try:
                        with _bs_lock:
                            _baostock_login()
                            try:
                                for code in to_fetch:
                                    df = self._fetch_remote_bs(code, start_date, end_date, already_logged_in=True)
                                    if df is not None and len(df) > 0:
                                        existing = self._load_cache(code)
                                        if existing is not None:
                                            df = pd.concat([existing, df]).drop_duplicates("trade_date", keep="last").sort_values("trade_date")
                                        self._save_cache(code, df)
                                        filtered = df[(df["trade_date"] >= req_start) & (df["trade_date"] <= req_end)]
                                        if len(filtered) > 0:
                                            all_data.append(filtered)
                                        bs_fetched.add(self._normalize_stock_code(code))
                            finally:
                                _baostock_logout()
                    except RuntimeError as bse:
                        logger.warning(f"[baostock] unavailable (login failed): {bse}; falling back")

                # Fallback 1: rqdatac for remaining stocks (optional, paid)
                rq_fetched = set()
                rq_remaining = [c for c in to_fetch if self._normalize_stock_code(c) not in bs_fetched]
                if rq_remaining and _rqdatac_init():
                    for i in range(0, len(rq_remaining), 200):
                        chunk = rq_remaining[i:i+200]
                        rq_results = self._fetch_remote_rq(chunk, start_date, end_date)
                        for bs_code, df in rq_results.items():
                            if df is not None and len(df) > 0:
                                existing = self._load_cache(bs_code)
                                if existing is not None:
                                    df = pd.concat([existing, df]).drop_duplicates("trade_date", keep="last").sort_values("trade_date")
                                self._save_cache(bs_code, df)
                                filtered = df[(df["trade_date"] >= req_start) & (df["trade_date"] <= req_end)]
                                if len(filtered) > 0:
                                    all_data.append(filtered)
                                rq_fetched.add(bs_code)

                # Fallback 2: akshare（补丁：baostock 不可用/黑名单时自动降级，对齐多源设计）
                ak_remaining = [c for c in to_fetch
                                if self._normalize_stock_code(c) not in bs_fetched | rq_fetched]
                if ak_remaining:
                    import time as _time
                    logger.info(f"[akshare] Fallback fetching {len(ak_remaining)} stocks...")
                    for code in ak_remaining:
                        bs_norm = self._normalize_stock_code(code)
                        df = _fetch_akshare(bs_norm, start_date, end_date)
                        if df is not None and len(df) > 0:
                            existing = self._load_cache(bs_norm)
                            if existing is not None:
                                df = pd.concat([existing, df]).drop_duplicates("trade_date", keep="last").sort_values("trade_date")
                            self._save_cache(bs_norm, df)
                            filtered = df[(df["trade_date"] >= req_start) & (df["trade_date"] <= req_end)]
                            if len(filtered) > 0:
                                all_data.append(filtered)
                        _time.sleep(0.6)

        if all_data:
            result = pd.concat(all_data, ignore_index=True)
            if "amount" in result.columns and "volume" in result.columns:
                raw_vol = result["volume"].replace(0, np.nan)
                result["vwap"] = result["amount"] / raw_vol
            logger.info(f"Loaded {len(result):,} records for {result['stock_code'].nunique()} stocks")
            return result
        return None

    def calculate_forward_returns(self, df: pd.DataFrame, periods: list[int] = None) -> pd.DataFrame:
        """Add fwd_ret_{N}d columns."""
        periods = periods or [5]
        df = df.sort_values(["stock_code", "trade_date"])
        for p in periods:
            df[f"fwd_ret_{p}d"] = df.groupby("stock_code")["close"].transform(
                lambda x: x.shift(-p) / x - 1
            )
        return df


# --- PLACEHOLDER_BENCHMARK ---


def _try_xingyao_benchmark(name: str, start_date: str | None, end_date: str | None) -> pd.Series | None:
    """星耀基准指数日K；失败时返回 None，由入口报告数据缺失。

    - 不支持的基准（csi2000）与任何 BenchmarkServiceError/XingYaoError 都在这里吞掉；
      T10 起 sh000001（上证指数）与 sz50（上证50）已是受支持的名字。
    - CACHE_ONLY / QUANTGPT_OFFLINE 下不联网，只读已有 data/benchmark_xingyao 缓存。
    - 返回口径与旧链路一致：Series(index=trade_date, name=中文名)，首行 NaN 按旧口径 dropna。
    """
    try:
        from . import benchmark_service  # 延迟 import：不依赖星耀可用
    except Exception as e:  # pragma: no cover - 模块缺失/依赖异常
        logger.warning(f"[xingyao] benchmark_service 不可用: {e}")
        return None

    offline = CACHE_ONLY or os.environ.get("QUANTGPT_OFFLINE", "").lower() in ("1", "true", "yes")
    try:
        if offline:
            frame = benchmark_service.load_cache(name)
            if frame is None:
                return None
            frame = benchmark_service.trim(frame, start_date, end_date)
        else:
            frame = benchmark_service.get_benchmark(name, start_date, end_date)

        if frame is None or len(frame) == 0:
            return None
        ret = frame.set_index("trade_date")["ret"].dropna()
        if len(ret) == 0:
            return None
        ret.name = BENCHMARK_CODES.get(name, BENCHMARK_CODES["hs300"])["name"]
        logger.info(f"[xingyao] 基准 {name}: {len(ret)} 天（{len(frame)} 根日线）")
        return ret
    except Exception as e:
        logger.warning(f"[xingyao] 基准 {name} 获取失败: {e}")
        return None


def fetch_benchmark_returns(
    benchmark: str, start_date: str | None = None, end_date: str | None = None,
    cache_dir: str | None = None,
) -> pd.Series:
    """Fetch benchmark returns from XingYao only; legacy cache paths are ignored."""
    if not isinstance(benchmark, str) or not benchmark.strip() or benchmark.strip() == "auto":
        raise ValueError("取基准必须显式指定名字 / benchmark must be resolved explicitly before fetching")
    name = benchmark.strip()
    returns = _try_xingyao_benchmark(name, start_date, end_date)
    if returns is None:
        raise ValueError(f"星耀 (XingYao) 缺少基准 {name} 的日收益数据。")
    return returns


def _fetch_benchmark_returns_legacy(
    benchmark: str,
    start_date: str | None = None,
    end_date: str | None = None,
    cache_dir: str | None = None,
) -> pd.Series | None:
    """Fetch benchmark index daily returns.

    **基准必须显式传入**（T23/P3）：这里不再有内置默认。原先 ``benchmark="hs300"``
    的缺省与请求层的 ``sh000001`` 是两个互不相干的默认，谁生效取决于调用链；现在
    唯一解析点是 :func:`quantgpt.benchmark_policy.resolve_benchmark`，三个入口都先解析再取数。
    传 None / 空串 / ``auto`` 直接报错，不静默挑一个基准。

    优先级：``adata`` 后端（显式配置时，旧行为不变）→ **星耀基准指数服务（T3，
    quantgpt/benchmark_service.py，日K 分段拉取 + data/benchmark_xingyao 增量缓存）**
    → 旧链路（``data/benchmark`` 缓存 → rqdatac → baostock）。

    支持 sh000001(上证指数) / sz50(上证50) / hs300 / zz500 / csi500 / csi1000；
    星耀不支持的基准（csi2000）、星耀失败或离线时，一律回退旧链路；
    返回类型不变：``pd.Series``（index=trade_date，name=指数中文名，值=日收益，NaN 已 dropna）
    或 ``None``。
    """
    if not isinstance(benchmark, str) or not benchmark.strip() or benchmark.strip() == "auto":
        raise ValueError(
            "取基准必须显式指定名字：先调 quantgpt.benchmark_policy.resolve_benchmark 解析"
            f"（收到 {benchmark!r}）/ benchmark must be resolved explicitly before fetching"
        )
    benchmark = benchmark.strip()

    info = BENCHMARK_CODES.get(benchmark, BENCHMARK_CODES["hs300"])
    if adata_backend.is_enabled() and not CACHE_ONLY and start_date:
        resolved = benchmark if benchmark in BENCHMARK_CODES else "hs300"
        return adata_backend.fetch_benchmark_returns(resolved, info["name"], start_date, end_date)

    xingyao_returns = _try_xingyao_benchmark(benchmark, start_date, end_date)
    if xingyao_returns is not None:
        return xingyao_returns

    cache_dir = cache_dir or str(_PROJECT_ROOT / "data" / "benchmark")
    os.makedirs(cache_dir, exist_ok=True)

    cache_path = os.path.join(cache_dir, f"benchmark_{benchmark}.parquet")

    # Try cache first
    if os.path.exists(cache_path):
        try:
            df = pd.read_parquet(cache_path)
            df["trade_date"] = pd.to_datetime(df["trade_date"])
            df = df.sort_values("trade_date")
            cache_min = df["trade_date"].min()
            cache_max = df["trade_date"].max()
            req_s = pd.Timestamp(start_date) if start_date else cache_min
            req_e = pd.Timestamp(end_date) if end_date else cache_max
            # Only use cache if it covers the full requested range
            if cache_min <= req_s + pd.Timedelta(days=5) and cache_max >= req_e - pd.Timedelta(days=5):
                ret = df.set_index("trade_date")["daily_return"].dropna()
                ret.name = info["name"]
                if start_date:
                    ret = ret[ret.index >= pd.Timestamp(start_date)]
                if end_date:
                    ret = ret[ret.index <= pd.Timestamp(end_date)]
                if len(ret) > 1:
                    return ret
        except Exception:
            pass

    if CACHE_ONLY:
        logger.warning(f"Cache-only mode: benchmark {benchmark} not cached, returning None")
        return None

    start_date = start_date or (datetime.now() - timedelta(days=365 * 5)).strftime("%Y-%m-%d")
    end_date = end_date or datetime.now().strftime("%Y-%m-%d")

    # Try rqdatac
    rq_code = info.get("rqdatac")
    if rq_code and _rqdatac_init():
        try:
            rq_df = rqdatac.get_price(
                rq_code,
                start_date=start_date,
                end_date=end_date,
                frequency='1d',
                adjust_type='pre',
                expect_df=True,
            )
            if rq_df is not None and len(rq_df) > 0:
                rq_df = rq_df.reset_index()
                if "date" in rq_df.columns:
                    rq_df = rq_df.rename(columns={"date": "trade_date"})
                rq_df["trade_date"] = pd.to_datetime(rq_df["trade_date"])
                rq_df["close"] = pd.to_numeric(rq_df["close"], errors="coerce")
                rq_df = rq_df.sort_values("trade_date")
                rq_df["daily_return"] = rq_df["close"].pct_change()
                rq_df[["trade_date", "close", "daily_return"]].to_parquet(cache_path, index=False)
                ret = rq_df.set_index("trade_date")["daily_return"].dropna()
                ret.name = info["name"]
                logger.info(f"[rqdatac] Benchmark {benchmark}: {len(ret)} days")
                return ret
        except Exception as e:
            logger.warning(f"rqdatac benchmark fetch failed: {e}, falling back to baostock")

    # Fallback: baostock
    bs_code = info["baostock"]
    with _bs_lock:
        _baostock_login()
        try:
            _bs_query_count()
            rs = bs.query_history_k_data_plus(
                bs_code,
                "date,close",
                start_date=start_date,
                end_date=end_date,
                frequency="d",
                adjustflag="2",
            )
            rows = []
            while rs.error_code == "0" and rs.next():
                rows.append(rs.get_row_data())
            if not rows:
                return None
            df = pd.DataFrame(rows, columns=rs.fields)
            df["trade_date"] = pd.to_datetime(df["date"])
            df["close"] = pd.to_numeric(df["close"], errors="coerce")
            df = df.sort_values("trade_date")
            df["daily_return"] = df["close"].pct_change()
            df[["trade_date", "close", "daily_return"]].to_parquet(cache_path, index=False)
            ret = df.set_index("trade_date")["daily_return"].dropna()
            ret.name = info["name"]
            logger.info(f"[baostock] Benchmark {benchmark}: {len(ret)} days")
            return ret
        finally:
            _baostock_logout()


def _fetch_akshare(bs_code: str, start_date: str, end_date: str) -> pd.DataFrame | None:
    raise RuntimeError("AkShare 已停用；请使用 stockdb 镜像。")


def _fetch_akshare_legacy(bs_code: str, start_date: str, end_date: str) -> pd.DataFrame | None:
    """Fetch single stock daily data from akshare (东方财富).

    Args:
        bs_code: baostock format code, e.g. "sh.600519"
        start_date: "YYYY-MM-DD"
        end_date: "YYYY-MM-DD"

    Returns DataFrame with columns matching cache format, or None.
    """
    try:
        import akshare as ak
    except ImportError:
        return None

    try:
        # Convert bs_code (sh.600519) to akshare symbol (600519)
        symbol = bs_code.split(".")[1]
        ak_start = start_date.replace("-", "")
        ak_end = end_date.replace("-", "")

        fn = getattr(ak, "stock_zh_a_hist_em", None) or ak.stock_zh_a_hist
        df = fn(
            symbol=symbol, period="daily",
            start_date=ak_start, end_date=ak_end, adjust="qfq",
        )
        if df is None or len(df) == 0:
            return None

        df = df.rename(columns={
            "日期": "trade_date",
            "开盘": "open",
            "最高": "high",
            "最低": "low",
            "收盘": "close",
            "成交量": "volume",
            "成交额": "amount",
            "涨跌幅": "pct_change",
        })
        df["stock_code"] = bs_code
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        for col in ("open", "high", "low", "close", "volume", "amount", "pct_change"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df[["trade_date", "stock_code", "open", "high", "low", "close", "volume", "amount", "pct_change"]]
        return df.sort_values("trade_date")
    except Exception as e:
        logger.warning(f"[akshare] Failed to fetch {bs_code}: {e}")
        return None


def fetch_universe_market_data(
    universe: str,
    start_date: str,
    end_date: str,
    rolling: bool = True,
) -> tuple[pd.DataFrame | None, list[str]]:
    """Fetch market data with a **monthly point-in-time** universe.

    ``rolling=False`` preserves the old fixed-at-start behavior. With rolling=True:
    1. Build monthly constituent snapshots (``get_universe(name, date=month_start)``);
    2. Fetch the union of all codes once;
    3. Add a boolean ``in_universe`` column per (trade_date month, stock_code);
    4. ``run_factor_backtest`` filters inactive rows before grouping/IC/returns,
       while factor history remains available for stocks that enter later.

    The monthly frequency is intentional: exact daily snapshots would multiply
    metadata/network work, while monthly membership is already point-in-time and
    is the normal research convention. Tests and non-index universes can use
    ``rolling=False`` / the legacy path.
    """
    if not rolling:
        stock_codes = get_universe(universe, date=start_date)
        market_df = MarketDataFetcher().fetch_stocks(stock_codes, start_date, end_date)
        return market_df, stock_codes

    start_ts = pd.Timestamp(start_date)
    end_ts = pd.Timestamp(end_date)
    month_starts = list(pd.date_range(start_ts.to_period("M").start_time, end_ts, freq="MS"))
    if not month_starts:
        month_starts = [start_ts]

    membership_frames: list[pd.DataFrame] = []
    union: set[str] = set()
    try:
        from . import universe_service  # lazy: avoid import cycles
    except Exception:  # pragma: no cover
        universe_service = None

    for month_start in month_starts:
        date_str = month_start.strftime("%Y-%m-%d")
        if universe in UNIVERSES:
            codes = get_universe(universe, date=date_str)
        elif universe_service is not None:
            # Read the cached point-in-time table directly. Do NOT call
            # get_universe() here: for months before an index launch it falls
            # back to baostock and logs in/out 80+ times (minutes of latency).
            try:
                codes = universe_service.members(universe, date_str)
            except Exception:
                codes = None
        else:
            codes = get_universe(universe, date=date_str)
        if not codes:
            # Before index launch / cache miss: no membership for this month.
            # The first later month with data becomes the initial universe.
            continue
        union.update(codes)
        membership_frames.append(pd.DataFrame({
            "month": month_start,
            "stock_code": list(codes),
            "in_universe": True,
        }))

    if not union:
        # No usable membership metadata (e.g. offline cache miss) → old behavior
        # rather than silently returning an empty backtest.
        stock_codes = get_universe(universe, date=start_date)
        market_df = MarketDataFetcher().fetch_stocks(stock_codes, start_date, end_date)
        return market_df, stock_codes

    stock_codes = sorted(union)
    market_df = MarketDataFetcher().fetch_stocks(stock_codes, start_date, end_date)
    if market_df is None or len(market_df) == 0:
        return market_df, stock_codes

    market_df = market_df.copy()
    market_df["month"] = pd.to_datetime(market_df["trade_date"]).dt.to_period("M").dt.start_time
    membership = pd.concat(membership_frames, ignore_index=True).drop_duplicates(
        ["month", "stock_code"], keep="last"
    )
    market_df = market_df.merge(membership, on=["month", "stock_code"], how="left")
    market_df["in_universe"] = market_df["in_universe"].notna()
    return market_df, stock_codes


def refresh_all_cached_stocks():
    raise RuntimeError("旧数据刷新已停用；请运行 stockdb/星耀增量同步。")


def _refresh_all_cached_stocks_legacy():
    """Refresh all cached stock data with incremental updates.

    Data source priority: akshare (same-day data) → baostock (fallback).
    rqdatac is globally disabled, only manual prefetch can use it.
    Designed to run as a daily cron job after market close (e.g. 15:10 CST).
    """
    _refresh_all_cached_stocks_impl()


def _refresh_all_cached_stocks_impl():
    """Incremental refresh implementation: akshare → baostock."""
    fetcher = MarketDataFetcher()
    cache_dir = fetcher.stock_cache_dir
    today = datetime.now().strftime("%Y-%m-%d")

    # Collect all cached stock codes and their last dates
    parquet_files = [f for f in os.listdir(cache_dir) if f.endswith(".parquet")]
    if not parquet_files:
        logger.info("[refresh] No cached stocks found, skipping")
        return

    stocks_to_update: list[tuple] = []  # (bs_code, start_date)
    for fname in parquet_files:
        bs_code = fname.replace(".parquet", "").replace("_", ".", 1)  # sh_600519 → sh.600519
        try:
            df = pd.read_parquet(os.path.join(cache_dir, fname))
            last_date = pd.to_datetime(df["trade_date"]).max()
            # Need update if last cached date is before today
            if last_date.strftime("%Y-%m-%d") < today:
                # Fetch from the day after last cached date
                fetch_start = (last_date + timedelta(days=1)).strftime("%Y-%m-%d")
                stocks_to_update.append((bs_code, fetch_start))
        except Exception as e:
            logger.warning(f"[refresh] Failed to read {fname}: {e}")
            continue

    if not stocks_to_update:
        logger.info("[refresh] All stocks up to date")
        return

    logger.info(f"[refresh] Updating {len(stocks_to_update)} stocks up to {today}")

    updated = 0
    failed = 0
    bs_fallback = 0

    # Phase 1: Try akshare (supports same-day data)
    bs_remaining: list[tuple] = []
    for bs_code, start_date in stocks_to_update:
        try:
            new_data = _fetch_akshare(bs_code, start_date, today)
            if new_data is not None and len(new_data) > 0:
                existing = fetcher._load_cache(bs_code)
                if existing is not None:
                    merged = pd.concat([existing, new_data]).drop_duplicates("trade_date", keep="last").sort_values("trade_date")
                else:
                    merged = new_data
                fetcher._save_cache(bs_code, merged)
                updated += 1
            else:
                bs_remaining.append((bs_code, start_date))
        except Exception as e:
            logger.warning(f"[refresh] akshare failed for {bs_code}: {e}")
            bs_remaining.append((bs_code, start_date))

    # Phase 2: Fallback to baostock for remaining stocks
    if bs_remaining and HAS_BAOSTOCK:
        logger.info(f"[refresh] Falling back to baostock for {len(bs_remaining)} stocks")
        with _bs_lock:
            _baostock_login()
            try:
                for bs_code, start_date in bs_remaining:
                    try:
                        new_data = fetcher._fetch_remote_bs(bs_code, start_date, today, already_logged_in=True)
                        if new_data is not None and len(new_data) > 0:
                            existing = fetcher._load_cache(bs_code)
                            if existing is not None:
                                merged = pd.concat([existing, new_data]).drop_duplicates("trade_date", keep="last").sort_values("trade_date")
                            else:
                                merged = new_data
                            fetcher._save_cache(bs_code, merged)
                            updated += 1
                            bs_fallback += 1
                    except Exception as e:
                        logger.warning(f"[refresh] baostock failed for {bs_code}: {e}")
                        failed += 1
            finally:
                _baostock_logout()

    no_data = len(stocks_to_update) - updated - failed
    logger.info(f"[refresh] Done: {updated} updated (akshare: {updated - bs_fallback}, baostock: {bs_fallback}), {failed} failed, {no_data} no new data")


def refresh_all_stocks_full(stock_codes: list[str] | None = None, start_date: str | None = None, end_date: str | None = None):
    raise RuntimeError("旧数据刷新已停用；请运行 stockdb/星耀增量同步。")


def _refresh_all_stocks_full_legacy(stock_codes: list[str] | None = None, start_date: str | None = None, end_date: str | None = None):
    """Full refresh via rqdatac. Manual trigger only.

    Fetches complete history for given stocks (or all cached stocks) and
    overwrites the cache. Uses rqdatac batch API for efficiency.
    """
    if not _rqdatac_init():
        raise RuntimeError("rqdatac not available — check credentials")

    fetcher = MarketDataFetcher()
    cache_dir = fetcher.stock_cache_dir
    today = end_date or datetime.now().strftime("%Y-%m-%d")
    start = start_date or "2020-01-01"

    # Default: all cached stocks
    if stock_codes is None:
        parquet_files = [f for f in os.listdir(cache_dir) if f.endswith(".parquet")]
        stock_codes = [f.replace(".parquet", "").replace("_", ".", 1) for f in parquet_files]

    if not stock_codes:
        logger.info("[full_refresh] No stocks to update")
        return

    logger.info(f"[full_refresh] rqdatac full refresh: {len(stock_codes)} stocks, {start} to {today}")

    updated = 0
    failed = 0
    chunk_size = 50  # rqdatac batch limit

    for i in range(0, len(stock_codes), chunk_size):
        chunk = stock_codes[i:i + chunk_size]
        try:
            results = fetcher._fetch_remote_rq(chunk, start, today)
            for bs_code, df in results.items():
                if df is not None and len(df) > 0:
                    fetcher._save_cache(bs_code, df)
                    updated += 1
        except Exception as e:
            logger.warning(f"[full_refresh] Chunk failed: {e}")
            failed += len(chunk)

        if (i + chunk_size) % 500 == 0:
            logger.info(f"[full_refresh] Progress: {min(i + chunk_size, len(stock_codes))}/{len(stock_codes)}")

    logger.info(f"[full_refresh] Done: {updated} updated, {failed} failed")


def refresh_all_stocks_rqdatac_incremental():
    raise RuntimeError("旧数据刷新已停用；请运行 stockdb/星耀增量同步。")


def _refresh_all_stocks_rqdatac_incremental_legacy():
    """Incremental refresh via rqdatac. Manual trigger only.

    Same logic as the daily akshare/baostock refresh, but uses rqdatac
    as the data source. Only fetches data from last cached date to today.
    """
    if not _rqdatac_init():
        raise RuntimeError("rqdatac not available — check credentials")

    fetcher = MarketDataFetcher()
    cache_dir = fetcher.stock_cache_dir
    today = datetime.now().strftime("%Y-%m-%d")

    parquet_files = [f for f in os.listdir(cache_dir) if f.endswith(".parquet")]
    if not parquet_files:
        logger.info("[rq_incr] No cached stocks found")
        return

    stocks_to_update: list[tuple] = []
    for fname in parquet_files:
        bs_code = fname.replace(".parquet", "").replace("_", ".", 1)
        try:
            df = pd.read_parquet(os.path.join(cache_dir, fname))
            last_date = pd.to_datetime(df["trade_date"]).max()
            if last_date.strftime("%Y-%m-%d") < today:
                fetch_start = (last_date + timedelta(days=1)).strftime("%Y-%m-%d")
                stocks_to_update.append((bs_code, fetch_start))
        except Exception:
            continue

    if not stocks_to_update:
        logger.info("[rq_incr] All stocks up to date")
        return

    logger.info(f"[rq_incr] rqdatac incremental: {len(stocks_to_update)} stocks to {today}")

    updated = 0
    failed = 0
    chunk_size = 50

    # Group by start_date for efficient batch fetching
    from collections import defaultdict
    by_start: defaultdict[str, list] = defaultdict(list)
    for bs_code, start_date in stocks_to_update:
        by_start[start_date].append(bs_code)

    for start_date, codes in by_start.items():
        for i in range(0, len(codes), chunk_size):
            chunk = codes[i:i + chunk_size]
            try:
                results = fetcher._fetch_remote_rq(chunk, start_date, today)
                for bs_code, df in results.items():
                    if df is not None and len(df) > 0:
                        existing = fetcher._load_cache(bs_code)
                        if existing is not None:
                            merged = pd.concat([existing, df]).drop_duplicates("trade_date", keep="last").sort_values("trade_date")
                        else:
                            merged = df
                        fetcher._save_cache(bs_code, merged)
                        updated += 1
            except Exception as e:
                logger.warning(f"[rq_incr] Chunk failed: {e}")
                failed += len(chunk)

        logger.info(f"[rq_incr] start_date={start_date}: processed {len(codes)} stocks")

    logger.info(f"[rq_incr] Done: {updated} updated, {failed} failed, {len(stocks_to_update) - updated - failed} no new data")
