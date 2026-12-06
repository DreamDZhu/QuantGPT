"""T24(P4) 前端契约（静态检查：不发 HTTP、不跑构建、不重启服务）。

锁住四件事：

1. EvalProfileEditor 真的走 §6 的六个接口（列表/新建/修改/删除/激活/preview），
   并且它声明的可编辑字段路径 **逐个都能在 DEFAULT_PROFILE.payload() 里找到**
   （字段名不写歪）；前端不复制后端默认值、不写死内置指纹。
2. 结果页接入：口径版本行旁有「口径」入口，任务 id 一路带到 preview；
   三档回撤卡片（绝对/超额/多空）与 IR/TE 都在结果页，且有说明文案。
3. 基准下拉：「自动（随股票池）」排第一，sh000001 标「对照基准」；回测表单默认仍是 auto。
4. 文案双语：编辑器/入口/回撤说明用到的每个 key 在 LangContext 里都有 zh+en 两套，
   且不存在只登记不使用的死文案；preview 的「不重跑、不写回」承诺在中英两套里都在。
"""
from __future__ import annotations

import re
from pathlib import Path

from quantgpt.eval_profile import DEFAULT_PROFILE, PROFILE_FINGERPRINT

ROOT = Path(__file__).resolve().parents[1]

EDITOR_TS = "frontend/src/components/EvalProfileEditor.tsx"
LINE_TS = "frontend/src/components/ProfileVersionLine.tsx"
RESULTS_TS = "frontend/src/components/ResultsDashboard.tsx"
ADVANCED_TS = "frontend/src/components/AdvancedSettings.tsx"
FORM_TS = "frontend/src/components/BacktestForm.tsx"
LANG_TS = "frontend/src/contexts/LangContext.tsx"

# 本任务必须能编辑的口径关键字段（计划 v2 §3 的字段名）
REQUIRED_FIELD_PATHS = [
    "scoring.weights.ic_mean",
    "scoring.weights.ic_ir",
    "scoring.weights.stability",
    "scoring.weights.anti_overfit",
    "scoring.weights.group_backtest",
    "scoring.anchors.ic_mean",
    "scoring.anchors.ic_ir",
    "scoring.anchors.ls_consistency",
    "scoring.anchors.ls_group",
    "scoring.anchors.ic_win_rate_excess",
    "scoring.grade_bands.A",
    "scoring.grade_bands.B",
    "scoring.grade_bands.C",
    "scoring.negative_nav_cap.enabled",
    "scoring.negative_nav_cap.cap_score",
    "scoring.negative_nav_cap.demote_to",
    "anti_overfit.ic_positive_rate_min",
    "anti_overfit.ic_abs_min",
    "anti_overfit.forbid_yearly_reversal",
    "anti_overfit.recommend_bands",
    "report_metrics.risk_free",
    "report_metrics.periods_per_year",
    "benchmark_policy.pairing",
    "benchmark_policy.reference_only",
    "benchmark_policy.fallback_when_unpaired",
    "drawdown_policy.display",
    "drawdown_policy.gate",
    "drawdown_policy.optional_gates",
]

API_FUNCTIONS = [
    "fetchEvalProfiles",
    "createEvalProfile",
    "updateEvalProfile",
    "deleteEvalProfile",
    "activateEvalProfile",
    "previewEvalProfile",
]

# 必须双语的关键文案（其余以「用到的都必须在册」为准）
CRITICAL_KEYS = [
    "eval_profile_open_editor",
    "eval_editor_title",
    "eval_editor_tab_list",
    "eval_editor_tab_edit",
    "eval_editor_tab_preview",
    "eval_editor_new",
    "eval_editor_edit",
    "eval_editor_save",
    "eval_editor_create",
    "eval_editor_activate",
    "eval_editor_delete",
    "eval_editor_delete_failed",
    "eval_editor_preview_run",
    "eval_editor_preview_note",
    "eval_editor_preview_no_writeback",
    "dd_abs_label",
    "dd_excess_label",
    "dd_ls_label",
    "dd_note",
    "bench_src_paired",
    "bench_src_fallback",
    "bench_src_explicit",
]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _editor_source() -> str:
    return _read(EDITOR_TS)


