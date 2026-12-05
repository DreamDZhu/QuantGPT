# -*- coding: utf-8 -*-
"""数据健康页 /sources 的 qfq 小节单测（T9）。

纪律：tmp_path 造 audit json / 空目录，monkeypatch 路径常量与假星耀客户端；
不读真实数据、不联网。缺审计/坏 json 一律 available=false + reason，不得 500。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quantgpt import api_server
from quantgpt.routes import data_health as dh


class FakeXingYao:
    def __init__(self, *a, **k):
        pass

    def healthz(self):
        return {"status": "ok"}

    def kline(self, codes, period, start=None, end=None, source="db", **kw):
        return {"rows": [], "n": 0, "source": source, "missing": [], "truncated": False}


AUDIT_PAYLOAD = {
    "tool": "audit_qfq",
    "generated_at": "2026-12-05T18:00:00",
    "tolerance": {"price_abs": 1e-4, "ratio_rel": 1e-4},
    "mirror_daily": {"available": True, "dir": "G:/ptrade/data/mirror/daily", "files": 8113,
                     "files_scanned": 8113, "files_ok": 8113, "files_missing_q_columns": 0,
                     "files_unreadable": 0, "rows_checked": 18791095, "ratio_violations": 0,
                     "rounding_only_over_ratio_tol": 12345,
                     "stats": {"n": 18791095, "median": 0.0, "p95": 0.0, "max": 5e-05},
                     "worst": [], "reason": None},
    "panel": {"available": True, "dir": "G:/ptrade/data/mirror/panel", "files": 27,
              "years": [2000, 2026], "missing_columns": {}, "sample_rows_checked": 40,
              "qfq_mismatches": 0, "raw_close_mismatches": 0, "reason": None},
    "m60": {"available": True, "dir": "G:/ptrade/data/xingyao/60m", "files": 5582,
            "files_with_q_columns": 5582, "files_missing_q_columns": 0, "files_unreadable": 0,
            "rows_checked": 47327604, "ratio_violations": 0, "stats": {"max": 5e-05},
            "note": "60m 时间戳为 bar 起点，q_* 由复权事件派生", "reason": None},
    "etf": {"available": True, "prefixes": ["1", "5"], "codes_total": 2235,
            "codes_with_events": 120, "codes_without_events": 2115,
            "codes_without_events_but_adj_ne_1": 0, "codes_with_events_but_all_adj_eq_1": 3,
            "sample_without_events_but_adj_ne_1": [], "note": "ETF/转债 复权事件覆盖", "reason": None},
    "index_benchmark": {"available": True, "dir": "G:/ptrade/data/benchmark_xingyao",
                        "files": ["hs300", "zz500", "csi1000"], "adjusted": False,
                        "note": "指数不复权：指数点位本身不含除权", "reason": None},
    "summary": {"ok": True, "problem_count": 0, "problems": []},
}


def _reset():
    for cache in (dh._summary_cache, dh._diff_cache, dh._sources_cache, dh._compare_cache):
        cache.update(ts=0.0, data=None, key=None)


def _dirs(tmp_path) -> dict:
    return {k: tmp_path / k for k in ("mirror", "xingyao", "benchmark", "state", "logs", "reports")}


def _patch(monkeypatch, dirs):
    monkeypatch.setattr(dh, "MIRROR", dirs["mirror"])
    monkeypatch.setattr(dh, "XINGYAO_DIR", dirs["xingyao"])
    monkeypatch.setattr(dh, "BENCHMARK_DIR", dirs["benchmark"])
    monkeypatch.setattr(dh, "STATE_DIR", dirs["state"])
    monkeypatch.setattr(dh, "LOG_DIR", dirs["logs"])
    monkeypatch.setattr(dh, "QFQ_AUDIT_DIR", dirs["reports"] / "data_quality")
    monkeypatch.setattr(dh, "QFQ_AUDIT_PATH", dirs["reports"] / "data_quality" / "qfq_audit.json")
    monkeypatch.setattr(dh, "XingYao", FakeXingYao)
    monkeypatch.setenv("QUANTGPT_BAOSTOCK_STATE", str(dirs["state"] / "baostock_usage.json"))
    for p in dirs.values():
        p.mkdir(parents=True, exist_ok=True)
    _reset()
    return dirs


def _client() -> TestClient:
    return TestClient(api_server.app)


def test_sources_reports_qfq_missing_without_500(tmp_path, monkeypatch):
    _patch(monkeypatch, _dirs(tmp_path))
    r = _client().get("/api/v1/data-health/sources")
    assert r.status_code == 200
    body = r.json()
    q = body["qfq"]
    assert q["available"] is False
    assert "audit_qfq.py" in q["reason"]
    assert q["daily"]["files"] == 0 and q["m60"]["files_with_q_columns"] == 0
    assert q["generated_at"] is None and q["age_hours"] is None
    assert any("qfq.audit" in p for p in body["problems"])
    # 其他端点结构不变
    assert set(body["sources"]) == {"stockdb", "xingyao", "baostock"}


def test_sources_reads_qfq_audit(tmp_path, monkeypatch):
    dirs = _patch(monkeypatch, _dirs(tmp_path))
    audit_dir = dirs["reports"] / "data_quality"
    audit_dir.mkdir(parents=True, exist_ok=True)
    (audit_dir / "qfq_audit.json").write_text(json.dumps(AUDIT_PAYLOAD, ensure_ascii=False), encoding="utf-8")
    (audit_dir / "qfq_audit.md").write_text("# 前复权审计", encoding="utf-8")

    body = _client().get("/api/v1/data-health/sources?refresh=true").json()
    q = body["qfq"]
    assert q["available"] is True and q["reason"] is None
    assert q["path"].endswith("qfq_audit.json") and q["md_path"].endswith("qfq_audit.md")
    assert q["generated_at"] == "2026-12-05T18:00:00"
    assert q["age_hours"] is not None
    assert q["daily"]["files"] == 8113 and q["daily"]["ratio_violations"] == 0
    assert q["daily"]["files_missing_q_columns"] == 0
    assert q["m60"]["files_with_q_columns"] == 5582 and q["m60"]["files_missing_q_columns"] == 0
    assert q["panel"]["qfq_mismatches"] == 0
    assert q["etf"]["codes_total"] == 2235 and q["etf"]["codes_without_events_but_adj_ne_1"] == 0
    assert q["index_benchmark"]["adjusted"] is False
    assert "指数不复权" in q["index_benchmark"]["note"]
    assert q["summary"]["ok"] is True
    # 注意：不能用裸 "qfq" 匹配——tmp_path 目录名里就带测试名
    assert not any("qfq.audit" in p for p in body["problems"]), body["problems"]


def test_sources_survives_corrupt_audit(tmp_path, monkeypatch):
    dirs = _patch(monkeypatch, _dirs(tmp_path))
    audit_dir = dirs["reports"] / "data_quality"
    audit_dir.mkdir(parents=True, exist_ok=True)
    (audit_dir / "qfq_audit.json").write_text("{not json", encoding="utf-8")
    r = _client().get("/api/v1/data-health/sources?refresh=true")
    assert r.status_code == 200
    q = r.json()["qfq"]
    assert q["available"] is False
    assert "不可解析" in q["reason"]


def test_sources_surfaces_audit_problems(tmp_path, monkeypatch):
    dirs = _patch(monkeypatch, _dirs(tmp_path))
    audit_dir = dirs["reports"] / "data_quality"
    audit_dir.mkdir(parents=True, exist_ok=True)
    payload = dict(AUDIT_PAYLOAD)
    payload["mirror_daily"] = dict(payload["mirror_daily"], files_missing_q_columns=7, ratio_violations=3)
    payload["summary"] = {"ok": False, "problem_count": 2,
                          "problems": ["mirror_daily: 7 个文件缺 q_* 列", "mirror_daily: 3 行复权比例不一致"]}
    (audit_dir / "qfq_audit.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    body = _client().get("/api/v1/data-health/sources?refresh=true").json()
    assert body["qfq"]["summary"]["ok"] is False
    assert body["qfq"]["daily"]["ratio_violations"] == 3
    assert any("qfq.audit" in p for p in body["problems"])


def test_qfq_section_helper_degrades_on_missing_dir(monkeypatch, tmp_path):
    problems: list[str] = []
    monkeypatch.setattr(dh, "QFQ_AUDIT_PATH", tmp_path / "none" / "qfq_audit.json")
    monkeypatch.setattr(dh, "QFQ_AUDIT_DIR", tmp_path / "none")
    section = dh._qfq_section(problems)
    assert section["available"] is False
    assert section["problems"] == [] or section["problems"]
    assert problems
