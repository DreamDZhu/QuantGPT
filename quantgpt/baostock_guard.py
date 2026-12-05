"""baostock 官方限流规则的本地位守（跨进程、跨线程）。

官方规则（用户转述官网）:
- 每日 API 请求 ≤ 50000 次，超限进黑名单控制；禁止并发连接访问。
- 本自然年首次被限 → 冻结 12 小时；本年多次被限 → 冻结时长 = 本年累计次数 × 12 小时。

本模块提供:
- acquire(n=1):     每个 API 请求（login / query）前调用；超预算或冻结期抛异常，不发起真实请求
- session():        login → … → logout 全程持跨进程锁，保证无并发连接（可重入）
- mark_blacklisted(): 检测到黑名单响应时调用，记录事件并计算本地冻结截止时间
- state():          查看当日用量/冻结状态（诊断用）

环境变量:
- QUANTGPT_BAOSTOCK_DAILY_LIMIT  日预算（默认 45000，官方 50000 留 10% 安全边际）
- QUANTGPT_BAOSTOCK_STATE        状态文件路径（默认 <repo>/data/state/baostock_usage.json）
- QUANTGPT_BAOSTOCK_BYPASS=1     绕过守卫（仅测试用）
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

DEFAULT_DAILY_LIMIT = 45_000
FREEZE_HOURS_PER_EVENT = 12
_YEAR_EVENT_WINDOW = 366 * 24 * 3600  # 只保留一年内的事件用于计数
_KEEP_DAYS = 7


class BaostockBudgetExceeded(RuntimeError):
    """当日 API 预算耗尽。调用方应降级到其他数据源，而不是重试。"""


class BaostockBlocked(RuntimeError):
    """本地冻结期（模拟官方黑名单）。调用方不得再连接 baostock。"""


def _bypass() -> bool:
    return os.environ.get("QUANTGPT_BAOSTOCK_BYPASS", "").strip().lower() in ("1", "true", "yes")


def _state_path() -> Path:
    env = os.environ.get("QUANTGPT_BAOSTOCK_STATE", "").strip()
    if env:
        return Path(env)
    repo_root = Path(__file__).resolve().parent.parent
    return repo_root / "data" / "state" / "baostock_usage.json"


def _daily_limit() -> int:
    try:
        return int(os.environ.get("QUANTGPT_BAOSTOCK_DAILY_LIMIT", DEFAULT_DAILY_LIMIT))
    except ValueError:
        return DEFAULT_DAILY_LIMIT


class _FileMutex:
    """跨进程互斥（Windows: msvcrt.locking 轮询；POSIX: fcntl.flock）。"""

    def __init__(self, path: Path):
        self.path = path
        self._f = None
        self._posix = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.path, "a+b")
        if self._f.seek(0, os.SEEK_END) == 0:
            self._f.write(b"\0")
            self._f.flush()
        self._f.seek(0)
        try:
            import msvcrt  # type: ignore
            waited = 0.0
            last_warn = 0
            while True:
                try:
                    msvcrt.locking(self._f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
                    waited += 0.05
                    if waited - last_warn >= 60:
                        last_warn = waited
                        import logging
                        logging.getLogger(__name__).warning(
                            "baostock 锁等待超过 %ds（路径 %s）：可能有会话未释放", int(waited), self.path
                        )
            self._posix = None
        except ImportError:
            import fcntl  # type: ignore
            fcntl.flock(self._f.fileno(), fcntl.LOCK_EX)
            self._posix = fcntl
        return self

    def __exit__(self, *exc):
        try:
            if self._posix is not None:
                self._posix.flock(self._f.fileno(), self._posix.LOCK_UN)
            else:
                import msvcrt  # type: ignore
                self._f.seek(0)
                msvcrt.locking(self._f.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self._f.close()
            self._f = None
        return False


def _state_lock_path() -> Path:
    p = _state_path()
    return p.parent / (p.stem + ".state.lock")


def _session_lock_path() -> Path:
    p = _state_path()
    return p.parent / (p.stem + ".session.lock")


def _read_state() -> dict:
    p = _state_path()
    if not p.exists():
        return {"version": 1, "daily": {}, "blocked_events": [], "blocked_until": None}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        d.setdefault("daily", {})
        d.setdefault("blocked_events", [])
        d.setdefault("blocked_until", None)
        return d
    except Exception:
        return {"version": 1, "daily": {}, "blocked_events": [], "blocked_until": None}


def _write_state(d: dict) -> None:
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _prune(d: dict, now: float) -> None:
    daily = d.get("daily", {})
    if len(daily) > _KEEP_DAYS:
        keep = sorted(daily)[-_KEEP_DAYS:]
        d["daily"] = {k: daily[k] for k in keep}
    events = d.get("blocked_events", [])
    d["blocked_events"] = [t for t in events if now - t <= _YEAR_EVENT_WINDOW * 2]


def acquire(n: int = 1, now: float | None = None) -> None:
    """每个 baostock API 请求前调用。超预算/冻结期抛异常且不计数。"""
    if _bypass():
        return
    now = time.time() if now is None else now
    with _FileMutex(_state_lock_path()):
        d = _read_state()
        blocked_until = d.get("blocked_until")
        if blocked_until and now < blocked_until:
            remain = int(blocked_until - now)
            raise BaostockBlocked(
                f"baostock 本地冻结中（模拟官方黑名单），剩余 {remain//3600}h{remain%3600//60}m，"
                f"冻结截止 {datetime.fromtimestamp(blocked_until):%Y-%m-%d %H:%M:%S}"
            )
        daily = d.setdefault("daily", {})
        day = _day_key(now)
        limit = _daily_limit()
        used = int(daily.get(day, 0))
        if used + n > limit:
            raise BaostockBudgetExceeded(
                f"baostock 当日预算耗尽：已用 {used} + 本次 {n} > 上限 {limit}（官方 50000/日，本地留安全边际）"
            )
        daily[day] = used + n
        _prune(d, now)
        d["last_updated"] = now
        _write_state(d)


def mark_blacklisted(message: str = "", now: float | None = None) -> int:
    """记录一次黑名单事件，按 12h × 本年累计次数 计算冻结截止。返回冻结小时数。"""
    if _bypass():
        return 0
    now = time.time() if now is None else now
    with _FileMutex(_state_lock_path()):
        d = _read_state()
        events = d.setdefault("blocked_events", [])
        events.append(now)
        year = datetime.fromtimestamp(now).year
        count = sum(1 for t in events if datetime.fromtimestamp(t).year == year)
        freeze_hours = FREEZE_HOURS_PER_EVENT * count
        d["blocked_until"] = now + freeze_hours * 3600
        d["last_block_message"] = str(message)[:300]
        d["last_block_at"] = now
        _prune(d, now)
        _write_state(d)
    return freeze_hours


# 会话锁持有状态（按线程记录深度，保证同线程可重入）
_session_owner: dict[int, int] = {}
_session_guard = threading.Lock()
_session_mutex: _FileMutex | None = None
_session_rlock = threading.RLock()   # 进程内串行（Windows 字节锁同进程多句柄不互斥，需线程锁配合）


@contextmanager
def session():
    """login…logout 全程独占（进程内 + 跨进程单连接）。同线程可重入。"""
    if _bypass():
        yield
        return
    global _session_mutex
    tid = threading.get_ident()
    with _session_guard:
        depth = _session_owner.get(tid, 0)
    if depth == 0:
        _session_rlock.acquire()  # 可能阻塞，不能持 _session_guard
        try:
            m = _FileMutex(_session_lock_path())
            m.__enter__()
        except Exception:
            _session_rlock.release()
            raise
        with _session_guard:
            _session_mutex = m
            _session_owner[tid] = 1
    else:
        with _session_guard:
            _session_owner[tid] = depth + 1
    try:
        yield
    finally:
        m = None
        with _session_guard:
            depth = _session_owner.get(tid, 1) - 1
            if depth <= 0:
                _session_owner.pop(tid, None)
                m, _session_mutex = _session_mutex, None
            else:
                _session_owner[tid] = depth
        if m is not None:
            m.__exit__(None, None, None)
            _session_rlock.release()


def state(now: float | None = None) -> dict:
    """诊断快照：当日用量、剩余额度、冻结状态、本年黑名单次数。"""
    now = time.time() if now is None else now
    d = _read_state()
    day = _day_key(now)
    used = int(d.get("daily", {}).get(day, 0))
    year = datetime.fromtimestamp(now).year
    events = [t for t in d.get("blocked_events", []) if datetime.fromtimestamp(t).year == year]
    return {
        "date": day,
        "used": used,
        "limit": _daily_limit(),
        "remaining": max(0, _daily_limit() - used),
        "blocked_until": d.get("blocked_until"),
        "blocked_now": bool(d.get("blocked_until") and now < d["blocked_until"]),
        "year_blacklist_events": len(events),
        "state_file": str(_state_path()),
    }
