"""T18-C 数据口径抽查（只读，不写任何数据文件）。

A) 20 码日线 qfq：镜像 q_close ↔ stockdb SDK fq="qfq" 收盘（逐值），并自检 q_close == close*adj_factor
B) 10 码 60m：bar 终点标签合法性 + 与 stockdb 60m 收盘对账 + 14:00 bar close == 当日日线 close
C) PIT：抽 20 码（并全量统计）断言 trade_date > ann_date（无未来函数）
D) 占位清洗：全量镜像日K + 全量年度面板，未标记占位行必须为 0；面板行数与日K行数一致

输出：data_audit_results.json / data_audit.csv / data_audit.log
"""
from __future__ import annotations

import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

import pandas as pd  # noqa: E402
import numpy as np  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # 仓库根：复用 quantgpt 唯一口径实现

MIRROR = Path(r"G:/ptrade/data/mirror")
PANEL = MIRROR / "panel"
XINGYAO_60M = Path(r"G:/ptrade/data/xingyao/60m")
CONSTITUENTS = Path(r"G:/ptrade/data/xingyao/index_constituent/hs300.parquet")
PIT_PANEL = Path(r"G:/ptrade/data/xingyao/fundamentals_pit/panel.parquet")
SDK_PATH = r"G:/ptrade/free-stockdb/stockdb/pybao"

BAR_END_LABELS = {"10:30", "11:30", "14:00", "15:00"}
PLACEHOLDER_COLS = ["date", "open", "high", "low", "close", "volume", "is_placeholder"]
PANEL_COLS = ["trade_date", "code", "open", "high", "low", "close", "volume", "is_placeholder"]
QFQ_TOL_ABS = 0.01        # 镜像 q_* 保留 4 位小数，SDK 给 2 位 → 允许 0.01
QFQ_TOL_SELF = 1e-4       # 项目既有审计判据：|q_close - close*adj_factor|
DAILY_WINDOW = ("20240101", "20241231")
RECENT_WINDOW = ("20261102", "20261204")
M60_WINDOW = ("20261102", "20261204")


def log(msg: str) -> None:
    C.append_log("data_audit.log", f"[{time.strftime('%H:%M:%S')}] {msg}")


def hs300_at(date: str = "20240628") -> list[str]:
    df = pd.read_parquet(CONSTITUENTS)
    out = df[(df["indate"].astype(str) <= date) &
             (df["outdate"].isna() | (df["outdate"].astype(str) > date))]["stock6"].astype(str).tolist()
    return sorted(set(out))


def ex_of(code: str) -> str:
    if code.startswith(("6", "5", "9")):
        return "sh"
    if code.startswith(("4", "8")):
        return "bj"
    return "sz"


def mirror_daily(code: str) -> pd.DataFrame | None:
    p = MIRROR / "daily" / f"{ex_of(code)}_{code}.parquet"
    if not p.exists():
        return None
    df = pd.read_parquet(p)
    df["date"] = df["date"].astype(str)  # 镜像 date 是 int64，统一成 YYYYMMDD 字符串再对账
    return df


def sdk_open():
    if SDK_PATH not in sys.path:
        sys.path.insert(0, SDK_PATH)
    from stock_sdk import rd  # noqa: PLC0415
    return rd


