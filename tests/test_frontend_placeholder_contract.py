"""方案A 前端契约：健康页的占位小节必须与后端字段同名、且中英文都有登记（静态检查，不发 HTTP）。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


KEYS = [
    "dh_placeholder", "dh_placeholder_rows", "dh_placeholder_files", "dh_placeholder_none",
    "dh_placeholder_unavailable", "dh_placeholder_unmarked", "dh_placeholder_unclassified",
    "dh_placeholder_note", "dh_placeholder_kind", "dh_placeholder_years",
    "dh_placeholder_samples", "dh_placeholder_ohl", "dh_placeholder_close",
    "dh_placeholder_nan", "dh_placeholder_kept", "dh_col_kind",
]


class TestPlaceholderContract:
    def test_lang_context_has_both_zh_and_en(self):
        src = _read("frontend/src/contexts/LangContext.tsx")
        for key in KEYS:
            block = re.search(rf'\n\s*{key}: \{{([^}}]*)\}}', src)
            assert block, f"LangContext 缺 key {key}"
            body = block.group(1)
            assert re.search(r'zh:\s*"[^"]+"', body), f"{key} 缺中文"
            assert re.search(r'en:\s*"[^"]+"', body), f"{key} 缺英文"

    def test_api_types_expose_placeholder_fields(self):
        api = _read("frontend/src/api/dataHealth.ts")
        assert re.search(r"interface PlaceholderStats \{", api)
        assert re.search(r"placeholder_rows:\s*number \| null;", api)
        assert re.search(r"placeholder:\s*PlaceholderStats;", api)
        assert re.search(r"interface AnomaliesPayload \{", api)
        assert re.search(r"export async function fetchAnomalies\([^)]*\): Promise<AnomaliesPayload>", api)

    def test_component_uses_translated_keys_and_placeholder_payload(self):
        src = _read("frontend/src/components/DataHealth.tsx")
        assert "fetchAnomalies" in src and "AnomaliesPayload" in src
        assert 'useState<AnomaliesPayload | null>' in src
        for key in ("dh_placeholder", "dh_placeholder_rows", "dh_placeholder_note",
                    "dh_placeholder_unavailable"):
            assert re.search(rf't\("{key}"\)', src), f"组件未用 t(\"{key}\")"
        # 真异常与占位是两块，不混在一张表里
        assert src.count("placeholderKindLabel(") >= 2
        assert "anomalies.items.map" in src

    def test_backend_field_names_match_frontend(self):
        route = _read("quantgpt/routes/data_health.py")
        api = _read("frontend/src/api/dataHealth.ts")
        for field in ("placeholder_rows", "by_kind", "unclassified_zero_volume",
                      "unmarked_placeholder_rows"):
            assert field in route, f"后端没有 {field}"
            assert field in api, f"前端类型没有 {field}"
