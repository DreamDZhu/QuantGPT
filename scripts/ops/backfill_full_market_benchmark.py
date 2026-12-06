"""T26(P6) 基准回补：中证全指 000985.SH → data/benchmark_xingyao/full_market.parquet

为什么单独一个脚本：这条基准有两个真实陷阱，回补时必须当场挡住，不能事后靠肉眼发现。

1. **裸码串指**：星耀日K 的 `code` 只回 6 位裸码，而 000985 同时是
   000985.SH（中证全指，指数）与 000985.SZ（南京熊猫，个股）—— 星耀 `code_list` 里确有
   000985.SZ。实测 `source="db"` 对 `000985.SH` 返回的是**个股**（2023–2026 close 14~24），
   对 `000001.SH` 返回的是平安银行（close 9.21）。所以这里在传输层逐次断言
   「返回码 == 请求裸码」，再加 benchmark_service 的点位量级判据，两关都过才落盘。
2. **上游覆盖**：`source="sdk"` 对 000985 只给 2013-01-04..2016-06-13；
   2016-06-14 起一律 `missing=["000985"]`（day/week/month 三种 period 一致，已多次复测）。
   脚本按请求区间照跑，但把「哪些窗口空返」如实报出来 —— 不假装补到了最新。
   另有一处**上游缺 bar**：2014-04~2014-07 实测缺 32 个交易日（重拉同区间也不返回），
   所以这些位置上的 `ret` 是跨多日收益而不是单日收益 —— 引用 2014 段前先知道这一点。

流程：请求 → 写进 `_staging/` → 校验（代码一致 / 点位量级 / 列形状 / 与现有基准互异 /
现有缓存未被改写）→ 全部通过才 `os.replace` 到真实缓存文件。任何一步失败都不覆盖旧缓存。

用法::

    .venv/Scripts/python.exe scripts/ops/backfill_full_market_benchmark.py            # 2013-01-01 → 今天
    .venv/Scripts/python.exe scripts/ops/backfill_full_market_benchmark.py --dry-run  # 只校验不落盘
    .venv/Scripts/python.exe scripts/ops/backfill_full_market_benchmark.py --end 2016-12-31
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pandas as pd  # noqa: E402

from quantgpt import benchmark_service  # noqa: E402
from quantgpt.benchmark_service import (  # noqa: E402
    CACHE_COLUMNS,
    MIN_PLAUSIBLE_INDEX_CLOSE,
    BenchmarkServiceError,
    cache_dir,
    index_code,
)
from quantgpt.xingyao_client import XingYao  # noqa: E402

TARGET = "full_market"
PEERS = ("hs300", "zz500", "csi1000", "sh000001", "sz50")
#: 互异性判据：与任何现有基准在同一天的收盘差必须大于这个点数（指数之间不可能这么近）。
MIN_PEER_DISTANCE = 100.0


def sha256(path: Path) -> str | None:
    if not path.exists():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class GuardedClient(XingYao):
    """逐次 kline 断言「返回码 == 请求裸码 + 必须带交易所后缀 + 只用 sdk」。"""

    def __init__(self, base_url: str, want_code: str) -> None:
        super().__init__(base_url)
        self.want_bare = re.sub(r"\D", "", want_code)
        self.want_code = want_code
        self.calls: list[dict] = []

    def kline(self, codes, period, start=None, end=None, source="db", **kwargs):  # noqa: ANN001
        requested = [str(c) for c in codes]
        if requested != [self.want_code]:
            raise BenchmarkServiceError(f"请求码不是 {self.want_code}: {requested}")
        if source != "sdk":
            raise BenchmarkServiceError(f"{self.want_code} 只能用 source=sdk（db 会串到同名个股）")
        data = super().kline(codes, period, start, end, source=source, **kwargs)
        rows = list(data.get("rows") or [])
        returned = sorted({str(row.get("code")) for row in rows})
        bad = [code for code in returned if code != self.want_bare]
        if bad:
            raise BenchmarkServiceError(
                f"{self.want_code} 返回的代码不匹配: {bad}（期望裸码 {self.want_bare}），拒绝落盘"
            )
        self.calls.append({
            "start": start, "end": end, "period": period, "source": source,
            "n": data.get("n"), "rows": len(rows), "missing": data.get("missing"),
            "truncated": data.get("truncated"),
            "codes_returned": returned,
        })
        return data


def load_peer(name: str, real_dir: Path) -> pd.DataFrame | None:
    """从**真实缓存目录**读某个基准（本脚本运行时 env 被指向暂存区）。"""
    saved = os.environ.get("QUANTGPT_BENCHMARK_XINGYAO_DIR")
    os.environ["QUANTGPT_BENCHMARK_XINGYAO_DIR"] = str(real_dir)
    try:
        return benchmark_service.load_cache(name)
    finally:
        if saved is None:
            os.environ.pop("QUANTGPT_BENCHMARK_XINGYAO_DIR", None)
        else:
            os.environ["QUANTGPT_BENCHMARK_XINGYAO_DIR"] = saved


def validate(frame: pd.DataFrame, real_dir: Path) -> dict:
    """落盘前的校验；任何一条不过就抛错（调用方保证不覆盖旧缓存）。"""
    if frame is None or frame.empty:
        raise SystemExit("没有任何有效行：不写缓存")
    if list(frame.columns) != list(CACHE_COLUMNS):
        raise SystemExit(f"列形状不对: {list(frame.columns)} != {list(CACHE_COLUMNS)}")
    low = frame[frame["close"] < MIN_PLAUSIBLE_INDEX_CLOSE]
    if not low.empty:
        raise SystemExit(f"{len(low)} 行低于指数点位下界 {MIN_PLAUSIBLE_INDEX_CLOSE}：疑似个股，不落盘")
    if not frame["trade_date"].is_monotonic_increasing or not frame["trade_date"].is_unique:
        raise SystemExit("日期序列非升序或有重复")

    coverage = {
        "rows": int(len(frame)),
        "first": str(frame["trade_date"].min().date()),
        "last": str(frame["trade_date"].max().date()),
        "close_min": round(float(frame["close"].min()), 4),
        "close_max": round(float(frame["close"].max()), 4),
    }

    # 与现有基准互异：同一天的收盘必须明显不同（不是同一条指数）
    own = frame.set_index("trade_date")["close"]
    distances: dict[str, float] = {}
    common_days: dict[str, int] = {}
    for peer in PEERS:
        other = load_peer(peer, real_dir)
        if other is None or other.empty:
            continue
        theirs = other.set_index("trade_date")["close"]
        common = own.index.intersection(theirs.index)
        common_days[peer] = int(len(common))
        if len(common) == 0:
            continue
        diff = float((own.loc[common] - theirs.loc[common]).abs().min())
        distances[peer] = diff
        if diff <= MIN_PEER_DISTANCE:
            raise SystemExit(
                f"与 {peer} 在公共交易日上几乎重合（最小差 {diff:.4f} ≤ {MIN_PEER_DISTANCE}）：疑似串数据，不落盘")
    if not distances:
        raise SystemExit("没有任何可对照的现有基准缓存，无法判断互异性")
    coverage["min_distance_to_peers"] = {k: round(v, 4) for k, v in distances.items()}
    coverage["peer_common_days"] = common_days
    return coverage


def main() -> int:
    parser = argparse.ArgumentParser(description="回补中证全指（000985.SH）基准缓存")
    parser.add_argument("--start", default="2013-01-01")
    parser.add_argument("--end", default=None, help="缺省=今天（上游只给到 2016-06-13，之后如实报空）")
    parser.add_argument("--dry-run", action="store_true", help="拉取+校验，但不写真实缓存")
    parser.add_argument("--base-url", default=None)
    args = parser.parse_args()

    real_dir = cache_dir()
    target_path = real_dir / f"{TARGET}.parquet"
    before = {name: sha256(real_dir / f"{name}.parquet") for name in PEERS}
    before_target = sha256(target_path)

    staging = Path(tempfile.mkdtemp(prefix="staging_", dir=str(real_dir.parent)))
    # 先把已有一份缓存搬进暂存区：合并是增量的，校验通过前真实缓存一字不动
    if target_path.exists():
        shutil.copy2(target_path, staging / f"{TARGET}.parquet")
    os.environ["QUANTGPT_BENCHMARK_XINGYAO_DIR"] = str(staging)  # 先写隔离区，校验通过才挪过去
    try:
        client = GuardedClient(args.base_url or benchmark_service.base_url(), index_code(TARGET))
        frame = benchmark_service.get_benchmark(
            TARGET, args.start, args.end or date.today(), client=client)
        cached = benchmark_service.load_cache(TARGET)
        coverage = validate(cached if cached is not None and not cached.empty else frame, real_dir)

        empty_windows = [c for c in client.calls if c["rows"] == 0]
        for call in empty_windows:
            print(f"[empty] {call['start']}..{call['end']} rows=0 missing={call['missing']}", flush=True)

        after = {name: sha256(real_dir / f"{name}.parquet") for name in PEERS}
        changed = sorted(name for name in PEERS if before[name] != after[name])
        if changed:
            raise SystemExit(f"现有基准缓存被改写了: {changed}（本脚本不该碰它们）")

        moved = None
        if not args.dry_run:
            staged = staging / f"{TARGET}.parquet"
            if not staged.exists():
                raise SystemExit("校验通过但暂存文件不存在，未落盘")
            os.replace(staged, target_path)
            moved = str(target_path)

        summary = {
            "benchmark": TARGET,
            "index_code": index_code(TARGET),
            "requested": {"start": args.start, "end": args.end or date.today().isoformat()},
            "requests": len(client.calls),
            "empty_windows": [{"start": c["start"], "end": c["end"]} for c in empty_windows],
            "coverage": coverage,
            "existing_caches_unchanged": not changed,
            "previous_target_sha256": before_target,
            "target_sha256": sha256(target_path),
            "written": moved,
            "dry_run": args.dry_run,
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        os.environ.pop("QUANTGPT_BENCHMARK_XINGYAO_DIR", None)
        for path in sorted(staging.glob("*")):
            path.unlink(missing_ok=True)
        staging.rmdir()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BenchmarkServiceError as exc:  # 明确的失败原因，不静默
        print(f"[FAIL] {exc}", file=sys.stderr)
        sys.exit(1)
