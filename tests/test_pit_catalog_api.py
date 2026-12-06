"""T31：PIT 目录/状态 API 单测（全 hermetic：不读真实面板）。

覆盖：
- catalog：32/32 指标无缺失、四分类总数 32 PIT + 4 日频派生、公式/源表/单位非空、
  kind 划分（pe/pb/ps/dividend_yield = daily_derived；total_share = PIT 期末股本）、
  meta 真值覆盖率透传、valuation_daily 口径说明、非法 category → 422；
- status：字段齐全且与 fixture 面板逐值一致、全表扫描只发生一次（60s 缓存命中不重扫）、
  面板被改写后缓存失效重扫、缺面板 → available=false + reason（不 500）、非法 query → 422。

全部把 QUANTGPT_XINGYAO_DIR 指到 tmp fixture，不依赖 G:/ptrade/data 的真实面板。
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

import quantgpt.routes.pit as pit_routes
from quantgpt.fundamental_history import INDICATORS, panel_meta_path, panel_path
from quantgpt.pit_catalog import (
    CATEGORY_IDS,
    SCHEMA_VERSION,
    valuation_daily_doc,
)

pytestmark = pytest.mark.asyncio

STATUS_URL = "/api/v1/pit/status"
CATALOG_URL = "/api/v1/pit/catalog"

DAILY_FIELDS = {"pe", "pb", "ps", "dividend_yield"}

#: fixture 面板：5 行、2 码、4 指标；其中 1 行 trade_date == ann_date（前视违规）。
PANEL_ROWS = [
    # code, trade_date, indicator, value, ann_date, report_period
    ("600000", 20240408, "roe_ttm", 0.12, 20240403, "20231231"),
    ("600000", 20240408, "debt_ratio", 0.55, 20240403, "20231231"),
    ("600000", 20240408, "bps", 8.1, 20240403, "20231231"),
    ("000001", 20240429, "roe_ttm", 0.07, 20240428, "20240331"),
    ("000001", 20240428, "revenue_ttm", 123456.0, 20240428, "20240331"),  # trade==ann → 前视违规
]

PANEL_STATS = {
    "rows": 5,
    "codes": 2,
    "indicators": 4,
    "window": [20240408, 20240429],
    "last_ann_date": 20240428,
    "future_violations": 1,
}

META = {
    "generated_at": "2026-12-06T13:00:33",
    "window": [20140101, 20261206],
    "coverage_rule": "coverage < 0.6 ⇒ usable=false（仅作覆盖度提示）",
    "indicators": {
        "roe_ttm": {"periods": {
            "20231231": {"codes": 1000, "values_ok": 900, "coverage": 0.9,
                         "financial_codes": 10, "financial_coverage": 1.0, "usable": True},
            "20240331": {"codes": 1000, "values_ok": 400, "coverage": 0.4,
                         "financial_codes": 10, "financial_coverage": 0.5, "usable": False},
        }},
        "debt_ratio": {"periods": {
            "20231231": {"codes": 1000, "values_ok": 800, "coverage": 0.8,
                         "financial_codes": 10, "financial_coverage": 0.9, "usable": True},
        }},
    },
}


def _write_panel(rows: list[tuple], root) -> None:
    pit_dir = root / "fundamentals_pit"
    pit_dir.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(rows, columns=["code", "trade_date", "indicator", "value", "ann_date", "report_period"])
    frame["trade_date"] = frame["trade_date"].astype("int64")
    frame["ann_date"] = frame["ann_date"].astype("int64")
    frame.to_parquet(pit_dir / "panel.parquet")


@pytest.fixture()
def pit_env(tmp_path, monkeypatch):
    """完整 fixture：面板 + meta 都在。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    _write_panel(PANEL_ROWS, tmp_path)
    meta_path = tmp_path / "fundamentals_pit" / "meta.json"
    meta_path.write_text(json.dumps(META, ensure_ascii=False), encoding="utf-8")
    return tmp_path


# ─── 模块级静态契约（不过 HTTP）──────────────────────────────────────