def audit_qfq(rd, codes: list[str]) -> list[dict]:
    rows = []
    for code in codes:
        rec = {"check": "daily_qfq_vs_stockdb", "code": code}
        m = mirror_daily(code)
        if m is None:
            rec["status"] = "mirror_file_missing"
            rows.append(rec)
            continue
        try:
            sdk = rd.get_data(code, start=DAILY_WINDOW[0], end=DAILY_WINDOW[1], frequency="1d", fq="qfq", as_df=True)
            recent = rd.get_data(code, start=RECENT_WINDOW[0], end=RECENT_WINDOW[1], frequency="1d", fq="qfq", as_df=True)
        except Exception as e:
            rec["status"] = f"stockdb_error: {type(e).__name__}: {e}"
            rows.append(rec)
            continue
        if sdk is None or len(sdk) == 0:
            rec["status"] = "stockdb_empty"
            rows.append(rec)
            continue
        s = sdk.copy()
        # SDK 可能给 int 或带分隔符的日期，统一成 YYYYMMDD 8 位
        s["date"] = s["date"].astype(str).str.replace("-", "", regex=False).str.slice(0, 8)
        mg = m[(m["date"].astype(str) >= DAILY_WINDOW[0]) & (m["date"].astype(str) <= DAILY_WINDOW[1])][["date", "close", "adj_factor", "q_close"]]
        j = mg.merge(s[["date", "close"]].rename(columns={"close": "sdk_q_close"}), on="date", how="inner")
        if j.empty:
            rec["status"] = "no_common_dates"
            rows.append(rec)
            continue
        diff = (j["q_close"] - j["sdk_q_close"]).abs()
        # 自身口径一致性：q_close == close * adj_factor（镜像全窗口，含 2024 与最近窗口）
        win = m[(m["date"] >= DAILY_WINDOW[0]) & (m["date"] <= RECENT_WINDOW[1])]
        self_err = (win["q_close"] - win["close"] * win["adj_factor"]).abs()
        rec.update({
            "status": "ok",
            "dates_compared": int(len(j)),
            "max_abs_diff": round(float(diff.max()), 6),
            "median_abs_diff": round(float(diff.median()), 6),
            "max_rel_diff_pct": round(float((diff / j["sdk_q_close"].abs().clip(lower=1e-9)).max()) * 100, 4),
            "dates_over_tol": int((diff > QFQ_TOL_ABS).sum()),
            "self_consistency_rows": int(len(win)),
            "self_consistency_max_abs": round(float(self_err.max()), 8) if len(win) else None,
            "self_consistency_over_tol": int((self_err > QFQ_TOL_SELF).sum()),
        })
        rows.append(rec)
    return rows


def audit_60m(rd, codes: list[str]) -> list[dict]:
    rows = []
    for code in codes:
        rec = {"check": "60m_bar_end_vs_stockdb", "code": code}
        p = XINGYAO_60M / f"{ex_of(code)}_{code}.parquet"
        if not p.exists():
            rec["status"] = "60m_file_missing"
            rows.append(rec)
            continue
        df = pd.read_parquet(p)
        labels = pd.to_datetime(df["datetime"]).dt.strftime("%H:%M")
        bad = (~labels.isin(BAR_END_LABELS)).sum()
        rec["local_rows"] = int(len(df))
        rec["illegal_bar_labels"] = int(bad)
        rec["label_histogram"] = labels.value_counts().to_dict()
        try:
            sdk = rd.get_data(code, start=M60_WINDOW[0], end=M60_WINDOW[1], frequency="60m", as_df=True)
        except Exception as e:
            rec["status"] = f"stockdb_error: {type(e).__name__}: {e}"
            rows.append(rec)
            continue
        if sdk is None or len(sdk) == 0:
            rec["status"] = "stockdb_empty"
            rows.append(rec)
            continue
        s = sdk.copy()
        dtcol = "datetime" if "datetime" in s.columns else "date"
        s["ts"] = pd.to_datetime(s[dtcol].astype(str))
        loc = df[(df["datetime"] >= "2026-11-02") & (df["datetime"] <= "2026-12-04")].copy()
        loc["ts"] = pd.to_datetime(loc["datetime"])
        j = loc.merge(s[["ts", "close"]].rename(columns={"close": "sdk_close"}), on="ts", how="inner")
        if j.empty:
            rec["status"] = "no_common_bars"
            rows.append(rec)
            continue
        diff = (j["close"] - j["sdk_close"]).abs()
        # 收盘 bar == 当日日线收盘（bfq 口径）。本仓库 60m 用 bar 终点标签
        # （10:30/11:30/14:00/15:00），收盘 bar 是 15:00 那根；旧版写死 "14:00" 是
        # bar 起点标签时代的口径，会把盘中价当日线收盘比，产生 0.5~7.9 元的假差异。
        # 改用「每日最后一根 bar」，对起点/终点两种标签都成立。
        j["day"] = j["ts"].dt.normalize()
        last_bar = j.loc[j.groupby("day")["ts"].idxmax()].copy()
        daily = mirror_daily(code)
        bar_vs_daily = None
        if daily is not None and not last_bar.empty:
            d = daily.copy()
            d["dt"] = pd.to_datetime(d["date"].astype(str), format="%Y%m%d")
            last_bar["d"] = last_bar["ts"].dt.normalize()
            jj = last_bar.merge(d[["dt", "close"]].rename(columns={"close": "daily_close"}), left_on="d", right_on="dt", how="inner")
            if not jj.empty:
                dd = (jj["close"] - jj["daily_close"]).abs()
                bar_vs_daily = {"bars": int(len(jj)), "max_abs_diff": round(float(dd.max()), 6),
                                "median_abs_diff": round(float(dd.median()), 6),
                                "closing_bar_labels": sorted(set(jj["ts"].dt.strftime("%H:%M")))}
        rec.update({
            "status": "ok",
            "bars_compared": int(len(j)),
            "max_abs_diff": round(float(diff.max()), 6),
            "median_abs_diff": round(float(diff.median()), 6),
            "sdk_bar_labels_seen": sorted(set(pd.to_datetime(s["ts"]).dt.strftime("%H:%M"))),
            "closing_bar_vs_daily_close": bar_vs_daily,
        })
        rows.append(rec)
    return rows


