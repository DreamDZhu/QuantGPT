"""孤儿 spawn worker 的识别与清理（T18b P1-1）。

T18 实测：``restart.sh`` 只按端口 ``Stop-Process`` 杀监听进程，**不回收它的子进程**；
每个 worker 常驻 420–450MB，跨多次重启累积到 45 个 / 7.9GB —— 这正是 P0-1 内存耗尽的诱因。

判定口径（``classify_workers`` 是纯函数，进程列表由调用方给，便于单测）：
- 只处理 multiprocessing spawn 出来的 worker（命令行里有 ``spawn_main(`` / ``--multiprocessing-fork``）；
- **父进程已经不在了** ⇒ 孤儿（跨重启残留的那批）→ 需要清理；
- 父进程还活着但不是当前监听进程 ⇒ 别人正在跑的任务 → 只报告，不动它；
- 父进程就是当前监听进程 ⇒ 正常 worker，保留。

普通 python 进程（跑脚本、跑探针）永远不会被这个模块列进清理计划。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from typing import Any, Iterable

logger = logging.getLogger(__name__)

SPAWN_MARKERS = ("spawn_main(", "spawn_main --", "--multiprocessing-fork", "multiprocessing.spawn")
_PARENT_KWARG_RE = re.compile(r"parent_pid=(\d+)")


def is_spawn_worker(command_line: str | None) -> bool:
    """是不是 ProcessPoolExecutor 用 spawn 启出来的 worker。"""
    if not command_line:
        return False
    text = str(command_line)
    return any(marker in text for marker in SPAWN_MARKERS)


def spawn_parent_pid(command_line: str | None) -> int | None:
    """spawn_main(parent_pid=..., pipe_handle=...) 里显式写了父 PID，比 ppid 字段更可靠。"""
    if not command_line:
        return None
    match = _PARENT_KWARG_RE.search(str(command_line))
    return int(match.group(1)) if match else None


def _recorded_parent(process: dict) -> int | None:
    ppid = process.get("ppid")
    if isinstance(ppid, int) and ppid > 0:
        return ppid
    return spawn_parent_pid(process.get("command_line"))


def classify_workers(processes: Iterable[dict], *, listener_pid: int | None = None) -> dict[str, Any]:
    """把进程表分成 orphans / kept / foreign，并给出要杀掉的 PID 列表。

    processes: ``[{"pid": int, "ppid": int|None, "name": str, "command_line": str|None}]``
    """
    table = [p for p in processes if isinstance(p, dict)]
    live_pids = {int(p["pid"]) for p in table if p.get("pid") is not None}

    orphans: list[dict] = []
    kept: list[dict] = []
    foreign: list[dict] = []

    for proc in table:
        command_line = proc.get("command_line")
        if not is_spawn_worker(command_line):
            continue
        try:
            pid = int(proc.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        parent = _recorded_parent(proc)
        item = {
            "pid": pid,
            "ppid": parent,
            "name": proc.get("name"),
            "command_line": command_line,
            "reason": "",
        }
        if parent is None:
            item["reason"] = "无法确定父进程（父 PID 缺失且命令行里没有 parent_pid）→ 视为残留"
            orphans.append(item)
        elif parent not in live_pids:
            item["reason"] = f"父进程 {parent} 已退出 → 跨服务重启残留的 worker"
            orphans.append(item)
        elif listener_pid is not None and parent != int(listener_pid):
            item["reason"] = f"父进程 {parent} 仍在运行，但不是当前监听进程 {listener_pid}（不处理）"
            foreign.append(item)
        else:
            item["reason"] = "属于当前监听进程" if listener_pid is not None else "父进程存活"
            kept.append(item)

    return {
        "orphans": orphans,
        "kept": kept,
        "foreign": foreign,
        "to_kill": sorted(item["pid"] for item in orphans),
        "total_spawn_workers": len(orphans) + len(kept) + len(foreign),
    }


def format_report(result: dict[str, Any], listener_pid: int | None = None) -> str:
    """人类可读 + 可 grep 的汇总（每行一个 worker）。"""
    lines = [
        f"listener_pid={listener_pid if listener_pid is not None else 'n/a'}",
        f"spawn_workers={result.get('total_spawn_workers', 0)} "
        f"orphan={len(result.get('orphans', []))} "
        f"foreign={len(result.get('foreign', []))}",
    ]
    for group in ("orphans", "foreign", "kept"):
        for item in result.get(group, []):
            lines.append(
                f"  [{group}] pid={item['pid']} ppid={item['ppid']} :: {item['reason']}"
            )
    lines.append(f"to_kill={result.get('to_kill', [])}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 真实进程枚举

def list_processes() -> list[dict]:
    """当前机器上的 python 进程表。psutil（若装了）→ PowerShell CIM → ps。"""
    try:
        import psutil  # type: ignore

        out: list[dict] = []
        for proc in psutil.process_iter(["pid", "ppid", "name", "cmdline"]):
            cmdline = proc.info.get("cmdline") or []
            out.append({
                "pid": proc.info["pid"],
                "ppid": proc.info.get("ppid"),
                "name": proc.info.get("name"),
                "command_line": " ".join(cmdline),
            })
        return out
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("psutil 枚举进程失败: %s", exc)

    if sys.platform.startswith("win"):
        return _list_processes_windows()
    return _list_processes_posix()


_PS_COMMAND = (
    "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" | "
    "Select-Object ProcessId,ParentProcessId,Name,CommandLine | ConvertTo-Json -Compress"
)


def _list_processes_windows() -> list[dict]:
    try:
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", _PS_COMMAND],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("PowerShell 枚举进程失败: %s", exc)
        return []
    raw = (completed.stdout or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("PowerShell 进程 JSON 解析失败: %s", exc)
        return []
    if isinstance(data, dict):
        data = [data]
    out: list[dict] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        out.append({
            "pid": row.get("ProcessId"),
            "ppid": row.get("ParentProcessId"),
            "name": row.get("Name"),
            "command_line": row.get("CommandLine"),
        })
    return out


def _list_processes_posix() -> list[dict]:
    try:
        completed = subprocess.run(
            ["ps", "-eo", "pid,ppid,comm,args"], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("ps 枚举进程失败: %s", exc)
        return []
    out: list[dict] = []
    for line in (completed.stdout or "").splitlines()[1:]:
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        pid, ppid, name, args = parts
        if "python" not in name and "python" not in args:
            continue
        out.append({"pid": int(pid), "ppid": int(ppid), "name": name, "command_line": args})
    return out


def kill_processes(pids: Iterable[int]) -> list[int]:
    """杀掉给定 PID，返回实际处理过的 PID（幂等：进程已没了就跳过）。"""
    killed: list[int] = []
    pids = sorted({int(p) for p in pids if p})
    if not pids:
        return killed

    try:
        import psutil  # type: ignore

        for pid in pids:
            try:
                proc = psutil.Process(pid)
                proc.terminate()
                proc.wait(timeout=5)
                killed.append(pid)
            except psutil.NoSuchProcess:
                continue
            except Exception as exc:
                logger.warning("终止 worker %s 失败: %s", pid, exc)
        return killed
    except ImportError:
        pass

    if sys.platform.startswith("win"):
        joined = ",".join(str(p) for p in pids)
        script = (
            "foreach ($p in @(%s)) { $proc = Get-Process -Id $p -ErrorAction SilentlyContinue; "
            "if ($proc) { Stop-Process -Id $p -Force; Write-Output $p } }" % joined
        )
        try:
            completed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", script],
                capture_output=True, text=True, timeout=60,
            )
            for line in (completed.stdout or "").split():
                if line.strip().isdigit():
                    killed.append(int(line.strip()))
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("PowerShell 清理 worker 失败: %s", exc)
        return killed

    import signal

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            killed.append(pid)
        except OSError:
            continue
    return killed


def sweep_stale_workers(*, listener_pid: int | None = None, dry_run: bool = False) -> dict[str, Any]:
    """枚举 → 分类 → （可选）清理。restart.sh 与 scripts/ops/orphan_workers.py 都走这里。"""
    result = classify_workers(list_processes(), listener_pid=listener_pid)
    if not dry_run and result["to_kill"]:
        result["killed"] = kill_processes(result["to_kill"])
        after = classify_workers(list_processes(), listener_pid=listener_pid)
        result["orphans_after"] = after["orphans"]
        result["remaining_orphans"] = len(after["orphans"])
    else:
        result["killed"] = []
        result["remaining_orphans"] = len(result["orphans"])
    return result
