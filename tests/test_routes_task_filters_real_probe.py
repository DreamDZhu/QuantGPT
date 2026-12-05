"""T12 真实探针：对真实库（.env 的 DATABASE_URL，即 PostgreSQL）核对报告过滤真的可用。

默认 skip：`INTEGRATION=1`（或沿用仓库的 `XY_INTEGRATION=1`）才运行。
探针只读（GET），不写任何数据。

它刻意不复用 quantgpt.task_filters 来判定命中，而是**从原始 result JSON 另算一遍**：
服务端过滤结果必须与这条独立口径逐条一致，否则说明真实历史数据里有摘要口径覆盖不到的形状。
"""

import os
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from quantgpt.db import get_db
from quantgpt.task_filters import extract_report_summary

pytestmark = pytest.mark.asyncio

_INTEGRATION = os.environ.get("INTEGRATION") == "1" or os.environ.get("XY_INTEGRATION") == "1"


def _real_database_url() -> str:
    """真实库连接串。

    注意顺序：tests/conftest.py 会把 os.environ 里没有的 DATABASE_URL 填成内存 sqlite，
    所以 os.environ 不能当「真实库」用 —— 优先读仓库的 .env（服务用的就是它）。
    """
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DATABASE_URL=") and not line.startswith("#"):
                value = line.split("=", 1)[1].strip()
                if value:
                    return value
    url = (os.environ.get("DATABASE_URL") or "").strip()
    return url or "sqlite+aiosqlite:///./quantgpt.db"


def _sub(task: dict, key: str) -> dict:
    value = task.get(key)
    return value if isinstance(value, dict) else {}


def _independent_metrics(task: dict) -> dict:
    """与 task_filters 无关的第二套取数口径（直接从原始 result 读）。"""
    result = _sub(task, "result")
    bs = _sub(result, "backtest_summary")
    metrics = _sub(result, "metrics")
    scoring = _sub(result, "scoring")
    interpretation = _sub(result, "interpretation")
    drawdown = metrics.get("max_drawdown")
    return {
        "ls_sharpe": bs.get("long_short_sharpe"),
        "ls_annual": bs.get("long_short_annual"),
        "ic_mean": bs.get("ic_mean") if bs.get("ic_mean") is not None else bs.get("rank_ic_mean"),
        "ic_ir": bs.get("ic_ir"),
        "turnover": bs.get("turnover"),
        "max_drawdown": abs(drawdown) if isinstance(drawdown, (int, float)) else None,
        "score": scoring.get("score"),
        "grade": interpretation.get("rating") or scoring.get("grade"),
    }


def _independent_match(task: dict, min_ls_sharpe: float, min_score: float) -> bool:
    m = _independent_metrics(task)
    for key, limit in (("ls_sharpe", min_ls_sharpe), ("score", min_score)):
        value = m[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return False
        if value < limit:
            return False
    return True


@pytest.mark.skipif(not _INTEGRATION, reason="真实库探针：设 INTEGRATION=1 才运行（只读）")
class TestRealDatabaseReportFilter:
    @pytest_asyncio.fixture
    async def real_client(self):
        from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

        from quantgpt.api_server import app

        engine = create_async_engine(_real_database_url(), echo=False)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def _override_get_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db] = _override_get_db
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://real") as ac:
            yield ac
        app.dependency_overrides.clear()
        await engine.dispose()

    async def _list_all(self, client) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            resp = await client.get("/api/v1/tasks", params={"page": page, "page_size": 100})
            assert resp.status_code == 200, resp.text
            payload = resp.json()
            items.extend(payload["tasks"])
            if len(items) >= payload["total"] or not payload["tasks"]:
                return items
            page += 1

    async def test_real_tasks_expose_real_metrics_not_null_placeholders(self, real_client):
        items = await self._list_all(real_client)
        assert len(items) > 10, f"真实库任务太少（{len(items)}），探针无意义"
        completed = [t for t in items if t["status"] == "completed"]
        assert completed, "真实库没有已完成任务"
        usable = [t for t in completed if t.get("ls_sharpe") is not None and t.get("score") is not None]
        assert len(usable) >= 5, "已完成任务里几乎没有可用指标，摘要口径失效"
        for item in items:
            for key in ("ls_sharpe", "ls_annual", "ic_mean", "ic_ir", "turnover", "max_drawdown", "score"):
                value = item.get(key)
                assert value is None or isinstance(value, float), f"{item['task_id']}.{key} 不是数字也不是 null"
        # 真实数据里不应出现「全 0 冒充缺失」
        all_zero = [
            t for t in completed
            if all(t.get(k) == 0 for k in ("ls_sharpe", "ic_mean", "turnover", "score"))
        ]
        assert len(all_zero) <= 1, f"疑似 0 冒充缺失：{[t['task_id'] for t in all_zero]}"

    async def test_server_side_filter_matches_independent_recomputation(self, real_client):
        items = await self._list_all(real_client)
        sharpe_values = sorted(t["ls_sharpe"] for t in items if t.get("ls_sharpe") is not None)
        assert len(sharpe_values) >= 10
        min_ls_sharpe = sharpe_values[len(sharpe_values) // 2]  # 中位数附近，两侧都有样本
        min_score = 50.0

        resp = await real_client.get(
            "/api/v1/tasks",
            params={"page_size": 100, "min_ls_sharpe": min_ls_sharpe, "min_score": min_score},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        expected_ids = [t["task_id"] for t in items if _independent_match(t, min_ls_sharpe, min_score)]
        assert payload["total"] == len(expected_ids)
        assert len(payload["tasks"]) == min(len(expected_ids), 100)
        # 命中集合与顺序都要与独立复算一致（items 本身按 created_at 倒序）
        assert [t["task_id"] for t in payload["tasks"]] == expected_ids[:100]
        # 服务端返回的每一条都必须真的满足条件（按第二套口径复算）
        for task in payload["tasks"]:
            assert _independent_match(task, min_ls_sharpe, min_score), task["task_id"]
            summary = extract_report_summary(task)
            assert summary["ls_sharpe"] >= min_ls_sharpe
            assert summary["score"] >= min_score
        # 未命中的真实任务确实被排除，且没有一条靠 null 混进来
        filtered_ids = {t["task_id"] for t in payload["tasks"]}
        for task in items:
            if not _independent_match(task, min_ls_sharpe, min_score):
                assert task["task_id"] not in filtered_ids

    async def test_real_probe_rejects_bad_params(self, real_client):
        resp = await real_client.get("/api/v1/tasks", params={"min_ls_sharpe": "abc"})
        assert resp.status_code == 422
        resp = await real_client.get("/api/v1/tasks", params={"max_drawdown": "-0.5"})
        assert resp.status_code == 422