def audit_pit(codes: list[str]) -> dict:
    """流式扫描 PIT 面板（不整表载入，机器内存紧张时也能跑完）。"""
    import pyarrow.parquet as _pq

    cols = ["code", "trade_date", "indicator", "ann_date", "report_period"]
    pf = _pq.ParquetFile(PIT_PANEL)
    total = sampled = 0
    viol_all = 0
    viol_sub = 0
    n_codes = set()
    examples: list[dict] = []
    wanted = set(codes)
    for batch in pf.iter_batches(batch_size=250_000, columns=cols):
        b = batch.to_pandas()
        b["code"] = b["code"].astype(str)
        b["trade_date"] = b["trade_date"].astype(str)
        b["ann_date"] = b["ann_date"].astype(str)
        total += len(b)
        n_codes.update(b["code"].unique().tolist())
        viol_all += int((b["trade_date"] <= b["ann_date"]).sum())
        sub = b[b["code"].isin(wanted)]
        sampled += len(sub)
        viol_sub += int((sub["trade_date"] <= sub["ann_date"]).sum())
        if len(examples) < 3 and len(sub):
            examples.extend(sub.sort_values(["code", "report_period", "trade_date"]).head(3).to_dict("records"))
    return {
        "check": "pit_no_lookahead",
        "panel_rows_total": int(total),
        "panel_codes": len(n_codes),
        "sampled_codes": len(codes),
        "sampled_rows": int(sampled),
        "sampled_violations": int(viol_sub),
        "global_violations": int(viol_all),
        "strict_assert": "trade_date > ann_date",
        "sampled_first_effective_examples": examples,
    }


def _scan_daily_file(path: Path) -> dict:
    """用项目唯一口径 quantgpt.placeholder_rows.classify_frame 判定占位（不自己另写判据）。"""
    from quantgpt.placeholder_rows import (  # noqa: PLC0415
        KIND_OHL_ZERO,
        KIND_ZERO_VOLUME_FROZEN,
        PLACEHOLDER_COLUMN,
        classify_frame,
    )

    df = pd.read_parquet(path, columns=PLACEHOLDER_COLS)
    flags = classify_frame(df)[0]
    computed = flags[PLACEHOLDER_COLUMN].fillna(False).astype(bool).to_numpy()
    stored = (df[PLACEHOLDER_COLUMN].fillna(False).astype(bool).to_numpy()
              if PLACEHOLDER_COLUMN in df.columns else np.zeros(len(df), dtype=bool))
    kinds = flags.get("placeholder_kind")
    n_ohl = n_frozen = 0
    if kinds is not None:
        kv = kinds.fillna("")
        n_ohl = int((kv == KIND_OHL_ZERO).sum())
        n_frozen = int((kv == KIND_ZERO_VOLUME_FROZEN).sum())
    years = df["date"].astype(str).str[:4].value_counts().to_dict()
    return {
        "file": path.name,
        "rows": int(len(df)),
        "placeholder_rows": int(computed.sum()),
        "kind_ohl_zero": n_ohl,
        "kind_zero_volume_frozen": n_frozen,
        "marked_rows": int(stored.sum()),
        "unmarked_placeholders": int((computed & ~stored).sum()),
        # 键名必须与 audit_placeholders() 的聚合/筛选口径一致（01:20 那次 KeyError 就是这里改名后没同步）
        "marked_not_placeholder": int((~computed & stored).sum()),
        "years": {str(k): int(v) for k, v in years.items()},
    }