async def test_catalog_covers_every_indicator_and_four_categories():
    from quantgpt.pit_catalog import CATEGORY_ASSIGNMENT, INDICATOR_META, missing_from_catalog

    assert missing_from_catalog() == []
    assert set(INDICATOR_META) == set(INDICATORS) | DAILY_FIELDS
    assert len(INDICATOR_META) == 32 + 4
    counts = {}
    for name, meta in INDICATOR_META.items():
        assert meta["category"] in CATEGORY_IDS
        counts[meta["category"]] = counts.get(meta["category"], 0) + 1
        assert meta["formula"].strip(), name
        assert meta["unit"].strip(), name
        assert meta["source_tables"], name
        assert isinstance(meta["aliases"], list) and name not in meta["aliases"]
        assert meta["description"]["zh"].strip() and meta["description"]["en"].strip(), name
        if name in DAILY_FIELDS:
            assert meta["kind"] == "daily_derived"
        else:
            assert meta["kind"] == "pit" and name in CATEGORY_ASSIGNMENT
    assert counts == {"profitability": 9, "growth": 4, "quality": 16, "valuation": 7}
    assert INDICATOR_META["total_share"]["kind"] == "pit"
    assert INDICATOR_META["total_share"]["category"] == "valuation"

    doc = valuation_daily_doc()
    assert doc["fields"] == ["pe", "pb", "ps", "dividend_yield"]
    assert "raw_close" in doc and "不复权" in doc["raw_close"]["zh"]
    assert doc["sources"]["pe"]["primary"] == "mirror:pe_ttm"


# ─── catalog 端点 ────────────────────────────────────────────────────

async def test_catalog_endpoint_four_groups(client, pit_env):
    resp = await client.get(CATALOG_URL)
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True and body["reason"] is None
    assert body["schema_version"] == SCHEMA_VERSION
    assert body["totals"] == {"categories": 4, "indicators": 36, "pit": 32, "daily_derived": 4}

    ids = [c["id"] for c in body["categories"]]
    assert ids == list(CATEGORY_IDS)
    assert [c["label"]["zh"] for c in body["categories"]] == ["盈利", "成长", "质量", "估值"]

    names = set()
    for group in body["categories"]:
        assert group["indicator_count"] == len(group["indicators"])
        assert group["note"]["zh"] and group["note"]["en"]
        for item in group["indicators"]:
            names.add(item["name"])
            assert item["category"] == group["id"]
            assert item["formula"].strip() and item["unit"].strip() and item["source_tables"]
            assert set(item["coverage"]) == {"periods", "usable_periods", "latest_period",
                                             "latest_coverage", "latest_financial_coverage"}
            assert isinstance(item["usable"], bool)
    assert names == set(INDICATORS) | DAILY_FIELDS  # 32/32 无缺失 + 4 个日频派生
    assert all(isinstance(item["aliases"], list) for item in
               (i for c in body["categories"] for i in c["indicators"]))


async def test_catalog_coverage_is_meta_truth(client, pit_env):
    body = (await client.get(CATALOG_URL)).json()
    items = {i["name"]: i for c in body["categories"] for i in c["indicators"]}

    roe = items["roe_ttm"]
    assert roe["coverage"] == {"periods": 2, "usable_periods": 1, "latest_period": "20240331",
                               "latest_coverage": 0.4, "latest_financial_coverage": 0.5}
    assert roe["usable"] is True
    debt = items["debt_ratio"]
    assert debt["coverage"]["periods"] == 1 and debt["usable"] is True
    # 日频派生没有 PIT 覆盖率概念（coverage 恒空）
    for name in DAILY_FIELDS:
        assert items[name]["kind"] == "daily_derived"
        assert items[name]["coverage"] == {"periods": 0, "usable_periods": 0, "latest_period": None,
                                           "latest_coverage": None, "latest_financial_coverage": None}
        assert items[name]["usable"] is True
    # meta 里缺的 PIT 指标会被显式列出来（不让它静默）
    missing = body["missing_coverage_from_meta"]
    assert "accruals" in missing
    assert len(missing) == 32 - 2


