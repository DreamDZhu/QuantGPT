"""T12 报告过滤：GET /api/v1/tasks 的报告摘要字段与服务端过滤（HTTP 全 mock，in-memory sqlite）。

覆盖：字段存在性、null 语义（不 0 冒充）、每个过滤条件、组合 AND、
缺失指标在被启用条件面前被排除、非法参数 422、与分页/排序兼容。
"""

import time
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from quantgpt.auth import _DEV_USER_ID
from quantgpt.task_store import tasks, tasks_lock

pytestmark = pytest.mark.asyncio

SUMMARY_KEYS = {
    "ls_sharpe", "ls_annual", "ic_mean", "ic_ir", "turnover",
    "max_drawdown", "score", "grade", "status", "created_at", "expression",
}

T_HI = "t12h00000001"
T_MID = "t12m00000001"
T_LOW = "t12l00000001"
T_NULL = "t12n00000001"
T_FAIL = "t12f00000001"
BASE_TIME = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


def _result(ls_sharpe, ls_annual, ic_mean, ic_ir, turnover, max_drawdown, score, grade) -> dict:
    return {
        "backtest_summary": {
            "long_short_sharpe": ls_sharpe,
            "long_short_annual": ls_annual,
            "ic_mean": ic_mean,
            "ic_ir": ic_ir,
            "turnover": turnover,
        },
        "metrics": {"max_drawdown": max_drawdown},
        "scoring": {"score": score, "grade": grade},
        "interpretation": {"rating": grade},
    }


def _seed_task(task_id: str, order: int, status: str = "completed", result: dict | None = None,
               expression: str | None = None):
    from quantgpt.models import Task as TaskModel
    return TaskModel(
        id=task_id,
        user_id=_DEV_USER_ID,
        status=status,
        task_type="backtest",
        expression=expression,
        result=result,
        created_at=BASE_TIME + timedelta(minutes=order),
        updated_at=BASE_TIME + timedelta(minutes=order, seconds=30),
    )


@pytest_asyncio.fixture
async def seeded_db(db_session):
    """5 条历史任务：高/中/低质量各一条（数值已知）、一条无指标、一条失败。"""
    db_session.add(_seed_task(T_HI, 4, expression="rank(hi)", result=_result(
        2.5, 0.30, 0.08, 1.4, 0.20, -0.12, 88.0, "A")))
    db_session.add(_seed_task(T_MID, 3, expression="rank(mid)", result=_result(
        1.0, 0.12, 0.03, 0.6, 0.60, -0.35, 55.0, "C")))
    db_session.add(_seed_task(T_LOW, 2, expression="rank(low)", result=_result(
        -0.4, -0.05, -0.02, -0.3, 1.50, -0.60, 20.0, "D")))
    db_session.add(_seed_task(T_NULL, 1, expression="rank(null)", result=None))
    db_session.add(_seed_task(T_FAIL, 0, status="failed", result=None, expression="rank(fail)"))
    await db_session.commit()


