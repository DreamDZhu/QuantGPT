"""T18b P1-1：spawn worker 活过服务重启（45 个 / 7.9GB 的那批）。

清理逻辑必须可单测：`classify_workers` 是纯函数，进程列表由调用方给（mock 或真实枚举）。
判定口径：
- 只处理 multiprocessing spawn 出来的 worker（命令行里有 spawn_main / --multiprocessing-fork）；
- 父进程已经不在了 ⇒ 孤儿（这就是跨重启累积的那批），必须清理；
- 父进程还活着但不是当前监听进程 ⇒ 别人的任务（不碰，只报告）；
- 父进程就是当前监听进程 ⇒ 正常 worker，保留。
"""

from __future__ import annotations

from quantgpt.worker_cleanup import classify_workers, is_spawn_worker, spawn_parent_pid

CURRENT_LISTENER = 5000
OLD_LISTENER = 1234
STRANGER = 7777


def _spawn_cmd(parent: int, handle: int = 9) -> str:
    return (
        '"C:/venv/Scripts/python.exe" -c "from multiprocessing.spawn import spawn_main; '
        f'spawn_main(parent_pid={parent}, pipe_handle={handle})" --multiprocessing-fork'
    )


# ---------------------------------------------------------------- 识别

def test_spawn_workers_are_recognised() -> None:
    assert is_spawn_worker(_spawn_cmd(OLD_LISTENER)) is True
    assert is_spawn_worker("python.exe -c 'import multiprocessing; ...' --multiprocessing-fork") is True
    assert is_spawn_worker('.venv/Scripts/python.exe -m quantgpt --transport http --port 8003') is False
    assert is_spawn_worker("python.exe scripts/stress/t18_concurrency.py") is False
    assert is_spawn_worker(None) is False
    assert is_spawn_worker("") is False


def test_parent_pid_is_read_from_the_spawn_arguments() -> None:
    assert spawn_parent_pid(_spawn_cmd(4321)) == 4321
    assert spawn_parent_pid("python.exe -m quantgpt") is None


# ---------------------------------------------------------------- 分类

def _table() -> list[dict]:
    return [
        {"pid": CURRENT_LISTENER, "ppid": 4, "name": "python.exe",
         "command_line": ".venv/Scripts/python.exe -m quantgpt --transport http --port 8003"},
        # 正常 worker：父 = 当前监听
        {"pid": 5001, "ppid": CURRENT_LISTENER, "name": "python.exe", "command_line": _spawn_cmd(CURRENT_LISTENER, 1)},
        {"pid": 5002, "ppid": CURRENT_LISTENER, "name": "python.exe", "command_line": _spawn_cmd(CURRENT_LISTENER, 2)},
        # 孤儿：父是上一次被 Stop-Process 杀掉的监听进程（记录里 ppid 仍指向已死的 PID）
        {"pid": 6001, "ppid": OLD_LISTENER, "name": "python.exe", "command_line": _spawn_cmd(OLD_LISTENER, 3)},
        {"pid": 6002, "ppid": None, "name": "python.exe", "command_line": _spawn_cmd(9999, 4)},
        # 别人的 multiprocessing 任务（父进程仍在跑）：不能动
        {"pid": 7778, "ppid": STRANGER, "name": "python.exe", "command_line": _spawn_cmd(STRANGER, 5)},
        # 非 worker 的普通 python 进程：绝不能被清理
        {"pid": 8001, "ppid": None, "name": "python.exe", "command_line": "python.exe scripts/stress/t18_concurrency.py"},
        {"pid": STRANGER, "ppid": 4, "name": "python.exe", "command_line": "python.exe tools/inventory.py"},
    ]


def test_orphans_are_workers_whose_parent_is_gone() -> None:
    result = classify_workers(_table(), listener_pid=CURRENT_LISTENER)
    assert [w["pid"] for w in result["orphans"]] == [6001, 6002]
    assert [w["pid"] for w in result["kept"]] == [5001, 5002]
    assert [w["pid"] for w in result["foreign"]] == [7778]
    assert all(w["reason"] for w in result["orphans"])


def test_kill_plan_contains_only_orphans() -> None:
    result = classify_workers(_table(), listener_pid=CURRENT_LISTENER)
    assert result["to_kill"] == [6001, 6002]
    assert CURRENT_LISTENER not in result["to_kill"]
    assert STRANGER not in result["to_kill"]
    assert 8001 not in result["to_kill"]


def test_without_listener_pid_every_live_parent_worker_is_kept() -> None:
    result = classify_workers(_table())
    assert [w["pid"] for w in result["orphans"]] == [6001, 6002]
    assert [w["pid"] for w in result["kept"]] == [5001, 5002, 7778]
    assert result["foreign"] == []


def test_a_clean_service_has_no_orphans() -> None:
    table = [
        {"pid": CURRENT_LISTENER, "ppid": 4, "name": "python.exe",
         "command_line": ".venv/Scripts/python.exe -m quantgpt --transport http --port 8003"},
        {"pid": 5001, "ppid": CURRENT_LISTENER, "name": "python.exe", "command_line": _spawn_cmd(CURRENT_LISTENER)},
    ]
    result = classify_workers(table, listener_pid=CURRENT_LISTENER)
    assert result["orphans"] == []
    assert result["to_kill"] == []
    assert [w["pid"] for w in result["kept"]] == [5001]


def test_report_text_is_human_readable_and_machine_parseable() -> None:
    from quantgpt.worker_cleanup import format_report

    text = format_report(classify_workers(_table(), listener_pid=CURRENT_LISTENER), listener_pid=CURRENT_LISTENER)
    assert "孤儿" in text or "orphan" in text.lower()
    assert "6001" in text
    assert str(CURRENT_LISTENER) in text


def test_real_machine_enumeration_is_safe_and_typed() -> None:
    """真实枚举（只读）：必须返回带 pid/ppid/command_line 的表，且不会因为没装 psutil 而崩。"""
    from quantgpt.worker_cleanup import classify_workers as cw
    from quantgpt.worker_cleanup import list_processes

    table = list_processes()
    assert isinstance(table, list)
    for row in table:
        assert {"pid", "ppid", "command_line"} <= set(row)
    result = cw(table)
    assert isinstance(result["to_kill"], list)
    assert all(isinstance(pid, int) for pid in result["to_kill"])
