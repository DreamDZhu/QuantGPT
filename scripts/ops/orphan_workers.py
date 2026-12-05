#!/usr/bin/env python
"""孤儿 spawn worker 的探测 / 清理 / 校验（T18b P1-1）。

T18 实测：``restart.sh`` 只按端口杀监听进程，worker 子进程活过了重启 —— 45 个 / 7.9GB，
把系统内存吃穿之后就是 P0-1（8 并发全失败、只能重启服务）。

用法：
    python scripts/ops/orphan_workers.py                        # 只报告（只读）
    python scripts/ops/orphan_workers.py --kill-stale           # 清理父进程已消失的 worker
    python scripts/ops/orphan_workers.py --check-listener PID   # 校验 worker 的父 PID == 监听 PID
    加 --json 输出机器可读结果

退出码：0 = 没有孤儿；2 = 仍有孤儿（或 worker 不属于该监听进程）；1 = 用法/枚举失败。
判定口径只在 quantgpt/worker_cleanup.py（纯函数，可单测）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 直接按路径跑（未 pip install -e .）时也能 import quantgpt
_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from quantgpt.worker_cleanup import classify_workers, format_report, sweep_stale_workers  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QuantGPT 孤儿 spawn worker 探测/清理")
    parser.add_argument("--kill-stale", action="store_true", help="终止父进程已消失的 spawn worker")
    parser.add_argument("--check-listener", type=int, default=None,
                        help="校验所有 spawn worker 的父 PID 等于这个监听 PID（restart.sh 用）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    listener = args.check_listener
    try:
        result = sweep_stale_workers(listener_pid=listener, dry_run=not args.kill_stale)
    except Exception as exc:  # 枚举失败不应把 restart.sh 带崩
        print(f"ERROR: 进程枚举失败: {exc}", file=sys.stderr)
        return 1

    remaining = int(result.get("remaining_orphans", len(result.get("orphans", []))))
    foreign = len(result.get("foreign", []))

    if args.json:
        slim = {
            "listener_pid": listener,
            "spawn_workers": result.get("total_spawn_workers", 0),
            "orphans": result.get("orphans", []),
            "foreign": foreign,
            "killed": result.get("killed", []),
            "remaining_orphans": remaining,
        }
        print(json.dumps(slim, ensure_ascii=False, indent=2))
    else:
        print(format_report(result, listener_pid=listener))
        if result.get("killed"):
            print(f"killed={result['killed']}")
        if foreign:
            print(f"WARN: {foreign} 个 spawn worker 属于别的进程（未处理）")

    if remaining:
        print(f"ORPHANS={remaining}", file=sys.stderr)
        return 2
    print(f"ORPHANS=0 listener_pid={listener if listener is not None else 'n/a'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