async def test_catalog_missing_meta_degrades(client, tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    _write_panel(PANEL_ROWS, tmp_path)  # 只有面板，没有 meta
    resp = await client.get(CATALOG_URL)
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False and "meta.json" in body["reason"]
    assert body["totals"]["indicators"] == 36  # 静态目录契约照常完整
    items = {i["name"]: i for c in body["categories"] for i in c["indicators"]}
    assert all(i["coverage"]["periods"] == 0 and i["usable"] is False
               for i in items.values() if i["kind"] == "pit")


async def test_catalog_category_filter_and_422(client, pit_env):
    resp = await client.get(CATALOG_URL, params={"category": "growth"})
    assert resp.status_code == 200
    body = resp.json()
    assert [c["id"] for c in body["categories"]] == ["growth"]
    assert {i["name"] for i in body["categories"][0]["indicators"]} == {
        "revenue_yoy", "net_profit_yoy", "yoy_asset", "yoy_equity"}

    resp = await client.get(CATALOG_URL, params={"category": "质量"})  # 中文标签也可用
    assert resp.status_code == 200
    assert resp.json()["categories"][0]["id"] == "quality"

    resp = await client.get(CATALOG_URL, params={"category": "bogus"})
    assert resp.status_code == 422
    assert "allowed" in resp.json()["detail"]


# ─── status 端点 ─────────────────────────────────────────────────────

async def test_status_fields_match_fixture_panel(client, pit_env):
    resp = await client.get(STATUS_URL)
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True and body["reason"] is None
    for key, expected in PANEL_STATS.items():
        assert body[key] == expected, key
    assert body["generated_at"] == META["generated_at"]
    assert body["schema_version"] == SCHEMA_VERSION
    assert body["meta_available"] is True
    assert body["meta_indicators"] == 2
    assert body["coverage_rule"] == META["coverage_rule"]


async def test_status_cache_does_not_rescan(client, pit_env):
    first = (await client.get(STATUS_URL)).json()
    scans_before = pit_routes._panel_scan_count
    assert first["cache"]["hit"] is False
    second = (await client.get(STATUS_URL)).json()
    assert pit_routes._panel_scan_count == scans_before  # 第二次走缓存，不再扫表
    assert second["cache"]["hit"] is True
    assert {k: second[k] for k in PANEL_STATS} == {k: first[k] for k in PANEL_STATS}

    # refresh=true 显式绕过缓存
    third = (await client.get(STATUS_URL, params={"refresh": True})).json()
    assert pit_routes._panel_scan_count == scans_before + 1
    assert third["cache"]["hit"] is False


async def test_status_cache_invalidates_when_panel_rebuilt(client, pit_env):
    first = (await client.get(STATUS_URL)).json()
    assert first["rows"] == 5
    _write_panel(PANEL_ROWS + [("600001", 20240430, "roe_ttm", 0.01, 20240429, "20240331")], pit_env)
    second = (await client.get(STATUS_URL)).json()
    assert second["cache"]["hit"] is False
    assert second["rows"] == 6
    assert second["window"] == [20240408, 20240430]
    assert second["last_ann_date"] == 20240429


async def test_status_missing_panel_available_false(client, tmp_path, monkeypatch):
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))  # 什么都不写
    resp = await client.get(STATUS_URL)
    assert resp.status_code == 200  # 不是 404/500
    body = resp.json()
    assert body["available"] is False
    assert "panel.parquet" in body["reason"]
    assert body["rows"] is None and body["codes"] is None and body["window"] is None
    assert body["future_violations"] is None and body["last_ann_date"] is None


# ─── T34：last_ann_date 必须优先取增量水位 meta.last_ann_date ────────

def _write_meta(root, meta: dict) -> None:
    pit_dir = root / "fundamentals_pit"
    pit_dir.mkdir(parents=True, exist_ok=True)
    (pit_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


async def test_status_last_ann_date_prefers_meta_watermark(client, pit_env):
    """增量水位比面板更新是常态：公告已处理（水位推进）但生效交易日还没到。"""
    stamped = dict(META)
    stamped.update({"schema_version": "pit-panel-v2", "last_ann_date": 20261205,
                    "last_build_at": "2026-12-06T18:03:59", "build_mode": "incremental"})
    _write_meta(pit_env, stamped)

    body = (await client.get(STATUS_URL)).json()
    assert body["available"] is True
    assert body["last_ann_date"] == 20261205, "不得回退到面板里的 ann_date 最大值"
    assert body["last_ann_date_source"] == "meta"
    assert body["meta_last_ann_date"] == 20261205
    assert body["panel_last_ann_date"] == PANEL_STATS["last_ann_date"]  # 面板原值仍然可见
    # 其它字段仍然来自面板扫描，逐值不变
    for key in ("rows", "codes", "indicators", "window", "future_violations"):
        assert body[key] == PANEL_STATS[key], key


async def test_status_last_ann_date_falls_back_to_panel_without_watermark(client, pit_env):
    """meta 没有水位字段（旧全量构建产物）才回退面板，并明确标 source=panel。"""
    body = (await client.get(STATUS_URL)).json()
    assert "last_ann_date" not in META
    assert body["last_ann_date"] == PANEL_STATS["last_ann_date"]
    assert body["last_ann_date_source"] == "panel"
    assert body["meta_last_ann_date"] is None
    assert body["panel_last_ann_date"] == PANEL_STATS["last_ann_date"]


async def test_status_last_ann_date_watermark_visible_even_without_panel(client, tmp_path, monkeypatch):
    """缺面板 → available=false、last_ann_date 仍是 None，但 meta 水位单独可见。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    _write_meta(tmp_path, {"generated_at": "x", "indicators": {}, "last_ann_date": 20261205})
    body = (await client.get(STATUS_URL)).json()
    assert body["available"] is False
    assert body["last_ann_date"] is None and body["last_ann_date_source"] == "none"
    assert body["meta_last_ann_date"] == 20261205
    assert body["panel_last_ann_date"] is None


async def test_status_invalid_query_422(client, pit_env):
    resp = await client.get(STATUS_URL, params={"refresh": "banana"})
    assert resp.status_code == 422
