"""Shared fixtures for QuantGPT tests."""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ["QUANTGPT_TASK_BACKEND"] = "thread"
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")

from quantgpt.backtest import api_context
from quantgpt.models import Base, User


@pytest.fixture(autouse=True)
def _enable_api_context():
    with api_context():
        yield


@pytest.fixture(autouse=True)
def _deterministic_memory_admission(monkeypatch):
    """单测不跟着真实机器内存走：把可用内存钉成健康值。

    内存准入（T18b P0-1）读的是真机内存，机器紧张时所有提交面测试都会变 503。
    要验证 503 路径的测试在自己的 monkeypatch 里覆盖它（fixture 先跑，测试后跑 → 测试赢）。
    真实探测本身由 tests/test_memory_admission.py 直接测 `_available_mb_windows/_available_mb_linux`。
    """
    import quantgpt.memory_guard as mg

    monkeypatch.setattr(mg, "available_memory_mb", lambda: 8192.0)


@pytest_asyncio.fixture
async def engine():
    eng = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def db_session(engine):
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session


@pytest_asyncio.fixture
async def client(engine):
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    from quantgpt.api_server import app
    from quantgpt.db import get_db

    async def _override_get_db():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = _override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def test_user(db_session: AsyncSession) -> User:
    user = User(
        id=uuid.uuid4(),
        email="test@example.com",
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {"Content-Type": "application/json"}
