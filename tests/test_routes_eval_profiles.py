"""T22(P2) 评价口径档案 API（计划 v2 §6）：CRUD / 403 / 404 / 409 / 422、activate 互斥、
preview 只重算评分（不取数、不写回）、active 口径参与新任务冻结。

全 mock：HTTP 走 ASGI in-memory（conftest 的 client + 共享的 memory sqlite），不碰真实库、不跑回测。
"""
from __future__ import annotations

import copy
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select

import quantgpt.routes.backtest_tasks as bt
from quantgpt.auth import _DEV_USER_ID
from quantgpt.eval_profile import DEFAULT_PROFILE, PROFILE_FINGERPRINT
from quantgpt.eval_profile import EvalProfile, frozen_snapshot, safe_profile_version
from quantgpt.iteration import compute_factor_score
from quantgpt.models import EvalProfile as EvalProfileRecord  # T22 新表（models.py）
from quantgpt.models import Task as TaskModel, User
from quantgpt.task_store import tasks as memory_tasks

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/eval-profiles"

CUSTOM_WEIGHTS = {"ic_mean": 0.40, "ic_ir": 0.20, "stability": 0.10,
                  "anti_overfit": 0.20, "group_backtest": 0.10}
CUSTOM_BANDS = {"A": 70.0, "B": 50.0, "C": 30.0}


def _payload(**sections: dict) -> dict:
    """默认口径 + 指定小节覆盖（其它字段保持默认，便于只改一处）。"""
    payload = DEFAULT_PROFILE.payload()
    for key, overrides in sections.items():
        target = payload[key]
        if isinstance(overrides, dict):
            for sub_key, value in overrides.items():
                if isinstance(target.get(sub_key), dict) and isinstance(value, dict):
                    target[sub_key].update(value)
                else:
                    target[sub_key] = value
        else:
            payload[key] = overrides
    return payload


def _custom_payload() -> dict:
    return _payload(scoring={"weights": CUSTOM_WEIGHTS, "grade_bands": CUSTOM_BANDS})


def _custom_profile() -> EvalProfile:
    return EvalProfile.from_payload(_custom_payload())


CUSTOM_FP = _custom_profile().fingerprint()

# 一份自洽的“已完成的旧任务结果”：默认口径下 79.2/B，自定义口径下 83.6/A
BACKTEST_SUMMARY = {
    "long_short_sharpe": 1.2,
    "monotonicity_score": 0.9,
    "spread": 0.03,
    "ic_mean": 0.06,
    "rank_ic_mean": 0.06,
    "ic_ir": 0.6,
    "ic_win_rate": 0.62,
    "turnover": 0.2,
}
REPORT_METRICS = {"cagr": 0.15, "sharpe": 1.1, "max_drawdown": -0.12}
AO_SCORE = 80.0

OLD_SCORING = compute_factor_score(
    backtest_summary=BACKTEST_SUMMARY, report_metrics=REPORT_METRICS,
    anti_overfit_score=AO_SCORE, profile=DEFAULT_PROFILE)
NEW_SCORING = compute_factor_score(
    backtest_summary=BACKTEST_SUMMARY, report_metrics=REPORT_METRICS,
    anti_overfit_score=AO_SCORE, profile=_custom_profile())


def _task_result(with_snapshot: bool = True, with_scoring: bool = True) -> dict:
    scoring = copy.deepcopy(OLD_SCORING)
    if not with_snapshot:
        # T21 之前的真实形状：scoring 里根本没有 profile_version
        scoring.pop("profile_version", None)
    result = {
        "report_url": None,
        "report_status": "ready",
        "metrics": copy.deepcopy(REPORT_METRICS),
        "backtest_summary": copy.deepcopy(BACKTEST_SUMMARY),
        "anti_overfit": {"score": AO_SCORE},
        "scoring": scoring if with_scoring else None,
        "interpretation": {"rating": OLD_SCORING["grade"]},
    }
    return result


