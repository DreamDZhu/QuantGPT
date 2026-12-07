"""数据健康 API v2 单测（T5）。

纪律：全部用 tmp_path 构造 mirror/xingyao/benchmark/state 目录，monkeypatch 路径常量与
XingYao 客户端——不读真实数据、不联网。真实探针只在文件末尾，标 integration +
skipif(XY_INTEGRATION != 1)。
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quantgpt import api_server
from quantgpt.routes import data_health as dh
from quantgpt.xingyao_client import XingYaoError

_INTEGRATION = os.environ.get("XY_INTEGRATION") == "1"

TODAY = int(date.today().strftime("%Y%m%d"))
YESTERDAY = int((date.today() - timedelta(days=1)).strftime("%Y%m%d"))
COMPARE_DATE = 20240506

# 5 只股票的构造样本：close 相对差 0/1%/2%/3%/4%，amount 0/0.5%/1%/1.5%/2%，volume 0/0.2%..0.8%
CLOSE_REL = [0.0, 0.01, 0.02, 0.03, 0.04]
AMOUNT_REL = [0.0, 0.005, 0.01, 0.015, 0.02]
VOLUME_REL = [0.0, 0.002, 0.004, 0.006, 0.008]
MIRROR_CLOSE, MIRROR_VOLUME, MIRROR_AMOUNT = 10.0, 1000.0, 10000.0
CODES = [f"60000{i}" for i in range(5)]


def _reset_caches() -> None:
    for cache in (dh._summary_cache, dh._sources_cache, dh._compare_cache, dh._probe_cache):
        cache.clear()


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _mirror(d: Path, *, with_data: bool = True) -> None:
    """stockdb 镜像：meta.json / codes.json / daily/*.parquet / panel/panel_YYYY.parquet。"""
    (d / "daily").mkdir(parents=True, exist_ok=True)
    (d / "panel").mkdir(parents=True, exist_ok=True)
    if not with_data:
        return
    codes = {f"sh_{code}": {"rows": 20, "first": 20200102, "last": COMPARE_DATE} for code in CODES}
    _write_json(d / "meta.json", {
        "built_at": "2026-12-05T09:21:38",
        "stats": {"mode": "full", "codes_written": 5, "rows_total": 100},
        "codes": codes,
        "files": 5,
        "total_rows": 100,
    })
    _write_json(d / "codes.json", [{"code": code, "kind": "stock"} for code in CODES + ["600005"]])
    for code in CODES:
        pd.DataFrame({
            "date": [20240503, COMPARE_DATE],
            "code": [int(code)] * 2,
            "close": [MIRROR_CLOSE, MIRROR_CLOSE],
            "volume": [MIRROR_VOLUME, MIRROR_VOLUME],
            "amount": [MIRROR_AMOUNT, MIRROR_AMOUNT],
            "adj_factor": [1.0, 1.0],
            "q_close": [MIRROR_CLOSE, MIRROR_CLOSE],
        }).to_parquet(d / "daily" / f"sh_{code}.parquet", index=False)
    pd.DataFrame({"date": [COMPARE_DATE], "code": [600000], "close": [10.0]}).to_parquet(
        d / "panel" / "panel_2024.parquet", index=False)


def _xingyao(d: Path, *, with_data: bool = True) -> None:
    """星耀落盘：60m/*.parquet + meta.json（根）+ state.json + 成分 + 财报表 + PIT + 快照。"""
    for sub in ("60m", "index_constituent", "financials", "fundamentals_pit", "fundamentals/20261205"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    if not with_data:
        return
    bars = pd.DataFrame({
        "datetime": pd.to_datetime(["2024-05-06 09:30", "2024-05-06 10:30"]),
        "open": [10.0, 10.1], "high": [10.2, 10.3], "low": [9.9, 10.0], "close": [10.1, 10.2],
        "volume": [100, 200], "amount": [1000.0, 2000.0], "is_final": [True, True],
    })
    bars.to_parquet(d / "60m" / "sh_600000.parquet", index=False)
    bars.to_parquet(d / "60m" / "sh_600001.parquet", index=False)
    _write_json(d / "meta.json", {
        "built_at": "2026-12-05T13:30:00",
        "files": 2, "rows": 4, "first": "2024-05-06 09:30:00", "last": "2024-05-06 10:30:00",
    })
    _write_json(d / "state.json", {"version": 1, "windows": {"20140101_20141226": 56}})

    # 成分：3 条记录，其中 2 条当前在册（indate<=today 且 outdate 为空/未来）
    pd.DataFrame({
        "stock6": ["600000", "600001", "600002"],
        "indate": [20200102, 20200102, TODAY],
        "outdate": [None, 20230113, None],
        "index_name": ["沪深300"] * 3,
    }).to_parquet(d / "index_constituent" / "hs300.parquet", index=False)
    for name in ("zz500", "csi1000"):
        pd.DataFrame({
            "stock6": ["600003"], "indate": [20200102], "outdate": [None], "index_name": [name],
        }).to_parquet(d / "index_constituent" / f"{name}.parquet", index=False)

    pd.DataFrame({"CODE": CODES[:3], "NET_PROFIT": [1, 2, 3]}).to_parquet(
        d / "financials" / "income.parquet", index=False)
    _write_json(d / "financials" / "income.state.json", {
        "version": 1,
        "done_batches": {"a": {"codes": 3, "rows": 3}},
        "failed_batches": {"b": {"codes": 1, "error": "timeout"}},
    })

    pd.DataFrame({
        "code": ["600000"] * 7, "trade_date": [COMPARE_DATE] * 7,
        "indicator": ["eps"] * 7, "value": [1.0] * 7,
    }).to_parquet(d / "fundamentals_pit" / "panel.parquet", index=False)
    _write_json(d / "fundamentals_pit" / "meta.json", {
        "generated_at": "2026-12-05T13:27:53",
        "window": [20240401, 20240430],
        "coverage_rule": "覆盖率<60% ⇒ usable=false",
        "indicators": {
            "eps": {"periods": {"20240331": {"codes": 3, "coverage": 1.0, "usable": True}}},
            "bps": {"periods": {"20240331": {"codes": 0, "coverage": 0.0, "usable": False}}},
        },
    })

    pd.DataFrame({
        "code": ["600000"] * 4, "period": ["20240331"] * 4,
        "category": ["盈利"] * 4, "indicator": ["eps"] * 4, "value": [1.0] * 4, "unit": ["元"] * 4,
    }).to_parquet(d / "fundamentals" / "20261205" / "indicators.parquet", index=False)


def _benchmark(d: Path, *, with_data: bool = True) -> None:
    d.mkdir(parents=True, exist_ok=True)
    if not with_data:
        return
    for name in ("hs300", "zz500", "csi1000"):
        dates = ["2024-05-02", "2024-05-03", "2024-05-06"] if name == "hs300" else ["2024-05-03", "2024-05-06"]
        pd.DataFrame({
            "trade_date": pd.to_datetime(dates),
            "close": [1.0, 1.1, 1.2][: len(dates)],
            "ret": [0.0, 0.1, 0.09][: len(dates)],
        }).to_parquet(d / f"{name}.parquet", index=False)


class FakeXingYao:
    """假星耀：healthz 在线，kline 返回可控的日K行；记录调用次数。"""

    calls: list = []
    kline_calls = 0

    def __init__(self, *args, **kwargs):
        self.init_kwargs = kwargs

    def healthz(self):
        return {"status": "ok", "tables": 57}

    def kline(self, codes, period, start=None, end=None, source="db", **kw):
        FakeXingYao.kline_calls += 1
        FakeXingYao.calls.append({"codes": list(codes), "period": period,
                                  "start": start, "end": end, "source": source})
        rows = []
        for code in codes:
            if code not in CODES:
                continue
            i = CODES.index(code)
            rows.append({
                "code": code, "date": COMPARE_DATE,
                "close": MIRROR_CLOSE * (1 + CLOSE_REL[i]),
                "volume": MIRROR_VOLUME * (1 + VOLUME_REL[i]),
                "amount": MIRROR_AMOUNT * (1 + AMOUNT_REL[i]),
            })
        return {"rows": rows, "n": len(rows), "source": source, "missing": [], "truncated": False}


class DownXingYao(FakeXingYao):
    def healthz(self):
        raise XingYaoError("NETWORK", "Connection refused")

    def kline(self, *a, **k):
        raise XingYaoError("NETWORK", "Connection refused")


class SlowXingYao(FakeXingYao):
    def healthz(self):
        time.sleep(0.5)
        return {"status": "ok"}


_QFQ_CLEAN_AUDIT = {
    "tool": "audit_qfq",
    "generated_at": "2026-12-05T09:30:00",
    "mirror_daily": {"available": True, "files": 5, "files_scanned": 5, "files_ok": 5,
                     "files_missing_q_columns": 0, "files_unreadable": 0,
                     "rows_checked": 10, "ratio_violations": 0},
    "panel": {"available": True, "files": 1, "years": [2024, 2024],
              "qfq_mismatches": 0, "raw_close_mismatches": 0},
    "m60": {"available": True, "files": 3, "files_with_q_columns": 3,
            "files_missing_q_columns": 0, "files_unreadable": 0,
            "rows_checked": 10, "ratio_violations": 0},
    "etf": {"available": True, "codes_total": 0, "codes_with_events": 0,
            "codes_without_events": 0, "codes_without_events_but_adj_ne_1": 0},
    "index_benchmark": {"available": True, "files": ["hs300", "zz500", "csi1000"], "adjusted": False},
    "summary": {"ok": True, "problem_count": 0, "problems": []},
}


def _patch(monkeypatch, dirs, client=None):
    monkeypatch.setattr(dh, "MIRROR", dirs["mirror"])
    monkeypatch.setattr(dh, "XINGYAO_DIR", dirs["xingyao"])
    monkeypatch.setattr(dh, "BENCHMARK_DIR", dirs["benchmark"])
    monkeypatch.setattr(dh, "STATE_DIR", dirs["state"])
    monkeypatch.setattr(dh, "LOG_DIR", dirs["logs"])
    # qfq 小节只读 reports/data_quality/qfq_audit.json：这里给一份干净审计，
    # 让「三源齐备 → problems==[]」的断言不被 T9 新增小节影响（qfq 行为在
    # tests/test_data_health_qfq.py 单独断言）。
    qfq_dir = dirs["logs"] / "reports" / "data_quality"
    monkeypatch.setattr(dh, "QFQ_AUDIT_DIR", qfq_dir)
    monkeypatch.setattr(dh, "QFQ_AUDIT_PATH", qfq_dir / "qfq_audit.json")
    monkeypatch.setattr(dh, "QFQ_AUDIT_MD_PATH", qfq_dir / "qfq_audit.md")
    _write_json(qfq_dir / "qfq_audit.json", _QFQ_CLEAN_AUDIT)
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_STATE", str(dirs["state"] / "baostock_usage.json"))
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_DAILY_LIMIT", "5000")
    if client is not None:
        monkeypatch.setattr(dh, "XingYao", client)
    _reset_caches()


def _dirs(tmp_path) -> dict:
    return {k: tmp_path / k for k in ("mirror", "xingyao", "benchmark", "state", "logs")}


@pytest.fixture()
def full(tmp_path, monkeypatch):
    """完整布局 + 在线假星耀 + baostock 状态。"""
    dirs = _dirs(tmp_path)
    _mirror(dirs["mirror"])
    _xingyao(dirs["xingyao"])
    _benchmark(dirs["benchmark"])
    for p in dirs.values():
        p.mkdir(parents=True, exist_ok=True)
    FakeXingYao.calls = []
    FakeXingYao.kline_calls = 0
    _patch(monkeypatch, dirs, FakeXingYao)
    _write_json(dirs["state"] / "baostock_usage.json", {
        "version": 1,
        "daily": {date.today().strftime("%Y-%m-%d"): 1234},
        "blocked_events": [],
        "blocked_until": None,
    })
    return dirs


@pytest.fixture()
def bare(tmp_path, monkeypatch):
    """空目录（什么文件都没有）——所有数据集必须 available=false 且不得 500。"""
    dirs = _dirs(tmp_path)
    for p in dirs.values():
        p.mkdir(parents=True, exist_ok=True)
    FakeXingYao.calls = []
    FakeXingYao.kline_calls = 0
    _patch(monkeypatch, dirs, FakeXingYao)
    return dirs


def client() -> TestClient:
    return TestClient(api_server.app)


# ─── /sources ──────────────────────────────────────────────────────

def test_sources_full_three_sources(full):
    r = client().get("/api/v1/data-health/sources")
    assert r.status_code == 200
    body = r.json()
    src = body["sources"]
    assert set(src) == {"stockdb", "xingyao", "baostock"}

    sdb = src["stockdb"]
    assert sdb["available"] is True
    assert sdb["meta"]["built_at"] == "2026-12-05T09:21:38"
    assert sdb["meta"]["files"] == 5 and sdb["meta"]["rows"] == 100
    assert sdb["daily"]["files"] == 5
    assert sdb["daily"]["start"] == 20200102 and sdb["daily"]["end"] == COMPARE_DATE
    assert sdb["panel"]["files"] == 1 and sdb["panel"]["years"] == [2024]
    assert sdb["minute"]["available"] is False and sdb["minute"]["reason"]
    assert sdb["adjustment"]["method"] == "qfq"
    assert "q_close" in sdb["adjustment"]["columns"] and "adj_factor" in sdb["adjustment"]["columns"]
    assert sdb["missing"]["count"] == 1 and sdb["missing"]["sample"] == ["600005"]

    xy = src["xingyao"]
    assert xy["available"] is True
    assert xy["health"]["online"] is True
    assert xy["minute_60m"]["files"] == 2 and xy["minute_60m"]["rows"] == 4
    assert xy["minute_60m"]["first"] == "2024-05-06 09:30:00"
    assert xy["minute_60m"]["last"] == "2024-05-06 10:30:00"
    assert xy["minute_60m"]["state"]["windows_total"] == 1

    items = xy["index_constituent"]["items"]
    assert set(items) == {"hs300", "zz500", "csi1000"}
    assert items["hs300"]["records"] == 3 and items["hs300"]["current_members"] == 2
    assert items["zz500"]["records"] == 1 and items["zz500"]["current_members"] == 1
    assert items["hs300"]["index_code"] == "000300.SH"

    bench = xy["benchmark"]["items"]
    assert set(bench) == {"hs300", "zz500", "csi1000"}
    assert bench["hs300"]["rows"] == 3 and bench["hs300"]["last"] == COMPARE_DATE
    assert bench["csi1000"]["rows"] == 2

    assert xy["financials"]["items"]["income"]["rows"] == 3
    assert xy["financials"]["items"]["income"]["state"]["done_batches"] == 1
    assert xy["financials"]["items"]["income"]["state"]["failed_batches"] == 1

    pit = xy["fundamentals_pit"]
    assert pit["panel_rows"] == 7
    assert pit["meta"]["indicator_count"] == 2
    assert pit["meta"]["periods_usable"] == 1 and pit["meta"]["periods_total"] == 2
    assert pit["meta"]["window"] == [20240401, 20240430]

    snaps = xy["fundamentals_snapshots"]["items"]
    assert snaps[0]["period"] == "20261205" and snaps[0]["rows"] == 4

    bs = src["baostock"]
    assert bs["used"] == 1234 and bs["limit"] == 5000 and bs["remaining"] == 3766
    assert bs["blocked_now"] is False and bs["blocked_until"] is None
    assert body["problems"] == []


def test_sources_missing_files_degrade(tmp_path, monkeypatch):
    dirs = _dirs(tmp_path)
    _mirror(dirs["mirror"], with_data=False)   # 目录在但空
    _xingyao(dirs["xingyao"], with_data=False)
    _benchmark(dirs["benchmark"], with_data=False)
    _patch(monkeypatch, dirs, FakeXingYao)

    r = client().get("/api/v1/data-health/sources")
    assert r.status_code == 200
    body = r.json()
    sdb = body["sources"]["stockdb"]
    assert sdb["available"] is False
    assert sdb["meta"]["available"] is False and sdb["meta"]["reason"]
    assert sdb["panel"]["available"] is False
    assert sdb["adjustment"]["available"] is False

    xy = body["sources"]["xingyao"]
    assert xy["minute_60m"]["available"] is False and xy["minute_60m"]["reason"]
    assert all(i["available"] is False and i["reason"] for i in xy["index_constituent"]["items"].values())
    assert all(i["available"] is False for i in xy["benchmark"]["items"].values())
    assert xy["financials"]["available"] is False
    assert xy["fundamentals_pit"]["available"] is False
    assert xy["fundamentals_snapshots"]["available"] is False
    assert any("financials" in p or "meta.json" in p for p in body["problems"])


def test_sources_missing_dirs_no_500(tmp_path, monkeypatch):
    """连目录都不存在（数据根未就绪）。"""
    _patch(monkeypatch, _dirs(tmp_path), FakeXingYao)
    r = client().get("/api/v1/data-health/sources")
    assert r.status_code == 200
    body = r.json()
    assert body["sources"]["stockdb"]["available"] is False
    assert body["sources"]["xingyao"]["minute_60m"]["available"] is False


def test_sources_xingyao_down(full, monkeypatch):
    _patch(monkeypatch, full, DownXingYao)
    r = client().get("/api/v1/data-health/sources")
    assert r.status_code == 200
    xy = r.json()["sources"]["xingyao"]
    assert xy["health"]["online"] is False
    assert "NETWORK" in xy["health"]["reason"] or "星耀" in xy["health"]["reason"]
    # 星耀离线不影响本地数据集的展示
    assert xy["minute_60m"]["rows"] == 4
    assert r.json()["sources"]["stockdb"]["available"] is True


def test_sources_healthz_timeout(full, monkeypatch):
    """healthz 卡住 ⇒ 在硬截止内返回 online=false，不拖住请求。"""
    monkeypatch.setattr(dh, "_XY_HEALTH_DEADLINE", 0.2)
    _patch(monkeypatch, full, SlowXingYao)
    t0 = time.monotonic()
    r = client().get("/api/v1/data-health/sources")
    elapsed = time.monotonic() - t0
    assert r.status_code == 200
    health = r.json()["sources"]["xingyao"]["health"]
    assert health["online"] is False and "超时" in health["reason"]
    assert elapsed < 3.0


def test_sources_baostock_blocked(full):
    _write_json(full["state"] / "baostock_usage.json", {
        "version": 1,
        "daily": {date.today().strftime("%Y-%m-%d"): 4999},
        "blocked_events": [time.time()],
        "blocked_until": time.time() + 3600,
    })
    dh._sources_cache.clear()
    dh._probe_cache.clear()
    bs = client().get("/api/v1/data-health/sources").json()["sources"]["baostock"]
    assert bs["blocked_now"] is True and bs["blocked_until"]
    assert bs["year_blacklist_events"] == 1


# ─── /sync-status ──────────────────────────────────────────────────

def test_sync_status_without_file(full):
    r = client().get("/api/v1/data-health/sync-status")
    assert r.status_code == 200
    body = r.json()
    assert body["sync_status"]["has_run"] is False
    assert body["sync_status"]["available"] is False and body["sync_status"]["reason"]
    assert body["expected_schedule"] == "18:00"
    assert body["mirror"]["built_at"] == "2026-12-05T09:21:38"
    assert body["mirror"]["latest_date"] == COMPARE_DATE
    assert body["xingyao_60m"]["rows"] == 4 and body["xingyao_60m"]["last"] == "2024-05-06 10:30:00"
    assert body["baostock"]["limit"] == 5000


def test_sync_status_with_orchestration_file(full):
    _write_json(full["state"] / "sync_status.json", {
        "ran_at": "2026-12-05T18:00:31",
        "date": 20261205,
        "steps": {
            "mirror": {"status": "ok", "rows_new": 5000},
            "xingyao_60m": {"status": "failed", "error": "UPSTREAM_BUSY"},
        },
    })
    body = client().get("/api/v1/data-health/sync-status").json()
    ss = body["sync_status"]
    assert ss["has_run"] is True and ss["available"] is True
    assert ss["ran_at"] == "2026-12-05T18:00:31" and ss["date"] == 20261205
    assert ss["steps"]["mirror"]["status"] == "ok"
    assert ss["steps"]["xingyao_60m"]["status"] == "failed"
    assert ss["failed_steps"] == ["xingyao_60m"]


def test_sync_status_bare_no_500(bare):
    r = client().get("/api/v1/data-health/sync-status")
    assert r.status_code == 200
    body = r.json()
    assert body["sync_status"]["has_run"] is False
    assert body["mirror"]["available"] is False
    assert body["xingyao_60m"]["available"] is False


# ─── /compare ──────────────────────────────────────────────────────

def test_compare_numbers_accuracy(full):
    r = client().get(f"/api/v1/data-health/compare?date={COMPARE_DATE}&sample=5")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True
    assert body["date"] == COMPARE_DATE and body["source"] == "sdk"
    assert body["sample_codes"] == 5 and body["rows_compared"] == 5
    assert FakeXingYao.calls[0]["period"] == "day"
    assert FakeXingYao.calls[0]["source"] == "sdk"
    assert FakeXingYao.calls[0]["start"] == str(COMPARE_DATE)

    assert body["close"]["median"] == pytest.approx(0.02, abs=1e-8)
    assert body["close"]["p95"] == pytest.approx(0.038, abs=1e-8)
    assert body["close"]["max"] == pytest.approx(0.04, abs=1e-8)
    assert body["amount"]["median"] == pytest.approx(0.01, abs=1e-8)
    assert body["amount"]["max"] == pytest.approx(0.02, abs=1e-8)
    assert body["volume"]["median"] == pytest.approx(0.004, abs=1e-8)
    assert body["volume"]["max"] == pytest.approx(0.008, abs=1e-8)

    worst = body["worst"]
    assert len(worst) == 5
    assert worst[0]["code"] == "600004" and worst[0]["close_rel"] == pytest.approx(0.04, abs=1e-8)
    assert worst[-1]["code"] == "600000"
    assert body["flagged_over_1pct"] == 3


def test_compare_default_date_uses_mirror_latest(full):
    body = client().get("/api/v1/data-health/compare?sample=5").json()
    assert body["available"] is True and body["date"] == COMPARE_DATE


def test_compare_xingyao_down(full, monkeypatch):
    _patch(monkeypatch, full, DownXingYao)
    r = client().get(f"/api/v1/data-health/compare?date={COMPARE_DATE}&sample=5")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is False
    assert body["rows_compared"] == 0
    assert body["reason"] and "NETWORK" in body["reason"]


def test_compare_no_comparable_rows(full, monkeypatch):
    """星耀返回空行 ⇒ available=false，不 500/404。"""
    class EmptyXingYao(FakeXingYao):
        def kline(self, codes, period, start=None, end=None, source="db", **kw):
            return {"rows": [], "n": 0, "missing": list(codes), "truncated": False}

    _patch(monkeypatch, full, EmptyXingYao)
    r = client().get(f"/api/v1/data-health/compare?date={19990105}&sample=5")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is False and body["reason"]
    assert body["rows_compared"] == 0


def test_compare_bare_dir_no_500(bare):
    r = client().get("/api/v1/data-health/compare?date=20240506&sample=5")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is False and body["reason"]


def test_compare_cache_24_hours(full):
    url = f"/api/v1/data-health/compare?date={COMPARE_DATE}&sample=5"
    c = client()
    first = c.get(url).json()
    second = c.get(url).json()
    assert FakeXingYao.kline_calls == 1          # 第二次走缓存
    assert second["cached"] is True and first["cached"] is False
    assert second["close"]["median"] == first["close"]["median"]
    c.get(url + "&refresh=1")
    assert FakeXingYao.kline_calls == 2          # refresh 强制重算
    assert second["ttl_seconds"] == 86400


# ─── /diff 兼容别名 ────────────────────────────────────────────────

def test_diff_is_deprecated_alias_of_compare(full):
    c = client()
    diff = c.get(f"/api/v1/data-health/diff?date={COMPARE_DATE}&sample=5")
    assert diff.status_code == 200
    body = diff.json()
    assert body["deprecated"] is True
    assert body["alias_of"] == "/api/v1/data-health/compare"
    assert body["available"] is True and body["rows_compared"] == 5
    assert body["close"]["max"] == pytest.approx(0.04, abs=1e-8)

    cmp_ = c.get(f"/api/v1/data-health/compare?date={COMPARE_DATE}&sample=5").json()
    for key in ("sample_codes", "rows_compared", "close", "worst"):
        assert body[key] == cmp_[key]
    # 旧前端读的是 median_abs_rel_diff / worst_codes 这套字段，别名必须继续给得出
    assert body["median_abs_rel_diff"] == pytest.approx(0.02, abs=1e-8)
    assert body["max_abs_rel_diff"] == pytest.approx(0.04, abs=1e-8)
    assert body["worst_codes"][0]["code"] == "600004"
    assert body["worst_codes"][0]["max_rel_diff"] == pytest.approx(0.04, abs=1e-8)
    # 兼容字段不得污染 /compare 的缓存
    assert "median_abs_rel_diff" not in c.get("/api/v1/data-health/compare").json()


def test_diff_no_market2_dependency():
    src = Path(dh.__file__).read_text(encoding="utf-8")
    assert "market2" not in src and "LEGACY_DIR" not in src
    assert not hasattr(dh, "LEGACY_DIR")


def test_new_endpoints_never_500(bare):
    c = client()
    for url in ("/api/v1/data-health/sources", "/api/v1/data-health/sync-status",
                "/api/v1/data-health/compare", "/api/v1/data-health/diff"):
        r = c.get(url)
        assert r.status_code == 200, url


# ─── 真实集成探针（默认 skip；XY_INTEGRATION=1 才跑，读真实数据根）────

@pytest.mark.integration
@pytest.mark.skipif(not _INTEGRATION, reason="需要本机真实数据根与星耀服务；XY_INTEGRATION=1 才跑")
def test_probe_real_paths_all_endpoints_200():
    c = client()
    sources = c.get("/api/v1/data-health/sources")
    assert sources.status_code == 200
    body = sources.json()
    print("[PROBE] stockdb:", json.dumps({k: v for k, v in body["sources"]["stockdb"].items()
                                          if k in ("available",)}, ensure_ascii=False))
    print("[PROBE] mirror:", json.dumps({k: body["sources"]["stockdb"][k] for k in ("meta", "daily", "panel")},
                                        ensure_ascii=False)[:600])
    print("[PROBE] xingyao health:", json.dumps(body["sources"]["xingyao"]["health"], ensure_ascii=False))
    print("[PROBE] 60m:", json.dumps(body["sources"]["xingyao"]["minute_60m"], ensure_ascii=False)[:400])
    print("[PROBE] constituent:", json.dumps(body["sources"]["xingyao"]["index_constituent"]["items"],
                                            ensure_ascii=False)[:600])
    print("[PROBE] financials/pit:", json.dumps({
        "financials": body["sources"]["xingyao"]["financials"],
        "pit": {k: v for k, v in body["sources"]["xingyao"]["fundamentals_pit"].items() if k != "meta"},
    }, ensure_ascii=False)[:600])
    print("[PROBE] baostock:", json.dumps(body["sources"]["baostock"], ensure_ascii=False))
    print("[PROBE] problems:", json.dumps(body["problems"], ensure_ascii=False)[:600])

    sync_status = c.get("/api/v1/data-health/sync-status")
    assert sync_status.status_code == 200
    print("[PROBE] sync-status:", json.dumps({k: v for k, v in sync_status.json().items()
                                             if k != "generated_at"}, ensure_ascii=False)[:700])

    compare = c.get("/api/v1/data-health/compare?sample=30")
    assert compare.status_code == 200
    cmp_body = compare.json()
    print("[PROBE] compare:", json.dumps({k: cmp_body[k] for k in
                                          ("available", "date", "sample_codes", "rows_compared", "close",
                                           "volume", "amount", "reason") if k in cmp_body},
                                         ensure_ascii=False)[:900])

    diff_alias = c.get("/api/v1/data-health/diff?sample=30")
    assert diff_alias.status_code == 200
    assert diff_alias.json()["deprecated"] is True
    assert "market2" not in json.dumps(diff_alias.json())


def test_compare_excludes_funds_by_default(full, monkeypatch):
    """对账默认只含股票(0/3/6/9)：基金/转债 amount 口径不同，会污染统计。"""
    pd.DataFrame({
        "date": [COMPARE_DATE], "code": [159915], "close": [1.0],
        "volume": [1_000_000.0], "amount": [1_000_000.0],
    }).to_parquet(dh.MIRROR / "daily" / "sz_159915.parquet", index=False)

    class XY:
        def kline(self, codes, period, start=None, end=None, source="db", **kw):
            rows = []
            for c in codes:
                if c in CODES:
                    i = CODES.index(c)
                    rows.append({"code": c, "close": MIRROR_CLOSE * (1 + CLOSE_REL[i]),
                                 "volume": MIRROR_VOLUME, "amount": MIRROR_AMOUNT})
                elif c == "159915":
                    rows.append({"code": c, "close": 1.0, "volume": 1_000_000.0, "amount": 1_000_000_000.0})
            return {"rows": rows}

    monkeypatch.setattr(dh, "_xy_client", lambda *a, **k: XY())
    dh._compare_cache.clear()
    b = client().get(f"/api/v1/data-health/compare?date={COMPARE_DATE}&sample=50").json()
    assert b["universe"] == "stocks" and b["codes_requested"] == 5
    assert all(w["code"] != "159915" for w in b["worst"])

    dh._compare_cache.clear()
    b2 = client().get(
        f"/api/v1/data-health/compare?date={COMPARE_DATE}&sample=50&include_all=true").json()
    assert b2["universe"] == "all" and b2["codes_requested"] == 6
    assert any(w["code"] == "159915" for w in b2["worst"])

def test_sources_cache_lasts_day_and_isolated_by_date_and_successful_sync(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from quantgpt.routes import data_health as dh

    now = [1000.0]
    checks = []
    monkeypatch.setattr(dh, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(dh, "STATE_DIR", tmp_path)
    monkeypatch.setattr(dh, "_sources_cache", {})
    monkeypatch.setattr(dh, "_stockdb_section", lambda _p: {})
    monkeypatch.setattr(dh, "_baostock_section", lambda: {})
    monkeypatch.setattr(dh, "_qfq_section", lambda _p: {})
    monkeypatch.setattr(dh, "_probe_xingyao_health", lambda: {"online": False})

    def source(date, _problems):
        checks.append(date)
        return {"date": date}

    monkeypatch.setattr(dh, "_xingyao_section", source)
    a, b = "20261204", "20261205"
    assert dh.sources(a)["ttl_seconds"] == 86400
    assert dh.sources(b)["sources"]["xingyao"]["date"] == int(b)
    now[0] += 86399
    assert dh.sources(a)["generated_at"] == 1000.0
    assert checks == [int(a), int(b)]
    now[0] += 1
    assert dh.sources(a)["generated_at"] == now[0]
    marker = tmp_path / "sync_status.json"
    marker.write_text(json.dumps({"ok": True, "finished_at": "2026-12-07T18:01:00+08:00"}))
    assert dh.sources(a)["cache_age_seconds"] is None
    marker.write_text(json.dumps({"ok": False, "finished_at": "2026-12-08T18:01:00+08:00"}))
    assert dh.sources(a)["cache_age_seconds"] == 0
    assert dh.sources(a, refresh=True)["cache_age_seconds"] is None
    assert checks == [int(a), int(b), int(a), int(a), int(a)]


def test_compare_refresh_failure_keeps_previous_good_snapshot(monkeypatch, tmp_path):
    from quantgpt.routes import data_health as dh

    monkeypatch.setattr(dh, "STATE_DIR", tmp_path)
    monkeypatch.setattr(dh, "_compare_cache", {})
    outcomes = iter([{"available": True, "generated_at": 10}, {"available": False, "error": "timeout"}])
    monkeypatch.setattr(dh, "_compare_impl", lambda *a, **kw: next(outcomes))
    assert dh.compare("20261204", 10, include_all=False)["available"]
    assert dh.compare("20261204", 10, refresh=True, include_all=False)["error"] == "timeout"
    cached = dh.compare("20261204", 10, include_all=False)
    assert cached["cached"] and cached["generated_at"] == 10

def test_xingyao_online_can_recover_without_rescanning_inventory(full, monkeypatch):
    import time

    start = time.time()
    clock = [start]
    from types import SimpleNamespace
    monkeypatch.setattr(dh, "time", SimpleNamespace(time=lambda: clock[0]))
    inventory_reads = []
    scan = dh._xingyao_section

    def observe(*args):
        inventory_reads.append(1)
        return scan(*args)

    monkeypatch.setattr(dh, "_xingyao_section", observe)
    healthy = [False]
    monkeypatch.setattr(dh, "_probe_xingyao_health", lambda: {"online": healthy[0]})
    first = dh.sources("20261205")
    assert first["sources"]["xingyao"]["health"]["online"] is False
    clock[0] += 61
    healthy[0] = True
    second = dh.sources("20261205")
    assert second["sources"]["xingyao"]["health"]["online"] is True
    assert second["generated_at"] == first["generated_at"]
    assert len(inventory_reads) == 1
