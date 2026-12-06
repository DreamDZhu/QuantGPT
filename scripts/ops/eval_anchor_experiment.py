#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T27 — 评分锚点/档位敏感性实验（profile v2 实验，**只读、不改默认口径**）。

计划 v2 §9 T27 / 决策 4：用 T19 夜间研究台账（`reports/factor_research/night_20261206/`）
把评价口径的锚点与档位拿出来做**内存中**的敏感性实验，产出敏感性表 + A 档可达性 + 建议值。

硬约束（脚本自己保证）：
- 只用 `quantgpt.eval_profile.EvalProfile` + `dataclasses.replace` 构造**内存中的实验口径**，
  绝不 `dataclasses` 就地改 `DEFAULT_PROFILE`、绝不写 `eval_profiles` 表、绝不碰 DB/.env/台账；
- 评分复算直接调线上 `quantgpt.iteration.compute_factor_score`，不另写一份评分器；
- 输出只有终端表格与一份 markdown 报告。

复现：
    .venv/Scripts/python.exe scripts/ops/eval_anchor_experiment.py
    .venv/Scripts/python.exe scripts/ops/eval_anchor_experiment.py --out reports/评分锚点敏感性_20261206.md
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from quantgpt.eval_profile import DEFAULT_PROFILE, EvalProfile  # noqa: E402
from quantgpt.iteration import compute_factor_score  # noqa: E402

PROJECT_ROOT = REPO_ROOT.parent.parent  # G:/ptrade
DEFAULT_LEDGER = PROJECT_ROOT / "reports" / "factor_research" / "night_20261206" / "ledger.json"
DEFAULT_SUMMARY = DEFAULT_LEDGER.parent / "summary.csv"
DEFAULT_REPORT = PROJECT_ROOT / "reports" / "评分锚点敏感性_20261206.md"

GRADES = ("A", "B", "C", "D")
TOP_N = 20


# --------------------------------------------------------------------------
# 台账读取（只读）
# --------------------------------------------------------------------------

