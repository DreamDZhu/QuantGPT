"""T18b P0-1 提交前内存准入：可用物理内存低于阈值 → 503（中英双语），不进执行队列。

- 阈值默认 1500MB，可用 QUANTGPT_MIN_FREE_MEM_MB 覆盖；
- 探测顺序 psutil（若装了）→ Windows GlobalMemoryStatusEx → /proc/meminfo；
- **量不到就不阻塞**（返回 None → 放行）：闸门不能在量不出内存的机器上把服务关死。
"""

from __future__ import annotations

import sys

import pytest

import quantgpt.memory_guard as mg


# ---------------------------------------------------------------- 阈值与探测

def test_default_threshold_is_1500mb(monkeypatch) -> None:
    monkeypatch.delenv("QUANTGPT_MIN_FREE_MEM_MB", raising=False)
    assert mg.DEFAULT_MIN_FREE_MEM_MB == 1500
    assert mg.min_free_mem_mb() == 1500


def test_threshold_is_configurable_and_tolerant_of_junk(monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "800")
    assert mg.min_free_mem_mb() == 800
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "not-a-number")
    assert mg.min_free_mem_mb() == mg.DEFAULT_MIN_FREE_MEM_MB
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "0")
    assert mg.min_free_mem_mb() == 0  # 0 = 显式关闭闸门
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "-5")
    assert mg.min_free_mem_mb() == mg.DEFAULT_MIN_FREE_MEM_MB


def test_real_probe_measures_available_physical_memory() -> None:
    """真实探测（不被 conftest 的钉值 fixture 影响）：这台机器就是被内存吃穿的。"""
    if sys.platform.startswith("win"):
        available = mg._available_mb_windows()
    elif sys.platform.startswith("linux"):
        available = mg._available_mb_linux()
    else:
        pytest.skip(f"该平台没有 stdlib 内存探测：{sys.platform}")
    assert available is not None
    assert available > 0.0


def test_available_memory_mb_works_without_the_test_pinning(monkeypatch) -> None:
    """psutil 没装时也必须落到 stdlib 探测上（本仓库依赖里没有 psutil）。

    conftest 把可用内存钉成了健康值，这里撤掉它测真实链路。
    """
    monkeypatch.undo()
    available = mg.available_memory_mb()
    assert available is not None and available > 0.0


# ---------------------------------------------------------------- 准入判定

def test_admission_blocks_below_threshold(monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")
    monkeypatch.setattr(mg, "available_memory_mb", lambda: 900.0)

    allowed, available, threshold = mg.check_memory_admission()
    assert allowed is False
    assert available == 900.0
    assert threshold == 1500

    message = mg.memory_pressure_message(available, threshold)
    assert "内存" in message
    assert "900" in message and "1500" in message
    assert "[EN]" in message and "memory" in message.lower()
    assert len(message) <= 500


def test_admission_allows_above_threshold(monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")
    monkeypatch.setattr(mg, "available_memory_mb", lambda: 8000.0)
    allowed, available, _threshold = mg.check_memory_admission()
    assert allowed is True
    assert available == 8000.0


def test_admission_allows_when_memory_cannot_be_measured(monkeypatch) -> None:
    """探测不到 ⇒ 放行（不把服务关死），但调用方仍能拿到 None。"""
    monkeypatch.setattr(mg, "available_memory_mb", lambda: None)
    allowed, available, _threshold = mg.check_memory_admission()
    assert allowed is True
    assert available is None


def test_admission_can_be_disabled(monkeypatch) -> None:
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "0")
    monkeypatch.setattr(mg, "available_memory_mb", lambda: 1.0)
    allowed, _available, threshold = mg.check_memory_admission()
    assert threshold == 0
    assert allowed is True


# ---------------------------------------------------------------- 提交面（503 / 202）

@pytest.fixture()
def clean_tasks():
    from quantgpt.task_store import tasks

    tasks.clear()
    yield
    tasks.clear()


@pytest.fixture()
def stub_runner(monkeypatch):
    seen: list = []

    def fake_run(task_id, req, user_id):  # noqa: ANN001
        seen.append((task_id, req))

    monkeypatch.setattr("quantgpt.routes.backtest_tasks._run_backtest_task", fake_run)
    monkeypatch.setenv("QUANTGPT_MIN_FREE_MEM_MB", "1500")
    return seen


@pytest.mark.asyncio
async def test_submission_returns_503_when_memory_is_low(client, auth_headers, clean_tasks, stub_runner, monkeypatch) -> None:
    monkeypatch.setattr(mg, "available_memory_mb", lambda: 400.0)

    resp = await client.post(
        "/api/v1/auto_backtest",
        json={"prompt": "rank(close/ts_mean(close,20))", "start_date": "2024-01-01", "end_date": "2024-06-30"},
        headers=auth_headers,
    )
    assert resp.status_code == 503, resp.text
    body = resp.text
    assert "内存" in body and "[EN]" in body
    assert "400" in body and "1500" in body
    assert stub_runner == []  # 没有任务被创建/启动
    from quantgpt.task_store import tasks

    assert tasks == {}


@pytest.mark.asyncio
async def test_small_task_is_unaffected_when_memory_is_healthy(client, auth_headers, clean_tasks, stub_runner, monkeypatch) -> None:
    monkeypatch.setattr(mg, "available_memory_mb", lambda: 9000.0)

    resp = await client.post(
        "/api/v1/auto_backtest",
        json={"prompt": "rank(close)", "start_date": "2024-01-01", "end_date": "2024-03-31"},
        headers=auth_headers,
    )
    assert resp.status_code == 202, resp.text
    assert len(stub_runner) == 1