async def _list(client, **params):
    resp = await client.get("/api/v1/tasks", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _ids(payload) -> set[str]:
    return {t["task_id"] for t in payload["tasks"]}


class TestReportSummaryInList:
    async def test_every_task_carries_report_summary_fields(self, client, seeded_db):
        payload = await _list(client)
        assert _ids(payload) == {T_HI, T_MID, T_LOW, T_NULL, T_FAIL}
        for item in payload["tasks"]:
            missing = SUMMARY_KEYS - set(item.keys())
            assert not missing, f"缺少摘要字段 {missing}"

    async def test_summary_values_match_stored_metrics(self, client, seeded_db):
        payload = await _list(client)
        by_id = {t["task_id"]: t for t in payload["tasks"]}
        hi = by_id[T_HI]
        assert hi["ls_sharpe"] == 2.5
        assert hi["ls_annual"] == 0.30
        assert hi["ic_mean"] == 0.08
        assert hi["ic_ir"] == 1.4
        assert hi["turnover"] == 0.20
        # 存储里 quantstats 是负数，列表按幅度（正数）暴露
        assert hi["max_drawdown"] == pytest.approx(0.12)
        assert hi["score"] == 88.0
        assert hi["grade"] == "A"
        assert hi["status"] == "completed"
        assert hi["expression"] == "rank(hi)"
        assert hi["created_at"].startswith("2026-12-05T10:04")
        assert by_id[T_MID]["grade"] == "C"
        assert by_id[T_LOW]["max_drawdown"] == pytest.approx(0.60)

    async def test_missing_metrics_are_null_not_zero(self, client, seeded_db):
        payload = await _list(client)
        by_id = {t["task_id"]: t for t in payload["tasks"]}
        for task_id in (T_NULL, T_FAIL):
            item = by_id[task_id]
            for key in ("ls_sharpe", "ls_annual", "ic_mean", "ic_ir", "turnover",
                        "max_drawdown", "score", "grade"):
                assert item[key] is None, f"{task_id}.{key} 必须是 null，不能用 0 冒充"
        assert by_id[T_NULL]["status"] == "completed"
        assert by_id[T_FAIL]["status"] == "failed"

    async def test_memory_tasks_also_expose_summary(self, client, seeded_db):
        with tasks_lock:
            tasks["t12mem000001"] = {
                "task_id": "t12mem000001",
                "user_id": str(_DEV_USER_ID),
                "status": "completed",
                "task_type": "backtest",
                "expression": "rank(mem)",
                "created_at": time.time(),
                "result": _result(1.8, 0.20, 0.06, 1.1, 0.30, -0.25, 77.0, "B"),
            }
        payload = await _list(client)
        item = next(t for t in payload["tasks"] if t["task_id"] == "t12mem000001")
        assert item["ls_sharpe"] == 1.8
        assert item["grade"] == "B"
        assert item["score"] == 77.0
        assert item["max_drawdown"] == pytest.approx(0.25)
        assert isinstance(item["created_at"], str) and item["created_at"].endswith("+00:00")

    async def test_result_payload_is_untouched(self, client, seeded_db):
        payload = await _list(client)
        hi = next(t for t in payload["tasks"] if t["task_id"] == T_HI)
        assert hi["result"]["scoring"]["grade"] == "A"
        assert "ls_sharpe" not in hi["result"]


class TestServerSideFilters:
    @pytest.mark.parametrize("params,expected", [
        ({"min_ls_sharpe": "1.0"}, {T_HI, T_MID}),
        ({"max_ls_sharpe": "1.0"}, {T_MID, T_LOW}),
        ({"min_ls_annual": "0.2"}, {T_HI}),
        ({"max_ls_annual": "0.2"}, {T_MID, T_LOW}),
        ({"min_ic": "0.05"}, {T_HI}),
        ({"max_ic": "0.05"}, {T_MID, T_LOW}),
        ({"min_ic_ir": "1.0"}, {T_HI}),
        ({"max_ic_ir": "1.0"}, {T_MID, T_LOW}),
        ({"max_turnover": "0.5"}, {T_HI}),
        ({"max_turnover": "0.7"}, {T_HI, T_MID}),
        ({"max_drawdown": "0.4"}, {T_HI, T_MID}),
        ({"min_score": "50"}, {T_HI, T_MID}),
        ({"grade": "A"}, {T_HI}),
        ({"grade": "d"}, {T_LOW}),
        ({"status": "failed"}, {T_FAIL}),
        ({"status": "completed"}, {T_HI, T_MID, T_LOW, T_NULL}),
    ])
    async def test_single_condition(self, client, seeded_db, params, expected):
        payload = await _list(client, **params)
        assert _ids(payload) == expected
        assert payload["total"] == len(expected)

    @pytest.mark.parametrize("params,expected", [
        ({"min_ls_sharpe": "1.0", "max_ls_sharpe": "1.5", "min_score": "40", "max_turnover": "0.7"}, {T_MID}),
        ({"min_ic": "-1", "max_ic": "0", "max_drawdown": "0.65"}, {T_LOW}),
        ({"min_ls_annual": "0.1", "max_ls_annual": "0.2", "min_ic_ir": "0.5", "max_ic_ir": "1.0", "grade": "C"}, {T_MID}),
        ({"min_ls_sharpe": "-1", "max_turnover": "2.0", "max_drawdown": "0.7", "min_score": "10"}, {T_HI, T_MID, T_LOW}),
    ])
    async def test_combined_and(self, client, seeded_db, params, expected):
        payload = await _list(client, **params)
        assert _ids(payload) == expected
        assert payload["total"] == len(expected)

    @pytest.mark.parametrize("params", [
        {"min_ls_sharpe": "99"},
        {"max_ls_sharpe": "-99"},
        {"min_score": "99"},
        {"max_turnover": "0.001"},
        {"max_drawdown": "0.001"},
        {"grade": "B"},
    ])
    async def test_missing_metric_tasks_are_excluded(self, client, seeded_db, params):
        payload = await _list(client, **params)
        assert T_NULL not in _ids(payload)
        assert T_FAIL not in _ids(payload)

    async def test_impossible_combination_returns_empty(self, client, seeded_db):
        payload = await _list(client, min_score="90", grade="D")
        assert payload["tasks"] == []
        assert payload["total"] == 0

    async def test_filters_and_pagination_are_compatible(self, client, seeded_db):
        unfiltered = await _list(client, page=1, page_size=2)
        assert unfiltered["total"] == 5
        assert len(unfiltered["tasks"]) == 2
        assert unfiltered["tasks"][0]["task_id"] == T_HI

        filtered = await _list(client, min_ls_sharpe="-1", page=1, page_size=2)
        assert filtered["total"] == 3
        assert len(filtered["tasks"]) == 2
        page2 = await _list(client, min_ls_sharpe="-1", page=2, page_size=2)
        assert page2["total"] == 3
        assert _ids(page2) == {T_LOW}
        assert _ids(filtered) | _ids(page2) == {T_HI, T_MID, T_LOW}

    async def test_created_at_order_is_preserved(self, client, seeded_db):
        payload = await _list(client, page_size=100)
        stamps = [t["created_at"] for t in payload["tasks"]]
        assert stamps == sorted(stamps, reverse=True)

    async def test_legacy_rating_param_still_filters(self, client, seeded_db):
        payload = await _list(client, rating="A")
        assert _ids(payload) == {T_HI}

    async def test_status_filter_still_works_with_report_filter(self, client, seeded_db):
        payload = await _list(client, status="completed", min_score="80")
        assert _ids(payload) == {T_HI}


class TestInvalidFilterParams422:
    @pytest.mark.parametrize("params", [
        {"min_ls_sharpe": "abc"},
        {"min_ls_annual": "not-a-number"},
        {"max_ic_ir": "1,5"},
        {"min_score": ""},
        {"min_score": "nan"},
        {"min_ls_sharpe": "2.0", "max_ls_sharpe": "1.0"},
        {"min_ic": "0.1", "max_ic": "0.0"},
        {"min_ic_ir": "1", "max_ic_ir": "-1"},
        {"min_ls_annual": "0.5", "max_ls_annual": "0.1"},
        {"max_turnover": "-0.1"},
        {"max_drawdown": "-1"},
        {"grade": "E"},
        {"grade": "AB"},
    ])
    async def test_invalid_params_return_422(self, client, seeded_db, params):
        if params.get("min_score") == "":
            # 空串在 FastAPI 里会直接按数字解析失败，同样必须 422
            pass
        resp = await client.get("/api/v1/tasks", params=params)
        assert resp.status_code == 422, resp.text
        assert "detail" in resp.json()

    async def test_valid_params_are_not_rejected(self, client, seeded_db):
        resp = await client.get("/api/v1/tasks", params={
            "min_ls_sharpe": "0.5",
            "max_ls_sharpe": "3.0",
            "min_ls_annual": "-1",
            "max_ls_annual": "0.5",
            "min_ic": "-1",
            "max_ic": "1",
            "min_ic_ir": "-2",
            "max_ic_ir": "2",
            "max_turnover": "2",
            "max_drawdown": "1",
            "min_score": "10",
            "grade": "A",
            "status": "completed",
        })
        assert resp.status_code == 200, resp.text
        assert _ids(resp.json()) == {T_HI}

async def test_global_ascending_sort_places_missing_last_before_pagination(client, seeded_db):
    first = await _list(client, sort_by="ls_sharpe", sort_dir="asc", page=1, page_size=2)
    second = await _list(client, sort_by="ls_sharpe", sort_dir="asc", page=2, page_size=2)
    assert [t["task_id"] for t in first["tasks"]] == [T_LOW, T_MID]
    assert [t["task_id"] for t in second["tasks"]] == [T_HI, T_FAIL]


async def test_invalid_sort_column_is_rejected(client, seeded_db):
    assert (await client.get("/api/v1/tasks", params={"sort_by": "unknown"})).status_code == 422
