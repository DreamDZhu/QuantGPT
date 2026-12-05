"""T11 数据库迁移测试：SavedFactor.category 加列 + saved_factor_reports 新表 + 旧数据回填。

迁移必须幂等：重复 init_db 不报错、不重复回填、不覆盖已有（含手动）分类。
测试库一律建在 tmp_path，绝不碰真实库文件。
"""

import uuid
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from quantgpt import db as db_module
from quantgpt.db import _migrate_add_columns
from quantgpt.models import Base, SavedFactor, SavedFactorReport

pytestmark = pytest.mark.asyncio

USER_ID = uuid.uuid4()


def _legacy_saved_factors() -> sa.Table:
    """升级前的 saved_factors 结构：没有 category 列，id 用与线上相同的 Uuid 类型。"""
    meta = sa.MetaData()
    return sa.Table(
        "saved_factors",
        meta,
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("user_id", sa.Uuid, nullable=False),
        sa.Column("task_id", sa.String(12), nullable=True),
        sa.Column("expression", sa.Text, nullable=False),
        sa.Column("name", sa.String(200), nullable=True),
        sa.Column("note", sa.Text, nullable=True),
        sa.Column("tags", sa.JSON, nullable=True),
        sa.Column("metrics", sa.JSON, nullable=True),
        sa.Column("backtest_summary", sa.JSON, nullable=True),
        sa.Column("params", sa.JSON, nullable=True),
        sa.Column("report_url", sa.String(500), nullable=True),
        sa.Column("market", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


LEGACY_ROWS = [
    ("rank(ts_delta(close, 20))", "momentum"),
    ("ts_std(close, 20)", "volatility"),
    ("rank(amount)", "volume_price"),
    ("rank(1 / pe)", "fundamental"),
    ("close / ts_mean(close, 20)", "custom"),
]


async def _build_legacy_db(path) -> None:
    """按升级前的结构建库并写入旧数据（id 由应用自己生成，和线上写法一致）。"""
    table = _legacy_saved_factors()
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: table.metadata.create_all(c))
        now = datetime.now(timezone.utc)
        for expression, _expected in LEGACY_ROWS:
            await conn.execute(
                sa.insert(table).values(
                    id=uuid.uuid4(),
                    user_id=USER_ID,
                    expression=expression,
                    market="a_share",
                    created_at=now,
                    updated_at=now,
                )
            )
    await engine.dispose()


async def _categories_of(path) -> dict[str, str]:
    """读回每个表达式的 category（迁移结果的可核对证据）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        result = await session.execute(select(SavedFactor.expression, SavedFactor.category))
        rows = {expr: category for expr, category in result.all()}
    await engine.dispose()
    return rows


@pytest.fixture
def point_db_at(tmp_path, monkeypatch):
    """把 db 模块的单例引擎临时指向指定文件，用完复原。"""
    restored = []

    def _point(path):
        restored.append((db_module._engine, db_module._session_factory))
        monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
        db_module._engine = None
        db_module._session_factory = None
        return path

    yield _point
    db_module._engine, db_module._session_factory = restored[-1]


async def test_init_db_adds_category_column_and_report_table(point_db_at, tmp_path):
    path = tmp_path / "legacy.db"
    await _build_legacy_db(path)
    point_db_at(path)
    await db_module.init_db()

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.connect() as conn:
        cols = await conn.run_sync(lambda c: [x["name"] for x in inspect(c).get_columns("saved_factors")])
        tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
    await engine.dispose()

    assert "category" in cols
    assert "saved_factor_reports" in tables


async def test_migration_backfills_categories_for_existing_rows(point_db_at, tmp_path):
    path = tmp_path / "legacy.db"
    await _build_legacy_db(path)
    point_db_at(path)
    await db_module.init_db()

    assert await _categories_of(path) == {expr: category for expr, category in LEGACY_ROWS}


async def test_migration_is_idempotent_and_keeps_manual_category(point_db_at, tmp_path):
    path = tmp_path / "legacy.db"
    await _build_legacy_db(path)
    point_db_at(path)

    await db_module.init_db()
    first = await _categories_of(path)

    # 用户手动改过的分类不能被回填覆盖
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.execute(
            sa.update(SavedFactor)
            .where(SavedFactor.expression == "rank(ts_delta(close, 20))")
            .values(category="reversal")
        )
    await engine.dispose()

    await db_module.init_db()          # 第二次运行不应报错、不应改动任何数据
    await _migrate_add_columns_noop(path)
    second = await _categories_of(path)

    assert second == {**first, "rank(ts_delta(close, 20))": "reversal"}


async def _migrate_add_columns_noop(path) -> None:
    """直接跑迁移函数本身：表已存在/列已存在时不得抛错。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(_migrate_add_columns)
    await engine.dispose()


async def test_migration_without_saved_factors_table_is_noop(point_db_at, tmp_path):
    path = tmp_path / "empty.db"
    point_db_at(path)
    await db_module.init_db()
    assert (await _categories_of(path)) == {}
