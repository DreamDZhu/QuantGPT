"""T33：PIT 面板维护统一 CLI。

用法（venv）::

    .venv/Scripts/python.exe -m quantgpt.pit_maintenance                     # 默认增量
    .venv/Scripts/python.exe -m quantgpt.pit_maintenance --incremental --dry-run
    .venv/Scripts/python.exe -m quantgpt.pit_maintenance --verify --json
    .venv/Scripts/python.exe -m quantgpt.pit_maintenance --full             # = scripts/ops/rebuild_pit_panel.py
    .venv/Scripts/python.exe -m quantgpt.pit_maintenance --restore <_backup_目录>

退出码（统一，调度/脚本可以据此判断）::

    0  成功，或本轮没有新公告（skip）
    2  有错误（无基线面板、派生为空、写盘失败、校验不通过、全量重建失败）
    3  参数冲突，或构建锁被占用（.build.lock 存在，不并发）

边界：本模块只做维护动作，**不接调度**（T34 才挂进 sync_orchestrator），不改数据源/.env，
不改 PIT 派生公式（全量口径在 ``fundamental_history.build_pit_panel``，增量口径在
``pit_incremental``，两者共用同一套公式与覆盖率定义）。
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from datetime import date as _date
from pathlib import Path
from typing import Any

import pandas as pd

from . import fundamental_history as fh
from . import pit_incremental as pi

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_CONFIG = 3

DEFAULT_FULL_START = "20140101"
REBUILD_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ops" / "rebuild_pit_panel.py"

_MODES = ("incremental", "full", "verify", "restore")


class _UsageError(Exception):
    """参数错误：统一走退出码 3。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # argparse 默认 exit(2)，这里改成 3
        raise _UsageError(message)


def _ensure_logging() -> None:
    """统一日志：一条带时间戳的行，CLI 与调度里都一样。"""
    target = logging.getLogger("quantgpt")
    if getattr(target, "_pit_maintenance_handler", None) is not None:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s",
                                           datefmt="%H:%M:%S"))
    target.addHandler(handler)
    target.setLevel(min(target.level or logging.INFO, logging.INFO))
    target._pit_maintenance_handler = handler  # type: ignore[attr-defined]


def build_parser() -> _Parser:
    parser = _Parser(prog="python -m quantgpt.pit_maintenance",
                     description="PIT 面板维护：增量 / 全量 / 校验 / 还原（只读模式不改数据）")
    parser.add_argument("--incremental", action="store_true", help="增量构建（默认动作）")
    parser.add_argument("--full", action="store_true",
                        help="全量重建（复用 scripts/ops/rebuild_pit_panel.py：备份→重建→校验，约 65 分钟）")
    parser.add_argument("--verify", action="store_true", help="只读校验面板与 meta 的一致性")
    parser.add_argument("--restore", default=None, metavar="BACKUP_DIR", help="从某个 _backup_ 目录还原后退出")
    parser.add_argument("--dry-run", action="store_true", help="只算不写（仅配合 --incremental）")
    parser.add_argument("--end", default=None, help="窗口上限 yyyymmdd（默认今天）")
    parser.add_argument("--start", default=None, help="--full 的重建起点（默认 20140101）")
    parser.add_argument("--json", action="store_true", help="把完整结果 JSON 打到 stdout")
    parser.add_argument("--log-file", default=None, help="同时把日志追加到该文件")
    return parser


def _resolve_mode(args: argparse.Namespace) -> str:
    chosen = [m for m in _MODES if getattr(args, m) not in (None, False)]
    if len(chosen) > 1:
        raise _UsageError(f"模式互斥，只能选一个：{chosen}")
    if args.dry_run and (args.full or args.verify or args.restore):
        raise _UsageError("--dry-run 只适用于 --incremental（其它模式本来就不写面板）")
    if chosen:
        return chosen[0]
    return "incremental"


def _emit(result: dict[str, Any], *, as_json: bool) -> None:
    summary = {k: v for k, v in result.items()
              if k in {"mode", "ok", "skipped", "dry_run", "error", "reason", "rows_added", "rows_removed",
                       "panel_rows_before", "panel_rows_after", "affected_pairs", "new_codes",
                       "skipped_later_announcement_pairs", "coverage_updated", "watermark_before",
                       "watermark_after", "calendar_source", "elapsed_seconds", "restored",
                       "hard_failures", "warnings"}}
    summary["affected_pairs"] = summary.get("affected_pairs", [])[:10]
    logger.info("结果摘要: %s", json.dumps(summary, ensure_ascii=False, default=str))
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


