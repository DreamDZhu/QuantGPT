"""T20-D4：build_mirror.py 增量面板策略单测（tmp 目录，不碰真实数据根）。

被修的缺陷（计划_T7同步就绪缺陷修复_v1.md §1.5）：
- 增量模式每晚全量重建 27 个年度面板（≈4.87GB 峰值）；
- 面板「先删后建」：重建中途失败会让 panel/ 留空或残缺；
修复（用户确认 (b)+(c)）：
- rows_new==0 → 跳过面板重建（但面板缺失年份的兜底仍要重建）；
- 非 0 → 只重建受影响年份；
- 先写 panel.tmp/ 再逐文件 os.replace（消灭先删后建窗口）；
- 按年流式（扫一遍日线 → 写该年 → 释放），峰值从全量 ~4.9GB 降到单年量级。

纪律：全部在 tmp_path 造 daily 日线文件与既有 panel；不连 stockdb、不跑子进程。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pandas as pd
import pytest

_REPO = Path(__file__).resolve().parents[1]
_MD = _REPO.parent / "market_data"

if not (_MD / "build_mirror.py").exists():
    pytest.skip(f"缺少 {_MD / 'build_mirror.py'}", allow_module_level=True)
sys.path.insert(0, str(_MD))

import build_mirror as bm  # noqa: E402


DAILY_COLS = ["date", "open", "high", "low", "close", "pre_close", "volume", "amount",
             "turnover", "pct_chg", "amplitude"]
PANEL_OUT_COLS = ["trade_date", "code", "stock_code", "open", "high", "low", "close",
                  "volume", "amount", "turnover", "pct_change", "raw_close", "is_placeholder"]


@pytest.fixture()
def mirror_root(tmp_path, monkeypatch):
    root = tmp_path / "mirror"
    (root / "daily").mkdir(parents=True)
    monkeypatch.setattr(bm, "MIRROR", root)
    monkeypatch.setattr(bm, "DAILY", root / "daily")
    monkeypatch.setattr(bm, "PANEL", root / "panel")
    monkeypatch.setattr(bm, "META", root / "meta.json")
    return root


def write_daily(root: Path, stem: str, dates: list[int], base: float = 10.0) -> None:
    n = len(dates)
    df = pd.DataFrame({
        "date": dates,
        "open": base, "high": base + 1, "low": base - 1, "close": base + 0.5,
        "pre_close": base, "volume": 100 * n, "amount": 1000.0,
        "turnover": 0.01, "pct_chg": 0.02, "amplitude": 0.1,
    })
    for src, dst in (("open", "q_open"), ("high", "q_high"), ("low", "q_low"), ("close", "q_close")):
        df[dst] = df[src] * 0.5
    df.to_parquet(root / "daily" / f"{stem}.parquet", index=False)


def fake_meta(root: Path, codes: dict[str, int]) -> dict:
    import json
    meta = {"built_at": "x", "files": len(codes), "total_rows": 0,
            "stats": {"mode": "incremental", "rows_new": 0},
            "codes": {stem: {"rows": 3, "first": 20000101, "last": v} for stem, v in codes.items()}}
    (root / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return meta


def seed_panels(root: Path, years: list[int]) -> dict[int, bytes]:
    (root / "panel").mkdir(parents=True, exist_ok=True)
    out = {}
    for y in years:
        p = root / "panel" / f"panel_{y}.parquet"
        p.write_bytes(f"OLD-PANEL-{y}".encode())
        out[y] = p.read_bytes()
    return out


# ─── 决策函数：incremental 何时跳过 / 只重建哪些年份 ────────────────

def test_zero_rows_new_skips_panel_rebuild(mirror_root):
    meta = fake_meta(mirror_root, {"sh_600000": 20261204, "sz_000001": 20261204})
    seed_panels(mirror_root, [2026])  # 面板目录完好
    targets = bm.plan_panel_targets("incremental", 0, {2026}, meta)
    assert targets == []          # 空列表 = 跳过（旧代码会在这里重建全部 27 个年份）


def test_missing_panel_year_rebuilt_even_with_zero_new_rows(mirror_root):
    """兜底：日线里存在的年份没有对应 panel 文件（例：上次先删后建半途崩）→ 必须重建。"""
    meta = fake_meta(mirror_root, {"sh_600000": 20251101, "sz_000001": 20261204})
    seed_panels(mirror_root, [2026])                    # 2025 的 panel 缺失
    targets = bm.plan_panel_targets("incremental", 0, set(), meta)
    assert targets == [2025]


def test_nonzero_rows_rebuilds_only_affected_years(mirror_root):
    meta = fake_meta(mirror_root, {"sh_600000": 20261205})
    targets = bm.plan_panel_targets("incremental", 4321, {2026}, meta)
    assert targets == [2026]                           # 不碰其它 26 个年份


def test_full_mode_rebuilds_everything(mirror_root):
    meta = fake_meta(mirror_root, {"sh_600000": 20261205})
    assert bm.plan_panel_targets("full", 999, {2026}, meta) is None   # None = 全部年份


# ─── build_panel：按年流式 + tmp 目录 + 原子替换 ────────────────────

def test_build_panel_streams_and_leaves_no_temp(mirror_root):
    write_daily(mirror_root, "sh_600000", [20240102, 20250102, 20250702], base=10.0)
    write_daily(mirror_root, "sz_000001", [20240103, 20250103], base=20.0)
    bm.build_panel()                                   # 全量（years=None）
    panels = sorted(p.name for p in (mirror_root / "panel").glob("*.parquet"))
    assert panels == ["panel_2024.parquet", "panel_2025.parquet"]
    df25 = pd.read_parquet(mirror_root / "panel" / "panel_2025.parquet")
    assert sorted(df25["code"].unique()) == ["000001", "600000"]
    assert len(df25) == 3
    assert set(df25["trade_date"].dt.year.unique()) == {2025}
    # qfq 映射生效：panel open 来自日线 q_open（10→5, 20→10），不是 raw open
    assert sorted(df25["open"].tolist()) == [5.0, 5.0, 10.0]
    assert "raw_close" in df25.columns and "is_placeholder" in df25.columns
    # 临时目录必须清干净：panel/ 里没有任何 *.tmp / panel.tmp 残留
    assert not list((mirror_root / "panel").glob("*.tmp"))
    assert not (mirror_root / "panel.tmp").exists() or not list((mirror_root / "panel.tmp").iterdir())


def test_build_panel_only_targets_requested_years(mirror_root):
    write_daily(mirror_root, "sh_600000", [20240102, 20250102])
    old = seed_panels(mirror_root, [2024, 2025])       # 先放「旧面板」哨兵内容
    mtime24_before = (mirror_root / "panel" / "panel_2024.parquet").stat().st_mtime
    time.sleep(0.01)
    bm.build_panel(years={2025})                       # 只重建受影响年份
    # 2024 未被触碰：哨兵内容与 mtime 都保持
    assert (mirror_root / "panel" / "panel_2024.parquet").read_bytes() == old[2024]
    assert (mirror_root / "panel" / "panel_2024.parquet").stat().st_mtime == mtime24_before
    # 2025 被真实数据替换
    df = pd.read_parquet(mirror_root / "panel" / "panel_2025.parquet")
    assert len(df) == 1 and df["stock_code"].iloc[0] == "sh.600000"


def test_build_failure_keeps_previous_panels_intact(mirror_root):
    """原子替换契约：某一年构建失败时，已存在的其它年度面板必须原样保留（先删后建已消灭）。"""
    write_daily(mirror_root, "sh_600000", [20240102, 20250102])
    old = seed_panels(mirror_root, [2024, 2025])
    original_iter = bm._iter_year_frames

    def failing_iter(year):
        if year == 2025:
            raise MemoryError("模拟重建中途被杀")
        yield from original_iter(year)

    monkey = pytest.MonkeyPatch()
    monkey.setattr(bm, "_iter_year_frames", failing_iter)
    try:
        with pytest.raises(MemoryError):
            bm.build_panel()                           # 2024 成功替换，2025 崩
    finally:
        monkey.undo()
    # 2024：已用真实数据替换（说明成功的年份照常落盘）
    df24 = pd.read_parquet(mirror_root / "panel" / "panel_2024.parquet")
    assert len(df24) == 1
    # 2025：旧面板原样保留（不是空、不是半截）
    assert (mirror_root / "panel" / "panel_2025.parquet").read_bytes() == old[2025]
    # 临时目录不留残渣
    assert not (mirror_root / "panel.tmp").exists() or not list((mirror_root / "panel.tmp").iterdir())
