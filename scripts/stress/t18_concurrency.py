"""T18-A 并发压测：POST /api/v1/auto_backtest 并发 1/2/4/8。

载荷固定：hs300 + sh000001 + 2023-01-01→2024-12-31 + n_groups=5 + holding_period=5。
每轮之间 sleep GAP 秒（默认 12 ≥ 计划要求的 10s）。只读，不改服务/数据/.env。

输出：reports/stress/20261206/concurrency_results.json / concurrency_records.csv / stress_concurrency.log
"""
from __future__ import annotations

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

# 复现：STRESS_LEVELS="1,2,4,8"（默认全档）；单档复跑用 STRESS_LEVELS="8" +
# STRESS_OUT_SUFFIX="_rerun8" 写独立文件，不覆盖首轮证据。
LEVELS = [int(x) for x in os.environ.get("STRESS_LEVELS", "1,2,4,8").split(",") if x.strip()]
SUFFIX = os.environ.get("STRESS_OUT_SUFFIX", "")
GAP = float(os.environ.get("STRESS_GAP", "12"))
TASK_TIMEOUT = 900.0


def run_level(client, level: int) -> dict:
    mem_before = C.memory_snapshot()
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=level) as ex:
        recs = list(ex.map(lambda i: C.run_task(client, C.payload(), timeout=TASK_TIMEOUT), range(level)))
    wall = round(time.perf_counter() - t0, 2)
    mem_after = C.memory_snapshot()
    stats = C.summarize(recs)
    stats["concurrency"] = level
    stats["wall_seconds"] = wall
    stats["throughput_tasks_per_min"] = round(60.0 * stats["completed"] / wall, 2) if wall and stats["completed"] else 0
    stats["memory_before"] = mem_before
    stats["memory_after"] = mem_after
    for i, r in enumerate(recs):
        r["concurrency_level"] = level
        r["slot"] = i
    return {"stats": stats, "records": recs}


def main() -> int:
    C.main_guard()
    log_name = f"stress_concurrency{SUFFIX}.log"
    client = C.make_client()
    health = client.get(f"{C.BASE_URL}/api/v1/health", timeout=15).json()
    C.append_log(log_name, f"# {time.strftime('%Y-%m-%d %H:%M:%S')} 起始 health={health} levels={LEVELS}")
    C.append_log(log_name, f"# payload={C.payload()}")

    results = []
    all_records = []
    for level in LEVELS:
        C.append_log(log_name, f"=== 并发 {level} 开始 {time.strftime('%H:%M:%S')} ===")
        out = run_level(client, level)
        results.append(out["stats"])
        all_records.extend(out["records"])
        s = out["stats"]
        C.append_log(
            log_name,
            f"并发 {level}: n={s['n']} completed={s['completed']} 成功率={s['success_rate_pct']}% "
            f"E2E P50={s['e2e_seconds_p50']}s P95={s['e2e_seconds_p95']}s max={s['e2e_seconds_max']}s "
            f"提交 P50={s['submit_seconds_p50']}s 轮内耗时={s['wall_seconds']}s "
            f"错误码={s['error_codes']} RSS {s['memory_before'].get('tree_rss_mb')}→{s['memory_after'].get('tree_rss_mb')}MB "
            f"freeMB {s['memory_before'].get('free_phys_mb')}→{s['memory_after'].get('free_phys_mb')}",
        )
        for r in out["records"]:
            C.append_log(
                log_name,
                f"  - slot={r['slot']} http={r['submit_http']} status={r['final_status']} "
                f"e2e={r['e2e_seconds']}s task={r['task_id']} err={r.get('error')}",
            )
        if level != LEVELS[-1]:
            time.sleep(GAP)

    total = C.summarize(all_records)
    payload_meta = {"levels": LEVELS, "gap_seconds": GAP, "payload": C.payload(),
                    "health_at_start": health, "overall": total, "per_level": results}
    C.write_json(f"concurrency_results{SUFFIX or '_first'}.json", payload_meta)
    C.write_csv(f"concurrency_records{SUFFIX or '_first'}.csv", all_records)
    print("\n=== 汇总 ===")
    for s in results:
        print(f"并发 {s['concurrency']}: 成功率 {s['success_rate_pct']}% P50 {s['e2e_seconds_p50']}s "
              f"P95 {s['e2e_seconds_p95']}s 错误码 {s['error_codes']}")
    print(f"整体: {total['completed']}/{total['n']} 成功, 错误码 {total['error_codes']}")
    return 0 if total["success_rate_pct"] == 100.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
