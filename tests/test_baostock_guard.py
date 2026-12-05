"""baostock 限流守卫单测（假时钟，不触网）。

覆盖: 日预算封顶 / 跨日重置 / 黑名单冻结 12h / 本年多次累进 / 会话锁可重入 / bypass
"""
from __future__ import annotations

import os
import threading
import time

import pytest

from quantgpt import baostock_guard as g


@pytest.fixture()
def guard_state(tmp_path, monkeypatch):
    state = tmp_path / "bs_state.json"
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_STATE", str(state))
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_DAILY_LIMIT", "3")
    monkeypatch.delenv("QUANTGPT_BAOSTOCK_BYPASS", raising=False)
    yield state


def _ts(y, m, d, hh=10):
    from datetime import datetime
    return datetime(y, m, d, hh).timestamp()


def test_daily_budget_cap(guard_state):
    now = _ts(2026, 12, 5)
    g.acquire(now=now)
    g.acquire(now=now)
    g.acquire(now=now)
    with pytest.raises(g.BaostockBudgetExceeded):
        g.acquire(now=now)
    st = g.state(now=now)
    assert st["used"] == 3 and st["remaining"] == 0


def test_cross_day_reset(guard_state):
    d1 = _ts(2026, 12, 5)
    for _ in range(3):
        g.acquire(now=d1)
    d2 = _ts(2026, 12, 6)
    g.acquire(now=d2)  # 新的一天额度重置
    assert g.state(now=d2)["used"] == 1


def test_blacklist_freeze_12h(guard_state):
    t0 = _ts(2026, 12, 5, 9)
    hours = g.mark_blacklisted("黑名单用户，请与管理员联系", now=t0)
    assert hours == 12
    with pytest.raises(g.BaostockBlocked):
        g.acquire(now=t0 + 11 * 3600)
    g.acquire(now=t0 + 12 * 3600 + 1)  # 冻结结束可恢复


def test_blacklist_escalation(guard_state):
    t0 = _ts(2026, 12, 5, 9)
    g.mark_blacklisted("黑名单", now=t0)
    t1 = t0 + 13 * 3600  # 第二次（同一年）
    hours = g.mark_blacklisted("黑名单", now=t1)
    assert hours == 24  # 12h × 本年累计 2 次
    with pytest.raises(g.BaostockBlocked):
        g.acquire(now=t1 + 23 * 3600)
    g.acquire(now=t1 + 24 * 3600 + 1)


def test_new_year_counter_resets(guard_state):
    t0 = _ts(2026, 12, 30, 9)
    g.mark_blacklisted("黑名单", now=t0)
    t1 = _ts(2027, 1, 2, 9)  # 新年度第一次
    hours = g.mark_blacklisted("黑名单", now=t1)
    assert hours == 12


def test_session_reentrant():
    os.environ["QUANTGPT_BAOSTOCK_BYPASS"] = "1"
    try:
        with g.session():
            with g.session():  # 同线程重入不阻塞
                pass
    finally:
        os.environ.pop("QUANTGPT_BAOSTOCK_BYPASS", None)


def test_session_lock_serializes_threads(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_STATE", str(tmp_path / "s.json"))
    monkeypatch.delenv("QUANTGPT_BAOSTOCK_BYPASS", raising=False)
    overlap = []
    inside = threading.Event()

    def worker(name):
        with g.session():
            if inside.is_set():
                overlap.append(name)
            inside.set()
            time.sleep(0.05)
            inside.clear()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not overlap, "存在并发会话"


def test_bypass_skips_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_STATE", str(tmp_path / "b.json"))
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_DAILY_LIMIT", "1")
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_BYPASS", "1")
    for _ in range(5):
        g.acquire()
    assert not os.path.exists(tmp_path / "b.json")