def _task_params(snapshot_profile: EvalProfile | None) -> dict:
    params = {
        "prompt": "rank(ts_delta(close, 20))",
        "universe": "hs300",
        "start_date": "2024-01-01",
        "end_date": "2024-03-31",
        "benchmark": "hs300",
    }
    if snapshot_profile is not None:
        params["eval_profile"] = frozen_snapshot(snapshot_profile)
    return params


async def _ensure_dev_user(db_session) -> None:
    existing = (await db_session.execute(select(User).where(User.id == _DEV_USER_ID))).scalar_one_or_none()
    if existing is None:
        db_session.add(User(id=_DEV_USER_ID, email="dev@localhost", nickname="Local User"))
        await db_session.commit()


async def _seed_task(db_session, *, params: dict, result: dict | None,
                     task_id: str | None = None, status: str = "completed") -> str:
    """在共享测试库里放一条任务（preview / 删除引用检测的对象）。"""
    await _ensure_dev_user(db_session)
    task_id = task_id or uuid.uuid4().hex[:12]
    db_session.add(TaskModel(id=task_id, user_id=_DEV_USER_ID, status=status,
                            task_type="backtest", params=params, result=result))
    await db_session.commit()
    return task_id


async def _create(client, name="严格口径 A", payload: dict | None = None) -> dict:
    # 注意 payload is None 才算“用默认夹具”：{} 是合法的“完全默认”口径，不能被 or 吃掉
    body = {"name": name, "payload": _custom_payload() if payload is None else payload}
    resp = await client.post(BASE, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest_asyncio.fixture(autouse=True)
async def _clean_memory_tasks():
    memory_tasks.clear()
    yield
    memory_tasks.clear()


@pytest.fixture()
def fetch_calls(monkeypatch):
    """取数函数调用计数器：preview 一次都不许碰（计划决策 2：不重跑回测、不算回撤）。

    返回的 dict 只在真的被调用时才出现键 ⇒ 断言 `fetch_calls == {}` 就是「零取数」。
    """
    import quantgpt.benchmark_service as benchmark_service
    import quantgpt.fundamental_data as fundamental_data
    import quantgpt.market_data as market_data
    import quantgpt.universe_service as universe_service

    calls: dict[str, int] = {}

    def _wrap(module, name: str) -> None:
        original = getattr(module, name)

        def _counter(*args, **kwargs):
            key = f"{module.__name__}.{name}"
            calls[key] = calls.get(key, 0) + 1
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, _counter)

    for module, name in ((market_data, "get_universe"),
                         (market_data, "fetch_benchmark_returns"),
                         (market_data, "MarketDataFetcher"),
                         (universe_service, "members"),
                         (benchmark_service, "get_benchmark"),
                         (fundamental_data, "enrich_market_data")):
        _wrap(module, name)
    return calls


