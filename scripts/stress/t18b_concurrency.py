"""T18b 并发冒烟：一轮 N 并发，同时记录成功率、内存水位与残留 worker。

和 t18_concurrency.py 的区别只有一处：载荷区间可调。T18 用的是 2023-01-01→2024-12-31
（hs300 300 码，单个 worker ~450MB）；本机内存被 stockdb 等常驻进程吃掉时，
短区间那轮用来验证「并发正确性 + 池自愈 + 内存闸门」本身，长区间那轮用来复现 T18 条件。

用法（服务已在 127.0.0.1:8003 运行）：
    .venv/Scripts/python.exe scripts/stress/t18b_concurrency.py
    SMOKE_LEVELS=8 SMOKE_START=2023-01-01 SMOKE_END=2024-12-31 .venv/Scripts/python.exe scripts/stress/t18b_concurrency.py

只读压测：不改服务、数据、.env。证据写到 reports/stress/YYYYMMDD/t18b_concurrency_*.json。
"""
from __future__ import annotations

import concurrent.futures as _futures
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

LEVELS = [int(x) for x in os.environ.get("SMOKE_LEVELS", "8").split(",") if x.strip()]
GAP_SECONDS = float(os.environ.get("SMOKE_GAP", "12"))
TASK_TIMEOUT = float(os.environ.get("SMOKE_TASK_TIMEOUT", "900"))
START_DATE = os.environ.get("SMOKE_START", "2023-01-01")
END_DATE = os.environ.get("SMOKE_END", "2023-03-31")
UNIVERSE = os.environ.get("SMOKE_UNIVERSE", "hs300")
LABEL = os.environ.get("SMOKE_LABEL", "short")
LOG_NAME = f"t18b_concurrency_{LABEL}.log"
JSON_NAME = f"t18b_concurrency_{LABEL}.json"


def now_str() -> str:
    return dt.datetime.now().strftime("%H:%M:%S")


def worker_state() -> dict:
    """调用运维脚本（判定口径只在 quantgpt/worker_cleanup.py）。"""
    repo = Path(__file__).resolve().parents[2]
    py = sys.executable
    try:
        p = subprocess.run(
            [py, str(repo / "scripts" / "ops" / "orphan_workers.py"), "--json"],
            capture_output=True, text=True, timeout=90,
        )
        try:
            parsed = json.loads(p.stdout or "")
        except ValueError:
            parsed = {"stdout": (p.stdout or "")[:300], "stderr": (p.stderr or "")[:300]}
        return {"exit_code": p.returncode, **parsed}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def main() -> int:
    C.main_guard()
    client = C.make_client()
    body = C.payload(start_date=START_DATE, end_date=END_DATE, universe=UNIVERSE)
    all_results: dict = {
        "started_at": time.time(),
        "base_url": C.BASE_URL,
        "payload": body,
        "levels": LEVELS,
        "gap_seconds": GAP_SECONDS,
        "task_timeout": TASK_TIMEOUT,
        "rounds": [],
    }

    for level in LEVELS:
        C.append_log(LOG_NAME, f"[{now_str()}] ===== level={level} start =====")
        C.append_log(LOG_NAME, f"[{now_str()}] payload={body}")
        before_mem = C.memory_snapshot()
        before_workers = worker_state()
        C.append_log(
            LOG_NAME,
            "[mem-before] "
            + (
                f"free_phys={before_mem.get('free_phys_mb')}MB tree_rss={before_mem.get('tree_rss_mb')}MB "
                f"all_python={before_mem.get('all_python_rss_mb')}MB/{before_mem.get('all_python_count')}"
                if before_mem.get("available")
                else f"unavailable: {before_mem.get('reason')}"
            ),
        )
        C.append_log(LOG_NAME, f"[workers-before] {before_workers}")

        t0 = time.perf_counter()
        records: list[dict] = []
        with _futures.ThreadPoolExecutor(max_workers=level) as pool:
            futures = [pool.submit(C.run_task, client, body, TASK_TIMEOUT) for _ in range(level)]
            for fut in _futures.as_completed(futures):
                records.append(fut.result())
        wall = round(time.perf_counter() - t0, 3)

        records.sort(key=lambda r: str(r.get("task_id") or ""))
        after_workers = worker_state()
        after_mem = C.memory_snapshot()
        s = C.summarize(records)
        s.update({
            "level": level,
            "wall_seconds": wall,
            "throughput_tasks_per_min": round(60.0 * len(records) / wall, 2) if wall > 0 else None,
            "workers_before": before_workers,
            "workers_after": after_workers,
            "mem_before": before_mem,
            "mem_after": after_mem,
        })
        all_results["rounds"].append(s)

        C.append_log(
            LOG_NAME,
            f"[{now_str()}] level={level} n={s['n']} completed={s['completed']} "
            f"success={s['success_rate_pct']}% wall={wall}s e2e_p50={s['e2e_seconds_p50']}s "
            f"max={s['e2e_seconds_max']}s codes={s['error_codes']}",
        )
        for r in records:
            C.append_log(
                LOG_NAME,
                f"  task={r.get('task_id')} submit_http={r.get('submit_http')} "
                f"final={r.get('final_status')} e2e={r.get('e2e_seconds')}s "
                f"err={(str(r.get('error'))[:160] if r.get('error') else '')}",
            )
        C.append_log(LOG_NAME, f"[workers-after] {after_workers}")
        C.append_log(
            LOG_NAME,
            "[mem-after] "
            + (
                f"free_phys={after_mem.get('free_phys_mb')}MB tree_rss={after_mem.get('tree_rss_mb')}MB "
                f"all_python={after_mem.get('all_python_rss_mb')}MB/{after_mem.get('all_python_count')}"
                if after_mem.get("available")
                else f"unavailable: {after_mem.get('reason')}"
            ),
        )
        if level != LEVELS[-1]:
            C.append_log(LOG_NAME, f"[{now_str()}] sleeping {GAP_SECONDS}s before next level")
            time.sleep(GAP_SECONDS)

    all_results["finished_at"] = time.time()
    C.write_json(JSON_NAME, all_results)
    for s in all_results["rounds"]:
        print(
            f"level={s['level']} completed={s['completed']}/{s['n']} "
            f"success={s['success_rate_pct']}% wall={s['wall_seconds']}s e2e_p50={s['e2e_seconds_p50']}s"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
