"""T35 前端契约：研究总览的评级读取要有完整回退链（静态契约，不发 HTTP、不跑浏览器）。

为什么要有这条测试：MCP 跑出来的任务只有 `result.scoring.grade`（没有 AI 解读的
`interpretation.rating`，也不是 WQ 仿真），而 ResearchDashboard 以前只读
`interpretation.rating` / `backtest_summary.wq_rating` —— 列表与详情里的评级因此是空白。
回退链必须与后端 `quantgpt/task_filters.py` 同一条顺序，否则「列表能按评级筛，
但界面看不到评级」这种分裂会重新出现。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    # 仓库里 .tsx / mcp_server.py 是 CRLF：统一成 LF 再匹配，别让行尾符决定测试结论
    return (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def _get_rating_body(src: str) -> str:
    match = re.search(r"const getRating = \(task: Task\).*?\n  \};", src, re.S)
    assert match, "ResearchDashboard 里找不到 getRating"
    return match.group(0)


class TestRatingFallbackChain:
    def test_get_rating_reads_every_source_in_the_backend_order(self):
        body = _get_rating_body(_read("frontend/src/components/ResearchDashboard.tsx"))
        assert "wq_rating" in body and "backtest_summary" in body, body
        chain = body[body.index("const rating ="):]
        sources = [
            "interpretation?.rating",   # 1. AI 解读 / MCP 写的评级
            "scoring?.grade",           # 2. 引擎综合评分（MCP 只有这条）
            "task.grade",               # 3. 列表摘要里的 grade（task_filters 同一口径）
            "wqFallback",               # 4. WQ 仿真的 wq_rating
        ]
        positions = []
        for token in sources:
            index = chain.find(token)
            assert index >= 0, f"回退链缺 {token}：{chain}"
            positions.append(index)
        assert positions == sorted(positions), f"回退链顺序必须是 {sources}，实际：{chain}"

    def test_get_rating_always_falls_back_to_empty_string(self):
        body = _get_rating_body(_read("frontend/src/components/ResearchDashboard.tsx"))
        assert 'return typeof rating === "string" ? rating : "";' in body, body
        assert 'typeof wqFallback === "string"' in body, "非字符串的 wq_rating 不能被当评级渲染"

    def test_filter_query_still_uses_the_grade_parameter(self):
        # T12 的过滤语义不能动：界面切评级 → 后端 parse_report_filters（含 rating 别名）
        src = _read("frontend/src/components/ResearchDashboard.tsx")
        assert re.search(r'if \(ratingFilter !== "all"\) url \+= `&grade=\$\{ratingFilter\}`;', src), src
        api = _read("frontend/src/api/taskFilters.ts")
        assert "reportFilterQuerySuffix" in api, api

    def test_backend_grade_chain_is_the_same_order(self):
        backend = _read("quantgpt/task_filters.py")
        start = backend.index('"grade": _grade_value(')
        chain = backend[start:start + 300]
        order = [
            chain.index('interpretation.get("rating")'),
            chain.index('scoring.get("grade")'),
            chain.index('backtest_summary.get("wq_rating")'),
        ]
        assert order == sorted(order), chain

    def test_mcp_paths_write_the_rating_field_the_ui_reads(self):
        # 前端读 interpretation.rating / scoring.grade，服务端两条 MCP 路径都必须写它
        mcp = _read("quantgpt/mcp_server.py")
        assert mcp.count('"interpretation": _rating_payload(scoring)') >= 2, (
            "run_batch（逐条任务）与 run_backtest 都要写 interpretation.rating")
        assert re.search(r"payload = \{\"rating\": grade\}", mcp), _rating_payload_source(mcp)
        assert '"rating": scoring["grade"]' in mcp, "score_factor 的既有写法不能被改掉"
        assert '"scoring": scoring' in mcp, "任务 result 必须带 scoring（UI 的第二级回退）"


def _rating_payload_source(mcp: str) -> str:
    match = re.search(r"def _rating_payload\(scoring: dict\) -> dict:.*?\n    return payload", mcp, re.S)
    return match.group(0) if match else "找不到 _rating_payload"