class TestListAndCreate:
    async def test_empty_list_reports_zero_and_builtin_fingerprint(self, client):
        resp = await client.get(BASE)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["profiles"] == []
        assert data["total"] == 0
        assert data["active_id"] is None
        assert data["builtin_default_fingerprint"] == PROFILE_FINGERPRINT

    async def test_create_returns_record_with_own_fingerprint(self, client):
        record = await _create(client)
        assert record["id"]
        assert record["name"] == "严格口径 A"
        assert record["fingerprint"] == CUSTOM_FP != PROFILE_FINGERPRINT
        assert record["is_default"] is False
        assert record["is_builtin_default"] is False
        # payload 归一化后逐值等于口径对象（前端契约就是这个形状）
        assert record["payload"] == _custom_profile().payload()
        assert record["created_at"] and record["updated_at"]

        listing = (await client.get(BASE)).json()
        assert listing["total"] == 1
        assert listing["profiles"][0]["id"] == record["id"]

    async def test_partial_payload_fills_missing_fields_with_defaults(self, client):
        record = await _create(client, name="只改评级边界", payload=_payload(scoring={"grade_bands": CUSTOM_BANDS}))
        expected = EvalProfile.from_payload(_payload(scoring={"grade_bands": CUSTOM_BANDS}))
        assert record["fingerprint"] == expected.fingerprint() != PROFILE_FINGERPRINT
        assert record["payload"]["scoring"]["weights"] == DEFAULT_PROFILE.payload()["scoring"]["weights"]
        # 空 payload ⇒ 归一化成内置默认口径（同一个指纹）
        same = await _create(client, name="等于默认口径", payload={})
        assert same["fingerprint"] == PROFILE_FINGERPRINT
        assert same["is_builtin_default"] is True

    async def test_weights_not_summing_to_one_rejected_422_bilingual(self, client):
        bad = _payload(scoring={"weights": {"ic_mean": 0.5}})  # 和 > 1
        resp = await client.post(BASE, json={"name": "坏口径", "payload": bad})
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "权重之和必须为 1.0" in detail
        assert "weights must sum to 1.0" in detail

    async def test_grade_bands_not_descending_rejected_422(self, client):
        bad = _payload(scoring={"grade_bands": {"A": 50.0, "B": 60.0}})
        resp = await client.post(BASE, json={"name": "坏边界", "payload": bad})
        assert resp.status_code == 422, resp.text
        assert "严格递减" in resp.json()["detail"]

    async def test_unknown_payload_section_rejected_422(self, client):
        # 口径校验在 eval_profile.from_payload 里：小节级未知字段被拒（叶子键按 T21 语义忽略）
        bad = _payload()
        bad["scoring"]["made_up"] = {"x": 1}
        resp = await client.post(BASE, json={"name": "未知字段", "payload": bad})
        assert resp.status_code == 422, resp.text
        assert "made_up" in resp.json()["detail"]

    async def test_missing_or_blank_name_rejected_422(self, client):
        resp = await client.post(BASE, json={"payload": _custom_payload()})
        assert resp.status_code == 422
        resp = await client.post(BASE, json={"name": "   ", "payload": _custom_payload()})
        assert resp.status_code == 422

    async def test_missing_payload_rejected_422(self, client):
        resp = await client.post(BASE, json={"name": "没有口径"})
        assert resp.status_code == 422


