"""数据健康路由单测（用临时目录模拟镜像与审计文件）。"""
from __future__ import annotations

import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quantgpt import api_server
from quantgpt.routes import data_health as dh


@pytest.fixture()
def env(tmp_path, monkeypatch):
    mirror = tmp_path / "mirror"
    (mirror / "daily").mkdir(parents=True)
    logs = tmp_path / "logs"
    logs.mkdir()

    meta = {
        "built_at": "2026-12-05T00:00:00",
        "files": 2,
        "total_rows": 10,
        "codes": {
            "sh_600000": {"rows": 6, "first": 20240102, "last": 20240109},
            "sz_000001": {"rows": 4, "first": 20240102, "last": 20240105},
        },
    }
    (mirror / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (mirror / "codes.json").write_text(json.dumps(
        [{"code": "600000", "kind": "stock"}, {"code": "000001", "kind": "stock"},
         {"code": "999999", "kind": "stock"}]), encoding="utf-8")
    df = pd.DataFrame({"date": [20240102, 20240103], "close": [10.0, 10.2], "amount": [1e8, 1.1e8]})
    df.to_parquet(mirror / "daily" / "sh_600000.parquet", index=False)
    audit = {"files": 2, "total_rows": 10, "latest_date": 20240109,
             "anomaly_files": 1, "anomalies": [{"code": "sh_600000", "ohlc_violations": 3}]}
    (logs / "mirror_audit_20261205_000000.json").write_text(json.dumps(audit), encoding="utf-8")

    monkeypatch.setattr(dh, "MIRROR", mirror)
    monkeypatch.setattr(dh, "LOG_DIR", logs)
    dh._summary_cache.update(ts=0.0, data=None)
    dh._diff_cache.update(ts=0.0, data=None)
    return mirror


def test_summary(env):
    c = TestClient(api_server.app)
    r = c.get("/api/v1/data-health/summary")
    assert r.status_code == 200
    d = r.json()
    assert d["files"] == 2 and d["total_rows"] == 10
    assert d["codes_in_mirror"] == 2 and d["codes_in_snapshot"] == 3
    assert d["missing_count"] == 1 and d["missing_from_mirror"] == ["999999"]
    assert d["audit"]["anomaly_files"] == 1
    assert d["first_year_histogram"]["2024"] == 2


def test_summary_exposes_backtest_date_defaults(env):
    """T10：回测默认日期由后端给出（结束日取镜像最新交易日，不写死）。"""
    c = TestClient(api_server.app)
    d = c.get("/api/v1/data-health/summary").json()
    assert d["min_start_date"] == "2014-01-01"
    assert d["default_start_date"] == "2014-01-01"
    assert d["default_end_date"] == "2024-01-09"  # 夹具 meta 里最大的 last=20240109
    assert d["default_end_date"] == d["latest_date"][:4] + "-" + d["latest_date"][4:6] + "-" + d["latest_date"][6:]


def test_anomalies(env):
    c = TestClient(api_server.app)
    r = c.get("/api/v1/data-health/anomalies?limit=10")
    assert r.status_code == 200
    assert r.json()["items"][0]["code"] == "sh_600000"
