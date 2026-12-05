"""T13 真实探针：用运行中的服务跑两份真实任务（zh / en），验收完整报告的语言与字体。

默认 skip。运行方式：
    INTEGRATION=1 .venv/Scripts/python.exe -m pytest tests/test_report_lang_real_probe.py -q -s
可选 QUANTGPT_BASE_URL（默认 http://127.0.0.1:8003）。

探针刻意走**真实链路**：真实取数（stockdb 镜像）→ 真实回测 → 真实 QuantStats 渲染 →
真实静态文件下载。它不 mock 任何东西，因此是 T13 的最终验收。
"""

import os
import re
import time

import pytest

try:
    from httpx import Client
except ImportError:  # pragma: no cover
    Client = None

from quantgpt.report import chart_font_signature

pytestmark = [
    pytest.mark.skipif(
        not (os.environ.get("INTEGRATION") == "1" or os.environ.get("XY_INTEGRATION") == "1"),
        reason="真实任务探针：需要运行中的服务与真实行情镜像（INTEGRATION=1 才跑）",
    ),
    pytest.mark.skipif(Client is None, reason="需要 httpx"),
]

BASE = os.environ.get("QUANTGPT_BASE_URL", "http://127.0.0.1:8003").rstrip("/")
EXPRESSION = "rank(-ts_delta(close, 20) / ts_shift(close, 20))"
TASK_TIMEOUT_S = 420.0

ZH_TITLE = "因子分组回测报告"
EN_TITLE = "Factor Top-Group Backtest"
ZH_LABELS = ("关键绩效指标", "累计收益", "最大回撤", "年化波动率", "盈利因子", "最大 10 次回撤")
EN_LABELS = ("Key Performance Metrics", "Cumulative Return", "Max Drawdown",
             "Volatility (ann.)", "Profit Factor", "Worst 10 Drawdowns")
KEEP_ENGLISH = ("Sharpe", "Sortino", "Alpha", "Beta")


def _html_text_only(html: str) -> str:
    """只保留 HTML 文案层（去掉图表 SVG）。

    图表里的英文小标题是 matplotlib 转成矢量字形的图内文本（HTML 中不存在可替换的文本），
    语言开关管的是报告文案：标题、章节、指标表、副标题。字体是否中文另有一道断言
    （chart_font_signature），它才是「图表里的中文有没有变成方块」的证据。
    """
    return re.sub(r"<svg\b.*?</svg>", "", html, flags=re.S)


def _client() -> Client:
    return Client(base_url=BASE, timeout=30.0)


def _run_real_task(lang: str | None) -> dict:
    """提交一个真实的 guest 回测任务（small_scale 池），等到报告 ready，返回 (task, html)。"""
    payload = {
        "prompt": EXPRESSION,
        "start_date": "2024-01-01",
        "end_date": "2024-06-28",
        "n_groups": 5,
        "holding_period": 5,
        "benchmark": "sh000001",
    }
    if lang is not None:
        payload["lang"] = lang

    with _client() as c:
        health = c.get("/api/v1/health")
        assert health.status_code == 200, f"服务不可用: {BASE} {health.status_code}"

        resp = c.post("/api/v1/auto_backtest", json=payload)
        assert resp.status_code == 202, resp.text
        task_id = resp.json()["task_id"]

        deadline = time.time() + TASK_TIMEOUT_S
        task: dict = {}
        while time.time() < deadline:
            got = c.get(f"/api/v1/tasks/{task_id}")
            assert got.status_code == 200, got.text
            task = got.json()
            result = task.get("result") or {}
            if result.get("report_status") == "ready" and result.get("report_url"):
                break
            if task.get("status") in ("failed", "cancelled"):
                pytest.fail(f"真实任务失败: {task.get('status')} {task.get('error')}")
            time.sleep(3.0)
        else:
            pytest.fail(f"真实任务超时（{TASK_TIMEOUT_S}s）: status={task.get('status')} "
                        f"report_status={(task.get('result') or {}).get('report_status')}")

        url = task["result"]["report_url"]
        html_resp = c.get(url)
        assert html_resp.status_code == 200, f"报告下载失败 {url}: {html_resp.status_code}"
        html = html_resp.text

    assert len(html) > 50_000, "报告必须是完整 QuantStats HTML"
    return {"task_id": task_id, "task": task, "html": html, "report_url": url}


class TestRealTaskReports:
    def test_zh_task_report_is_chinese_and_uses_a_cjk_font(self):
        out = _run_real_task("zh")
        html = out["html"]
        text_layer = _html_text_only(html)
        h1 = re.search(r"<h1>(.*?)</h1>", html, re.S).group(1)
        assert ZH_TITLE in h1, h1
        for token in ZH_LABELS:
            assert token in text_layer, f"zh 报告缺少中文文案: {token}"
        for english in ("Key Performance Metrics", "Cumulative Return", "Max Drawdown",
                        "Profit Factor", "Volatility (ann.)"):
            assert english not in text_layer, f"zh 报告文案里仍有英文: {english}"
        for abbr in KEEP_ENGLISH:
            assert abbr in html, f"缩写被翻译了: {abbr}"
        assert "\ufffd" not in html and "□" not in html
        sig = chart_font_signature(html)
        assert not any(k.lower().startswith("lastresort") for k in sig), sig
        assert any(("yahei" in k.lower() or "simhei" in k.lower() or "noto" in k.lower()) for k in sig), sig
        # 任务参数与结果都记录语言，前端与迭代都能沿用
        assert (out["task"].get("params") or {}).get("lang") == "zh"

    def test_en_task_report_is_unchanged_english(self):
        out = _run_real_task("en")
        html = out["html"]
        text_layer = _html_text_only(html)
        h1 = re.search(r"<h1>(.*?)</h1>", html, re.S).group(1)
        assert EN_TITLE in h1 and "(Compounded)" in h1
        for token in EN_LABELS:
            assert token in text_layer, f"en 报告缺英文原文案: {token}"
        for zh_token in ZH_LABELS:
            assert zh_token not in text_layer
        assert (out["task"].get("params") or {}).get("lang") == "en"

    def test_legacy_task_without_lang_defaults_to_zh(self):
        """历史任务口径（不传 lang）必须与显式 zh 一致。"""
        out = _run_real_task(None)
        text_layer = _html_text_only(out["html"])
        assert ZH_TITLE in re.search(r"<h1>(.*?)</h1>", out["html"], re.S).group(1)
        assert "关键绩效指标" in text_layer and "Key Performance Metrics" not in text_layer
        assert (out["task"].get("params") or {}).get("lang") == "zh"

    def test_metrics_are_language_independent(self):
        """同一表达式两次（zh/en）的指标必须一致：本地化不参与计算。"""
        zh = _run_real_task("zh")["task"]["result"]["metrics"]
        en = _run_real_task("en")["task"]["result"]["metrics"]
        assert set(zh) == set(en)
        for key in ("total_return", "cagr", "sharpe", "max_drawdown", "volatility"):
            assert zh[key] == pytest.approx(en[key]), key
