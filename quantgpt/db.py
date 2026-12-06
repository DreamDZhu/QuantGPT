"""Database engine, session factory, and FastAPI dependency."""

import logging
import os

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .models import Base

logger = logging.getLogger(__name__)

_engine = None
_session_factory = None


def _get_engine():
    global _engine
    if _engine is None:
        # An empty DATABASE_URL (as shipped in .env.example) also means SQLite
        url = os.environ.get("DATABASE_URL") or "sqlite+aiosqlite:///./quantgpt.db"
        kwargs: dict = {"echo": False}
        if "postgresql" in url:
            kwargs["pool_size"] = 5
            kwargs["max_overflow"] = 10
        elif "sqlite" in url:
            from sqlalchemy.pool import StaticPool
            kwargs["connect_args"] = {"check_same_thread": False}
            kwargs["poolclass"] = StaticPool
        _engine = create_async_engine(url, **kwargs)
    return _engine


def _get_session_factory():
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            _get_engine(), class_=AsyncSession, expire_on_commit=False
        )
    return _session_factory


async def get_db():
    """FastAPI dependency that yields an async DB session."""
    factory = _get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db():
    """Create all tables (dev convenience). Use Alembic for production.

    新表就是这里的 create_all：T22 的 eval_profiles 没有独立迁移脚本，重启服务即建表
    （旧库不受影响，只多一张表）；只有「给已存在的表加列」才需要 _migrate_add_columns。
    """
    engine = _get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_add_columns)
    logger.info("Database tables created/verified")


def _migrate_add_columns(connection):
    """Add columns that were added after initial table creation."""
    import sqlalchemy as sa
    inspector = sa.inspect(connection)
    _add_column_if_missing(
        connection, inspector, "submitted_alphas", "tag",
        "ALTER TABLE submitted_alphas ADD COLUMN tag VARCHAR(100)",
    )
    # T11: saved_factors.category（旧库升级）。列是新建的才回填，避免覆盖用户手动分类。
    if _add_column_if_missing(
        connection, inspector, "saved_factors", "category",
        "ALTER TABLE saved_factors ADD COLUMN category VARCHAR(32) NOT NULL DEFAULT 'custom'",
    ):
        _backfill_factor_categories(connection)


def _add_column_if_missing(connection, inspector, table, column, ddl) -> bool:
    """幂等加列：已存在返回 False，真正加了列返回 True。"""
    import sqlalchemy as sa
    if not inspector.has_table(table):
        return False
    cols = [c["name"] for c in inspector.get_columns(table)]
    if column in cols:
        return False
    connection.execute(sa.text(ddl))
    logger.info(f"Migration: added column {table}.{column}")
    return True


def _backfill_factor_categories(connection) -> int:
    """给升级前已存在的因子跑一次分类器（只在加列那一次执行）。"""
    import sqlalchemy as sa

    from .factor_classify import classify_expression
    from .models import SavedFactor

    rows = connection.execute(
        sa.select(SavedFactor.id, SavedFactor.expression).where(
            sa.or_(SavedFactor.category.is_(None), SavedFactor.category == "custom")
        )
    ).fetchall()
    for row in rows:
        category = classify_expression(row.expression or "").category
        connection.execute(
            sa.update(SavedFactor).where(SavedFactor.id == row.id).values(category=category)
        )
    logger.info("Migration: backfilled category for %d saved factors", len(rows))
    return len(rows)


async def close_db():
    """Close the engine connection pool."""
    global _engine, _session_factory
    if _engine:
        await _engine.dispose()
        _engine = None
        _session_factory = None
