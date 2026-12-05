"""T13 契约：前端提交回测/组合回测时必须带上当前界面语言。

服务端缺省是 zh，但「界面切到 English 后新任务报告要变英文」这件事只有前端传了
lang 才成立，所以这条前端约定要有测试锁着（静态契约，不发 HTTP）。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


class TestFrontendSendsLang:
    def test_backtest_request_type_has_lang(self):
        src = Path(__file__).resolve().parents[1] / "frontend/src/types/backtest.ts"
        body = src.read_text(encoding="utf-8")
        block = re.search(r"interface BacktestRequest \{(.*?)\n\}", body, re.S).group(1)
        assert re.search(r"lang\?\s*:\s*\"zh\"\s*\|\s*\"en\"", block), block

    def test_submit_path_injects_current_lang(self):
        src = Path(__file__).resolve().parents[1] / "frontend/src/hooks/useBacktest.ts"
        body = src.read_text(encoding="utf-8")
        assert "useLang" in body
        assert re.search(r"\.\.\.req,\s*lang", body), body

    def test_composite_submit_path_injects_current_lang(self):
        api = (Path(__file__).resolve().parents[1] / "frontend/src/api/composite.ts").read_text(encoding="utf-8")
        assert re.search(r"lang\?\s*:\s*\"zh\"\s*\|\s*\"en\"", api), api
        app = (Path(__file__).resolve().parents[1] / "frontend/src/App.tsx").read_text(encoding="utf-8")
        assert re.search(r"useLang\(\)", app), app
        assert re.search(r"\.\.\.payload,\s*lang", app), app
