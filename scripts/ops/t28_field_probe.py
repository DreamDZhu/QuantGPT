"""T28 阶段 B/C 真实验收探针：字段型因子必须 completed，且取源计划里没有备用源字段。

跑法（服务必须在 8003 上、PIT 面板已重建）::

    .venv/Scripts/python.exe scripts/ops/t28_field_probe.py
    .venv/Scripts/python.exe scripts/ops/t28_field_probe.py --universe hs300 \
        --start 2023-01-01 --end 2023-06-30

为什么需要它：计划 §6 的验收不是「单测绿」而是「真实回测不再整批回退 baostock」。
每条表达式都读任务 params 里的 ``fundamentals_plan``（提交前预检写下的三分组），
`fields_baostock` 非空就是回归。只读 API，不改数据、不重启服务。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:8003"
#: 阶段 B/C 要打通的字段（计划 §6 验收清单里的四条）
DEFAULT_EXPRESSIONS = [
    "rank(revenue)",
    "rank(ps)",
    "rank(nav)",
    "rank(equity_multiplier)",
]
TERMINAL = {"completed", "failed", "cancelled", "error"}


def _http_json(method: str, url: str, payload: dict | None = None, timeout: float = 60.0):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise SystemExit(f"{url} 不是 JSON：{raw[:200]}")


def _submit(base: str, expression: str, universe: str, start: str, end: str) -> str:
    body = {"prompt": expression, "universe": universe, "start_date": start, "end_date": end}
    try:
        result = _http_json("POST", f"{base}/api/v1/auto_backtest", body)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"提交被拒 {exc.code}: {expression} → {detail[:400]}")
    task_id = result.get("task_id")
    if not task_id:
        raise SystemExit(f"提交没有返回 task_id: {result}")
    return str(task_id)


def _poll(base: str, task_id: str, budget: float) -> dict:
    deadline = time.time() + budget
    last_status = ""
    while time.time() < deadline:
        task = _http_json("GET", f"{base}/api/v1/tasks/{task_id}")
        status = str(task.get("status", ""))
        if status != last_status:
            print(f"    {task_id[:8]} status={status}", flush=True)
            last_status = status
        if status in TERMINAL:
            return task
        time.sleep(3.0)
    raise SystemExit(f"任务 {task_id} 在 {budget}s 内没有结束")


def _plan_of(task: dict) -> dict:
    params = task.get("params") or {}
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except json.JSONDecodeError:
            params = {}
    return params.get("fundamentals_plan") or {}


def _ic_of(task: dict) -> dict:
    result = task.get("result") or {}
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except json.JSONDecodeError:
            result = {}
    summary = result.get("backtest_summary") or {}
    out = {}
    for key in ("ic_mean", "icir", "rank_ic_mean", "long_short_sharpe"):
        if key in summary:
            out[key] = summary.get(key)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="T28 阶段 B/C 字段型因子真实验收")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--universe", default="hs300")
    parser.add_argument("--start", default="2023-01-01")
    parser.add_argument("--end", default="2023-06-30")
    parser.add_argument("--budget", type=float, default=900.0, help="单条任务的等待上限（秒）")
    parser.add_argument("--expression", action="append", default=None,
                        help="覆盖默认表达式清单（可重复）")
    args = parser.parse_args()

    health = _http_json("GET", f"{args.base}/api/v1/health", timeout=15.0)
    if health.get("status") != "ok":
        raise SystemExit(f"服务不健康：{health}")

    expressions = args.expression or DEFAULT_EXPRESSIONS
    rows: list[dict] = []
    for expression in expressions:
        print(f"[t28-probe] submit {expression!r} universe={args.universe} {args.start}→{args.end}",
              flush=True)
        started = time.time()
        task_id = _submit(args.base, expression, args.universe, args.start, args.end)
        task = _poll(args.base, task_id, args.budget)
        plan = _plan_of(task)
        row = {
            "expression": expression,
            "task_id": task_id,
            "status": task.get("status"),
            "seconds": round(time.time() - started, 1),
            "fields_baostock": list(plan.get("fields_baostock") or []),
            "fields_pit": list(plan.get("fields_pit") or []),
            "fields_local_derived": list(plan.get("fields_local_derived") or []),
            "pit_inputs": list(plan.get("pit_inputs") or []),
            "metrics": _ic_of(task),
            "error": task.get("error"),
        }
        rows.append(row)
        print(f"    plan: pit={row['fields_pit']} local={row['fields_local_derived']} "
              f"baostock={row['fields_baostock']} pit_inputs={row['pit_inputs']}", flush=True)
        if row["metrics"]:
            print(f"    metrics: {row['metrics']}", flush=True)

    print("\n[t28-probe] 汇总")
    failures = []
    for row in rows:
        ok = row["status"] == "completed" and not row["fields_baostock"]
        print(f"  {'OK ' if ok else 'BAD'} {row['expression']:<32} status={row['status']} "
              f"{row['seconds']}s baostock={row['fields_baostock']}")
        if not ok:
            failures.append(row)
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    if failures:
        print(f"[t28-probe] 失败 {len(failures)} 条（status 不是 completed 或 fields_baostock 非空）")
        return 3
    print(f"[t28-probe] 全部 {len(rows)} 条 completed，fields_baostock 均为空")
    return 0


if __name__ == "__main__":
    sys.exit(main())
