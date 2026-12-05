"""数据健康页的占位行单列单测：/summary 与 /anomalies 必须把占位与真异常分开。"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from quantgpt import api_server
from quantgpt.routes import data_health as dh

STATS = {
    "generated_at": "2026-12-05T22:00:00",
    "files_scanned": 8113,
    "rows_scanned": 18791095,
    "files_with_placeholder": 74,
    "placeholder_rows": 91,
    "unmarked_placeholder_rows": 0,
    "unclassified_zero_volume": 0,
    "by_kind": {"ohl_zero": 37, "zero_volume_frozen": 54},
    "by_year": {"2026": {"total": 91, "ohl_zero": 37, "zero_volume_frozen": 54}},
    "per_file": {"sh_600228": {"total": 1, "ohl_zero": 1, "zero_volume_frozen": 0}},
    "samples": [{"file": "sh_600228", "date": 20260624, "code": "600228", "kind": "ohl_zero",
                 "open": None, "high": None, "low": None, "close": 8.92, "volume": 0}],
}
AUDIT = {"files": 8113, "total_rows": 18791095, "latest_date": 20261204,
         "anomaly_files": 1, "anomalies": [{"code": "sh_600000", "ohlc_violations": 2},
                                            {"code": "sz_000001", "ohlc_violations": 9}]}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    mirror = tmp_path / "mirror"
    (mirror / "daily").mkdir(parents=True)
    logs = tmp_path / "logs"
    logs.mkdir()
    (mirror / "meta.json").write_text(json.dumps({
        "built_at": "2026-12-05T21:00:00", "files": 1, "total_rows": 5,
        "codes": {"sh_600000": {"rows": 5, "first": 20240102, "last": 20261204}},
    }), encoding="utf-8")
    (logs / "mirror_audit_20261205_210000.json").write_text(json.dumps(AUDIT), encoding="utf-8")
    (mirror / dh.PLACEHOLDER_STATS_NAME).write_text(json.dumps(STATS), encoding="utf-8")
    monkeypatch.setattr(dh, "MIRROR", mirror)
    monkeypatch.setattr(dh, "LOG_DIR", logs)
    dh._summary_cache.update(ts=0.0, data=None)
    return mirror


def _client() -> TestClient:
    return TestClient(api_server.app)


def test_summary_reports_placeholder_separately(env):
    d = _client().get("/api/v1/data-health/summary").json()
    assert d["placeholder_rows"] == 91
    ph = d["placeholder"]
    assert ph["available"] is True and ph["rows"] == 91 and ph["files"] == 74
    assert ph["by_kind"] == {"ohl_zero": 37, "zero_volume_frozen": 54}
    assert ph["unmarked_placeholder_rows"] == 0
    assert ph["definition"]["zh"] and ph["definition"]["en"]
    # 真异常仍然是审计口径，占位不掺进去
    assert d["audit"]["anomaly_files"] == 1


def test_anomalies_separates_real_and_placeholder(env):
    r = _client().get("/api/v1/data-health/anomalies?limit=10")
    assert r.status_code == 200
    d = r.json()
    assert d["count"] == 2 and d["true_anomaly_rows"] == 11
    assert [x["code"] for x in d["items"]] == ["sz_000001", "sh_600000"]
    assert all(x["kind"] == "ohlc_violation" for x in d["items"])
    assert d["placeholder_rows"] == 91
    assert d["placeholder"]["available"] is True
    assert d["placeholder"]["by_kind"]["zero_volume_frozen"] == 54
    assert "占位行" in d["definition"] and "excluded" in d["definition_en"]


def test_anomalies_without_stats_file_is_unavailable_not_500(tmp_path, monkeypatch):
    mirror = tmp_path / "mirror"
    (mirror / "daily").mkdir(parents=True)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "mirror_audit_20261205_210000.json").write_text(json.dumps(AUDIT), encoding="utf-8")
    monkeypatch.setattr(dh, "MIRROR", mirror)
    monkeypatch.setattr(dh, "LOG_DIR", logs)
    dh._summary_cache.update(ts=0.0, data=None)

    r = _client().get("/api/v1/data-health/anomalies")
    assert r.status_code == 200
    d = r.json()
    assert d["placeholder"]["available"] is False
    assert d["placeholder"]["rows"] is None and d["placeholder_rows"] is None
    assert "placeholder_stats.json" in d["placeholder"]["reason"]
    assert d["count"] == 2  # 真异常照常给出


def test_anomalies_falls_back_to_audit_placeholder_fields(tmp_path, monkeypatch):
    mirror = tmp_path / "mirror"
    (mirror / "daily").mkdir(parents=True)
    logs = tmp_path / "logs"
    logs.mkdir()
    audit = dict(AUDIT, placeholder_rows=42, placeholder_files=12,
                 placeholder_by_kind={"ohl_zero": 30, "zero_volume_frozen": 12},
                 unmarked_placeholder_rows=0)
    (logs / "mirror_audit_20261205_210001.json").write_text(json.dumps(audit), encoding="utf-8")
    monkeypatch.setattr(dh, "MIRROR", mirror)
    monkeypatch.setattr(dh, "LOG_DIR", logs)
    dh._summary_cache.update(ts=0.0, data=None)

    d = _client().get("/api/v1/data-health/anomalies").json()
    assert d["placeholder"]["available"] is True and d["placeholder_rows"] == 42
    assert d["placeholder"]["by_kind"]["ohl_zero"] == 30