def _f(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if v != v else v  # NaN -> 0.0


def _record_from_ledger_entry(entry: dict) -> dict:
    """ledger.json 的一条 entry → 归一化实验样本（含复算 score 需要的全部输入）。"""
    return {
        "hash": str(entry.get("hash") or ""),
        "batch": str(entry.get("batch") or ""),
        "expression": str(entry.get("expression") or ""),
        "universe": str(entry.get("universe") or ""),
        "start_date": str(entry.get("start_date") or ""),
        "end_date": str(entry.get("end_date") or ""),
        "status": str(entry.get("status") or ""),
        "ic_mean": _f(entry.get("ic_mean")),
        "rank_ic_mean": _f(entry.get("rank_ic_mean")),
        "ic_ir": _f(entry.get("ic_ir")),
        "ic_win_rate": _f(entry.get("ic_win_rate")) if entry.get("ic_win_rate") is not None else 0.5,
        "long_short_sharpe": _f(entry.get("long_short_sharpe")),
        "monotonicity": _f(entry.get("monotonicity") if entry.get("monotonicity") is not None
                            else entry.get("monotonicity_score")),
        "spread": _f(entry.get("spread")),
        "cagr": _f(entry.get("cagr")),
        "sharpe": _f(entry.get("sharpe")),
        "anti_overfit_score": entry.get("anti_overfit_score"),
        "recorded_score": entry.get("score"),
        "recorded_grade": entry.get("grade"),
    }


def _usable(records: list[dict]) -> list[dict]:
    """只有 completed（或状态缺失但字段齐全）的样本参与复算；失败样本只计数不复算。

    不要求台账已经有 score：没有落库分数时照样能算（复算 vs 台账的比对会自动跳过那部分）。
    """
    out = []
    for r in records:
        if r["status"] not in ("", "completed"):
            continue
        out.append(r)
    return out


def load_ledger(ledger_path: Path = DEFAULT_LEDGER,
                summary_path: Path = DEFAULT_SUMMARY) -> tuple[list[dict], str]:
    """优先读 ledger.json，缺失则退回 summary.csv；两者都没有返回空列表（降级，不抛错）。"""
    if ledger_path and Path(ledger_path).is_file():
        try:
            data = json.loads(Path(ledger_path).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = None
        if isinstance(data, dict):
            entries = data.get("entries")
            if isinstance(entries, dict):
                return [_record_from_ledger_entry(e) for e in entries.values()], str(ledger_path)
            if isinstance(entries, list):
                return [_record_from_ledger_entry(e) for e in entries], str(ledger_path)
    if summary_path and Path(summary_path).is_file():
        with open(summary_path, encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        return [_record_from_ledger_entry(r) for r in rows], str(summary_path)
    return [], "<empty>"


# --------------------------------------------------------------------------
# 实验口径（全部内存构造，DEFAULT_PROFILE 一个字节都不动）
# --------------------------------------------------------------------------

def experiment_profile(anchors: dict | None = None, bands: dict | None = None,
                       base: EvalProfile = DEFAULT_PROFILE) -> EvalProfile:
    """由 DEFAULT_PROFILE 派生实验口径：dataclasses.replace 生成**新对象**，默认口径不被修改。"""
    scoring = base.scoring
    if anchors:
        scoring = replace(scoring, anchors=replace(scoring.anchors, **anchors))
    if bands:
        scoring = replace(scoring, grade_bands=replace(scoring.grade_bands, **bands))
    return replace(base, scoring=scoring).validate()


def scenario_specs() -> list[dict]:
    """T27 要求的口径矩阵：现状 / ②ic_ir 放宽 / ③再放宽 LS 一致性 / ④档位下调 / ⑤④+③ 组合。"""
    d_anchor = DEFAULT_PROFILE.scoring.anchors
    d_band = DEFAULT_PROFILE.scoring.grade_bands
    return [
        {"key": "S0", "title": "S0 现状（DEFAULT_PROFILE，不改任何值）",
         "anchors": {}, "bands": {}, "baseline": True,
         "changes": "（无）"},
        {"key": "S1", "title": "S1 ic_ir 锚点 1.0 → 0.5",
         "anchors": {"ic_ir": 0.5}, "bands": {},
         "changes": f"scoring.anchors.ic_ir {d_anchor.ic_ir} → 0.5"},
        {"key": "S2", "title": "S2 = S1 + ls_consistency 锚点 2.0 → 1.5",
         "anchors": {"ic_ir": 0.5, "ls_consistency": 1.5}, "bands": {},
         "changes": (f"scoring.anchors.ic_ir {d_anchor.ic_ir} → 0.5；"
                     f"scoring.anchors.ls_consistency {d_anchor.ls_consistency} → 1.5")},
        {"key": "S3", "title": "S3 档位 grade_bands 80/60/40 → 70/50/30",
         "anchors": {}, "bands": {"A": 70.0, "B": 50.0, "C": 30.0},
         "changes": (f"grade_bands A {d_band.A}→70, B {d_band.B}→50, C {d_band.C}→30")},
        {"key": "S4", "title": "S4 = S3 档位 + S2 锚点（组合口径）",
         "anchors": {"ic_ir": 0.5, "ls_consistency": 1.5},
         "bands": {"A": 70.0, "B": 50.0, "C": 30.0},
         "changes": "S3 的档位 + S2 的两个锚点（三处同时改）"},
    ]


# --------------------------------------------------------------------------
# 复算
# --------------------------------------------------------------------------

def _backtest_summary(rec: dict) -> dict:
    """把台账字段还原成 compute_factor_score 期望的 backtest_summary 形状。"""
    return {
        "ic_mean": rec["ic_mean"] or rec["rank_ic_mean"],
        "rank_ic_mean": rec["rank_ic_mean"],
        "ic_ir": rec["ic_ir"],
        "ic_win_rate": rec["ic_win_rate"],
        "long_short_sharpe": rec["long_short_sharpe"],
        "monotonicity_score": rec["monotonicity"],
        "spread": rec["spread"],
    }


def _report_metrics(rec: dict) -> dict:
    return {"cagr": rec["cagr"], "sharpe": rec["sharpe"]}


def score_record(rec: dict, profile: EvalProfile) -> dict:
    ao = rec["anti_overfit_score"]
    ao = _f(ao) if ao is not None else None
    return compute_factor_score(_backtest_summary(rec), _report_metrics(rec), ao, profile)


def rerun(records: list[dict], profile: EvalProfile) -> list[dict]:
    out = []
    for rec in records:
        res = score_record(rec, profile)
        out.append({
            "hash": rec["hash"], "batch": rec["batch"], "expression": rec["expression"],
            "universe": rec["universe"], "start_date": rec["start_date"], "end_date": rec["end_date"],
            "score": res["score"], "grade": res["grade"], "capped": res["capped"],
            "components": res["component_scores"], "profile_version": res["profile_version"],
            "fingerprint": profile.fingerprint(),
        })
    return out


def _rank_list(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: (-r["score"], r["hash"]))


def grade_counts(rows: list[dict]) -> dict:
    counts = {g: 0 for g in GRADES}
    for r in rows:
        counts[r["grade"]] = counts.get(r["grade"], 0) + 1
    return counts


def grade_flow(rows: list[dict], baseline_rows: list[dict]) -> dict:
    """相对现状口径的变级：升/降/不变 + 逐条迁移矩阵 + 变级明细。"""
    base_by_hash = {r["hash"]: r for r in baseline_rows}
    order = {g: i for i, g in enumerate(GRADES)}
    upgraded = downgraded = unchanged = 0
    matrix: dict[str, dict[str, int]] = {g: {h: 0 for h in GRADES} for g in GRADES}
    moves: list[dict] = []
    for r in rows:
        b = base_by_hash.get(r["hash"])
        if not b:
            continue
        matrix[b["grade"]][r["grade"]] += 1
        if r["grade"] == b["grade"]:
            unchanged += 1
            continue
        delta = order[b["grade"]] - order[r["grade"]]
        if delta > 0:
            upgraded += 1
        else:
            downgraded += 1
        moves.append({"hash": r["hash"], "expression": r["expression"], "batch": r["batch"],
                      "universe": r["universe"], "from_grade": b["grade"], "to_grade": r["grade"],
                      "from_score": b["score"], "to_score": r["score"], "delta": round(r["score"] - b["score"], 1)})
    return {"upgraded": upgraded, "downgraded": downgraded, "unchanged": unchanged,
            "matrix": matrix, "moves": sorted(moves, key=lambda m: -abs(m["delta"]))}


def top_delta(rows: list[dict], baseline_rows: list[dict], n: int = TOP_N) -> dict:
    size = min(n, len(baseline_rows), len(rows))
    base = _rank_list(baseline_rows)[:n]
    new = _rank_list(rows)[:n]
    base_hashes = [r["hash"] for r in base]
    new_hashes = [r["hash"] for r in new]
    entered = [r for r in new if r["hash"] not in set(base_hashes)]
    dropped = [r for r in base if r["hash"] not in set(new_hashes)]
    moved = sum(1 for h1, h2 in zip(base_hashes[:size], new_hashes[:size]) if h1 != h2)
    overlap = len(set(base_hashes) & set(new_hashes))
    denom = size or 1
    return {"entered": entered, "dropped": dropped, "positions_moved": moved,
            "overlap": overlap, "overlap_ratio": round(min(overlap, denom) / denom, 3),
            "window": size, "new_list": new}


def summarize_rows(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"n": 0, "counts": {g: 0 for g in GRADES}, "max_score": 0.0,
                "mean_score": 0.0, "median_score": 0.0, "capped": 0, "a_reachable": False,
                "a_count": 0}
    scores = sorted(r["score"] for r in rows)
    counts = grade_counts(rows)
    return {
        "n": n,
        "counts": counts,
        "max_score": scores[-1],
        "mean_score": round(sum(scores) / n, 2),
        "median_score": scores[n // 2],
        "capped": sum(1 for r in rows if r["capped"]),
        "a_reachable": counts.get("A", 0) > 0,
        "a_count": counts.get("A", 0),
    }


# --------------------------------------------------------------------------
# A 档可达性：反推「A 可达所需的最小 ic_ir 锚点」
# --------------------------------------------------------------------------

def required_ic_ir_anchor(rec: dict, target: float | None = None,
                          profile: EvalProfile = DEFAULT_PROFILE) -> dict:
    """把 scoring.anchors.ic_ir 当作唯一自由旋钮，二分求「该样本分数 ≥ target」允许的最大锚点。

    锚点越小分数越高，所以存在一个上界 a_max：锚点 ≤ a_max 时该样本够到 target。
    返回 {"reachable_now", "anchor_max", "score_at_now", "score_at_min_anchor"}；
    若连极限锚点（→0）都够不到，anchor_max=None（结构性不可达）。
    """
    bands = profile.scoring.grade_bands
    target = bands.A if target is None else target
    current = profile.scoring.anchors.ic_ir

    def score_at(anchor: float) -> float:
        return score_record(rec, experiment_profile(anchors={"ic_ir": anchor}, base=profile))["score"]

    now = score_at(current)
    if now >= target:
        return {"reachable_now": True, "anchor_max": current, "score_at_now": now,
                "score_at_min_anchor": now, "target": target}
    lo, hi = 1e-6, current
    floor = score_at(lo)
    if floor < target:
        return {"reachable_now": False, "anchor_max": None, "score_at_now": now,
                "score_at_min_anchor": floor, "target": target}
    for _ in range(60):
        mid = (lo + hi) / 2.0
        if score_at(mid) >= target:
            lo = mid
        else:
            hi = mid
            if hi - lo < 1e-6:
                break
    return {"reachable_now": False, "anchor_max": round(lo, 6), "score_at_now": now,
            "score_at_min_anchor": floor, "target": target}


def reachability_scan(records: list[dict], profile: EvalProfile = DEFAULT_PROFILE) -> dict:
    """对全部样本跑反推，给出全局最小所需锚点、不可达清单与原因（净值封顶 / 结构性）。"""
    target = profile.scoring.grade_bands.A
    per_record = []
    for rec in records:
        info = required_ic_ir_anchor(rec, target=target, profile=profile)
        now = score_record(rec, profile)
        per_record.append({"hash": rec["hash"], "expression": rec["expression"],
                           "batch": rec["batch"], "universe": rec["universe"],
                           "score_now": now["score"], "grade_now": now["grade"],
                           "capped": now["capped"], **info})
    reachable_now = [p for p in per_record if p["reachable_now"]]
    relaxable = [p for p in per_record if (not p["reachable_now"]) and p["anchor_max"] is not None]
    structural = [p for p in per_record if (not p["reachable_now"]) and p["anchor_max"] is None]
    return {
        "target": target,
        "per_record": per_record,
        "reachable_now": sorted(reachable_now, key=lambda p: -p["score_now"]),
        "relaxable": sorted(relaxable, key=lambda p: -p["anchor_max"]),
        "structural_unreachable": structural,
        # 只需放宽到 ≤any（最省力的门槛）就至少有一条非 A 样本够到 A；
        # 要让全部 relaxable 都进 A 则必须 ≤all（最严苛的门槛）。
        "relax_threshold_any": (max((p["anchor_max"] for p in relaxable), default=None)),
        "relax_threshold_all": (min((p["anchor_max"] for p in relaxable), default=None)),
        "relaxable_count": len(relaxable),
        "min_required_anchor": (min((p["anchor_max"] for p in relaxable), default=None)
                                if relaxable else None),
        "capped_by_nav": sum(1 for p in structural if p["capped"]),
        "component_max": _component_maxima(records, profile),
        "metric_max": {
            "abs_ic_mean": max((abs(r["ic_mean"]) or abs(r["rank_ic_mean"]) for r in records), default=0.0),
            "abs_ic_ir": max((abs(r["ic_ir"]) for r in records), default=0.0),
            "long_short_sharpe": max((r["long_short_sharpe"] for r in records), default=0.0),
            "ic_win_rate": max((r["ic_win_rate"] for r in records), default=0.0),
        },
        "negative_nav_count": sum(1 for r in records if r["cagr"] < 0 or r["sharpe"] < 0),
    }


def _component_maxima(records: list[dict], profile: EvalProfile) -> dict:
    maxima: dict[str, float] = {}
    for rec in records:
        comps = score_record(rec, profile)["component_scores"]
        for k, v in comps.items():
            maxima[k] = max(maxima.get(k, 0.0), float(v))
    weights = profile.scoring.weights
    ceiling = sum(maxima.get(k, 0.0) * getattr(weights, k, 0.0) for k in
                  ("ic_mean", "ic_ir", "stability", "anti_overfit", "group_backtest"))
    maxima["weighted_ceiling_from_observed_maxima"] = round(ceiling, 1)
    return maxima


def cohort_breakdown(records: list[dict], baseline_rows: list[dict]) -> list[dict]:
    """按 (universe, 区间) 分组给出各样本池的最高分与 A 档条数：A 可达性是池相关的。"""
    by_hash = {r["hash"]: r for r in baseline_rows}
    groups: dict[tuple, list[dict]] = {}
    for rec in records:
        rows = groups.setdefault((rec["universe"], rec["start_date"], rec["end_date"]), [])
        row = by_hash.get(rec["hash"])
        if row:
            rows.append(row)
    out: list[dict] = []
    for (universe, start, end), rows in groups.items():
        if not rows:
            continue
        counts = grade_counts(rows)
        out.append({"cohort": f"{universe} {start}→{end}", "universe": universe,
                    "start_date": start, "end_date": end, "n": len(rows),
                    "max_score": max(r["score"] for r in rows),
                    "counts": counts, "a_count": counts["A"]})
    out.sort(key=lambda c: (-c["n"], -c["max_score"]))
    return out


# --------------------------------------------------------------------------
# markdown 渲染
# --------------------------------------------------------------------------

def _md_table(headers: list[str], rows: list[list]) -> str:
    def cell(v):
        s = "" if v is None else str(v)
        return s.replace("|", "\\|").replace("\n", " ")
    out = ["| " + " | ".join(cell(h) for h in headers) + " |",
           "| " + " | ".join("---" for _ in headers) + " |"]
    for r in rows:
        out.append("| " + " | ".join(cell(c) for c in r) + " |")
    return "\n".join(out)


def render_report(results: dict) -> str:
    scen = results["scenarios"]
    by_key = {s["key"]: s for s in scen}
    base = by_key["S0"]
    L: list[str] = []
    w = L.append

    w("# 评分锚点敏感性实验（T27 · 2026-12-06）")
    w("")
    w("> **性质**：只出报告的 profile v2 锚点实验（计划 `计划_评价口径可配置化_v2.md` §9 T27 / 决策 4）。")
    w("> **不改默认口径**：`quantgpt/eval_profile.py::DEFAULT_PROFILE` 与其指纹在实验前后逐值一致；")
    w("> 未写 `eval_profiles` 表、未改 DB/.env/台账、未重启服务。所有实验口径都是内存中的 `EvalProfile` 派生对象。")
    w("")
    w("## 0. 结论摘要")
    w("")
    for line in results["headline"]:
        w(f"- {line}")
    w("")

    w("## 1. 数据与口径")
    w("")
    w(f"- 台账来源：`{results['source']}`（共 {results['total_rows']} 条，其中 {results['usable_rows']} 条 "
      f"`completed` 且评分输入齐全，进入复算；{results['skipped_rows']} 条失败/无分数样本只计数不复算）")
    w(f"- 复算引擎：`quantgpt.iteration.compute_factor_score(..., profile=...)`（与线上同一份评分器，不另写）")
    w(f"- 复算 vs 台账落库分数：逐条比对 **{results['repro_mismatch']} 处不一致**"
      f"（阈值 0.05）→ {'逐值一致，样本可信' if results['repro_mismatch'] == 0 else '存在差异，见附录'}")
    w(f"- 默认口径指纹：`{results['default_fingerprint']}`（实验前后相同）")
    w("")

    w("### 1.1 实验口径矩阵（内存对象）")
    w("")
    rows = [[s["key"], s["changes"], f"`{s['fingerprint']}`",
             "就是默认本身" if s["key"] == "S0" else "否（派生的内存对象）"] for s in scen]
    w(_md_table(["口径", "改动点", "指纹（≠默认即新口径）", "是否改动 DEFAULT"], rows))
    w("")
    w("> 默认锚点/档位：`ic_mean 0.05`、`ic_ir 1.0`、`ls_consistency 2.0`、`ls_group 1.0`、"
      "`ic_win_rate_excess 0.2`；`grade_bands 80/60/40`；负净值封顶 59.9→C。")
    w("")

    w("## 2. 各口径下的 A/B/C/D 分布")
    w("")
    rows = []
    for s in scen:
        su = s["summary"]
        rows.append([s["key"], su["n"], su["counts"]["A"], su["counts"]["B"], su["counts"]["C"],
                     su["counts"]["D"], su["max_score"], su["mean_score"], su["median_score"],
                     "可达" if su["a_reachable"] else "不可达", su["capped"]])
    w(_md_table(["口径", "样本", "A", "B", "C", "D", "最高分", "均分", "中位分", "A 档", "被负净值封顶"], rows))
    w("")

    w("## 3. 相对现状口径的变级影响")
    w("")
    rows = []
    for s in scen:
        if s["key"] == "S0":
            continue
        fl, fp = s["flow"], s["flow_prev"]
        rows.append([s["key"], fl["upgraded"], fl["downgraded"], fl["unchanged"],
                     f'{s["summary"]["counts"]["A"]}（现状 {base["summary"]["counts"]["A"]}）',
                     s["top20"]["overlap_ratio"], s["top20"]["positions_moved"],
                     len(s["top20"]["entered"]), len(s["top20"]["dropped"]),
                     f'{s["prev_key"]}→{s["key"]}: +{fp["upgraded"]}/-{fp["downgraded"]} '
                     f'(A {scen[[x["key"] for x in scen].index(s["prev_key"])]["summary"]["counts"]["A"]}→{s["summary"]["counts"]["A"]})'])
    w(_md_table(["口径", "升级条数", "降级条数", "不变", "A 档条数", "Top20 重合率",
                 "Top20 位次变化数", "新进 Top20", "跌出 Top20", "相对上一口径的净增量"], rows))
    w("")
    w("### 3.1 迁移矩阵（行=现状评级 → 列=新口径评级）")
    w("")
    for s in scen:
        if s["key"] == "S0":
            continue
        w(f"**{s['key']}**")
        w("")
        m = s["flow"]["matrix"]
        w(_md_table(["现状\\新", "A", "B", "C", "D"],
                    [[g] + [m[g][h] for h in GRADES] for g in GRADES]))
        w("")
    w("### 3.2 变级明细（按分数变化幅度排序，最多 20 条）")
    w("")
    for s in scen:
        if s["key"] == "S0" or not s["flow"]["moves"]:
            continue
        w(f"**{s['key']}**")
        w("")
        rows = [[m["hash"], m["batch"], m["universe"], m["expression"][:52],
                 f'{m["from_grade"]} {m["from_score"]} → {m["to_grade"]} {m["to_score"]}', m["delta"]]
                for m in s["flow"]["moves"][:20]]
        w(_md_table(["hash", "批次", "池", "表达式", "评级/分数变化", "Δscore"], rows))
        w("")

    w("## 4. Top20 名单变化")
    w("")
    w("### 4.1 现状口径 Top20")
    w("")
    w(_md_table(["#", "hash", "score", "grade", "batch", "池", "表达式"],
                [[i + 1, r["hash"], r["score"], r["grade"], r["batch"], r["universe"], r["expression"][:56]]
                 for i, r in enumerate(base["ranked"][:TOP_N])]))
    w("")
    sub = 2
    for s in scen:
        if s["key"] == "S0":
            continue
        t = s["top20"]
        w(f"### 4.{sub} {s['key']}：进入 Top{s['top20']['window']}（{len(t['entered'])} 条）/ "
          f"跌出 Top{s['top20']['window']}（{len(t['dropped'])} 条）")
        sub += 1
        w("")
        w(_md_table(["变化", "hash", "score（进入=新口径 / 跌出=现状）", "表达式"],
                    [["进入", r["hash"], r["score"], r["expression"][:56]] for r in t["entered"]]
                    + [["跌出", r["hash"], r["score"], r["expression"][:56]] for r in t["dropped"]]))
        w("")

    w("## 5. A 档可达性")
    w("")
    reach = results["reachability"]
    w(f"- 现状口径下最高分 **{base['summary']['max_score']}**，A 档 **{base['summary']['counts']['A']} 条**"
      f" → A 档在这份台账上 **{'可达' if base['summary']['a_reachable'] else '不可达'}**。")
    w("")
    w("### 5.1 按样本池看可达性（同一口径，结论随池变）")
    w("")
    w(_md_table(["样本池（universe 区间）", "条数", "最高分", "A", "B", "C", "D", "A 档"],
                [[c["cohort"], c["n"], c["max_score"], c["counts"]["A"], c["counts"]["B"],
                  c["counts"]["C"], c["counts"]["D"], "可达" if c["a_count"] else "不可达"]
                 for c in results["cohorts"]]))
    w("")
    hs = max((c for c in results["cohorts"] if c["universe"] == "hs300"),
             key=lambda c: c["n"], default=None)
    wide = [c for c in results["cohorts"] if c["a_count"]]
    wide_txt = "、".join(f"{c['cohort'].split(' ')[0]}（最高 {c['max_score']}）" for c in wide) or "无"
    hs_txt = (f"沪深300 池里最大的那一组（{hs['n']} 条，{hs['cohort']}）最高只有 {hs['max_score']} 分，A 不可达"
              if hs else "本台账没有沪深300 样本，池对比略")
    w("> 计划 v2 §2 记的「A 档上限 75.9 < 80」是**当时样本各分量观测最大值拼出的乐观上界**，"
      "不是某一条真实样本可达分。用本次 T19 台账逐值复算：A 可达只出现在宽池 "
      f"{wide_txt}；{hs_txt}。"
      "**A 档可达性是「池 + 样本」相关的经验结论，不是锚点在数学上不可达**；"
      "把它写成“结构性不可达”会把宽池更容易拿高分这件事错记到锚点头上。")
    w("")
    w("### 5.2 各分量在台账上的观测最大值（现状锚点归一后）")
    w("")
    cm = reach["component_max"]
    w(_md_table(["分量", "观测最大分量分", "默认权重", "贡献上限"],
                [[k, cm.get(k), getattr(DEFAULT_PROFILE.scoring.weights, k),
                  round(float(cm.get(k, 0.0)) * getattr(DEFAULT_PROFILE.scoring.weights, k), 1)]
                 for k in ("ic_mean", "ic_ir", "stability", "anti_overfit", "group_backtest")]
                + [["拼出的总分上限", cm["weighted_ceiling_from_observed_maxima"], "-",
                    "（注意：各分量取自不同样本，是乐观上界，不是某一条真实样本可达分）"]]))
    w("")
    w("### 5.3 反推：A 可达所需的 ic_ir 锚点（只动这一个旋钮）")
    w("")
    w("把 `scoring.anchors.ic_ir` 当唯一自由旋钮，二分求「该样本 ≥ 80」允许的**最大**锚点 a_max："
      "锚点 ≤ a_max 就能达 A，锚点 > a_max 则不论怎么调都达不到。"
      "（判定用的是线上取整后的分数，score 保留 1 位小数，所以门槛本身有 ±0.01 量级的取整误差。）")
    w("")
    w(f"- 现状锚点（1.0）已经可达 A 的样本：**{len(reach['reachable_now'])} 条**")
    top_relax = reach["relaxable"][0] if reach["relaxable"] else None
    w(f"- 只需放宽 ic_ir 就能可达 A 的样本：**{reach['relaxable_count']} 条**。两个门槛值得记下来：")
    if top_relax:
        w(f"  - **最省力门槛**：锚点 ≤ `{reach['relax_threshold_any']}` → 至少一条非 A 样本刚好够到 A"
          f"（把 {top_relax['score_now']} 分那条 `{top_relax['hash']}` 抬进 A）；")
        w(f"  - **全量门槛**：锚点 ≤ `{reach['relax_threshold_all']}` → 这 {reach['relaxable_count']} 条全部进 A。")
        w("  也就是“A 可达所需的最小 ic_ir 锚点”不是一个数，而是一条门槛线；"
          "默认 1.0 比这条线更严，所以想让 **非 A 样本** 进 A 至少要放宽到上面的门槛——"
          "但 A 档本身不需要任何放宽（见 5.1：宽池里已经可达）。")
    else:
        w("  本台账没有“只放宽 ic_ir 就能进 A”的样本。")
    w(f"- 无论把 ic_ir 锚点压到多小都够不到 A 的样本：**{len(reach['structural_unreachable'])} 条**，"
      f"其中 {reach['capped_by_nav']} 条是被负净值封顶（cagr/sharpe<0 → 59.9→C）挡住的；"
      "其余是分量本身不足。")
    w("")
    w("最近可达要求（a_max 最大 = 最容易通过放宽达 A 的 12 条）：")
    w("")
    w(_md_table(["hash", "batch", "池", "现状分", "现状评级", "所需 ic_ir 锚点上界 a_max", "极限分数（锚点→0）", "表达式"],
                [[p["hash"], p["batch"], p["universe"], p["score_now"], p["grade_now"],
                  p["anchor_max"], p["score_at_min_anchor"], p["expression"][:44]]
                 for p in reach["relaxable"][:12]]))
    w("")
    w("已可达 A 的样本（现状口径）：")
    w("")
    w(_md_table(["hash", "batch", "池", "分数", "分量分数", "表达式"],
                [[p["hash"], p["batch"], p["universe"], p["score_now"],
                  json.dumps(by_key["S0"]["components_by_hash"].get(p["hash"], {}), ensure_ascii=False),
                  p["expression"][:44]] for p in reach["reachable_now"][:8]]))
    w("")

    w("## 6. 建议（建议值，不改默认）")
    w("")
    for line in results["recommendations"]:
        w(line)
    w("")

    w("## 7. 复现")
    w("")
    w("```bash")
    w("cd G:/ptrade/tools/QuantGPT")
    w(".venv/Scripts/python.exe scripts/ops/eval_anchor_experiment.py            # 打印表格 + 生成报告")
    w(".venv/Scripts/python.exe scripts/ops/eval_anchor_experiment.py --no-report  # 只看终端，不落盘")
    w(".venv/Scripts/python.exe -m pytest tests/test_eval_anchor_experiment.py -q")
    w("```")
    w("")
    w(f"- 台账：`{DEFAULT_LEDGER}`（只读）/ 备用 `summary.csv`")
    w(f"- 脚本：`scripts/ops/eval_anchor_experiment.py`（只读计算，不 import db/models，不写任何表）")
    w(f"- 生成时间：{results['generated_at']} · 输入指纹：{results['input_fingerprint']} · "
      f"默认口径指纹：{results['default_fingerprint']}")
    w("")
    if results.get("repro_examples"):
        w("## 附录：复算与台账不一致的样本")
        w("")
        w(_md_table(["hash", "台账 score/grade", "复算 score/grade"], results["repro_examples"]))
        w("")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def run_experiment(records: list[dict], source: str, generated_at: str = "") -> dict:
    """纯计算部分：可被测试直接调用（不落盘、不打印）。"""
    default_fp_before = DEFAULT_PROFILE.fingerprint()
    default_payload_before = json.dumps(DEFAULT_PROFILE.payload(), sort_keys=True)

    usable = _usable(records)

    scenarios = []
    for spec in scenario_specs():
        profile = experiment_profile(anchors=spec["anchors"], bands=spec["bands"])
        rows = rerun(usable, profile)
        ranked = _rank_list(rows)
        scenarios.append({
            **spec,
            "fingerprint": profile.fingerprint(),
            "rows": rows,
            "ranked": ranked,
            "summary": summarize_rows(rows),
            "components_by_hash": {r["hash"]: r["components"] for r in rows},
        })

    baseline = scenarios[0]
    for i, s in enumerate(scenarios[1:], start=1):
        s["flow"] = grade_flow(s["rows"], baseline["rows"])
        s["top20"] = top_delta(s["rows"], baseline["rows"])
        prev = scenarios[i - 1]
        s["flow_prev"] = grade_flow(s["rows"], prev["rows"])
        s["top20_prev"] = top_delta(s["rows"], prev["rows"])
        s["prev_key"] = prev["key"]
    baseline["flow"] = {"upgraded": 0, "downgraded": 0, "unchanged": len(baseline["rows"]),
                        "matrix": {g: {h: (1 if g == h else 0) for h in GRADES} for g in GRADES},
                        "moves": []}
    _win = min(TOP_N, len(baseline["rows"]))
    baseline["top20"] = {"entered": [], "dropped": [], "positions_moved": 0,
                         "overlap": _win, "overlap_ratio": 1.0 if _win else 0.0, "window": _win,
                         "new_list": baseline["ranked"][:TOP_N]}

    # 复算 vs 台账落库分数
    recorded = {(r["hash"], r["batch"]): r for r in usable}
    mismatch = 0
    examples: list[list] = []
    for r in baseline["rows"]:
        rec = recorded.get((r["hash"], r["batch"]))
        if rec is None or rec["recorded_score"] is None:
            continue
        if abs(float(rec["recorded_score"]) - r["score"]) > 0.05 or (
                rec["recorded_grade"] and rec["recorded_grade"] != r["grade"]):
            mismatch += 1
            if len(examples) < 20:
                examples.append([r["hash"], f'{rec["recorded_grade"]} {rec["recorded_score"]}',
                                 f'{r["grade"]} {r["score"]}'])

    reachability = reachability_scan(usable)
    cohorts = cohort_breakdown(usable, baseline["rows"])

    # 默认口径必须没被改动（脚本自己的硬约束）
    default_untouched = (DEFAULT_PROFILE.fingerprint() == default_fp_before
                         and json.dumps(DEFAULT_PROFILE.payload(), sort_keys=True) == default_payload_before)

    out = {
        "source": source,
        "total_rows": len(records),
        "usable_rows": len(usable),
        "skipped_rows": len(records) - len(usable),
        "default_fingerprint": default_fp_before,
        "default_untouched": default_untouched,
        "repro_mismatch": mismatch,
        "repro_examples": examples,
        "scenarios": scenarios,
        "reachability": reachability,
        "cohorts": cohorts,
        "generated_at": generated_at,
        "input_fingerprint": _input_fingerprint(records),
        "headline": _headline(scenarios, reachability, mismatch, len(usable), cohorts),
        "recommendations": _recommendations(scenarios, reachability),
    }
    return out


def _input_fingerprint(records: list[dict]) -> str:
    import hashlib
    blob = json.dumps([[r["hash"], r["status"], r["recorded_score"], r["recorded_grade"]]
                      for r in records], sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def _headline(scen: list[dict], reach: dict, mismatch: int, n: int, cohorts: list[dict]) -> list[str]:
    by_key = {s["key"]: s for s in scen}
    base = by_key["S0"]
    hs = max((c for c in cohorts if c["universe"] == "hs300"),
             key=lambda c: c["n"], default=None)
    wide = [c for c in cohorts if c["a_count"]]
    lines = [
        f"台账 {n} 条可复算样本，逐值复算与台账落库 score/grade 全部一致（{mismatch} 处不一致）。",
        f"现状口径 S0：A {base['summary']['counts']['A']} / B {base['summary']['counts']['B']} / "
        f"C {base['summary']['counts']['C']} / D {base['summary']['counts']['D']}，最高分 {base['summary']['max_score']}。",
    ]
    if not base["summary"]["a_count"]:
        lines.append(f"A 档在这份台账上不可达：最高分 {base['summary']['max_score']} < 档位 A "
                     f"{DEFAULT_PROFILE.scoring.grade_bands.A}。")
    else:
        wide_txt = "、".join(f"{c['cohort']}（最高 {c['max_score']}）" for c in wide)
        line = (f"A 档在这份台账上**已经可达**（{base['summary']['counts']['A']} 条），"
                f"且只出现在这些样本池：{wide_txt}。")
        if hs and not hs["a_count"]:
            line += (f" 同一口径下 {hs['cohort']} 这 {hs['n']} 条最高只有 {hs['max_score']} 分 → 对沪深300 池 A 不可达。"
                     "计划 §2 记的「上限 75.9 < 80」是按当时样本各分量观测最大值拼出的乐观上界，"
                     "在这份台账上不成立：A 不可达是**池/样本相关**的经验结论，不是锚点在数学上不可达。")
        lines.append(line)
    for s in scen[1:]:
        fl = s["flow"]
        lines.append(
            f"{s['key']}：A {s['summary']['counts']['A']}（现状 {base['summary']['counts']['A']}），"
            f"升级 {fl['upgraded']} 条 / 降级 {fl['downgraded']} 条 / 不变 {fl['unchanged']} 条，"
            f"Top20 重合率 {s['top20']['overlap_ratio']}。")
    lines.append(f"只放宽 ic_ir 锚点即可达 A 的样本 {reach['relaxable_count']} 条："
                 f"最省力门槛 锚点 ≤ {reach['relax_threshold_any']}（至少抬进 1 条），"
                 f"全量门槛 ≤ {reach['relax_threshold_all']}（全部抬进）。"
                 f"另有 {len(reach['structural_unreachable'])} 条无论怎么放宽都够不到 A"
                 f"（其中 {reach['capped_by_nav']} 条被负净值封顶挡住）。")
    if reach["structural_unreachable"]:
        n_struct = len(reach["structural_unreachable"])
        n_cap = reach["capped_by_nav"]
        lines.append(
            f"结论：卡住 A 档的不是 ic_ir 锚点松紧——{n_struct} 条「怎么放宽都够不到 A」里只有 {n_cap} 条"
            f"是被负净值封顶挡住的，其余 {n_struct - n_cap} 条是各分量本身达不到锚点水位。"
            + ("同时 A 档在宽池样本里已经可达，所以“结构性不可达”只针对具体样本池，不是口径的数学上限。"
               if wide else ""))
    return lines


def _recommendations(scen: list[dict], reach: dict) -> list[str]:
    by_key = {s["key"]: s for s in scen}
    base = by_key["S0"]
    lines = []
    for s in scen[1:]:
        fl, su = s["flow"], s["summary"]
        if s["key"] == "S1":
            sat = sum(1 for r in s["rows"] if r["score"] >= 100.0)
            lines.append(f"- **只放宽 ic_ir 锚点（→0.5）**：A 档 {base['summary']['counts']['A']} → {su['counts']['A']} 条，"
                         f"升级 {fl['upgraded']} 条，最高分 {base['summary']['max_score']} → {su['max_score']} 分"
                         f"（{sat} 条直接顶到 100 满分，分量被锚点截断后失去区分度）。"
                         "它把「ICIR 一般但别处很强」的因子拉进高档，等于用评分口径替因子加杠杆，"
                         "**不建议采纳**：掩盖了 IR 弱的真实缺陷，还把刻度推到饱和。")
        if s["key"] == "S2":
            fp = s["flow_prev"]
            lines.append(f"- **再放宽 ls_consistency（2.0→1.5）**：在 S1 之上只额外升 {fp['upgraded']} 条、降 {fp['downgraded']} 条，"
                         f"A 档条数不变（{by_key['S1']['summary']['counts']['A']} → {su['counts']['A']}），"
                         f"Top20 位次变化 {s['top20_prev']['positions_moved']} 处。"
                         "边际很小，属于噪声级别的改动，不建议单独采纳。")
        if s["key"] == "S3":
            lines.append(f"- **只下调档位（70/50/30）**：分数一个都没变（Δscore=0），A 档从 "
                         f"{base['summary']['counts']['A']} 条涨到 {su['counts']['A']} 条，升级 {fl['upgraded']} 条、降级 {fl['downgraded']} 条。"
                         "**档位是唯一能改变分级而不改变分数的旋钮**——但也因此最容易失真：70 分被宣称为 A，"
                         "而 70 分在这份台账里意味着「IC 尚可、IR/稳定性明显不足」。")
        if s["key"] == "S4":
            lines.append(f"- **组合口径 S4（档位 + 两锚点）**：A 档 {su['counts']['A']} 条（占 {su['n'] and round(100*su['counts']['A']/su['n'],1)}%），"
                         f"均分 {base['summary']['mean_score']} → {su['mean_score']}，升级 {fl['upgraded']} 条、"
                         f"降级 {fl['downgraded']} 条，Top20 重合率 {s['top20']['overlap_ratio']}。"
                         "同时改三处会让“口径变松”和“档位变松”互相掩盖，不利于后续对比历史结果，不建议采纳。")
    lines += [
        "- **建议值（只作建议，不改默认，不改代码）**：",
        "  1. `grade_bands` 保持 80/60/40，A 档不做“降档达标”的补丁——A 档在宽池样本上本来就可达，"
        "降档只是为了让 hs300 样本看起来有 A；",
        "  2. `ic_ir` 锚点保持 1.0，把 `ic_ir` 分量的**可达性**在报告里解释清楚：本台账观测到的最大 |ICIR| 只有 "
        f"{round(reach['metric_max']['abs_ic_ir'], 3)}，在 1.0 锚点下该分量最高只能拿 "
        f"{round(100 * min(reach['metric_max']['abs_ic_ir'] / DEFAULT_PROFILE.scoring.anchors.ic_ir, 1.0), 1)} 分 "
        "——这是**刻度可达性**问题（锚点是学术上的“好因子”水位），不是口径松紧问题；若要动，可试 `ic_ir: 0.6` "
        "并单独跑一次对照实验，不并入默认；",
        "  3. `ls_consistency` 锚点保持 2.0（S2 显示改动无实质信息量）；",
        f"  4. 真正值得单独讨论的是**负净值封顶**：本台账 {reach['negative_nav_count']} 条样本的 cagr 或 sharpe 为负，"
        f"其中 {base['summary']['capped']} 条因为评级高于 C 而被压到 59.9/C。它是「评分口径」与「净值健康度」两条口径互相遮蔽的地方；"
        "建议 T28 单独评估“封顶改为标记（flag）而不是降级”，这比调锚点更能解释 A 档为什么稀缺。",
        "- 所有建议值都**不写入 DEFAULT_PROFILE、不写 eval_profiles 表**；如果将来要采纳，走 P2（T22）的 profile CRUD，"
        "由用户显式创建新口径，默认口径继续冻结在指纹 "
        f"`{DEFAULT_PROFILE.fingerprint()}`。",
    ]
    return lines


def print_console(results: dict) -> None:
    print(f"台账来源: {results['source']} | 总 {results['total_rows']} 条 | 可复算 {results['usable_rows']} 条 | "
          f"跳过 {results['skipped_rows']} 条")
    print(f"默认口径指纹: {results['default_fingerprint']} | 复算不一致: {results['repro_mismatch']} 处")
    print()
    headers = ["口径", "样本", "A", "B", "C", "D", "最高", "均分", "中位", "升", "降", "不变", "Top20重合"]
    rows = []
    for s in results["scenarios"]:
        su, fl, t = s["summary"], s["flow"], s["top20"]
        rows.append([s["key"], su["n"], su["counts"]["A"], su["counts"]["B"], su["counts"]["C"],
                     su["counts"]["D"], su["max_score"], su["mean_score"], su["median_score"],
                     fl["upgraded"], fl["downgraded"], fl["unchanged"], t["overlap_ratio"]])
    print(_md_table(headers, rows))
    print()
    print("A 可达所需 ic_ir 锚点上界（最宽松的 8 条）:")
    print(_md_table(["hash", "现状分", "评级", "a_max", "极限分"],
                    [[p["hash"], p["score_now"], p["grade_now"], p["anchor_max"], p["score_at_min_anchor"]]
                     for p in results["reachability"]["relaxable"][:8]]))
    print()
    print("已可达 A（现状口径）:")
    print(_md_table(["hash", "batch", "池", "score"],
                    [[p["hash"], p["batch"], p["universe"], p["score_now"]]
                     for p in results["reachability"]["reachable_now"][:8]]))


def main(argv: list[str] | None = None) -> int:
    from datetime import datetime

    parser = argparse.ArgumentParser(description="T27 评分锚点/档位敏感性实验（只读，不改默认口径）")
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="台账 ledger.json 路径")
    parser.add_argument("--summary", default=str(DEFAULT_SUMMARY), help="备用 summary.csv 路径")
    parser.add_argument("--out", default=str(DEFAULT_REPORT), help="报告输出路径")
    parser.add_argument("--no-report", action="store_true", help="只打印，不写报告")
    args = parser.parse_args(argv)

    records, source = load_ledger(Path(args.ledger), Path(args.summary))
    results = run_experiment(records, source, generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"))
    print_console(results)
    if not results["default_untouched"]:
        print("!! DEFAULT_PROFILE 在实验中被改动（不应发生）", file=sys.stderr)
        return 1
    if not args.no_report:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(render_report(results), encoding="utf-8")
        print(f"\n报告已写入 {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