def _lang_messages() -> dict[str, dict[str, str]]:
    """LangContext 的 MESSAGES：key -> {zh, en}（只解析本任务关心的形状）。"""
    src = _read(LANG_TS)
    block = re.search(r"const MESSAGES: Record<string, \{ zh: string; en: string \}> = \{(.*?)\n\};", src, re.S)
    assert block, "LangContext 里找不到 MESSAGES 表"
    body = block.group(1)
    out: dict[str, dict[str, str]] = {}
    pattern = re.compile(
        r'^\s{2}(?P<key>[a-z0-9_]+): \{\s*zh:\s*"(?P<zh>(?:[^"\\]|\\.)*)"\s*,\s*'
        r'en:\s*"(?P<en>(?:[^"\\]|\\.)*)"\s*,?\s*\},?$',
        re.M,
    )
    for match in pattern.finditer(body):
        out[match.group("key")] = {"zh": match.group("zh"), "en": match.group("en")}
    return out


def _used_keys(*sources: str) -> set[str]:
    """组件里引用到的 key：t("k")、labelKey/hintKey/sectionKey/key/badge("k")。"""
    keys: set[str] = set()
    patterns = [
        r'\bt\("([a-z0-9_]+)"\)',
        r'labelKey:\s*"([a-z0-9_]+)"',
        r'hintKey:\s*"([a-z0-9_]+)"',
        r'sectionKey:\s*"([a-z0-9_]+)"',
        r'\{ key:\s*"([a-z0-9_]+)"',
        r'badge\("([a-z0-9_]+)"',
        r'\["[a-z]+",\s*"(eval_editor_tab_[a-z_]+)"\]',
    ]
    for src in sources:
        for pattern in patterns:
            keys.update(re.findall(pattern, src))
    return keys


def _declared_field_paths(source: str) -> set[str]:
    """FieldSpec 里的 path: "scoring.weights.ic_mean" —— 编辑器声明要改的后端字段。"""
    return set(re.findall(r'\bpath:\s*"([A-Za-z_.]+)"', source))


class TestEditorIsBackedByTheRealApi:
    def test_editor_exists_and_uses_all_six_profile_endpoints(self):
        src = _editor_source()
        assert "from \"../api/evalProfile\"" in src
        for fn in API_FUNCTIONS:
            assert re.search(rf"\b{fn}\(", src), f"编辑器没有调用 {fn}()"
        assert re.search(r"export default function EvalProfileEditor", src)

    def test_editor_does_not_hardcode_builtin_fingerprint(self):
        src = _editor_source() + _read(LINE_TS)
        assert PROFILE_FINGERPRINT not in src, "内置默认指纹必须来自 API"

    def test_declared_field_paths_exist_in_backend_payload(self):
        backend = DEFAULT_PROFILE.payload()
        declared = _declared_field_paths(_editor_source())
        assert declared, "编辑器没有声明任何字段路径"
        for path in declared:
            node = backend
            for part in path.split("."):
                assert isinstance(node, dict) and part in node, (
                    f"编辑器字段 {path} 在后端 payload 里不存在（后端字段名变了要先改前端）")
                node = node[part]

    def test_every_required_profile_field_is_editable(self):
        declared = _declared_field_paths(_editor_source())
        missing = sorted(set(REQUIRED_FIELD_PATHS) - declared)
        assert not missing, f"这些关键字段没有进编辑器: {missing}"

    def test_editor_submits_only_changed_fields(self):
        """空输入不提交 → 后端按内置默认补，所以前端不需要 DEFAULT_PROFILE 副本。"""
        src = _editor_source()
        assert re.search(r"if \(!text\) continue;", src), "buildPayload 应跳过未改动的字段"
        assert re.search(r"buildPayload\(form\)", src)

    def test_api_layer_unwraps_the_bilingual_detail(self):
        """409/422 的原因要在界面可读：取 {\"detail\": \"中文 / english\"} 里的 detail，不甩整包 JSON。"""
        src = _read("frontend/src/api/evalProfile.ts")
        assert re.search(r"parsed\?\.detail", src), "错误响应里的 detail 没有解出来"
        assert re.search(r'throw new Error\(`\$\{res\.status\} \$\{detail', src)


