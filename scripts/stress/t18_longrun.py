"""T18-B 长区间稳定性：hs300 + sh000001，2014-01-01 → 最新数据日，串行 3 次。

记录：每次 E2E 耗时、每次前后的服务进程树 RSS（MB）、系统可用内存。
判据（来自计划）：耗时差异 >30% 或 RSS 增长 >20% 记为问题。
结束日不写死：运行时读 GET /api/v1/data-health/summary 的 default_end_date。

输出：longrun_results.json / longrun.log
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

RUNS = 3
GAP = 12.0
TASK_TIMEOUT = 1800.0


def main() -> int:
    C.main_guard()
    client = C.make_client()
    end = C.latest_end_date()
    if not end:
        print("无法从 /api/v1/data-health/summary 取 default_end_date")
        return 2
    body = C.payload(start_date="2014-01-01", end_date=end)
    C.append_log("longrun.log", f"# {time.strftime('%Y-%m-%d %H:%M:%S')} 长区间 {RUNS} 次: {body}")

    runs = []
    mem_first = None
    mem_last = None
    for i in range(RUNS):
        before = C.memory_snapshot()
        if mem_first is None:
            mem_first = before
        t0 = time.perf_counter()
        rec = C.run_task(client, body, timeout=TASK_TIMEOUT)
        dur = round(time.perf_counter() - t0, 2)
        after = C.memory_snapshot()
        mem_last = after
        # 报告是后台渲染的：completed 时可能仍是 generating，这里再等它 ready（最多 180s）
        url = (rec.get("brief") or {}).get("report_url")
        if rec.get("final_status") == "completed" and not url:
            tid = rec.get("task_id")
            deadline = time.time() + 180
            while time.time() < deadline:
                time.sleep(5)
                try:
                    d = client.get(f"{C.BASE_URL}/api/v1/tasks/{tid}", timeout=30).json()
                except Exception:
                    continue
                url = (d.get("result") or {}).get("report_url")
                if url:
                    break
        after_report = C.memory_snapshot()
        rep = None
        if url:
            try:
                r = client.get(f"{C.BASE_URL}{url}", timeout=60)
                rep = {"http": r.status_code, "bytes": len(r.content), "report_url": url}
            except Exception as e:
                rep = {"http": 0, "error": str(e), "report_url": url}
        else:
            rep = {"http": None, "report_url": None, "note": "180s 内未取得 report_url"}
        entry = {
            "run": i + 1,
            "payload": body,
            "task_id": rec.get("task_id"),
            "final_status": rec.get("final_status"),
            "e2e_seconds": rec.get("e2e_seconds"),
            "wall_seconds": dur,
            "error": rec.get("error"),
            "expression_used": rec.get("brief", {}).get("expression"),
            "ic": rec.get("brief", {}).get("ic"),
            "report": rep,
            "memory_before": before,
            "memory_after": after,
            "memory_after_report_ready": after_report,
        }
        runs.append(entry)
        rss_b = before.get("tree_rss_mb")
        rss_a = after.get("tree_rss_mb")
        C.append_log(
            "longrun.log",
            f"run {i+1}: status={entry['final_status']} e2e={entry['e2e_seconds']}s "
            f"RSS {rss_b}→{rss_a}MB (Δ={None if not isinstance(rss_b,(int,float)) or not rss_b else round(100*(rss_a-rss_b)/rss_b,1)}%) "
            f"report={rep} err={entry['error']}",
        )
        if i != RUNS - 1:
            time.sleep(GAP)

    durs = [r["e2e_seconds"] for r in runs if r["final_status"] == "completed" and r["e2e_seconds"]]
    spread = None
    dur_flag = False
    if len(durs) >= 2 and min(durs) > 0:
        spread = round(100.0 * (max(durs) - min(durs)) / min(durs), 1)
        dur_flag = spread > 30.0
    rss0 = mem_first.get("tree_rss_mb") if mem_first else None
    rssN = mem_last.get("tree_rss_mb") if mem_last else None
    rss_growth = None
    rss_flag = False
    if isinstance(rss0, (int, float)) and rss0 > 0 and isinstance(rssN, (int, float)):
        rss_growth = round(100.0 * (rssN - rss0) / rss0, 1)
        rss_flag = rss_growth > 20.0
    out = {
        "runs": runs,
        "durations_seconds": durs,
        "duration_spread_pct": spread,
        "duration_flag_over_30pct": dur_flag,
        "rss_first_mb": rss0,
        "rss_last_mb": rssN,
        "rss_growth_pct": rss_growth,
        "rss_flag_over_20pct": rss_flag,
        "completed": sum(1 for r in runs if r["final_status"] == "completed"),
        "total": len(runs),
    }
    C.write_json("longrun_results.json", out)
    print(f"耗时={durs} 离散度={spread}% (>30% 判定={dur_flag})")
    print(f"RSS {rss0}→{rssN}MB 增长={rss_growth}% (>20% 判定={rss_flag})")
    return 0 if (out["completed"] == RUNS and not dur_flag and not rss_flag) else 1


if __name__ == "__main__":
    raise SystemExit(main())