def _stamp_full_build_meta(end: str | None) -> dict[str, Any]:
    """全量重建后把增量水位/schema 补进 meta（build_pit_panel 本身不写这些字段）。"""
    meta = pi.read_meta()
    if meta is None or not fh.panel_path().exists():
        return {"stamped": False, "reason": "全量重建后没有 meta/面板，不写水位"}
    end_i = fh._compact_date(end) if end else int(_date.today().strftime("%Y%m%d"))
    candidates: list[int] = []
    for table in fh.STATEMENT_TABLES:
        path = fh.financial_table_path(table)
        if not path.exists():
            continue
        try:
            frame = pd.read_parquet(path, columns=["ANN_DATE"])  # 只读这一列，别再整表进内存
        except Exception as exc:
            logger.warning("读 %s 的 ANN_DATE 失败（不写水位）: %s", path, exc)
            continue
        if frame is None or "ANN_DATE" not in getattr(frame, "columns", []):
            continue
        values = [v for v in (fh._norm_yyyymmdd(x) for x in frame["ANN_DATE"]) if v is not None]
        candidates.extend(int(v) for v in values if int(v) <= end_i)
    if not candidates:
        return {"stamped": False, "reason": "读不到报表 ANN_DATE，不写水位"}
    meta.update({
        "schema_version": pi.PANEL_SCHEMA_VERSION,
        "last_ann_date": max(candidates),
        "last_build_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "build_mode": "full",
    })
    fh._atomic_write_json(meta, fh.panel_meta_path())
    return {"stamped": True, "last_ann_date": max(candidates), "build_mode": "full"}


def _run_full(args: argparse.Namespace) -> dict[str, Any]:
    cmd = [sys.executable, str(REBUILD_SCRIPT), "--start", args.start or DEFAULT_FULL_START]
    if args.end:
        cmd += ["--end", args.end]
    logger.info("全量重建（复用 %s）：%s", REBUILD_SCRIPT, " ".join(cmd))
    completed = subprocess.run(cmd, text=True)
    result: dict[str, Any] = {"mode": "full", "ok": completed.returncode == 0,
                              "command": cmd, "returncode": completed.returncode}
    if result["ok"]:
        result["meta_stamp"] = _stamp_full_build_meta(args.end)
    else:
        result["error"] = f"全量重建失败（rebuild_pit_panel.py 退出码 {completed.returncode}）"
    return result


def main(argv: list[str] | None = None, *, result_sink: dict[str, Any] | None = None) -> int:
    _ensure_logging()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        mode = _resolve_mode(args)
    except _UsageError as exc:
        logger.error("参数错误: %s（退出码 %s）", exc, EXIT_CONFIG)
        if result_sink is not None:
            result_sink["result"] = {"mode": None, "ok": False, "error": f"参数错误: {exc}"}
        return EXIT_CONFIG

    log_file = args.log_file
    handler = None
    if log_file:
        handler = logging.FileHandler(log_file, encoding="utf-8")
        handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s"))
        logging.getLogger("quantgpt").addHandler(handler)

    logger.info("PIT 维护开始：mode=%s dry_run=%s end=%s", mode, args.dry_run, args.end or "今天")
    code = EXIT_OK
    result: dict[str, Any] = {"mode": mode}
    try:
        if mode == "verify":
            result = pi.verify_panel()
            code = EXIT_OK if result["ok"] else EXIT_ERROR
        elif mode == "restore":
            with pi.build_lock(owner="restore"):
                result = pi.restore_backup(args.restore)
            code = EXIT_OK
        elif mode == "full":
            with pi.build_lock(owner="full"):
                result = _run_full(args)
            code = EXIT_OK if result["ok"] else EXIT_ERROR
        else:
            with pi.build_lock(owner="incremental"):
                result = pi.incremental_build(end=args.end, dry_run=args.dry_run)
            code = EXIT_OK if result.get("ok") else EXIT_ERROR
    except pi.BuildLockHeldError as exc:
        result = {"mode": mode, "ok": False, "error": str(exc), "lock": str(pi.lock_path())}
        code = EXIT_CONFIG
    except pi.PitIncrementalError as exc:
        result = {"mode": mode, "ok": False, "error": str(exc)}
        code = EXIT_ERROR
    except _UsageError as exc:
        result = {"mode": mode, "ok": False, "error": f"参数错误: {exc}"}
        code = EXIT_CONFIG
    except Exception as exc:  # 兜底：不吞异常类型，方便调度里定位
        logger.exception("PIT 维护异常")
        result = {"mode": mode, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        code = EXIT_ERROR
    finally:
        if handler is not None:
            logging.getLogger("quantgpt").removeHandler(handler)
            handler.close()

    _emit(result, as_json=args.json)
    logger.info("PIT 维护结束：exit=%s", code)
    if result_sink is not None:
        result_sink["result"] = result
    return code


if __name__ == "__main__":
    raise SystemExit(main())