class TestReadUpdateDelete:
    async def test_get_detail_and_404_for_unknown_id(self, client):
        record = await _create(client)
        resp = await client.get(f"{BASE}/{record['id']}")
        assert resp.status_code == 200, resp.text
        assert resp.json()["fingerprint"] == CUSTOM_FP
        resp = await client.get(f"{BASE}/{uuid.uuid4()}")
        assert resp.status_code == 404
        resp = await client.get(f"{BASE}/not-a-uuid")
        assert resp.status_code == 404

    async def test_foreign_users_profile_is_403_not_readable(self, client, db_session):
        await _ensure_dev_user(db_session)
        other = User(id=uuid.uuid4(), email="other@example.com")
        db_session.add(other)
        await db_session.commit()
        db_session.add(EvalProfileRecord(
            id=uuid.uuid4(), user_id=other.id, name="别人的口径",
            payload=_custom_payload(), fingerprint=CUSTOM_FP, is_default=False))
        await db_session.commit()
        rows = (await db_session.execute(select(EvalProfileRecord))).scalars().all()
        foreign = [r for r in rows if r.user_id == other.id][0]

        listing = (await client.get(BASE)).json()
        assert listing["total"] == 0  # 列表只含当前用户
        assert (await client.get(f"{BASE}/{foreign.id}")).status_code == 403
        assert (await client.delete(f"{BASE}/{foreign.id}")).status_code == 403

    async def test_update_changes_fingerprint_keeps_row_id(self, client):
        record = await _create(client)
        payload = _payload(scoring={"weights": {**CUSTOM_WEIGHTS, "ic_mean": 0.30, "stability": 0.20}})
        expected_fp = EvalProfile.from_payload(payload).fingerprint()
        assert expected_fp != CUSTOM_FP
        resp = await client.put(f"{BASE}/{record['id']}", json={"name": "改过的口径", "payload": payload})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["id"] == record["id"]
        assert data["name"] == "改过的口径"
        assert data["fingerprint"] == expected_fp
        listing = (await client.get(BASE)).json()
        assert listing["total"] == 1  # 改口径不新增行

    async def test_update_of_default_profile_is_allowed(self, client):
        record = await _create(client)
        await client.post(f"{BASE}/{record['id']}/activate")
        payload = _payload(scoring={"grade_bands": {"A": 75.0, "B": 45.0, "C": 25.0}})
        resp = await client.put(f"{BASE}/{record['id']}", json={"payload": payload})
        assert resp.status_code == 200, resp.text
        assert resp.json()["is_default"] is True
        assert (await client.get(f"{BASE}/{record['id']}")).json()["fingerprint"] == \
            EvalProfile.from_payload(payload).fingerprint()

    async def test_update_invalid_payload_422_and_404_for_unknown_id(self, client):
        record = await _create(client)
        bad = _payload(scoring={"weights": {"ic_mean": 0.9}})
        resp = await client.put(f"{BASE}/{record['id']}", json={"payload": bad})
        assert resp.status_code == 422, resp.text
        resp = await client.put(f"{BASE}/{uuid.uuid4()}", json={"payload": _custom_payload()})
        assert resp.status_code == 404
        resp = await client.put(f"{BASE}/{record['id']}", json={})
        assert resp.status_code == 422  # 什么都不改

    async def test_delete_removes_row(self, client):
        record = await _create(client)
        resp = await client.delete(f"{BASE}/{record['id']}")
        assert resp.status_code == 204
        assert (await client.get(BASE)).json()["total"] == 0
        assert (await client.delete(f"{BASE}/{record['id']}")).status_code == 404

    async def test_delete_default_profile_rejected_409(self, client):
        record = await _create(client)
        await client.post(f"{BASE}/{record['id']}/activate")
        resp = await client.delete(f"{BASE}/{record['id']}")
        assert resp.status_code == 409, resp.text
        assert "默认" in resp.json()["detail"] or "default" in resp.json()["detail"]
        assert (await client.get(BASE)).json()["total"] == 1

    async def test_delete_profile_referenced_by_task_rejected_409(self, client, db_session):
        record = await _create(client)
        await _seed_task(db_session, params=_task_params(_custom_profile()),
                         result=_task_result())
        resp = await client.delete(f"{BASE}/{record['id']}")
        assert resp.status_code == 409, resp.text
        assert "引用" in resp.json()["detail"] or "referenced" in resp.json()["detail"]

        # 引用消失后可以删；引用的是别的指纹不影响
        await db_session.execute(TaskModel.__table__.delete())
        await db_session.commit()
        assert (await client.delete(f"{BASE}/{record['id']}")).status_code == 204

    async def test_builtin_default_fingerprint_is_always_deletable(self, client, db_session):
        """任务里冻结的是内置默认口径：不能因此把用户自定义档案卡住。"""
        record = await _create(client)
        await _seed_task(db_session, params=_task_params(DEFAULT_PROFILE), result=_task_result())
        assert (await client.delete(f"{BASE}/{record['id']}")).status_code == 204


class TestActivate:
    async def test_activate_is_mutually_exclusive(self, client):
        a = await _create(client, name="口径 A")
        b = await _create(client, name="口径 B")
        resp = await client.post(f"{BASE}/{a['id']}/activate")
        assert resp.status_code == 200, resp.text
        data = (await client.get(BASE)).json()
        assert data["active_id"] == a["id"]
        assert data["active_fingerprint"] == a["fingerprint"]
        assert [p["id"] for p in data["profiles"] if p["is_default"]] == [a["id"]]

        resp = await client.post(f"{BASE}/{b['id']}/activate")
        assert resp.status_code == 200, resp.text
        data = (await client.get(BASE)).json()
        assert data["active_id"] == b["id"]
        defaults = [p["id"] for p in data["profiles"] if p["is_default"]]
        assert defaults == [b["id"]]  # 互斥：同时只有一个默认

    async def test_activate_unknown_id_404(self, client):
        assert (await client.post(f"{BASE}/{uuid.uuid4()}/activate")).status_code == 404

    async def test_activate_foreign_profile_403(self, client, db_session):
        await _ensure_dev_user(db_session)
        other = User(id=uuid.uuid4(), email="other2@example.com")
        db_session.add(other)
        await db_session.commit()
        foreign = EvalProfileRecord(id=uuid.uuid4(), user_id=other.id, name="别人的默认",
                                   payload=_custom_payload(), fingerprint=CUSTOM_FP, is_default=True)
        db_session.add(foreign)
        await db_session.commit()
        resp = await client.post(f"{BASE}/{foreign.id}/activate")
        assert resp.status_code == 403
        assert (await client.get(BASE)).json()["active_id"] is None


