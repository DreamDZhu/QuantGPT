"""T22(P2) 前端契约（静态检查，不发 HTTP、不跑构建）：

1. evalProfile.ts 的 payload 接口字段与后端 `eval_profile.DEFAULT_PROFILE.payload()` 逐层同名；
2. 档案记录/列表/preview 的响应字段名两边一致（计划 v2 §6）；
3. 结果页口径版本行的文案在中英两套都有登记，且组件真的用 t("…")。
"""
from __future__ import annotations

import re
from pathlib import Path

from quantgpt.eval_profile import DEFAULT_PROFILE, PROFILE_FINGERPRINT
from quantgpt.routes import eval_profiles as eval_profile_routes

ROOT = Path(__file__).resolve().parents[1]

TS = "frontend/src/api/evalProfile.ts"
LINE_TS = "frontend/src/components/ProfileVersionLine.tsx"
LANG_TS = "frontend/src/contexts/LangContext.tsx"
RESULTS_TS = "frontend/src/components/ResultsDashboard.tsx"

LANG_KEYS = [
    "eval_profile_version", "eval_profile_builtin", "eval_profile_custom",
    "eval_profile_custom_named", "eval_profile_legacy",
]

# TS 接口名 → 后端 payload 的层级路径（空元组 = payload 顶层）
PAYLOAD_INTERFACES: dict[str, tuple[str, ...]] = {
    "EvalProfilePayload": (),
    "ScoringPolicy": ("scoring",),
    "WeightsPolicy": ("scoring", "weights"),
    "AnchorsPolicy": ("scoring", "anchors"),
    "GradeBandsPolicy": ("scoring", "grade_bands"),
    "NegativeNavCapPolicy": ("scoring", "negative_nav_cap"),
    "AntiOverfitPolicy": ("anti_overfit",),
    "ReportMetricsPolicy": ("report_metrics",),
    "DrawdownPolicy": ("drawdown_policy",),
    "BenchmarkPolicy": ("benchmark_policy",),
    "DedupePolicy": ("dedupe_policy",),
    "LibraryGatePolicy": ("library_gate",),
}

RECORD_FIELDS = ["id", "name", "payload", "fingerprint", "is_default",
                 "is_builtin_default", "created_at", "updated_at"]
LIST_FIELDS = ["profiles", "total", "active_id", "active_fingerprint",
               "builtin_default_fingerprint"]
PREVIEW_FIELDS = ["task_id", "profile_id", "profile_version", "profile_is_builtin",
                  "old_profile_version", "old_score", "old_grade", "components_old",
                  "new_score", "new_grade", "components_new", "changed"]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _node(payload: dict, path: tuple[str, ...]) -> dict:
    current: dict = payload
    for part in path:
        current = current[part]
    return current


def _ts_fields(source: str, interface: str) -> set[str]:
    match = re.search(rf"export interface {interface} \{{(.*?)\n\}}", source, re.S)
    assert match, f"evalProfile.ts 缺 interface {interface}"
    body = match.group(1)
    return {name.rstrip("?") for name in re.findall(r"^\s{2}([A-Za-z_][A-Za-z0-9_]*)\??:", body, re.M)}


class TestPayloadContract:
    def test_every_payload_layer_matches_backend_field_names(self):
        source = _read(TS)
        backend_payload = DEFAULT_PROFILE.payload()
        for interface, path in PAYLOAD_INTERFACES.items():
            expected = set(_node(backend_payload, path))
            actual = _ts_fields(source, interface)
            assert actual == expected, (
                f"{interface} 与后端 payload['{'.'.join(path)}'] 字段不一致: "
                f"前端多={sorted(actual - expected)} 缺={sorted(expected - actual)}")

    def test_builtin_default_fingerprint_is_not_hardcoded_in_ts(self):
        source = _read(TS) + _read(LINE_TS)
        assert PROFILE_FINGERPRINT not in source, "内置默认指纹必须来自 API，不写死在前端"


class TestRecordAndPreviewContract:
    def test_record_and_list_fields_exist_on_both_sides(self):
        ts = _read(TS)
        route = _read("quantgpt/routes/eval_profiles.py")
        for field in RECORD_FIELDS:
            assert re.search(rf"^\s{{2}}{field}\??:", ts, re.M), f"TS 记录类型缺 {field}"
            assert field in route, f"后端响应没有 {field}"
        for field in LIST_FIELDS:
            assert re.search(rf"^\s{{2}}{field}:", ts, re.M), f"TS 列表类型缺 {field}"
            assert field in route, f"后端列表响应没有 {field}"

    def test_preview_response_fields_exist_on_both_sides(self):
        ts = _read(TS)
        route = _read("quantgpt/routes/eval_profiles.py")
        for field in PREVIEW_FIELDS:
            assert re.search(rf"^\s{{2}}{field}\??:", ts, re.M), f"TS preview 类型缺 {field}"
            assert field in route, f"后端 preview 响应没有 {field}"
        assert re.search(r"export async function previewEvalProfile\(", ts)
        assert re.search(r"export async function fetchEvalProfiles\(", ts)

    def test_route_paths_match_the_plan(self):
        source = _read("quantgpt/api_server.py")
        assert "eval_profiles_router" in source, "路由没挂到 api_server"
        assert eval_profile_routes.router.prefix == ""
        paths = {r.path for r in eval_profile_routes.router.routes}
        assert "/api/v1/eval-profiles" in paths
        assert "/api/v1/eval-profiles/{profile_id}" in paths
        assert "/api/v1/eval-profiles/{profile_id}/activate" in paths
        assert "/api/v1/eval-profiles/preview" in paths


class TestVersionLineIsBilingual:
    def test_lang_context_has_both_zh_and_en(self):
        src = _read(LANG_TS)
        for key in LANG_KEYS:
            block = re.search(rf'\n\s*{key}: \{{([^}}]*)\}}', src)
            assert block, f"LangContext 缺 key {key}"
            body = block.group(1)
            assert re.search(r'zh:\s*"[^"]+"', body), f"{key} 缺中文"
            assert re.search(r'en:\s*"[^"]+"', body), f"{key} 缺英文"

    def test_version_line_component_uses_translated_keys(self):
        src = _read(LINE_TS)
        assert "fetchEvalProfiles" in src
        for key in ("eval_profile_version", "eval_profile_builtin", "eval_profile_custom",
                    "eval_profile_custom_named", "eval_profile_legacy"):
            assert re.search(rf't\("{key}"\)', src), f"组件未用 t(\"{key}\")"
        # 旧任务（没有 profile_version）必须走「历史默认（未冻结）」分支而不是报错
        assert re.search(r"legacy|profile_version\s*==\s*null|!", src)

    def test_results_page_renders_the_line_above_the_metric_cards(self):
        src = _read(RESULTS_TS)
        assert "ProfileVersionLine" in src
        assert src.index("ProfileVersionLine") < src.index('grid grid-cols-2 sm:grid-cols-4'), (
            "口径版本行必须在指标卡之前")

    def test_scoring_type_carries_profile_version(self):
        src = _read("frontend/src/types/backtest.ts")
        assert re.search(r"profile_version\?:\s*string \| null;", src), "ScoringResult 没有 profile_version"