class TestResultsPageIntegration:
    def test_version_line_has_profile_entry_opening_editor(self):
        src = _read(LINE_TS)
        assert "import EvalProfileEditor from \"./EvalProfileEditor\"" in src
        assert 'data-testid="profile-editor-entry"' in src
        assert re.search(r"<EvalProfileEditor taskId=\{taskId", src)

    def test_results_page_passes_task_id_for_preview(self):
        src = _read(RESULTS_TS)
        assert re.search(r"taskId\?: string;", src), "ResultsDashboard 的 Props 没有 taskId"
        assert re.search(r"taskId=\{taskId \?\? null\}", src), "taskId 没传到 ProfileVersionLine"
        app = _read("frontend/src/App.tsx")
        assert re.search(r"taskId=\{activeTask\.task_id\}", app), "App 没把当前任务 id 传进结果页"

    def test_preview_is_explicitly_not_a_re_run_or_writeback(self):
        messages = _lang_messages()
        note = messages["eval_editor_preview_note"]
        assert "不重跑" in note["zh"] and "不写回" in note["zh"], "preview 说明中文没写清不重跑/不写回"
        assert "no re-run" in note["en"].lower() and "nothing written back" in note["en"].lower(), (
            "preview 说明英文没写清不重跑/不写回")
        writeback = messages["eval_editor_preview_no_writeback"]
        assert "临时对照" in writeback["zh"] and "没有" in writeback["zh"] and "改动" in writeback["zh"], (
            "结果行脚注中文没写清「不写回」")
        assert "only a side-by-side preview" in writeback["en"] and "not modified" in writeback["en"], (
            "结果行脚注英文没写清「不写回」")

    def test_three_drawdown_cards_and_ir_are_rendered_with_note(self):
        src = _read(RESULTS_TS)
        for key in ("dd_abs_label", "dd_excess_label", "dd_ls_label", "dd_te_label", "dd_ir_label"):
            assert re.search(rf't\("{key}"\)', src), f"结果页没有用 t(\"{key}\") 渲染回撤卡"
        assert 'data-testid="drawdown-trio"' in src
        assert re.search(r't\("dd_note"\)', src), "三档回撤没有说明文案"
        assert "ls_max_drawdown" in src and "excess_max_drawdown" in src
        assert "information_ratio" in src and "tracking_error" in src

    def test_benchmark_source_is_visible_on_results_page(self):
        src = _read(RESULTS_TS)
        for key in ("bench_src_paired", "bench_src_fallback", "bench_src_explicit"):
            assert re.search(rf't\("{key}"\)', src), f"基准来源 {key} 没有出现在结果页"
        assert "params.benchmark_source" in src


class TestBenchmarkDropdownStaysAutoFirst:
    def test_auto_is_first_option_and_default(self):
        src = _read(ADVANCED_TS)
        match = re.search(r"const BENCHMARK_OPTIONS[^=]*= \[(.*?)\n\];", src, re.S)
        assert match, "AdvancedSettings 里找不到 BENCHMARK_OPTIONS"
        block = match.group(1)
        values = re.findall(r'value:\s*"([a-z0-9_]+)"', block)
        assert values[0] == "auto", f"基准下拉第一项必须是 auto，实际是 {values[0]}"
        assert "sh000001" in values, "对照基准仍在下拉里"
        labels = dict(re.findall(r'value:\s*"([a-z0-9_]+)",\s*labelKey:\s*"([a-z0-9_]+)"', block))
        assert labels["sh000001"] == "bench_sh000001"

    def test_reference_only_label_says_reference_benchmark(self):
        messages = _lang_messages()
        zh, en = messages["bench_sh000001"]["zh"], messages["bench_sh000001"]["en"]
        assert "对照基准" in zh, "sh000001 必须标成对照基准"
        assert "reference" in en.lower()

    def test_backtest_form_default_is_auto(self):
        src = _read(FORM_TS)
        assert re.search(r'benchmark:\s*"auto"', src), "回测表单默认基准必须仍是 auto"


class TestCopyIsBilingualAndNotDead:
    def test_every_used_key_has_zh_and_en(self):
        messages = _lang_messages()
        used = _used_keys(_editor_source(), _read(LINE_TS), _read(RESULTS_TS))
        missing = sorted(k for k in used if k not in messages)
        assert not missing, f"这些 key 被引用但没有登记在中英两套里: {missing}"
        broken = sorted(
            k for k in used if k in messages and (not messages[k]["zh"].strip() or not messages[k]["en"].strip())
        )
        assert not broken, f"这些 key 缺中文或英文: {broken}"

    def test_critical_keys_are_registered(self):
        messages = _lang_messages()
        missing = sorted(k for k in CRITICAL_KEYS if k not in messages)
        assert not missing, f"关键文案缺失: {missing}"

    def test_no_orphan_copy_for_the_new_ui(self):
        """只登记不用的文案要删：新前缀的每个 key 都必须被某个组件引用到。"""
        messages = _lang_messages()
        haystack = "\n".join(
            _read(rel) for rel in (EDITOR_TS, LINE_TS, RESULTS_TS, ADVANCED_TS, "frontend/src/App.tsx")
        )
        prefixes = ("eval_editor_", "eval_sec_", "eval_err_", "eval_hint_", "fld_", "dd_", "bench_src_")
        orphans = sorted(k for k in messages if k.startswith(prefixes) and k not in haystack)
        assert not orphans, f"这些文案登记了但没有组件在用: {orphans}"
