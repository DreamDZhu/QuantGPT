"""T18 压力测试公共工具（只读压测，不改服务/数据/.env）。

用法：由 scripts/stress/t18_*.py 导入。证据统一写到 OUT_DIR（reports/stress/YYYYMMDD）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

BASE_URL = os.environ.get("QUANTGPT_BASE_URL", "http://127.0.0.1:8003")
OUT_DIR = Path(os.environ.get("STRESS_OUT_DIR", r"G:/ptrade/reports/stress/20261206"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

TERMINAL = ("completed", "failed", "cancelled", "iteration_completed")

DEFAULT_PROMPT = "rank(ts_delta(close, 20) / ts_shift(close, 20))"


def payload(prompt: str = DEFAULT_PROMPT, **overrides) -> dict:
    """基准压测载荷：hs300 + 上证指数 + 2023-01-01→2024-12-31 + 5 组/5 日持仓。"""
    body = {
        "prompt": prompt,
        "universe": "hs300",
        "benchmark": "sh000001",
        "start_date": "2023-01-01",
        "end_date": "2024-12-31",
        "n_groups": 5,
        "holding_period": 5,
        "lang": "zh",
    }
    body.update(overrides)
    return body


def latest_end_date() -> str | None:
    """读服务推导的最新数据日（不写死日期）。"""
    import requests

    try:
        r = requests.get(f"{BASE_URL}/api/v1/data-health/summary", timeout=30)
        r.raise_for_status()
        return r.json().get("default_end_date")
    except Exception:
        return None


def submit(client, body: dict) -> tuple[int, dict | None, float, str | None]:
    """POST /api/v1/auto_backtest → (http_status, json, 提交耗时, 错误文案)。"""
    import requests

    t0 = time.perf_counter()
    try:
        r = client.post(f"{BASE_URL}/api/v1/auto_backtest", json=body, timeout=60)
    except requests.RequestException as e:
        return 0, None, time.perf_counter() - t0, f"client_error: {type(e).__name__}: {e}"
    dt = time.perf_counter() - t0
    try:
        data = r.json()
    except ValueError:
        data = None
    detail = None
    if r.status_code >= 400:
        detail = (data or {}).get("detail") if isinstance(data, dict) else (r.text[:300] or None)
        if isinstance(detail, list):  # FastAPI 422 的 pydantic 错误数组
            detail = "; ".join(f"{e.get('loc')}: {e.get('msg')}" for e in detail)
    return r.status_code, data, dt, detail


def poll(client, task_id: str, timeout: float = 900.0, interval: float = 0.5) -> dict:
    """轮询任务直到终态。返回 {final_status, polls, http_codes, error, result_brief}。"""
    polls = 0
    codes: list[int] = []
    last_error = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"{BASE_URL}/api/v1/tasks/{task_id}", timeout=30)
        polls += 1
        codes.append(r.status_code)
        if r.status_code >= 400:
            last_error = f"HTTP {r.status_code}: {r.text[:200]}"
            time.sleep(interval)
            continue
        data = r.json()
        status = data.get("status")
        if status in TERMINAL:
            result = data.get("result") or {}
            brief = {}
            if isinstance(result, dict):
                bs = result.get("backtest_summary") or {}
                brief = {
                    "report_status": result.get("report_status"),
                    "report_url": result.get("report_url"),
                    "expression": result.get("expression") or data.get("expression"),
                    "ic": bs.get("ic_mean") or bs.get("ic"),
                    "sharpe": bs.get("sharpe"),
                }
            return {
                "final_status": status,
                "polls": polls,
                "http_codes": sorted(set(codes)),
                "error": data.get("error") or last_error,
                "brief": brief,
            }
        time.sleep(interval)
    return {
        "final_status": "timeout",
        "polls": polls,
        "http_codes": sorted(set(codes)),
        "error": f"轮询超时 {timeout}s",
        "brief": {},
    }


def run_task(client, body: dict, timeout: float = 900.0) -> dict:
    """提交 + 轮询一个任务，返回完整记录（含端到端耗时）。"""
    t0 = time.perf_counter()
    status, data, submit_dt, err = submit(client, body)
    rec = {
        "submit_http": status,
        "submit_seconds": round(submit_dt, 3),
        "task_id": (data or {}).get("task_id"),
        "submit_error": err,
        "task_started_at": time.time(),
    }
    if status != 202 or not rec["task_id"]:
        rec.update({"final_status": "submit_rejected", "e2e_seconds": round(time.perf_counter() - t0, 3),
                    "polls": 0, "http_codes": [status], "error": err, "brief": {}})
        return rec
    pr = poll(client, rec["task_id"], timeout=timeout)
    rec.update(pr)
    rec["e2e_seconds"] = round(time.perf_counter() - t0, 3)
    rec["finished_at"] = time.time()
    return rec


def pct(values: list[float], p: float) -> float | None:
    """线性插值分位数（stdlib）。"""
    if not values:
        return None
    vs = sorted(values)
    if len(vs) == 1:
        return vs[0]
    k = (len(vs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(vs) - 1)
    frac = k - lo
    return round(vs[lo] * (1 - frac) + vs[hi] * frac, 3)


def summarize(records: list[dict]) -> dict:
    ok = [r for r in records if r["final_status"] == "completed"]
    bad = [r for r in records if r["final_status"] != "completed"]
    e2e = [r["e2e_seconds"] for r in ok]
    submits = [r["submit_seconds"] for r in records]
    codes: dict[str, int] = {}
    for r in records:
        key = f"submit_{r['submit_http']}"
        codes[key] = codes.get(key, 0) + 1
        if r["final_status"] != "completed":
            key = f"task_{r['final_status']}"
            codes[key] = codes.get(key, 0) + 1
    return {
        "n": len(records),
        "completed": len(ok),
        "not_completed": len(bad),
        "success_rate_pct": round(100.0 * len(ok) / len(records), 2) if records else None,
        "submit_seconds_p50": pct(submits, 0.5),
        "submit_seconds_p95": pct(submits, 0.95),
        "e2e_seconds_min": min(e2e) if e2e else None,
        "e2e_seconds_p50": pct(e2e, 0.5),
        "e2e_seconds_p95": pct(e2e, 0.95),
        "e2e_seconds_max": max(e2e) if e2e else None,
        "wall_seconds": None,
        "error_codes": codes,
        "errors": [r["error"] for r in bad if r.get("error")],
    }


# ---------------- 进程内存（PowerShell，不依赖 psutil） ----------------

_PS_SNAPSHOT = r"""
$conns = Get-NetTCPConnection -LocalPort 8003 -State Listen -ErrorAction SilentlyContinue
$pids = @($conns | ForEach-Object { $_.OwningProcess } | Select-Object -Unique)
$all = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Select-Object ProcessId, ParentProcessId, CommandLine, WorkingSetSize
$tree = @()
foreach ($p in $all) {
  if ($pids -contains $p.ProcessId) { $tree += $p }
}
# 遍历必须双向：向上收父进程（venv 启动器），向下收 multiprocessing spawn worker。
# 只向上走的旧写法会把 worker 全部漏掉，tree_rss 只剩主进程（已在 20261206 证据中复现）。
$changed = $true
$guard = 0
while ($changed -and $guard -lt 12) {
  $guard++
  $changed = $false
  foreach ($p in $all) {
    if ($tree.ProcessId -notcontains $p.ProcessId -and
        ($tree.ParentProcessId -contains $p.ProcessId -or $tree.ProcessId -contains $p.ParentProcessId)) {
      $tree += $p; $changed = $true
    }
  }
}
$out = [pscustomobject]@{
  listeners = $pids
  server_rss_mb = [math]::Round(((Get-Process -Id $pids -ErrorAction SilentlyContinue | Measure-Object WorkingSet64 -Sum).Sum) / 1MB, 1)
  tree_rss_mb = [math]::Round(((($tree | Measure-Object WorkingSetSize -Sum).Sum)) / 1MB, 1)
  all_python_rss_mb = [math]::Round(((($all | Measure-Object WorkingSetSize -Sum).Sum)) / 1MB, 1)
  all_python_count = (($all | Measure-Object).Count)
  procs = $tree | ForEach-Object { [pscustomobject]@{ pid = $_.ProcessId; parent = $_.ParentProcessId; rss_mb = [math]::Round($_.WorkingSetSize / 1MB, 1); cmd = (($_.CommandLine -as [string]) -replace '\s+', ' ') } }
  free_phys_mb = [math]::Round(((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1KB), 1)
  total_phys_mb = [math]::Round(((Get-CimInstance Win32_OperatingSystem).TotalVisibleMemorySize / 1KB), 1)
  loaded = (($all | Measure-Object).Count)
}
$out | ConvertTo-Json -Depth 5 -Compress
"""


def memory_snapshot() -> dict:
    """服务进程树 RSS（MB）+ 系统可用内存。PowerShell 失败时返回 available=False，不抛异常。"""
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _PS_SNAPSHOT],
            capture_output=True, text=True, timeout=60,
        )
        raw = (p.stdout or "").strip()
        if not raw:
            return {"available": False, "reason": (p.stderr or "empty output")[:300]}
        data = json.loads(raw)
        data["available"] = True
        data["ts"] = time.time()
        return data
    except Exception as e:  # 探针失败只记 available=False，绝不影响压测本身
        return {"available": False, "reason": f"{type(e).__name__}: {e}"}


def write_json(name: str, obj) -> Path:
    path = OUT_DIR / name
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[written] {path}")
    return path


def append_log(name: str, line: str) -> None:
    (OUT_DIR / name).open("a", encoding="utf-8").write(line.rstrip() + "\n")
    print(line.rstrip())


def write_csv(name: str, rows: list[dict]) -> Path:
    import csv

    path = OUT_DIR / name
    if not rows:
        path.write_text("", encoding="utf-8")
        return path
    fields: list[str] = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v)
                        for k, v in r.items()})
    print(f"[written] {path}")
    return path


def make_client():
    import requests

    s = requests.Session()
    s.headers["User-Agent"] = "quantgpt-t18-stress/1.0"
    return s


def wait_for_report(client, task_id: str, timeout: float = 180.0, interval: float = 5.0) -> str | None:
    """任务 completed 后报告仍在后台渲染：轮询到 report_url 出现（超时返回 None）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = client.get(f"{BASE_URL}/api/v1/tasks/{task_id}", timeout=30).json()
        except Exception:
            data = None
        url = ((data or {}).get("result") or {}).get("report_url")
        if url:
            return url
        time.sleep(interval)
    return None


def main_guard() -> None:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