class TestActiveProfileInjection:
    """任务提交读 active 口径；没有 active 回退 DEFAULT_PROFILE（计划 §5）。"""

    _SUBMIT = {
        "prompt": "rank(ts_delta(close, 20))",
        "universe": "hs300",
        "start_date": "2024-01-01",
        "end_date": "2024-03-31",
    }

    @pytest.fixture()
    def stub_runner(self, monkeypatch):
        seen: list[str] = []

        def _fake(task_id, req, user_id):  # 不真跑回测，只看冻结快照
            seen.append(task_id)

        monkeypatch.setattr(bt, "_run_backtest_task", _fake)
        return seen

    async def test_without_active_snapshot_is_builtin_default(self, client, stub_runner):
        resp = await client.post("/api/v1/auto_backtest", json=self._SUBMIT)
        assert resp.status_code == 202, resp.text
        snapshot = memory_tasks[stub_runner[0]]["params"]["eval_profile"]
        assert snapshot["fingerprint"] == PROFILE_FINGERPRINT
        assert snapshot["payload"] == DEFAULT_PROFILE.payload()
        assert safe_profile_version(memory_tasks[stub_runner[0]]) == PROFILE_FINGERPRINT

    async def test_active_profile_is_frozen_into_new_task(self, client, stub_runner):
        record = await _create(client)
        await client.post(f"{BASE}/{record['id']}/activate")
        resp = await client.post("/api/v1/auto_backtest", json=self._SUBMIT)
        assert resp.status_code == 202, resp.text
        task = memory_tasks[stub_runner[0]]
        snapshot = task["params"]["eval_profile"]
        assert snapshot["fingerprint"] == CUSTOM_FP
        assert snapshot["payload"] == _custom_profile().payload()
        # 请求参数原样保留（T21 契约：快照是追加，不是替换）
        assert task["params"]["universe"] == "hs300"
        assert task["params"]["end_date"] == "2024-03-31"

    async def test_switching_active_changes_the_next_freeze(self, client, stub_runner):
        a = await _create(client, name="口径 A")
        b = await _create(client, name="口径 B", payload=_payload(scoring={"grade_bands": CUSTOM_BANDS}))
        await client.post(f"{BASE}/{a['id']}/activate")
        await client.post("/api/v1/auto_backtest", json=self._SUBMIT)
        await client.post(f"{BASE}/{b['id']}/activate")
        await client.post("/api/v1/auto_backtest", json=self._SUBMIT)
        first = memory_tasks[stub_runner[0]]["params"]["eval_profile"]["fingerprint"]
        second = memory_tasks[stub_runner[1]]["params"]["eval_profile"]["fingerprint"]
        assert first == a["fingerprint"]
        assert second == b["fingerprint"]
        # 已冻结的任务不受后续改口径影响（旧版本行保留）
        payload_changed = _payload(scoring={"grade_bands": {"A": 65.0, "B": 40.0, "C": 20.0}})
        await client.put(f"{BASE}/{a['id']}", json={"payload": payload_changed})
        assert memory_tasks[stub_runner[0]]["params"]["eval_profile"] == {
            "fingerprint": first, "payload": _custom_profile().payload()}

    async def test_corrupt_active_profile_falls_back_to_default(self, client, db_session, stub_runner):
        await _ensure_dev_user(db_session)
        db_session.add(EvalProfileRecord(
            id=uuid.uuid4(), user_id=_DEV_USER_ID, name="坏口径",
            payload={"scoring": {"weights": {"ic_mean": 0.9}}},  # 权重和 ≠ 1
            fingerprint="badfingerprint", is_default=True))
        await db_session.commit()
        resp = await client.post("/api/v1/auto_backtest", json=self._SUBMIT)
        assert resp.status_code == 202, resp.text
        assert memory_tasks[stub_runner[0]]["params"]["eval_profile"]["fingerprint"] == PROFILE_FINGERPRINT

    def test_profile_from_frozen_snapshot_survives_and_tolerates_legacy(self):
        """运行侧读的就是任务里冻结的口径；旧任务没有快照不报错。"""
        from quantgpt.routes.eval_profiles import profile_from_task

        task = {"params": _task_params(_custom_profile())}
        assert profile_from_task(task).fingerprint() == CUSTOM_FP
        legacy = {"params": {"universe": "hs300"}}
        assert profile_from_task(legacy).fingerprint() == PROFILE_FINGERPRINT
        broken = {"params": {"eval_profile": {"fingerprint": "x", "payload": {"scoring": {"weights": {"ic_mean": 0.9}}}}}}
        assert profile_from_task(broken).fingerprint() == PROFILE_FINGERPRINT
        assert profile_from_task({}).fingerprint() == PROFILE_FINGERPRINT


