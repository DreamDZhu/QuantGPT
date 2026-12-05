"""T11 真实探针：对真实库（.env 里的 DATABASE_URL）核对因子库迁移真的落了。

默认 skip：`INTEGRATION=1`（或沿用仓库的 `XY_INTEGRATION=1`）才运行。
探针只做「启动期同一入口」的幂等迁移 + 只读检查，不写业务数据。
"""

import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from quantgpt.db import _migrate_add_columns
from quantgpt.models import Base, SavedFactor

pytestmark = pytest.mark.asyncio

_INTEGRATION = os.environ.get("INTEGRATION") == "1" or os.environ.get("XY_INTEGRATION") == "1"


def _real_database_url() -> str:
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if url:
        return url
    # 测试进程不会自动读 .env；探针按服务实际使用的配置回退
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("DATABASE_URL="):
                value = line.split("=", 1)[1].strip()
                if value:
                    return value
    return "sqlite+aiosqlite:///./quantgpt.db"


@pytest.mark.skipif(
    not _INTEGRATION,
    reason="真实库探针：设 INTEGRATION=1 才运行（读 .env 的 DATABASE_URL）",
)
async def test_real_database_migrated_for_factor_library():
    url = _real_database_url()
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_migrate_add_columns)

        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: sa.inspect(c).get_table_names())
            assert "saved_factors" in tables, tables
            assert "saved_factor_reports" in tables, tables

            columns = await conn.run_sync(lambda c: [x["name"] for x in sa.inspect(c).get_columns("saved_factors")])
            assert "category" in columns, columns

            rows = (await conn.execute(select_query())).all()

        # 老数据必须都有分类（迁移回填过），且取值都在允许集合内
        from quantgpt.factor_classify import CATEGORIES

        assert all(category in CATEGORIES for _expr, category in rows), rows[:10]
        print(f"[probe] {url.split('://')[0]} saved_factors={len(rows)} 行，分类分布已回填")
    finally:
        await engine.dispose()


def select_query():
    return sa.select(SavedFactor.expression, SavedFactor.category)