def audit_placeholders() -> dict:
    files = sorted((MIRROR / "daily").glob("*.parquet"))
    t0 = time.perf_counter()
    per_file = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for r in ex.map(_scan_daily_file, files):
            per_file.append(r)
    tot = {k: sum(r[k] for r in per_file) for k in ("rows", "placeholder_rows", "kind_ohl_zero",
                                                    "kind_zero_volume_frozen", "marked_rows",
                                                    "unmarked_placeholders", "marked_not_placeholder")}
    log(f"日K 全量扫描 {len(files)} 文件 {tot['rows']} 行 用时 {time.perf_counter()-t0:.1f}s")
    bad_files = [{k: v for k, v in r.items() if k != "years"} for r in per_file
                 if r["unmarked_placeholders"] or r["marked_not_placeholder"]]
    daily_by_year: dict[str, int] = {}
    for r in per_file:
        for y, n in r["years"].items():
            daily_by_year[y] = daily_by_year.get(y, 0) + n

    # 年度面板：未标记占位（同一口径）+ 行数与日K 一致性
    from quantgpt.placeholder_rows import PLACEHOLDER_COLUMN as _PC  # noqa: PLC0415
    from quantgpt.placeholder_rows import classify_frame as _classify  # noqa: PLC0415

    panel_rows_total = 0
    panel_bad = 0
    panel_marked = 0
    panel_by_year: dict[str, int] = {}
    for pf in sorted(PANEL.glob("panel_*.parquet")):
        year = pf.stem.replace("panel_", "")
        df = pd.read_parquet(pf, columns=PANEL_COLS)
        computed = _classify(df)[0][_PC].fillna(False).astype(bool).to_numpy()
        marked = df["is_placeholder"].fillna(False).astype(bool).to_numpy()
        panel_rows_total += int(len(df))
        panel_by_year[year] = int(len(df))
        panel_bad += int((computed & ~marked).sum())
        panel_marked += int(marked.sum())
    mismatch = {y: (daily_by_year.get(y, 0), panel_by_year.get(y, 0)) for y in sorted(set(daily_by_year) | set(panel_by_year))
               if daily_by_year.get(y, 0) != panel_by_year.get(y, 0)}
    log(f"面板扫描 {len(panel_by_year)} 个年度文件 rows={panel_rows_total} 未标记占位={panel_bad}")
    return {
        "check": "placeholder_marking",
        "daily_files": len(files),
        "daily_rows": tot["rows"],
        "daily_placeholder_rows": tot["placeholder_rows"],
        "daily_marked_placeholder_rows": tot["marked_rows"],
        "daily_unmarked_placeholders": tot["unmarked_placeholders"],
        "daily_marked_but_not_placeholder": tot["marked_not_placeholder"],
        "daily_bad_files": bad_files[:20],
        "panel_years": sorted(panel_by_year),
        "panel_rows_total": panel_rows_total,
        "panel_unmarked_placeholders": panel_bad,
        "panel_marked_placeholder_rows": panel_marked,
        "daily_vs_panel_row_mismatch_by_year": mismatch,
        "scan_seconds": round(time.perf_counter() - t0, 1),
    }


