"""重建本地 PIT 基本面面板（T28 阶段 B）：备份 → 单进程向量化重建 → 校验，失败可还原。

用法（venv）::

    .venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py            # 备份 + 重建 + 校验
    .venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --no-backup
    .venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --restore <_backup_目录>
    .venv/Scripts/python.exe scripts/ops/rebuild_pit_panel.py --verify-only   # 只读校验现有面板

纪律（都是踩过的坑）：
- **同一时间只允许一个构建**；停掉旧构建要连 python 子进程一起停（kill bash 包装不算）。
- 重建前必须备份 ``fundamentals_pit/{panel.parquet,meta.json}`` 到 ``_backup_<ts>/``：
  构建期间面板被覆盖，失败时唯一能回退的就是这份备份。
- 全程单进程 + 向量化（``build_pit_panel`` 内部已实现）；不要另起并发构建。
- 数据产物在仓库外（``G:/ptrade/data/``），不进 git。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pandas as pd  # noqa: E402

from quantgpt import fundamental_history as fh  # noqa: E402

DEFAULT_START = "20140101"
NEW_INDICATORS = [
    "revenue_ttm", "net_profit_ttm", "equity", "assets", "total_share",
    "nav", "equity_multiplier", "dupont_roe", "dupont_asset_turn", "yoy_asset", "yoy_equity",
]


def _log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _memory_mb() -> float | None:
    try:
        from quantgpt.memory_guard import available_memory_mb

        return available_memory_mb()
    except Exception as exc:  # 探测失败不阻断构建
        _log(f"内存探测失败: {exc}")
        return None


def _memory_heartbeat(stop: threading.Event) -> None:
    while not stop.wait(60.0):
        mb = _memory_mb()
        _log(f"存活检查：可用物理内存 {mb if mb is not None else '未知'} MB")


def backup_panel() -> Path:
    directory = fh.pit_dir()
    ts = time.strftime("%Y%m%d_%H%M%S")
    target = directory / f"_backup_{ts}"
    target.mkdir(parents=True, exist_ok=True)
    for name in ("panel.parquet", "meta.json"):
        src = directory / name
        if src.exists():
            shutil.copy2(src, target / name)
            _log(f"备份 {name} ({src.stat().st_size} 字节) → {target / name}")
        else:
            _log(f"警告：{src} 不存在，未备份")
    return target


def restore_backup(backup: Path) -> None:
    from quantgpt import pit_fundamentals as pf

    directory = fh.pit_dir()
    for name in ("panel.parquet", "meta.json"):
        src = backup / name
        if not src.exists():
            raise SystemExit(f"备份缺少 {src}")
        shutil.copy2(src, directory / name)
        _log(f"还原 {name} ← {src}")
    pf.clear_panel_cache()


def verify(start: str) -> dict:
    """只读校验：行数/码数/指标数、前视违规、新指标覆盖率（meta 口径）。"""
    panel = pd.read_parquet(fh.panel_path())
    meta = json.loads(fh.panel_meta_path().read_text(encoding="utf-8"))
    violations = int((panel["trade_date"] <= panel["ann_date"]).sum())
    window_floor = f"{start[:4]}0101"  # 覆盖率只看请求窗口内的报告期（更早的只是生效种子）
    out: dict = {
        "panel_rows": int(len(panel)),
        "codes": int(panel["code"].nunique()),
        "indicators": int(panel["indicator"].nunique()),
        "indicator_names": sorted(panel["indicator"].unique()),
        "window": [int(panel["trade_date"].min()), int(panel["trade_date"].max())],
        "meta_window": meta.get("window"),
        "meta_generated_at": meta.get("generated_at"),
        "future_lookahead_violations": violations,
        "report_periods": int(panel["report_period"].nunique()),
        "new_indicator_coverage": {},
    }
    for name in NEW_INDICATORS:
        rows = panel[panel["indicator"] == name]
        periods = meta.get("indicators", {}).get(name, {}).get("periods", {})
        in_window = {p: e for p, e in periods.items() if str(p) >= window_floor}
        vals = [e["coverage"] for e in in_window.values() if isinstance(e.get("coverage"), (int, float))]
        ok_periods = sum(1 for e in in_window.values() if e.get("usable"))
        out["new_indicator_coverage"][name] = {
            "panel_rows": int(len(rows)),
            "panel_codes": int(rows["code"].nunique()) if len(rows) else 0,
            "periods": len(periods),
            "in_window_periods": len(in_window),
            "usable_periods": ok_periods,
            "coverage_mean": (sum(vals) / len(vals)) if vals else None,
            "coverage_min": min(vals) if vals else None,
            "coverage_max": max(vals) if vals else None,
            "meta_values_ok": int(sum(e.get("values_ok", 0) for e in periods.values())),
        }
        info = out["new_indicator_coverage"][name]
        _log(
            f"{name}: 面板 {info['panel_rows']} 行 / {info['panel_codes']} 码 / "
            f"期次 {info['periods']}（窗口内 {info['in_window_periods']}，可用 {info['usable_periods']}）"
            f" 覆盖率均值 {info['coverage_mean']}"
        )
    return out



def main() -> int:
    parser = argparse.ArgumentParser(description="重建本地 PIT 基本面面板（备份→重建→校验）")
    parser.add_argument("--start", default=DEFAULT_START)
    parser.add_argument("--end", default=None, help="默认今天（面板窗口上限）")
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("--restore", default=None, help="从某个 _backup_ 目录还原后退出")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--out", default=None, help="校验结果 JSON 落盘路径（默认 reports/fundamentals/）")
    args = parser.parse_args()

    if args.restore:
        restore_backup(Path(args.restore))
        return 0

    if not args.verify_only:
        tmps = list(fh.pit_dir().glob("*.parquet.tmp"))
        if tmps:
            _log(f"警告：存在未完成的临时面板 {tmps}（可能另有构建在跑）")
        if not args.no_backup:
            backup = backup_panel()
            _log(f"备份目录：{backup}")
        _log(f"可用物理内存（构建前）：{_memory_mb()} MB")
        _log(f"开始重建 PIT：start={args.start} end={args.end or '今天'}（单进程向量化）")
        stop = threading.Event()
        heartbeat = threading.Thread(target=_memory_heartbeat, args=(stop,), daemon=True)
        heartbeat.start()
        started = time.time()
        try:
            built = fh.build_pit_panel(start=args.start, end=args.end)
        except BaseException as exc:  # 失败不吞：把原因与备份位置一起报出来
            stop.set()
            _log(f"构建失败：{type(exc).__name__}: {exc}")
            return 1
        stop.set()
        stats = built["stats"]
        _log(f"构建完成（{time.time() - started:.0f}s）：{stats}")
        _log(f"可用物理内存（构建后）：{_memory_mb()} MB")

    result = verify(args.start)
    _log(json.dumps({k: v for k, v in result.items() if k != "new_indicator_coverage"}, ensure_ascii=False))
    out_path = Path(args.out) if args.out else (
        Path(r"G:/ptrade/reports/fundamentals") / f"pit_rebuild_{time.strftime('%Y%m%d_%H%M%S')}.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    _log(f"校验结果 → {out_path}")
    if result["future_lookahead_violations"]:
        _log("校验失败：存在 trade_date <= ann_date 的前视违规")
        return 2
    missing = [n for n in NEW_INDICATORS if result["new_indicator_coverage"][n]["panel_rows"] == 0]
    if missing:
        _log(f"校验失败：新指标没有进面板 {missing}")
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
