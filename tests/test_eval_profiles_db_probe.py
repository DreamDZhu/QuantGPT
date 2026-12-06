"""T22(P2) 建表探针：eval_profiles 必须走 `db.init_db()`（create_all）真的建出来，无 alembic。

- SQLite：临时文件库跑启动期同一入口（init_db），重复 init 幂等，写读一轮。
- PostgreSQL：真实库探针（设 INTEGRATION=1 或 XY_INTEGRATION=1 才跑），读 .env 的 DATABASE_URL；
  插入后回滚，真实库不留任何行（不改数据）。
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from quantgpt import db as db_module
from quantgpt.eval_profile import DEFAULT_PROFILE, PROFILE_FINGERPRINT
from quantgpt.models import Base

pytestmark = pytest.mark.asyncio

_INTEGRATION = os.environ.get("INTEGRATION") == "1" or os.environ.get("XY_INTEGRATION") == "1"

TABLE = "eval_profiles"
COLUMNS = {"id", "user_id", "name", "payload", "is_default", "fingerprint",
           "created_at", "updated_at"}


def _real_database_url() -> str:
    """真实库地址一律优先读仓库 .env。

    conftest 会把未设置的 DATABASE_URL 填成内存 sqlite ⇒ 只看 os.environ 会让“真实库探针”
    静默跑在空库上（T11 踩过的坑）。需要临时换库时用 PG_DATABASE_URL 显式覆盖。
    """
    override = (os.environ.get("PG_DATABASE_URL") or "").strip()
    if override:
        return override
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DATABASE_URL=") and not line.startswith("#"):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    return value
    return (os.environ.get("DATABASE_URL") or "sqlite+aiosqlite:///./quantgpt.db").strip()


async def _init_db_with_url(url: str) -> None:
    """按启动期同一入口建表：临时把 DATABASE_URL 指到探针库，跑 init_db() 两次（幂等）。"""
    saved_url = os.environ.get("DATABASE_URL")
    saved_engine, saved_factory = db_module._engine, db_module._session_factory
    os.environ["DATABASE_URL"] = url
    db_module._engine = db_module._session_factory = None
    try:
        await db_module.init_db()
        await db_module.init_db()
    finally:
        await db_module.close_db()
        if saved_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = saved_url
        db_module._engine, db_module._session_factory = saved_engine, saved_factory


async def _table_shape(url: str) -> dict:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: sa.inspect(c).get_table_names())
            assert TABLE in tables, tables
            columns = {c["name"]: c for c in await conn.run_sync(lambda c: sa.inspect(c).get_columns(TABLE))}
            pk = await conn.run_sync(
                lambda c: sorted(sa.inspect(c).get_pk_constraint(TABLE)["constrained_columns"]))
            return {"columns": columns, "pk": pk}
    finally:
        await engine.dispose()


def _assert_shape(shape: dict) -> None:
    from quantgpt.models import EvalProfile as EvalProfileRecord

    assert set(shape["columns"]) == COLUMNS, sorted(shape["columns"])
    assert shape["pk"] == ["id"], shape["pk"]
    # 声明口径必须与其余表一致用 sa.Uuid（方言渲染不同：SQLite=CHAR(32)，PG=UUID）
    assert isinstance(EvalProfileRecord.__table__.c.id.type, sa.Uuid)
    rendered_id = str(shape["columns"]["id"]["type"]).lower()
    assert rendered_id.startswith("uuid") or rendered_id.startswith("char(32)"), rendered_id
    assert str(shape["columns"]["fingerprint"]["type"]).upper().startswith("VARCHAR"), \
        shape["columns"]["fingerprint"]["type"]
    assert shape["columns"]["fingerprint"] is not None
    for column in ("payload", "is_default", "name"):
        assert shape["columns"][column]["nullable"] is False, column


async def _write_and_read_back(url: str, *, commit: bool) -> dict:
    """用 ORM（应用实际走的路径）插一条探针行并读回；commit=False 时整体回滚。

    用户行也一起造：PG 会真的执行外键（SQLite 不会），只插 profile 会撞 eval_profiles_user_id_fkey。
    两条都不留在真实库里：commit=False 走回滚，commit=True 建完就删。
    """
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from quantgpt.models import EvalProfile as EvalProfileRecord
    from quantgpt.models import User

    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    row_id = uuid.uuid4()
    user_id = uuid.uuid4()
    try:
        async with factory() as session:
            session.add(User(id=user_id, email=f"probe-{row_id.hex[:8]}@invalid.local"))
            session.add(EvalProfileRecord(
                id=row_id, user_id=user_id, name="探针口径",
                payload=DEFAULT_PROFILE.payload(), is_default=True,
                fingerprint=PROFILE_FINGERPRINT))
            if commit:
                await session.commit()
            row = (await session.execute(
                sa.select(EvalProfileRecord).where(EvalProfileRecord.id == row_id)
            )).scalar_one()
            payload = row.payload
            if isinstance(payload, str):  # 方言差异：JSON 列读回字符串也要能对上
                import json as _json
                payload = _json.loads(payload)
            assert payload == DEFAULT_PROFILE.payload()
            assert row.fingerprint == PROFILE_FINGERPRINT
            assert bool(row.is_default) is True
            await session.rollback()  # 未 commit 的一律回滚（PG 探针不留任何行）
        async with factory() as session:
            if commit:
                await session.execute(sa.delete(EvalProfileRecord).where(
                    EvalProfileRecord.id == row_id))
                await session.execute(sa.delete(User).where(User.id == user_id))
                await session.commit()
            leftover = (await session.execute(
                sa.select(sa.func.count()).select_from(EvalProfileRecord)
                .where(EvalProfileRecord.user_id == user_id))).scalar()
            assert leftover == 0, "探针行必须清干净"
        return {"id": str(row_id)}
    finally:
        await engine.dispose()


async def test_sqlite_create_all_builds_eval_profiles_table(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'eval_profiles_probe.db'}"
    await _init_db_with_url(url)
    _assert_shape(await _table_shape(url))
    await _write_and_read_back(url, commit=True)


@pytest.mark.skipif(
    not _INTEGRATION,
    reason="真实 PG 探针：设 INTEGRATION=1 才运行（读 .env 的 DATABASE_URL，不留数据）",
)
async def test_postgres_create_all_builds_eval_profiles_table():
    url = _real_database_url()
    assert "postgresql" in url, f"探针需要 PG，当前 DATABASE_URL={url}"
    await _init_db_with_url(url)
    _assert_shape(await _table_shape(url))
    await _write_and_read_back(url, commit=False)  # 回滚：真实库不留行
