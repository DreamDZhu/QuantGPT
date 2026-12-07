"""T36 前端契约：研究总览的「仅评分」徽标（静态契约，不发 HTTP、不跑浏览器）。

为什么要有这条测试：MCP `score_factor` 的任务只有指标与评分、永远没有报告，界面上以前和
「跑完但报告失败 / 报告在生成」长得一模一样，读者会以为报告坏了。判据必须只有一个 ——
`result.score_only === true`（run_backtest / run_batch 写 false，旧任务没有这个字段 → 不打徽标）。
同时锁两件事：徽标挂在**已有的**评级列与详情面板里（不新增表格列、不参与筛选），
以及徽标文案必须中英双语。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DASHBOARD = "frontend/src/components/ResearchDashboard.tsx"
LANG_TS = "frontend/src/contexts/LangContext.tsx"
TYPES_TS = "frontend/src/types/backtest.ts"

BADGE_KEYS = ("score_only_badge", "score_only_hint")


def _read(rel: str) -> str:
    # 仓库里的 .tsx 是 CRLF：统一成 LF 再匹配，别让行尾符决定测试结论
    return (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def _messages() -> dict[str, dict[str, str]]:
    """LangContext 的 MESSAGES：key -> {zh, en}（与 test_frontend_eval_profile_editor_contract 同一解析）。"""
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


class TestScoreOnlyFlagSource:
    def test_flag_type_is_declared_on_the_task_result(self):
        types = _read(TYPES_TS)
        result_block = types[types.index("export interface BacktestResult"):]
        assert "score_only?: boolean;" in result_block, "score_only 必须是可选布尔（旧任务没有）"
        assert "report_note?: string | null;" in result_block

    def test_dashboard_reads_only_score_only_true(self):
        body = _read(DASHBOARD)
        match = re.search(r"const isScoreOnly = \(task: Task\) => .*?;", body, re.S)
        assert match, "ResearchDashboard 里找不到 isScoreOnly"
        assert "task.result?.score_only === true" in match.group(0), match.group(0)
        # 不能顺手把「没有 report_url」也当成仅评分：那是另一种状态（generating / failed / skipped）
        assert "report_status" not in match.group(0)

    def test_server_writes_the_flag_the_ui_reads(self):
        mcp = _read("quantgpt/mcp_server.py")
        assert '"score_only": True' in mcp, "score_factor 必须写 score_only=true"
        assert mcp.count('"score_only": False') >= 2, "run_backtest 与 run_batch 都要显式写 false"


class TestBadgePlacementKeepsExistingTable:
    def test_badge_is_rendered_in_list_and_detail(self):
        body = _read(DASHBOARD)
        assert "const scoreOnlyBadge = (task: Task, testId: string) =>" in body, "徽标只允许一处构造"
        assert body.count("scoreOnlyBadge(") >= 2, "列表与详情都要用它"
        assert 'detail-score-only' in body, "卡片详情也要标注"
        assert "score-only-${task.task_id}" in body, "列表徽标要能按任务定位（验收脚本要数它）"

    def test_badge_lives_inside_the_existing_grade_cell(self):
        body = _read(DASHBOARD)
        # 评级单元格是表里唯一这个形状（标签列与状态列的 className 不同），用它当锚点
        grade_td = body.index('<td className="px-5 py-4 text-center">')
        metrics_start = body.index("{metrics.map((cell, index)")
        assert grade_td < metrics_start
        cell = body[grade_td:metrics_start]
        assert "scoreOnlyBadge(" in cell, "徽标必须挂在已有的评级列里"
        assert "<th" not in cell, "不能在评级列之后偷偷加新列"
        assert "col_grade" not in cell, "锚点不能漂到表头"

    def test_score_only_adds_no_column_or_filter(self):
        body = _read(DASHBOARD)
        table_header = body[body.index("<thead>"):body.index("</thead>")]
        assert re.findall(r'sortHeader\("([^"]+)"', table_header) == [
            "task_id", "instruction", "expression", "tag", "grade", "ls_sharpe",
            "ls_annual", "ic_mean", "ic_ir", "turnover", "max_drawdown", "score",
            "status", "duration", "created_at",
        ]
        assert '{showId && sortHeader("task_id"' in table_header
        assert '{showInstruction && sortHeader("instruction"' in table_header
        assert "colSpan={13 + Number(showId) + Number(showInstruction)}" in body
        assert body.count('url += `&grade=') == 1
        load_tasks = body[body.index("const loadTasks = useCallback"):body.index("const hasActiveTasks")]
        assert load_tasks.strip() and "score_only" not in load_tasks

    def test_report_link_uses_report_state_not_score_only(self):
        body = _read(DASHBOARD)
        start = body.index("selectedTask.result?.report_url ?")
        end = body.index('selectedTask.status === "completed" && getExpression', start)
        block = body[start:end]
        assert 'selectedTask.result?.report_status === "generating"' in block
        assert 'selectedTask.result?.report_status === "failed"' in block
        assert "score_only" not in block


class TestBadgeCopyIsBilingual:
    def test_badge_copy_exists_in_zh_and_en(self):
        messages = _messages()
        for key in BADGE_KEYS:
            entry = messages.get(key)
            assert entry, f"LangContext 缺 key {key}"
            assert entry["zh"].strip() and entry["en"].strip(), f"{key} 必须中英都有"
        assert messages["score_only_badge"]["zh"] == "仅评分"
        assert messages["score_only_badge"]["en"] == "score-only"

    def test_copy_is_used_not_just_registered(self):
        body = _read(DASHBOARD)
        for key in BADGE_KEYS:
            assert f't("{key}")' in body, f"{key} 只登记不使用"

    def test_note_has_one出口_and_english_gets_localized_copy(self):
        # 说明文案只有一个出口：中文优先用服务端下发的 report_note（权威文案），英文界面用本地化文案；
        # 界面不许自己另编一套说法。
        body = _read(DASHBOARD)
        match = re.search(r"const scoreOnlyNote = \(task: Task\) =>\s*\n?\s*(.*?);", body, re.S)
        assert match, "ResearchDashboard 里找不到 scoreOnlyNote"
        resolver = match.group(1)
        assert 'lang === "en" ? t("score_only_hint")' in resolver, resolver
        assert 'task.result?.report_note ||' in resolver, "中文必须优先用服务端的 report_note"
        assert body.count("scoreOnlyNote(") >= 2, "徽标 title 与详情块都只能走这个出口"
        assert body.count('t("score_only_hint")') == 2, "文案不能在多处各写一遍"