def main() -> int:
    C.main_guard()
    t0 = time.time()
    log("开始 T18-C 数据口径抽查（只读）")
    cons = hs300_at()
    log(f"hs300@2024-06-28 在册 {len(cons)} 只")
    step = max(1, len(cons) // 20)
    codes = cons[::step][:20]
    if len(codes) < 20:
        codes = cons[:20]
    log(f"抽样 20 码: {codes}")

    rd_available = True
    try:
        rd = sdk_open()
        probe = rd.get_data("600000", start="20240102", end="20240105", frequency="1d", fq="qfq", as_df=True)
        if probe is None or len(probe) == 0:
            rd_available = False
            log("stockdb 探针返回空 → 后续 stockdb 对比标记不可用")
    except Exception as e:
        rd_available = False
        rd = None
        log(f"stockdb SDK 不可用: {type(e).__name__}: {e}")

    qfq_rows = audit_qfq(rd, codes) if rd_available else [{"check": "daily_qfq_vs_stockdb", "status": "stockdb_unavailable"}]
    ok_q = [r for r in qfq_rows if r.get("status") == "ok"]
    over_tol = [r for r in ok_q if r.get("dates_over_tol", 0) > 0 or r.get("self_consistency_over_tol", 0) > 0]
    log(f"日线 qfq 对比: 可比 {len(ok_q)}/{len(codes)} 最大绝对差 "
        f"{max((r['max_abs_diff'] for r in ok_q), default=None)} 超容差码 {len(over_tol)}")

    codes60 = [c for c in codes if (XINGYAO_60M / f"{ex_of(c)}_{c}.parquet").exists()][:10]
    m60_rows = audit_60m(rd, codes60) if rd_available else [{"check": "60m_bar_end_vs_stockdb", "status": "stockdb_unavailable"}]
    ok_m = [r for r in m60_rows if r.get("status") == "ok"]
    bad_labels = [r["code"] for r in ok_m if r.get("illegal_bar_labels", 0)]
    log(f"60m 对账: 可比 {len(ok_m)}/{len(codes60)} 非法 bar 标签码 {bad_labels}")

    pit = audit_pit(codes)
    log(f"PIT: 抽样 {pit['sampled_rows']} 行 违规 {pit['sampled_violations']} / 全量 {pit['global_violations']} (共 {pit['panel_rows_total']} 行)")

    ph = audit_placeholders()
    log(f"占位: 日K 未标记 {ph['daily_unmarked_placeholders']} 面板未标记 {ph['panel_unmarked_placeholders']} 行数不一致年份 {list(ph['daily_vs_panel_row_mismatch_by_year'])}")

    per_code_rows = [{k: v for k, v in r.items() if k != "label_histogram"} for r in qfq_rows + m60_rows]
    C.write_csv("data_audit.csv", per_code_rows)
    out = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_seconds": round(time.time() - t0, 1),
        "sample_codes": codes,
        "sample_codes_60m": codes60,
        "stockdb_available": rd_available,
        "thresholds": {"qfq_abs_tol": QFQ_TOL_ABS, "self_consistency_tol": QFQ_TOL_SELF,
                       "bar_labels_allowed": sorted(BAR_END_LABELS)},
        "daily_qfq": {"rows": qfq_rows,
                      "comparable": len(ok_q),
                      "max_abs_diff_over_all": max((r["max_abs_diff"] for r in ok_q), default=None),
                      "codes_over_tolerance": [r["code"] for r in over_tol]},
        "intraday_60m": {"rows": m60_rows, "comparable": len(ok_m),
                         "codes_with_illegal_bar_labels": bad_labels,
                         "max_median_diff": max((r["median_abs_diff"] for r in ok_m), default=None)},
        "pit": pit,
        "placeholders": ph,
    }
    C.write_json("data_audit_results.json", out)

    fail = bool(over_tol) or bool(bad_labels) or pit["global_violations"] or pit["sampled_violations"] \
        or ph["daily_unmarked_placeholders"] or ph["panel_unmarked_placeholders"] or ph["daily_vs_panel_row_mismatch_by_year"]
    print("=== T18-C 汇总 ===")
    print(f"日线 qfq: 可比 {len(ok_q)}/{len(codes)}, 超容差 {len(over_tol)}")
    print(f"60m: 可比 {len(ok_m)}/{len(codes60)}, 非法标签 {bad_labels}")
    print(f"PIT: 抽样违规 {pit['sampled_violations']}, 全量违规 {pit['global_violations']}")
    print(f"占位: 日K未标记 {ph['daily_unmarked_placeholders']}, 面板未标记 {ph['panel_unmarked_placeholders']}, 行数不一致 {list(ph['daily_vs_panel_row_mismatch_by_year'])}")
    return 1 if fail else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        raise SystemExit(2)