class TestPreview:
    async def _seed(self, client, db_session, *, status="completed", with_snapshot=True,
                    with_scoring=True):
        record = await _create(client)
        profile = _custom_profile() if with_snapshot else None
        task_id = await _seed_task(
            db_session, params=_task_params(profile),
            result=_task_result(with_snapshot=with_snapshot, with_scoring=with_scoring),
            status=status)
        return record, task_id

    async def test_preview_recomputes_score_only(self, client, db_session, fetch_calls):
        record, task_id = await self._seed(client, db_session)
        before = (await db_session.execute(
            select(TaskModel.result, TaskModel.params, TaskModel.updated_at)
            .where(TaskModel.id == task_id))).one()

        resp = await client.post(f"{BASE}/preview", json={"task_id": task_id, "profile_id": record["id"]})
        assert resp.status_code == 200, resp.text
        data = resp.json()

        assert data["profile_version"] == CUSTOM_FP
        assert data["profile_id"] == record["id"]
        assert data["task_id"] == task_id
        assert data["old_score"] == OLD_SCORING["score"]
        assert data["old_grade"] == OLD_SCORING["grade"]
        assert data["components_old"] == OLD_SCORING["component_scores"]
        assert data["new_score"] == NEW_SCORING["score"]
        assert data["new_grade"] == NEW_SCORING["grade"]
        assert data["components_new"] == NEW_SCORING["component_scores"]
        assert data["old_profile_version"] == PROFILE_FINGERPRINT
        assert data["profile_is_builtin"] is False
        assert data["changed"] is True
        # 只重算评分：五分量都在，但不产生任何回撤/净值新字段（决策 2）
        assert set(data["components_new"]) == set(OLD_SCORING["component_scores"])
        assert "ls_max_drawdown" not in data and "drawdown" not in data
        assert "result" not in data  # 不返回、也不产生新的 result 快照

        # 不取数
        assert fetch_calls == {}

        # 不写回
        after = (await db_session.execute(
            select(TaskModel.result, TaskModel.params, TaskModel.updated_at)
            .where(TaskModel.id == task_id))).one()
        assert after.result == before.result
        assert after.params == before.params
        assert after.updated_at == before.updated_at

    async def test_preview_same_path_as_profile_scoped_route(self, client, db_session, fetch_calls):
        record, task_id = await self._seed(client, db_session)
        resp = await client.post(f"{BASE}/{record['id']}/preview", json={"task_id": task_id})
        assert resp.status_code == 200, resp.text
        assert resp.json()["new_score"] == NEW_SCORING["score"]
        assert fetch_calls == {}

    async def test_preview_with_builtin_default_changes_nothing(self, client, db_session, fetch_calls):
        """对照实验：新口径 = 内置默认时新旧逐值一致 ⇒ 证明旧值/新值都来自已存结果，不是重跑。"""
        record = await _create(client, name="等于默认口径", payload={})
        assert record["fingerprint"] == PROFILE_FINGERPRINT and record["is_builtin_default"] is True
        task_id = await _seed_task(db_session, params=_task_params(DEFAULT_PROFILE), result=_task_result())
        resp = await client.post(f"{BASE}/preview", json={"task_id": task_id, "profile_id": record["id"]})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["new_score"] == OLD_SCORING["score"]
        assert data["new_grade"] == OLD_SCORING["grade"]
        assert data["components_new"] == OLD_SCORING["component_scores"]
        assert data["changed"] is False
        assert fetch_calls == {}

    async def test_preview_legacy_task_without_snapshot_does_not_raise(self, client, db_session, fetch_calls):
        record, task_id = await self._seed(client, db_session, with_snapshot=False)
        resp = await client.post(f"{BASE}/preview", json={"task_id": task_id, "profile_id": record["id"]})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["old_profile_version"] is None
        assert data["old_score"] == OLD_SCORING["score"]
        assert data["new_score"] == NEW_SCORING["score"]
        assert fetch_calls == {}

    async def test_preview_task_without_stored_scoring_reports_null_old(self, client, db_session, fetch_calls):
        record, task_id = await self._seed(client, db_session, with_scoring=False)
        resp = await client.post(f"{BASE}/preview", json={"task_id": task_id, "profile_id": record["id"]})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["old_score"] is None and data["old_grade"] is None
        assert data["components_old"] == {}
        assert data["new_score"] == NEW_SCORING["score"]

    async def test_preview_rejects_non_completed_task_422(self, client, db_session, fetch_calls):
        record, task_id = await self._seed(client, db_session, status="failed")
        resp = await client.post(f"{BASE}/preview", json={"task_id": task_id, "profile_id": record["id"]})
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert "没有可重算" in detail or "completed" in detail
        assert fetch_calls == {}

    async def test_preview_rejects_task_without_result_422(self, client, db_session, fetch_calls):
        record = await _create(client)
        task_id = await _seed_task(db_session, params=_task_params(DEFAULT_PROFILE), result=None)
        resp = await client.post(f"{BASE}/preview", json={"task_id": task_id, "profile_id": record["id"]})
        assert resp.status_code == 422, resp.text
        assert fetch_calls == {}

    async def test_preview_unknown_task_or_profile_404(self, client, db_session):
        record = await _create(client)
        task_id = await _seed_task(db_session, params=_task_params(DEFAULT_PROFILE), result=_task_result())
        assert (await client.post(f"{BASE}/preview",
                                  json={"task_id": "missing00000", "profile_id": record["id"]})).status_code == 404
        assert (await client.post(f"{BASE}/preview",
                                  json={"task_id": task_id, "profile_id": str(uuid.uuid4())})).status_code == 404

    async def test_preview_foreign_profile_403(self, client, db_session):
        await _ensure_dev_user(db_session)
        other = User(id=uuid.uuid4(), email="other3@example.com")
        db_session.add(other)
        await db_session.commit()
        foreign = EvalProfileRecord(id=uuid.uuid4(), user_id=other.id, name="别人的口径",
                                   payload=_custom_payload(), fingerprint=CUSTOM_FP, is_default=False)
        db_session.add(foreign)
        await db_session.commit()
        task_id = await _seed_task(db_session, params=_task_params(DEFAULT_PROFILE), result=_task_result())
        resp = await client.post(f"{BASE}/preview", json={"task_id": task_id, "profile_id": str(foreign.id)})
        assert resp.status_code == 403


class TestResponseShape:
    async def test_list_and_detail_expose_the_fields_the_frontend_reads(self, client):
        record = await _create(client)
        listing = (await client.get(BASE)).json()
        row = listing["profiles"][0]
        for field in ("id", "name", "payload", "fingerprint", "is_default",
                      "is_builtin_default", "created_at", "updated_at"):
            assert field in row, field
        assert listing["builtin_default_fingerprint"] == PROFILE_FINGERPRINT
        assert set(row["payload"]) == {"scoring", "anti_overfit", "report_metrics",
                                       "drawdown_policy", "benchmark_policy",
                                       "dedupe_policy", "library_gate"}
