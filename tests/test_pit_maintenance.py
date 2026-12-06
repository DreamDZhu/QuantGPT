"""T33 单测：PIT 增量构建与 pit_maintenance CLI（全 mock，不触网，不碰真实数据根）。

覆盖（先红后绿）：
- 新公告只新增受影响行（其它 code/期次逐值不变）
- 无新公告 → skip：面板字节与 mtime 都不变，只写 meta 的 last_build_at
- 同报告期的后到公告（更正）不覆盖已有行（保持"最早公告"PIT 口径）
- 新代码做全历史派生（包括公告日早于水位的期次）
- 覆盖率只重算受影响 (indicator, report_period)；其余期次逐值不变；水位/schema 落 meta
- 锁存在 → 退出 3 且不改任何文件；dry-run 不写盘、不留临时文件
- --verify 通过 / 失败（注入前视违规）；--verify 不改任何文件
- 无面板 → 提示先全量（退出 2）；参数冲突 → 退出 3
- 重复跑幂等；--restore 还原备份；--full 走 scripts/ops/rebuild_pit_panel.py 并映射退出码

真实面板的只读验收（--incremental --dry-run / --verify）见交付记录，不在这里跑。
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from quantgpt import fundamental_history as fh
from quantgpt import pit_incremental as pi
from quantgpt import pit_maintenance as pm

# ─── 夹具：四张报表（列名照真实 schema）+ 交易日历 + 行业表 ──────────────

CAL_DAYS = [
    20240102, 20240103, 20240104, 20240105, 20240108, 20240109,
    20240311, 20240312, 20240313, 20240314, 20240315, 20240318, 20240319, 20240320,
    20240422, 20240423, 20240424, 20240425, 20240426, 20240429, 20240430,
    20240506, 20240507, 20240508, 20240509, 20240510,
    20240821, 20240822, 20240823, 20240826, 20240827, 20240828, 20240829, 20240830,
    20241104, 20241105, 20241106, 20241107, 20241108,
]
START, END = "20240101", "20241231"
INDUSTRY_DF = pd.DataFrame({
    "stock_code": ["600001", "600002", "600009"],
    "sw1": ["食品饮料", "银行", "医药生物"],
})


def market(code: str) -> str:
    return f"{code}.SH"


def inc_row(code, period, ann, rev, cost, np_excl, *, rd=None, eps=None, st=1):
    return {
        "code": code, "MARKET_CODE": market(code), "SECURITY_NAME": "测试",
        "STATEMENT_TYPE": st, "REPORT_TYPE": 1, "IS_CALCULATION": 0,
        "REPORTING_PERIOD": period, "ANN_DATE": ann, "ACTUAL_ANN_DATE": ann,
        "OPERA_REV": rev, "TOT_OPERA_REV": rev, "LESS_OPERA_COST": cost, "TOT_OPERA_COST": cost,
        "OPERA_PROFIT": int(np_excl * 1.2), "NET_PRO_EXCL_MIN_INT_INC": np_excl,
        "NET_PRO_INCL_MIN_INT_INC": int(np_excl * 1.05), "RD_EXP": rd, "BASIC_EPS": eps,
    }


def bs_row(code, period, ann, assets, liab, cur_a, cur_l, inv, recv, equity, shares):
    return {
        "code": code, "MARKET_CODE": market(code), "SECURITY_NAME": "测试",
        "STATEMENT_TYPE": 1, "REPORT_TYPE": 1, "IS_CALCULATION": 0,
        "REPORTING_PERIOD": period, "ANN_DATE": ann, "ACTUAL_ANN_DATE": ann,
        "TOTAL_ASSETS": assets, "TOTAL_LIAB": liab,
        "TOTAL_CUR_ASSETS": cur_a, "TOTAL_CUR_LIAB": cur_l,
        "INV": inv, "ACC_RECEIVABLES": recv, "ACCOUNTS_RECEIVABLE": None,
        "TOT_SHARE_EQUITY_EXCL_MIN_INT": equity, "CAP_STOCK": shares,
    }


def cf_row(code, period, ann, ocf):
    return {
        "code": code, "MARKET_CODE": market(code), "SECURITY_NAME": "测试",
        "STATEMENT_TYPE": 1, "REPORT_TYPE": 1, "IS_CALCULATION": 0,
        "REPORTING_PERIOD": period, "ANN_DATE": ann, "ACTUAL_ANN_DATE": ann,
        "NET_CASH_FLOWS_OPERA_ACT": ocf,
    }


def base_rows() -> dict[str, list[dict[str, Any]]]:
    """基线剧本：600001（全序列）/600002（银行）各两期，公告日 20240315、20240426。"""
    return {
        "income": [
            inc_row("600001", "20231231", "20240315", 3000, 1800, 600, rd=300, eps=0.6),
            inc_row("600001", "20240331", "20240426", 1000, 600, 200, rd=100, eps=0.2),
            inc_row("600002", "20231231", "20240315", 900, 300, 100),
            inc_row("600002", "20240331", "20240426", 300, 100, 40),
        ],
        "balance_sheet": [
            bs_row("600001", "20231231", "20240315", 4000, 2000, 1600, 800, 400, 500, 2000, 1000),
            bs_row("600001", "20240331", "20240426", 4200, 2100, 1700, 850, 420, 520, 2100, 1000),
            bs_row("600002", "20231231", "20240315", 9000, 8100, None, None, None, None, 900, 1000),
            bs_row("600002", "20240331", "20240426", 9200, 8200, None, None, None, None, 1000, 1000),
        ],
        "cash_flow": [
            cf_row("600001", "20231231", "20240315", 500),
            cf_row("600001", "20240331", "20240426", 100),
            cf_row("600002", "20231231", "20240315", 200),
            cf_row("600002", "20240331", "20240426", 50),
        ],
        "dividend": [],
    }


def new_period_rows() -> dict[str, list[dict[str, Any]]]:
    """600001 的 20240630 新公告（水位的下一期）；600002 同期没有公告。"""
    return {
        "income": [inc_row("600001", "20240630", "20240828", 1100, 650, 230, rd=110, eps=0.23)],
        "balance_sheet": [bs_row("600001", "20240630", "20240828", 4300, 2150, 1750, 860, 430, 530, 2150, 1000)],
        "cash_flow": [cf_row("600001", "20240630", "20240828", 120)],
    }


def new_code_rows() -> dict[str, list[dict[str, Any]]]:
    """600009 是新代码：20221231/20231231 公告早于水位，20240331 公告晚于水位。"""
    return {
        "income": [
            inc_row("600009", "20221231", "20230320", 700, 400, 150),
            inc_row("600009", "20231231", "20240320", 800, 450, 170),
            inc_row("600009", "20240331", "20240506", 200, 110, 45),
        ],
        "balance_sheet": [
            bs_row("600009", "20221231", "20230320", 2000, 1000, 800, 400, 200, 250, 1000, 500),
            bs_row("600009", "20231231", "20240320", 2200, 1100, 900, 450, 220, 260, 1100, 500),
            bs_row("600009", "20240331", "20240506", 2300, 1150, 950, 470, 230, 270, 1150, 500),
        ],
        "cash_flow": [cf_row("600009", "20240331", "20240506", 40)],
    }


def correction_rows() -> dict[str, list[dict[str, Any]]]:
    """同一报告期 20240331 的更正公告（20240429，数值改成 9999）——必须被忽略。"""
    return {
        "income": [inc_row("600001", "20240331", "20240429", 9999, 600, 200, rd=100, eps=0.2)],
    }


def write_statements(rows_by_table: dict[str, list[dict[str, Any]]]) -> None:
    directory = fh.financials_dir()
    directory.mkdir(parents=True, exist_ok=True)
    merged: dict[str, list[dict[str, Any]]] = {}
    for table, rows in rows_by_table.items():
        merged.setdefault(table, []).extend(rows)
    for table, rows in merged.items():
        fh._atomic_write_parquet(pd.DataFrame(rows), fh.financial_table_path(table))


def staged(*scripts: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """把多轮公告合并成"缓存里现在有什么"（新公告是追加，不是替换）。"""
    out: dict[str, list[dict[str, Any]]] = {}
    for script in scripts:
        for table, rows in script.items():
            out.setdefault(table, []).extend(rows)
    return out


@pytest.fixture(autouse=True)
def pit_root(tmp_path, monkeypatch):
    """重定向星耀数据根 + 固定行业表 + 固定日历（不触网）。"""
    monkeypatch.setenv("QUANTGPT_XINGYAO_DIR", str(tmp_path))
    monkeypatch.setattr(fh, "load_industry_map", lambda *a, **k: INDUSTRY_DF.copy())
    monkeypatch.setattr(pi, "_fetch_calendar_days",
                       lambda start_i, end_i, client=None, sleep=None: list(CAL_DAYS))
    yield tmp_path


def build_initial_panel() -> dict[str, Any]:
    write_statements(base_rows())
    return fh.build_pit_panel(start=START, end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)


def panel_frame() -> pd.DataFrame:
    return pd.read_parquet(fh.panel_path())


def read_meta() -> dict[str, Any]:
    return json.loads(fh.panel_meta_path().read_text(encoding="utf-8"))


def snapshot(path: Path) -> tuple[int, int, bytes]:
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns, path.read_bytes())


def content(path: Path) -> tuple[int, bytes]:
    """只比内容（restore 会重写文件，mtime 必然变，但字节必须与备份逐值一致）。"""
    return (path.stat().st_size, path.read_bytes())


def run_cli(argv: list[str], *, sink: dict[str, Any] | None = None) -> int:
    return pm.main(argv, result_sink=sink)


def rows_of(frame: pd.DataFrame, code: str, period: str) -> pd.DataFrame:
    return frame[(frame["code"] == code) & (frame["report_period"] == period)]


def keyed(frame: pd.DataFrame) -> dict[tuple[str, str, int], tuple[str, int, Any]]:
    """(code, indicator, trade_date) → (report_period, ann_date, value)：面板行的可比指纹。

    NaN 一律映射成 None，避免"两个 NaN 不相等"把逐值比较变成假阳性。
    """
    out: dict[tuple[str, str, int], tuple[str, int, Any]] = {}
    for row in frame.itertuples(index=False):
        value = float(row.value)
        out[(str(row.code), str(row.indicator), int(row.trade_date))] = (
            str(row.report_period), int(row.ann_date), value if value == value else None)
    return out


# ─── 1. 新公告只新增受影响行 ─────────────────────────────────────────

def test_new_announcement_only_adds_affected_rows(pit_root) -> None:
    build_initial_panel()
    before = panel_frame()
    before_keyed = keyed(before)
    write_statements(staged(base_rows(), new_period_rows()))

    result = pi.incremental_build(end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)

    assert result["ok"] and not result["skipped"]
    assert result["affected_pairs"] == [("600001", "20240630")]
    assert result["rows_added"] > 0
    after = panel_frame()
    after_keyed = keyed(after)
    added = sorted(set(after_keyed) - set(before_keyed))
    changed = sorted(k for k in set(before_keyed) & set(after_keyed) if before_keyed[k] != after_keyed[k])
    assert not changed  # 任何一条既有行（含 600002 与更早期次）都没有被改写
    assert len(added) == result["rows_added"]
    assert {code for code, _ind, _d in added} == {"600001"}          # 只新增受影响 code
    assert {after_keyed[k][0] for k in added} == {"20240630"}        # 只新增受影响期次
    assert {d for _c, _i, d in added} == {20240829}                 # 公告 20240828 的下一交易日
    assert len(after) == len(before) + result["rows_added"]
    assert result["panel_rows_before"] == len(before) and result["panel_rows_after"] == len(after)
    assert result["new_indicator_periods"]  # 受影响 (指标, 期次) 被记录


# ─── 2. 无新公告 → skip，面板不变 ───────────────────────────────────

def test_no_new_announcements_skips_without_touching_panel(pit_root) -> None:
    build_initial_panel()
    panel_before = snapshot(fh.panel_path())
    meta_before = read_meta()

    sink: dict[str, Any] = {}
    code = run_cli(["--incremental"], sink=sink)
    result = sink["result"]

    assert code == 0
    assert result["skipped"] and result["rows_added"] == 0 and result["affected_pairs"] == []
    assert snapshot(fh.panel_path()) == panel_before  # 字节 + mtime 都不变
    meta_after = read_meta()
    assert meta_after["indicators"] == meta_before["indicators"]
    assert meta_after["last_ann_date"] == meta_before.get("last_ann_date") or \
        meta_after["last_ann_date"] == 20240426  # 水位不推进
    assert meta_after["last_build_at"]  # 只记本轮尝试
    assert not list(fh.pit_dir().glob("*.tmp"))
    assert not pi.lock_path().exists()


# ─── 3. 同报告期的后到公告不覆盖 ─────────────────────────────────────

def test_later_announcement_for_same_period_is_ignored(pit_root) -> None:
    build_initial_panel()
    before = panel_frame()
    before_rows = snapshot(fh.panel_path())
    write_statements(staged(base_rows(), correction_rows()))

    sink: dict[str, Any] = {}
    code = run_cli(["--incremental"], sink=sink)
    result = sink["result"]

    assert code == 0
    assert result["new_announcement_rows"] == 1  # 确实看到了 20240429 的公告
    assert result["skipped_later_announcement_pairs"] == [("600001", "20240331")]
    assert result["affected_pairs"] == [] and result["rows_added"] == 0
    after = panel_frame()
    assert snapshot(fh.panel_path()) == before_rows  # 面板没被改
    old = rows_of(before, "600001", "20240331").sort_values("indicator")
    new = rows_of(after, "600001", "20240331").sort_values("indicator")
    pd.testing.assert_frame_equal(old, new)  # 仍是最早公告 20240426、原值（9999 没进来）
    assert set(old["ann_date"]) == {20240426}
    assert not (after["value"] == 9999).any()


# ─── 4. 新代码全历史 ─────────────────────────────────────────────────

def test_new_code_is_derived_for_all_its_periods(pit_root) -> None:
    build_initial_panel()
    before = panel_frame()
    before_keyed = keyed(before)
    assert "600009" not in set(before["code"])
    write_statements(staged(base_rows(), new_code_rows()))

    result = pi.incremental_build(end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)

    assert result["new_codes"] == ["600009"]
    periods = sorted({p for (c, p) in result["affected_pairs"] if c == "600009"})
    # 早于水位的 20221231/20231231 也要补（新代码不是只看新公告）
    assert periods == ["20221231", "20231231", "20240331"]
    after = panel_frame()
    after_keyed = keyed(after)
    new_periods = {after_keyed[k][0] for k in set(after_keyed) - set(before_keyed) if k[0] == "600009"}
    assert new_periods == {"20221231", "20231231", "20240331"}
    # 生效日仍按日历（公告 20230320 → 窗口起点后的首个交易日），不提前落
    assert {d for (c, _i, d) in after_keyed if c == "600009"} >= {CAL_DAYS[0]}
    assert min(d for (c, _i, d) in after_keyed if c == "600009") == CAL_DAYS[0]
    # 既有代码的行一条都没变
    assert all(before_keyed[k] == after_keyed[k] for k in before_keyed)


# ─── 5. 覆盖率只重算受影响期次；水位与 schema 落 meta ────────────────

def test_meta_updates_only_affected_periods_and_stamps_watermark(pit_root) -> None:
    build_initial_panel()
    meta_before = read_meta()
    assert "last_ann_date" not in meta_before  # 全量 meta 没有水位字段 → 增量必须补上
    write_statements(staged(base_rows(), new_period_rows()))

    result = pi.incremental_build(end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)
    meta_after = read_meta()

    assert meta_after["schema_version"] == pi.PANEL_SCHEMA_VERSION == "pit-panel-v2"
    assert meta_after["build_mode"] == "incremental"
    assert meta_after["last_ann_date"] == 20240828  # 本轮处理的最大 ANN_DATE
    assert meta_after["last_build_at"]
    assert meta_after["window"][1] >= 20240829  # 面板窗口延伸时 meta 跟着走

    # 新增期次的覆盖率是本轮真值
    entry = meta_after["indicators"]["gross_margin"]["periods"]["20240630"]
    assert entry["codes"] == 1 and entry["values_ok"] == 1 and entry["coverage"] == 1.0
    # 未受影响的 (指标, 期次) 逐值不变
    untouched = {ind: {p: e for p, e in blob["periods"].items() if p != "20240630"}
                 for ind, blob in meta_after["indicators"].items()}
    for ind, blob in meta_before["indicators"].items():
        for period, entry_before in blob["periods"].items():
            if period == "20240630":
                continue
            assert untouched[ind][period] == entry_before, (ind, period)
    assert meta_after["coverage_rule"] == meta_before["coverage_rule"]


# ─── 6. 锁 ───────────────────────────────────────────────────────────

def test_build_lock_held_exits_3_and_writes_nothing(pit_root) -> None:
    build_initial_panel()
    panel_before = snapshot(fh.panel_path())
    meta_before = snapshot(fh.panel_meta_path())
    pi.lock_path().write_text("held", encoding="utf-8")

    sink: dict[str, Any] = {}
    code = run_cli(["--incremental"], sink=sink)

    assert code == 3
    assert "lock" in json.dumps(sink["result"], ensure_ascii=False).lower()
    assert snapshot(fh.panel_path()) == panel_before
    assert snapshot(fh.panel_meta_path()) == meta_before
    assert pi.lock_path().read_text(encoding="utf-8") == "held"  # 别人的锁没被删


def test_lock_is_released_after_a_real_run(pit_root) -> None:
    build_initial_panel()
    assert run_cli(["--incremental"]) == 0
    assert not pi.lock_path().exists()


# ─── 7. dry-run 不写盘 ───────────────────────────────────────────────

def test_dry_run_reports_changes_but_writes_nothing(pit_root) -> None:
    build_initial_panel()
    panel_before = snapshot(fh.panel_path())
    meta_before = snapshot(fh.panel_meta_path())
    write_statements(staged(base_rows(), new_period_rows()))

    sink: dict[str, Any] = {}
    code = run_cli(["--incremental", "--dry-run"], sink=sink)
    result = sink["result"]

    assert code == 0
    assert result["dry_run"] is True
    assert result["would_write"] is True and result["rows_added"] > 0
    assert snapshot(fh.panel_path()) == panel_before
    assert snapshot(fh.panel_meta_path()) == meta_before
    assert not list(fh.pit_dir().glob("*.tmp"))
    assert not list(fh.pit_dir().glob("*.parquet.tmp"))
    assert not pi.lock_path().exists()


# ─── 8. --verify ─────────────────────────────────────────────────────

def test_verify_passes_on_a_consistent_panel(pit_root) -> None:
    build_initial_panel()
    panel_before = snapshot(fh.panel_path())
    meta_before = snapshot(fh.panel_meta_path())

    sink: dict[str, Any] = {}
    code = run_cli(["--verify"], sink=sink)
    report = sink["result"]

    assert code == 0
    assert report["ok"] and report["future_lookahead_violations"] == 0
    assert report["panel_rows"] == len(panel_frame())
    assert report["indicators"] == len({i for i in panel_frame()["indicator"]})
    assert report["hard_failures"] == []
    assert snapshot(fh.panel_path()) == panel_before  # 只读
    assert snapshot(fh.panel_meta_path()) == meta_before


def test_verify_detects_lookahead_violation_and_is_read_only(pit_root) -> None:
    build_initial_panel()
    panel_before = snapshot(fh.panel_path())
    frame = panel_frame()
    bad = frame.iloc[[0]].copy()
    bad["trade_date"] = int(bad["ann_date"].iloc[0]) - 1  # 生效日早于公告日 = 前视
    fh._atomic_write_parquet(pd.concat([frame, bad]), fh.panel_path())

    sink: dict[str, Any] = {}
    code = run_cli(["--verify"], sink=sink)
    report = sink["result"]

    assert code == 2
    assert not report["ok"]
    assert report["future_lookahead_violations"] == 1
    assert any(c["name"] == "future_lookahead_violations" and not c["ok"] for c in report["checks"])
    assert snapshot(fh.panel_path()) != panel_before  # 坏面板没有被 verify 修掉


def test_verify_flags_panel_periods_missing_from_meta(pit_root) -> None:
    built = build_initial_panel()
    frame = panel_frame()
    ghost = rows_of(frame, "600001", "20240331").iloc[:1].copy()
    ghost["report_period"] = "20991231"
    fh._atomic_write_parquet(pd.concat([frame, ghost]), fh.panel_path())

    sink: dict[str, Any] = {}
    code = run_cli(["--verify"], sink=sink)
    report = sink["result"]
    assert code == 2
    assert any(c["name"] == "meta_covers_panel_periods" and not c["ok"] for c in report["checks"])


def test_verify_warns_when_watermark_is_missing(pit_root) -> None:
    built = build_initial_panel()
    sink: dict[str, Any] = {}
    code = run_cli(["--verify"], sink=sink)
    report = sink["result"]
    assert code == 0
    assert any("last_ann_date" in w for w in report["warnings"])
    assert report["hard_failures"] == []


# ─── 9. 无面板 → 先全量 ──────────────────────────────────────────────

def test_incremental_without_panel_points_to_full_build(pit_root) -> None:
    write_statements(base_rows())
    sink: dict[str, Any] = {}
    code = run_cli(["--incremental"], sink=sink)
    assert code == 2
    assert "全量" in json.dumps(sink["result"], ensure_ascii=False)
    assert not list((pit_root / "fundamentals_pit").glob("panel.parquet"))


# ─── 10. 幂等 + 水位来源 ─────────────────────────────────────────────

def test_incremental_is_idempotent(pit_root) -> None:
    build_initial_panel()
    write_statements(staged(base_rows(), new_period_rows()))

    first = pi.incremental_build(end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)
    after_first = snapshot(fh.panel_path())
    second = pi.incremental_build(end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)

    assert first["rows_added"] > 0
    assert second["skipped"] and second["rows_added"] == 0
    assert snapshot(fh.panel_path()) == after_first


def test_watermark_comes_from_meta_then_falls_back_to_panel(pit_root) -> None:
    build_initial_panel()
    wm = pi.read_watermark()
    assert wm["source"] == "panel" and wm["last_ann_date"] == 20240426  # meta 没有字段

    write_statements(staged(base_rows(), new_period_rows()))
    pi.incremental_build(end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)
    wm2 = pi.read_watermark()
    assert wm2["source"] == "meta" and wm2["last_ann_date"] == 20240828

    empty = pi.read_watermark({}, panel=None)  # 没有 meta 字段、也没有面板 → 不猜
    assert empty["source"] == "none" and empty["last_ann_date"] is None


# ─── 11. CLI 参数与其它模式 ──────────────────────────────────────────

def test_cli_mode_conflicts_exit_3(pit_root) -> None:
    assert run_cli(["--full", "--dry-run"]) == 3
    assert run_cli(["--incremental", "--verify"]) == 3
    assert run_cli(["--restore"]) == 3
    assert run_cli(["--nonsense"]) == 3


def test_restore_from_backup(pit_root) -> None:
    build_initial_panel()
    original = content(fh.panel_path())
    backup = fh.pit_dir() / "_backup_test"
    backup.mkdir(parents=True)
    for name in ("panel.parquet", "meta.json"):
        shutil.copy2(fh.pit_dir() / name, backup / name)
    write_statements(staged(base_rows(), new_period_rows()))
    pi.incremental_build(end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)
    assert content(fh.panel_path()) != original

    assert run_cli(["--restore", str(backup)]) == 0
    assert content(fh.panel_path()) == original
    assert content(fh.panel_meta_path()) == content(backup / "meta.json")
    assert not pi.lock_path().exists()


def test_full_reuse_of_rebuild_script_and_exit_mapping(pit_root, monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(pm.subprocess, "run", fake_run)
    sink: dict[str, Any] = {}
    assert run_cli(["--full"], sink=sink) == 0
    assert calls and calls[0][1].endswith(str(Path("scripts") / "ops" / "rebuild_pit_panel.py"))
    assert sink["result"]["mode"] == "full"

    def failing_run(cmd, **kwargs):
        return type("R", (), {"returncode": 3, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(pm.subprocess, "run", failing_run)
    assert run_cli(["--full"]) == 2


def test_cli_exit_code_helper_maps_errors() -> None:
    assert pm.EXIT_OK == 0 and pm.EXIT_ERROR == 2 and pm.EXIT_CONFIG == 3


# ─── 12. 真实缓存的形状：无效变体/脏行不能把掩码错位（T33 实测踩过的坑）──

def dirty_rows() -> dict[str, list[dict[str, Any]]]:
    """带脏数据的缓存：非合并报表变体、计算数变体、非法 code、缺 ANN_DATE 的行。"""
    inc = [
        inc_row("600001", "20231231", "20240315", 3000, 1800, 600),
        inc_row("600001", "20240331", "20240426", 1000, 600, 200),
        inc_row("600001", "20240630", "20240828", 1100, 650, 230),
        inc_row("600001", "20240630", "20240828", 4000, 2600, 900, st=2),        # 母公司报表：不取
        inc_row("600001", "20240630", "20240828", 5000, 2600, 900),              # 下面改成 calc=1
    ]
    inc[-1]["IS_CALCULATION"] = 1                                                # 计算数：不取
    inc.append({**inc_row("BADCODE", "20240630", "20240828", 1, 1, 1), "code": "不要紧",
                "MARKET_CODE": "不要紧"})                                        # 非法 code：不取
    bs = [
        bs_row("600001", "20231231", "20240315", 4000, 2000, 1600, 800, 400, 500, 2000, 1000),
        bs_row("600001", "20240331", "20240426", 4200, 2100, 1700, 850, 420, 520, 2100, 1000),
        bs_row("600001", "20240630", "20240828", 4300, 2150, 1750, 860, 430, 530, 2150, 1000),
    ]
    cf = [cf_row("600001", "20240630", "20240828", 120)]
    return {"income": inc, "balance_sheet": bs, "cash_flow": cf, "dividend": []}


def test_dirty_cache_rows_do_not_shift_the_selection_mask(pit_root) -> None:
    build_initial_panel()
    write_statements(dirty_rows())
    statements = fh.load_statements()
    index = pi._announcement_index(statements)
    assert len(index) < sum(len(f) for f in statements.values())  # 脏行确实被识别出来
    scan = pi._panel_scan(sorted({c for c in index["code"]}))
    classification = pi._classify_pairs(index, 20240426, scan)
    assert classification["affected"] == [("600001", "20240630")]

    restricted = pi._restricted_statements(statements, classification["affected"], index, [])
    assert set(restricted) == {"income", "balance_sheet", "cash_flow"}
    for table, frame in restricted.items():
        original = statements[table]
        # 掩码选中的行必须逐值来自原表（不是错位后的行），且不会比原表更长
        assert 0 < len(frame) <= len(original)
        assert frame.reset_index(drop=True).equals(
            original.loc[[i for i in frame.index]].reset_index(drop=True))
    # 变体过滤发生在派生层：切片保留原表行，但派生只能用合并报表实际数（最早公告那一条）
    income = restricted["income"]
    assert len(income[income["REPORTING_PERIOD"] == "20240630"]) == 3
    derived = fh.derive_indicators(restricted, INDUSTRY_DF)
    gross = derived[(derived["indicator"] == "gross_margin") & (derived["report_period"] == "20240630")]
    assert len(gross) == 1 and str(gross["code"].iloc[0]) == "600001"
    assert abs(float(gross["value"].iloc[0]) - (1100 - 650) / 1100) < 1e-9  # 不是 4000/5000 那两条脏变体


def test_valid_variant_mask_matches_rowwise_helper(pit_root) -> None:
    rows = dirty_rows()["income"] + dirty_rows()["balance_sheet"]
    frame = pd.DataFrame(rows)
    vector = pi._valid_variant_mask(frame)
    rowwise = frame.apply(fh._valid_variant, axis=1).to_numpy()
    assert len(vector) == len(frame)
    assert (vector == rowwise).all()
    assert vector.sum() < len(frame)  # 确实有行被剔掉，不是恒真


# ─── 13. 真实缓存会遇到的两种"算不出行"情况：挂起，不是失败 ───────────

def div_row(code, period, ann, per_share, base_share):
    return {"code": code, "MARKET_CODE": market(code), "DIV_PROGRESS": 1,
            "DVD_PER_SHARE_PRE_TAX_CASH": per_share, "REPORT_PERIOD": period,
            "ANN_DATE": ann, "DIV_BASESHARE": base_share,
            "DATE_EX": None, "DATE_EQY_RECORD": None}


def q3_full_rows(ann: str = "20240828") -> dict[str, list[dict[str, Any]]]:
    return {
        "income": [inc_row("600001", "20240930", ann, 1200, 700, 260, rd=120, eps=0.26)],
        "balance_sheet": [bs_row("600001", "20240930", ann, 4400, 2200, 1800, 900, 440, 540, 2200, 1000)],
        "cash_flow": [cf_row("600001", "20240930", ann, 140)],
    }


def _pairs(value) -> set[tuple[str, str]]:
    return {tuple(item) for item in value}


def test_dividend_only_announcements_never_produce_rows_and_are_not_parked(pit_root) -> None:
    """分红公告不是期次报表：全量口径也不会生成行，所以不挂 pending，也不算错误。"""
    build_initial_panel()
    before_panel = content(fh.panel_path())
    dividends_only = {"dividend": [div_row("600001", "20240930", "20240828", 1.5, 1000.0)]}
    write_statements(staged(base_rows(), dividends_only))

    sink: dict[str, Any] = {}
    assert run_cli(["--incremental"], sink=sink) == 0  # 不是错误：退出 0
    result = sink["result"]
    assert result["skipped"] is True
    assert result["reason"] == "new_announcements_have_no_derivable_statements"
    assert _pairs(result["affected_pairs"]) == {("600001", "20240930")}
    assert result["rows_added"] == 0
    assert content(fh.panel_path()) == before_panel  # 面板不动

    meta = read_meta()
    assert meta["pending_pairs"] == []  # 只有分红公告 → 不挂起
    assert int(meta["last_ann_date"]) == 20240828

    # 真正的期次报表之后到达（ANN_DATE 更晚）→ 正常增量补上，不需要 --full
    write_statements(staged(base_rows(), dividends_only, q3_full_rows(ann="20240902")))
    second = pi.incremental_build(end=END, trading_days=CAL_DAYS, industry_df=INDUSTRY_DF)
    assert second["ok"] and not second["skipped"]
    assert _pairs(second["affected_pairs"]) == {("600001", "20240930")}
    assert second["rows_added"] > 0
    assert read_meta()["pending_pairs"] == []
    assert len(rows_of(panel_frame(), "600001", "20240930")) > 0


def test_announcement_after_the_last_known_trade_day_is_parked_then_applied(pit_root) -> None:
    """公告日就是日历最后一个交易日：本轮不落，但水位照常推进，下一轮（日历延长）自动补上。"""
    build_initial_panel()
    before_panel = content(fh.panel_path())
    write_statements(staged(base_rows(), q3_full_rows(ann="20241108")))

    sink: dict[str, Any] = {}
    assert run_cli(["--incremental"], sink=sink) == 0
    result = sink["result"]
    assert result["skipped"] is True
    assert result["reason"] == "no_effective_trade_date_within_calendar_yet"
    assert result["deferred_announcements"] > 0
    assert result["rows_added"] == 0
    assert content(fh.panel_path()) == before_panel

    meta = read_meta()
    assert int(meta["last_ann_date"]) == 20241108  # 水位推进，但 pair 不会被甩掉
    assert _pairs(meta["pending_pairs"]) == {("600001", "20240930")}

    extended = CAL_DAYS + [20241111, 20241112]
    second = pi.incremental_build(end="20241112", trading_days=extended, industry_df=INDUSTRY_DF)
    assert second["ok"] and not second["skipped"]
    assert _pairs(second["affected_pairs"]) == {("600001", "20240930")}
    assert second["rows_added"] > 0
    assert int(second["new_trade_date_range"][0]) == 20241111
    assert read_meta()["pending_pairs"] == []
    frame = panel_frame()
    parked_rows = rows_of(frame, "600001", "20240930")
    assert len(parked_rows) > 0
    assert int(parked_rows["trade_date"].min()) == 20241111
    assert {int(x) for x in parked_rows["ann_date"]} == {20241108}
