"""T11 因子库 API 测试（全 mock：HTTP 走 ASGI in-memory，无真实网络/无真实库）。

覆盖：手动新建（含表达式语法校验/非法分类 422）、列表过滤 + 分类统计、
编辑（含分类手动覆盖）、删除（连带报告关联）、报告关联（校验 task 存在、重复 409）、
从任务结果保存因子（成功 / 重复 409）、旧前缀 /api/v1/factor-library 兼容。
"""

import uuid

import pytest
from sqlalchemy import select

from quantgpt.auth import _DEV_USER_ID
from quantgpt.models import SavedFactorReport, Task as TaskModel, User

pytestmark = pytest.mark.asyncio

NEW_BASE = "/api/v1/factors"
LEGACY_BASE = "/api/v1/factor-library"

EXPR_MOMENTUM = "rank(ts_delta(close, 20))"
EXPR_VOLATILITY = "ts_std(close, 20)"
EXPR_VOLUME_PRICE = "rank(amount)"
EXPR_FUNDAMENTAL = "rank(1 / pe)"
EXPR_CUSTOM = "close / ts_mean(close, 20)"


async def _create(client, **payload):
    resp = await client.post(NEW_BASE, json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _seed_one_per_category(client):
    for expr in (EXPR_MOMENTUM, EXPR_VOLATILITY, EXPR_VOLUME_PRICE, EXPR_FUNDAMENTAL, EXPR_CUSTOM):
        await _create(client, expression=expr)


@pytest.fixture
def task_payload():
    return {
        "params": {
            "expression": EXPR_VOLUME_PRICE,
            "universe": "hs300",
            "start_date": "2023-01-01",
            "end_date": "2023-12-31",
        },
        "metrics": {"sharpe": 1.42, "cagr": 0.21, "max_drawdown": -0.11},
        "backtest_summary": {"rank_ic_mean": 0.051, "monotonicity_score": 0.83},
        "interpretation": {"rating": "B"},
        "report_url": "/reports/factor_report_task11abc.html",
    }


class TestManualCreate:
    async def test_create_factor_infers_category(self, client):
        data = await _create(
            client,
            expression=EXPR_MOMENTUM,
            name="20 日动量",
            note="横截面动量",
            tags=["demo"],
        )
        assert data["name"] == "20 日动量"
        assert data["expression"] == EXPR_MOMENTUM
        assert data["category"] == "momentum"
        assert data["auto_category"] == "momentum"
        assert data["category_source"] == "auto"
        assert data["auto_confidence"] >= 0.5
        assert data["tags"] == ["demo"]
        assert data["report_count"] == 0

    async def test_create_factor_honours_manual_category(self, client):
        data = await _create(
            client,
            expression=EXPR_MOMENTUM,
            name="手动归类成反转",
            category="reversal",
        )
        assert data["category"] == "reversal"
        assert data["category_source"] == "manual"
        # 自动推断结果仍然可见，便于 UI 提示「已手动覆盖」
        assert data["auto_category"] == "momentum"

    async def test_create_factor_rejects_unknown_category(self, client):
        resp = await client.post(NEW_BASE, json={"expression": EXPR_MOMENTUM, "category": "momentumx"})
        assert resp.status_code == 422

    @pytest.mark.parametrize("bad_expression", ["", "   ", "rank(", "not_a_factor(close)", "rank(close,,2)"])
    async def test_create_factor_rejects_invalid_expression(self, client, bad_expression):
        resp = await client.post(NEW_BASE, json={"expression": bad_expression})
        assert resp.status_code == 422, resp.text

    async def test_create_factor_rejects_duplicate_expression(self, client):
        await _create(client, expression=EXPR_MOMENTUM)
        resp = await client.post(NEW_BASE, json={"expression": EXPR_MOMENTUM, "name": "again"})
        assert resp.status_code == 409
        assert "已收藏" in resp.json()["detail"]


class TestListAndFilters:
    async def test_list_returns_category_stats(self, client):
        await _seed_one_per_category(client)
        resp = await client.get(NEW_BASE)
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 5
        assert body["categories"] == {
            "custom": 1,
            "fundamental": 1,
            "momentum": 1,
            "reversal": 0,
            "volume_price": 1,
            "volatility": 1,
        }
        assert {f["category"] for f in body["factors"]} == {
            "momentum", "volatility", "volume_price", "fundamental", "custom",
        }

    async def test_filter_by_category(self, client):
        await _seed_one_per_category(client)
        resp = await client.get(f"{NEW_BASE}?category=volatility")
        body = resp.json()
        assert body["total"] == 1
        assert [f["expression"] for f in body["factors"]] == [EXPR_VOLATILITY]
        # 分类统计始终是全局的（左侧栏要显示每类数量）
        assert sum(body["categories"].values()) == 5

    async def test_filter_by_query_matches_name(self, client):
        await _seed_one_per_category(client)
        await _create(client, expression="ts_corr(returns, volume, 20)", name="低波动代理", note="低波动备注")
        body = (await client.get(f"{NEW_BASE}?q=低波动")).json()
        assert body["total"] == 1
        assert body["factors"][0]["name"] == "低波动代理"

    async def test_filter_by_query_matches_note(self, client):
        await _seed_one_per_category(client)
        await _create(client, expression="ts_corr(returns, volume, 20)", name="相关因子", note="低波动备注")
        body = (await client.get(f"{NEW_BASE}?q=低波动备注")).json()
        assert body["total"] == 1
        assert body["factors"][0]["name"] == "相关因子"

    async def test_filter_by_query_matches_expression(self, client):
        await _seed_one_per_category(client)
        body = (await client.get(f"{NEW_BASE}?q=ts_std")).json()
        assert body["total"] == 1
        assert body["factors"][0]["expression"] == EXPR_VOLATILITY

    async def test_query_without_hit_returns_empty(self, client):
        await _seed_one_per_category(client)
        body = (await client.get(f"{NEW_BASE}?q=不存在的东西")).json()
        assert body["total"] == 0
        assert body["factors"] == []
        # 关键词过滤不影响分类统计
        assert sum(body["categories"].values()) == 5

    async def test_filter_by_tag(self, client):
        await _create(client, expression=EXPR_VOLATILITY, name="波动率因子", tags=["低波动", "hs300"])
        await _create(client, expression=EXPR_MOMENTUM, name="动量因子")
        hit = (await client.get(f"{NEW_BASE}?tag=低波动")).json()
        assert hit["total"] == 1
        assert hit["factors"][0]["name"] == "波动率因子"
        miss = (await client.get(f"{NEW_BASE}?tag=不存在")).json()
        assert miss["total"] == 0
        assert miss["factors"] == []

    async def test_category_and_tag_combine(self, client):
        await _create(client, expression=EXPR_VOLATILITY, tags=["低波动"])
        await _create(client, expression=EXPR_MOMENTUM, tags=["低波动"])
        resp = await client.get(f"{NEW_BASE}?category=momentum&tag=低波动")
        body = resp.json()
        assert body["total"] == 1
        assert body["factors"][0]["expression"] == EXPR_MOMENTUM


class TestUpdateAndDelete:
    async def test_patch_name_note_tags(self, client):
        created = await _create(client, expression=EXPR_MOMENTUM, name="原名", tags=["a"])
        resp = await client.patch(
            f"{NEW_BASE}/{created['id']}",
            json={"name": "新名", "note": "备注", "tags": ["b", "c"]},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["name"] == "新名"
        assert body["note"] == "备注"
        assert body["tags"] == ["b", "c"]
        assert body["category"] == "momentum"
        assert body["category_source"] == "auto"

    async def test_patch_category_is_manual_override(self, client):
        created = await _create(client, expression=EXPR_MOMENTUM)
        resp = await client.patch(f"{NEW_BASE}/{created['id']}", json={"category": "custom"})
        assert resp.status_code == 200
        assert resp.json()["category"] == "custom"
        assert resp.json()["category_source"] == "manual"
        assert resp.json()["auto_category"] == "momentum"

    async def test_patch_rejects_unknown_category(self, client):
        created = await _create(client, expression=EXPR_MOMENTUM)
        resp = await client.patch(f"{NEW_BASE}/{created['id']}", json={"category": "价格"})
        assert resp.status_code == 422

    async def test_patch_missing_factor_404(self, client):
        resp = await client.patch(f"{NEW_BASE}/{uuid.uuid4()}", json={"name": "x"})
        assert resp.status_code == 404

    async def test_delete_factor_removes_report_links(self, client, db_session):
        created = await _create(client, expression=EXPR_MOMENTUM)
        await _make_task(db_session, "t11del000001")
        link = await client.post(f"{NEW_BASE}/{created['id']}/reports", json={"task_id": "t11del000001"})
        assert link.status_code == 201

        resp = await client.delete(f"{NEW_BASE}/{created['id']}")
        assert resp.status_code == 204

        listing = (await client.get(NEW_BASE)).json()
        assert listing["total"] == 0
        remaining = await db_session.execute(
            select(SavedFactorReport).where(
                SavedFactorReport.factor_id == uuid.UUID(created["id"])
            )
        )
        assert remaining.scalars().all() == []

    async def test_delete_missing_factor_404(self, client):
        resp = await client.delete(f"{NEW_BASE}/{uuid.uuid4()}")
        assert resp.status_code == 404


class TestReportLinks:
    async def test_link_report_to_factor(self, client, db_session):
        created = await _create(client, expression=EXPR_VOLATILITY, name="低波动")
        await _make_task(db_session, "t11link00001")
        resp = await client.post(
            f"{NEW_BASE}/{created['id']}/reports",
            json={"task_id": "t11link00001"},
        )
        assert resp.status_code == 201, resp.text
        link = resp.json()
        assert link["task_id"] == "t11link00001"
        assert link["report_url"] == "/reports/factor_report_t11link00001.html"

        listed = await client.get(f"{NEW_BASE}/{created['id']}/reports")
        assert listed.status_code == 200
        assert listed.json()["reports"][0]["task_id"] == "t11link00001"

        detail = (await client.get(NEW_BASE)).json()["factors"][0]
        assert detail["report_count"] == 1

    async def test_link_report_twice_is_rejected(self, client, db_session):
        created = await _create(client, expression=EXPR_VOLATILITY)
        await _make_task(db_session, "t11dup000001")
        first = await client.post(f"{NEW_BASE}/{created['id']}/reports", json={"task_id": "t11dup000001"})
        assert first.status_code == 201
        second = await client.post(f"{NEW_BASE}/{created['id']}/reports", json={"task_id": "t11dup000001"})
        assert second.status_code == 409
        assert "已关联" in second.json()["detail"]

    async def test_link_report_requires_existing_task(self, client):
        created = await _create(client, expression=EXPR_VOLATILITY)
        resp = await client.post(f"{NEW_BASE}/{created['id']}/reports", json={"task_id": "nosuchtask"})
        assert resp.status_code == 404
        assert "Task not found" in resp.json()["detail"]

    async def test_link_report_to_missing_factor_404(self, client, db_session):
        await _make_task(db_session, "t11nofactor")
        resp = await client.post(f"{NEW_BASE}/{uuid.uuid4()}/reports", json={"task_id": "t11nofactor"})
        assert resp.status_code == 404

    async def test_reports_of_missing_factor_404(self, client):
        resp = await client.get(f"{NEW_BASE}/{uuid.uuid4()}/reports")
        assert resp.status_code == 404


class TestSaveFactorFromTask:
    async def test_save_from_task_creates_factor_and_report_link(self, client, db_session):
        await _make_task(db_session, "t11save00001")
        resp = await client.post("/api/v1/tasks/t11save00001/save_factor")
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["created"] is True
        factor = body["factor"]
        assert factor["expression"] == EXPR_VOLUME_PRICE
        assert factor["task_id"] == "t11save00001"
        assert factor["category"] == "volume_price"
        assert factor["report_count"] == 1
        assert factor["metrics"]["sharpe"] == 1.42
        assert factor["backtest_summary"]["rank_ic_mean"] == 0.051
        # 评级快照：卡片要能显示保存当时的评级
        assert factor["rating"] == "B"
        assert factor["report_url"] == "/reports/factor_report_t11save00001.html"

    async def test_save_from_task_twice_is_409(self, client, db_session):
        await _make_task(db_session, "t11twice0001")
        first = await client.post("/api/v1/tasks/t11twice0001/save_factor")
        assert first.status_code == 201
        second = await client.post("/api/v1/tasks/t11twice0001/save_factor")
        assert second.status_code == 409
        assert "已收藏" in second.json()["detail"]
        # 409 不得留下第二条因子或第二条报告关联
        assert (await client.get(NEW_BASE)).json()["total"] == 1

    async def test_save_from_missing_task_404(self, client):
        resp = await client.post("/api/v1/tasks/nosuchtask/save_factor")
        assert resp.status_code == 404

    async def test_save_from_task_without_expression_422(self, client, db_session):
        await _make_task(db_session, "t11noexpr001", expression=None, result={"params": {}})
        resp = await client.post("/api/v1/tasks/t11noexpr001/save_factor")
        assert resp.status_code == 422, resp.text

    async def test_save_from_task_accepts_optional_name_and_tags(self, client, db_session):
        await _make_task(db_session, "t11named0001")
        resp = await client.post(
            "/api/v1/tasks/t11named0001/save_factor",
            json={"name": "成交额排行", "note": "来自研究总览", "tags": ["量价"], "category": "momentum"},
        )
        assert resp.status_code == 201, resp.text
        factor = resp.json()["factor"]
        assert factor["name"] == "成交额排行"
        assert factor["note"] == "来自研究总览"
        assert factor["tags"] == ["量价"]
        assert factor["category"] == "momentum"
        assert factor["category_source"] == "manual"


class TestLegacyPrefixStillWorks:
    async def test_legacy_save_and_list(self, client):
        resp = await client.post(LEGACY_BASE, json={"expression": EXPR_MOMENTUM, "name": "旧入口"})
        assert resp.status_code == 201, resp.text
        created = resp.json()
        assert created["category"] == "momentum"
        listed = await client.get(LEGACY_BASE)
        assert listed.status_code == 200
        assert [f["expression"] for f in listed.json()["factors"]] == [EXPR_MOMENTUM]


async def _make_task(
    db_session,
    task_id: str,
    expression: str | None = EXPR_VOLUME_PRICE,
    result=None,
):
    """把一条已完成任务写进测试库（研究总览的保存因子按钮读的就是这张表）。"""
    payload = {
        "params": {"expression": expression, "universe": "hs300"},
        "metrics": {"sharpe": 1.42, "cagr": 0.21, "max_drawdown": -0.11},
        "backtest_summary": {"rank_ic_mean": 0.051, "monotonicity_score": 0.83},
        "interpretation": {"rating": "B"},
        "report_url": f"/reports/factor_report_{task_id}.html",
    }
    task = TaskModel(
        id=task_id,
        user_id=_DEV_USER_ID,
        status="completed",
        task_type="backtest",
        expression=expression,
        params=payload["params"],
        result=result if result is not None else payload,
    )
    user = User(id=_DEV_USER_ID, email="dev@localhost", is_active=True)
    existing = await db_session.get(User, _DEV_USER_ID)
    if existing is None:
        db_session.add(user)
    db_session.add(task)
    await db_session.commit()

async def test_factor_search_matches_partial_tag_and_restores_full_list(client):
    factor = await _create(client, expression=EXPR_MOMENTUM, tags=["MomentumSet"])
    await _create(client, expression=EXPR_VOLATILITY)
    result = (await client.get(NEW_BASE, params={"q": "entumS"})).json()
    assert [item["id"] for item in result["factors"]] == [factor["id"]]
    assert (await client.get(NEW_BASE, params={"q": ""})).json()["total"] == 2


async def test_facets_group_by_all_linked_report_universes_not_factor_name(client, db_session):
    factor = await _create(client, expression=EXPR_MOMENTUM, name="All samples")
    no_report = await _create(client, expression=EXPR_VOLATILITY, name="沪深300")
    for task_id, universe in (("scope-a", "hs300"), ("scope-b", "csi500")):
        db_session.add(TaskModel(id=task_id, user_id=_DEV_USER_ID, status="completed",
                                 expression=EXPR_MOMENTUM, params={"universe": universe},
                                 result={"report_url": f"/reports/{task_id}.html"}))
        await db_session.commit()
        response = await client.post(f"{NEW_BASE}/{factor['id']}/reports", json={"task_id": task_id})
        assert response.status_code == 201, response.text
    for universe, expected in (("hs300", factor), ("zz500", factor), ("unclassified", no_report)):
        payload = (await client.get(NEW_BASE, params={"universe": universe})).json()
        assert [item["id"] for item in payload["factors"]] == [expected["id"]]
        assert payload["factors"][0]["universes"] == (["hs300", "zz500"] if expected == factor else [])
