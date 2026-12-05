"""T18 内存/孤儿 worker 复核（只读探针，修好 _common.memory_snapshot 之后跑）。

证据：
1) memory_snapshot_after_fix.json —— 修正进程树遍历后的服务进程树 RSS（含 multiprocessing worker）
2) orphan_recheck.txt —— 当前仍存活的、父进程已死的 spawn worker（P1 泄漏现场证据）
"""
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, r"G:/ptrade/tools/QuantGPT/scripts/stress")
import _common as C  # noqa: E402

OUT = Path(r"G:/ptrade/reports/stress/20261206")

PS_ORPHAN = r"""
$all = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
  Select-Object ProcessId, ParentProcessId, CreationDate, WorkingSetSize, CommandLine
$alive = (Get-Process -ErrorAction SilentlyContinue).Id
$rows = @()
foreach ($p in $all) {
  $parentAlive = $alive -contains $p.ParentProcessId
  $isWorker = ($p.CommandLine -as [string]) -match 'multiprocessing'
  if ($isWorker -and -not $parentAlive) {
    $rows += [pscustomobject]@{ pid=$p.ProcessId; ppid=$p.ParentProcessId;
      created=$p.CreationDate.ToString('MM-dd HH:mm:ss');
      rss_mb=[math]::Round($p.WorkingSetSize/1MB,1) }
  }
}
[pscustomobject]@{
  orphan_workers = $rows
  orphan_count = $rows.Count
  orphan_rss_mb = [math]::Round((($rows | Measure-Object rss_mb -Sum).Sum),1)
  all_python_count = $all.Count
  all_python_rss_mb = [math]::Round(((($all | Measure-Object WorkingSetSize -Sum).Sum))/1MB,1)
  free_phys_mb = [math]::Round(((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1KB),1)
} | ConvertTo-Json -Depth 5 -Compress
"""

snap = C.memory_snapshot()
snap["note"] = "进程树遍历已修（向下收 worker）；对比 00:4x-01:0x 证据中 tree_rss 只含主进程的旧口径"
(OUT / "memory_snapshot_after_fix.json").write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")

p = subprocess.run(["powershell", "-NoProfile", "-Command", PS_ORPHAN], capture_output=True, text=True, timeout=120)
orph = json.loads((p.stdout or "").strip() or "{}")
(OUT / "orphan_recheck.json").write_text(json.dumps(orph, ensure_ascii=False, indent=2), encoding="utf-8")

lines = [f"# {time.strftime('%Y-%m-%d %H:%M:%S')} 孤儿 worker 复核（父进程已死的 multiprocessing spawn worker）"]
lines.append(f"orphans={orph.get('orphan_count')} orphan_rss_mb={orph.get('orphan_rss_mb')}")
for r in (orph.get("orphan_workers") or []):
    lines.append(f"  pid={r['pid']} ppid={r['ppid']} alive_parent=False created={r['created']} rss_mb={r['rss_mb']}")
lines.append(f"all_python_count={orph.get('all_python_count')} all_python_rss_mb={orph.get('all_python_rss_mb')} free_phys_mb={orph.get('free_phys_mb')}")
tree = snap.get("procs") or []
lines.append(f"server_tree_procs={len(tree)} tree_rss_mb={snap.get('tree_rss_mb')} server_rss_mb={snap.get('server_rss_mb')}")
for r in tree:
    lines.append(f"  pid={r['pid']} ppid={r['parent']} rss_mb={r['rss_mb']} cmd={str(r['cmd'])[:80]}")
(OUT / "orphan_recheck.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
print("\n".join(lines))
