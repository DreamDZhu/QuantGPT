"""T32 前端契约：PIT 只读页必须与 /api/v1/pit/{status,catalog} 的字段同名、双语齐全（静态检查，不发 HTTP）。

与 tests/test_frontend_placeholder_contract.py 同一套做法：不发请求、不起浏览器，
只锁「前端类型字段 == 后端真实字段」「界面文案 zh/en 都在」「三态与只读纪律」，
真实数字与渲染由浏览器验收（见 计划_使用指南与PIT维护_v1.md §六 T32）。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


STATUS_FIELDS = [
    "rows", "codes", "indicators", "window", "last_ann_date", "future_violations",
    "generated_at", "schema_version", "meta_available", "meta_indicators",
    "coverage_rule", "build_mode", "last_build_at", "degradation_note",
]
CATALOG_FIELDS = [
    "categories", "totals", "valuation_daily", "missing_semantics",
    "coverage_source", "missing_coverage_from_meta", "indicator_count",
    "source_tables", "aliases", "latest_coverage", "usable_periods",
]
# 页面必须登记的双语文案（缺任何一种语言 → 界面会掉成 key 本身）
LANG_KEYS = [
    "guide_pit_title", "guide_pit_source_note", "guide_pit_readonly_note",
    "guide_pit_overview_title", "guide_pit_rows", "guide_pit_codes",
    "guide_pit_indicators", "guide_pit_window", "guide_pit_last_build_at",
    "guide_pit_generated_at", "guide_pit_schema_version", "guide_pit_last_ann_date",
    "guide_pit_future_violations", "guide_pit_missing_field",
    "guide_pit_catalog_title", "guide_pit_catalog_totals", "guide_pit_indicators_count",
    "guide_pit_expand", "guide_pit_collapse",
    "guide_pit_col_indicator", "guide_pit_col_formula", "guide_pit_col_sources",
    "guide_pit_col_unit", "guide_pit_col_aliases", "guide_pit_col_coverage",
    "guide_pit_col_usable", "guide_pit_col_kind",
    "guide_pit_cov_periods", "guide_pit_cov_usable_periods",
    "guide_pit_cov_latest_period", "guide_pit_cov_latest", "guide_pit_cov_none",
    "guide_kind_pit", "guide_kind_daily",
    "guide_pit_daily_title", "guide_pit_daily_intro", "guide_pit_daily_diff_title",
    "guide_pit_missing_semantics_title", "guide_pit_no_rebuild_button",
    "guide_pit_read_cmd_title", "guide_pit_rebuild_now_title", "guide_pit_maint_t33_title",
    "guide_pit_load_failed", "guide_pit_partial_failed", "guide_pit_retry",
    "guide_pit_empty_title", "guide_pit_empty_hint",
]


class TestPitPanelContract:
    def test_lang_context_has_both_zh_and_en(self):
        src = _read("frontend/src/contexts/LangContext.tsx")
        for key in LANG_KEYS:
            block = re.search(rf"\n\s*{key}: \{{(.{{0,900}}?)\}}", src, re.S)
            assert block, f"LangContext 缺 key {key}"
            body = block.group(1)
            assert re.search(r'zh:\s*"', body), f"{key} 缺中文"
            assert re.search(r'en:\s*"', body), f"{key} 缺英文"

    def test_api_types_cover_backend_fields(self):
        route = _read("quantgpt/routes/pit.py")
        api = _read("frontend/src/api/pitCatalog.ts")
        for field in STATUS_FIELDS:
            assert re.search(rf'"{field}"', route), f"后端 status 没有 {field}"
            assert re.search(rf"\b{field}\?:", api), f"前端 PitStatus 没有 {field}"
        for field in CATALOG_FIELDS:
            assert re.search(rf'"{field}"', route) or field in _read("quantgpt/pit_catalog.py"), (
                f"后端 catalog 没有 {field}"
            )
            assert re.search(rf"\b{field}\?:", api), f"前端 PitCatalog 类型没有 {field}"

    def test_api_fetches_both_endpoints_in_parallel(self):
        api = _read("frontend/src/api/pitCatalog.ts")
        assert 'const BASE = "/api/v1/pit"' in api
        assert 'getJson(`/status' in api, "缺 /pit/status 请求"
        assert 'getJson("/catalog")' in api, "缺 /pit/catalog 请求"
        assert "export async function fetchPitPanel(" in api
        assert "Promise.allSettled" in api, "两个端点必须并行、且各自失败独立"
        assert 'errors: { status?: string; catalog?: string }' in api

    def test_page_uses_pit_endpoints_and_renders_all_blocks(self):
        src = _read("frontend/src/components/GuidePitPanel.tsx")
        assert "fetchPitPanel" in src and "PitCatalog" in src and "PitStatus" in src
        assert "fetchSources" not in src, "T32 起数据源是 /pit/*，不再是 data-health/sources"
        for key in ("guide_pit_overview_title", "guide_pit_catalog_title",
                    "guide_pit_daily_title", "guide_pit_missing_semantics_title",
                    "guide_pit_read_cmd_title", "guide_pit_maint_t33_title"):
            assert f't("{key}")' in src, f"页面缺区块 {key}"
        # 表格列必须齐全（指标/公式/源表/单位/别名/覆盖率/可用/kind）
        for key in ("guide_pit_col_indicator", "guide_pit_col_formula", "guide_pit_col_sources",
                    "guide_pit_col_unit", "guide_pit_col_aliases", "guide_pit_col_coverage",
                    "guide_pit_col_usable", "guide_pit_col_kind"):
            assert f't("{key}")' in src, f"表格缺列 {key}"
        for key in ("guide_pit_cov_periods", "guide_pit_cov_usable_periods",
                    "guide_pit_cov_latest_period", "guide_pit_cov_latest"):
            assert f't("{key}")' in src, f"覆盖率四列缺 {key}"
        for key in ("guide_kind_pit", "guide_kind_daily"):
            assert f't("{key}")' in src, f"kind 徽章缺 {key}"
        # 分类可展开/收起 + 中英都取后端 label
        assert "aria-expanded" in src and 't("guide_pit_expand")' in src and 't("guide_pit_collapse")' in src
        assert "pick(cat.label)" in src, "分类名必须用 catalog 的 zh/en label"
        # 缺失字段一律「未提供」；宽表只在容器内横向滚动
        assert 't("guide_pit_missing_field")' in src
        assert src.count("overflow-x-auto") >= 2, "宽表必须包在横向滚动容器里"
        # 三态：loading / 失败可重试 / 空
        assert 't("dh_loading")' in src
        assert 't("guide_pit_retry")' in src and "load(true)" in src
        assert 't("guide_pit_empty_title")' in src and 't("guide_pit_empty_hint")' in src

    def test_page_is_read_only_no_rebuild_button(self):
        src = _read("frontend/src/components/GuidePitPanel.tsx")
        api = _read("frontend/src/api/pitCatalog.ts")
        assert 'method: "POST"' not in api and "fetch(" in api
        assert "pit_maintenance" not in src, "维护命令只能出现在代码块文案里（guideContent），不是可点按钮"
        assert 't("guide_pit_no_rebuild_button")' in src
        assert src.count("<form") == 0

    def test_maintenance_commands_present_with_t33_marker(self):
        content = _read("frontend/src/content/guideContent.ts")
        src = _read("frontend/src/components/GuidePitPanel.tsx")
        for name in ("PIT_READ_COMMANDS", "PIT_MAINT_NOW", "PIT_MAINT_T33", "PIT_DAILY_VS_PIT", "PIT_MISSING_RULES"):
            assert f"export const {name}" in content, f"guideContent 缺 {name}"
            assert name in src, f"页面未引用 {name}"
        assert "/api/v1/pit/status" in content and "/api/v1/pit/catalog" in content
        assert "python -m quantgpt.pit_maintenance --verify" in content
        assert "python -m quantgpt.pit_maintenance --full" in content
        assert "T33" in content, "T33 的计划命令必须显式标 T33"
        assert "raw_close" in content, "日频派生必须写明用不复权 raw_close"
