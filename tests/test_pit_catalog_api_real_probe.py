"""T31 真实探针：/api/v1/pit/status 与 /api/v1/pit/catalog 对上真实面板与 meta 逐值一致。

默认 skip。运行方式：

    INTEGRATION=1 .venv/Scripts/python.exe -m pytest tests/test_pit_catalog_api_real_probe.py -q -s

真实路径，不 mock：读 `G:/ptrade/data/xingyao/fundamentals_pit/{panel.parquet,meta.json}`
（不重定向 QUANTGPT_XINGYAO_DIR）。判据：
- status 的 rows/codes/indicators/window/future_violations 与直接扫面板逐值一致；
- last_ann_date 取 meta.last_ann_date（T34），面板 ann_date 最大值仍在 panel_last_ann_date；
- generated_at/schema_version/meta_indicators 与 meta.json 一致；
- 60s 内第二次请求不再全表扫描（cache.hit=true）；
- catalog 返回 32/32 指标 + 4 日频派生、每个 PIT 指标的 coverage 与 meta 的期数/最新期一致。
"""
from __future__ import annotations

import json
import os

import pandas as pd
import pytest

from quantgpt.fundamental_history import INDICATORS, panel_meta_path, panel_path
from quantgpt.pit_catalog import SCHEMA_VERSION
from quantgpt.routes import pit as pit_routes

pytestmark = [
    pytest.mark.skipif(
        not (os.environ.get("INTEGRATION") == "1" or os.environ.get("XY_INTEGRATION") == "1"),
        reason="真实探针：需要本机 PIT 面板（INTEGRATION=1 才跑）",
    ),
    pytest.mark.asyncio,
]

STATUS_URL = "/api/v1/pit/status"
CATALOG_URL = "/api/v1/pit/catalog"


def _direct_panel_stats() -> dict:
    frame = pd.read_parquet(panel_path(), columns=["code", "trade_date", "indicator", "ann_date"])
    trade = frame["trade_date"].astype("int64")
    ann = frame["ann_date"].astype("int64")
    return {
        "rows": int(len(frame)),
        "codes": int(frame["code"].nunique()),
        "indicators": int(frame["indicator"].nunique()),
        "window": [int(trade.min()), int(trade.max())],
        "last_ann_date": int(ann.max()),
        "future_violations": int((trade <= ann).sum()),
    }


async def test_status_matches_real_panel_and_meta(client):
    assert panel_path().exists(), "真实面板不存在，探针无法运行"
    expected = _direct_panel_stats()
    meta = json.loads(panel_meta_path().read_text(encoding="utf-8"))

    body = (await client.get(STATUS_URL)).json()
    assert body["available"] is True and body["reason"] is None
    # 面板扫描类字段逐值一致；last_ann_date 单独按 T34 口径校验（下面）
    for key, value in expected.items():
        if key == "last_ann_date":
            continue
        assert body[key] == value, key
    # T34：增量水位 meta.last_ann_date 优先，面板 ann_date 最大值仍作为 panel_last_ann_date 可见
    meta_watermark = meta.get("last_ann_date")
    assert body["panel_last_ann_date"] == expected["last_ann_date"]
    assert body["meta_last_ann_date"] == meta_watermark
    assert body["last_ann_date"] == (meta_watermark if meta_watermark is not None
                                     else expected["last_ann_date"])
    assert body["last_ann_date_source"] == ("meta" if meta_watermark is not None else "panel")
    assert body["generated_at"] == meta["generated_at"]
    assert body["meta_available"] is True
    assert body["meta_indicators"] == len(meta["indicators"])
    assert body["window"][0] >= meta["window"][0] and body["window"][1] <= meta["window"][1]
    assert body["schema_version"] == meta.get("schema_version", SCHEMA_VERSION)

    # 缓存：第二次请求不得再扫表
    scans = pit_routes._panel_scan_count
    second = (await client.get(STATUS_URL)).json()
    assert second["cache"]["hit"] is True
    assert pit_routes._panel_scan_count == scans


async def test_catalog_covers_real_panel_indicators_with_meta_coverage(client):
    meta = json.loads(panel_meta_path().read_text(encoding="utf-8"))
    body = (await client.get(CATALOG_URL)).json()
    assert body["available"] is True
    assert body["totals"] == {"categories": 4, "indicators": 36, "pit": 32, "daily_derived": 4}
    assert not body["missing_coverage_from_meta"]  # meta 对 32 个指标都有 coverage 记录

    items = {i["name"]: i for c in body["categories"] for i in c["indicators"]}
    assert set(INDICATORS) <= set(items)
    for name in INDICATORS:
        meta_periods = (meta["indicators"].get(name) or {}).get("periods") or {}
        cov = items[name]["coverage"]
        assert cov["periods"] == len(meta_periods), name
        assert cov["latest_period"] == (max(meta_periods) if meta_periods else None), name
        expected_usable = sum(1 for e in meta_periods.values() if e.get("usable"))
        assert cov["usable_periods"] == expected_usable, name
        assert items[name]["formula"].strip() and items[name]["source_tables"]

    real_indicators = int(pd.read_parquet(panel_path(), columns=["indicator"])["indicator"].nunique())
    pit_in_catalog = sum(1 for i in items.values() if i["kind"] == "pit")
    assert pit_in_catalog == real_indicators == 32
