"""T27 评分锚点/档位敏感性实验脚本单测（无网、不连库、不改默认口径）。

锁四件事：
1. **分数变化方向**：只放宽 ic_ir 锚点 → 分数只会变高（单调），且能把 Rank 顺序换掉；
   只改档位 grade_bands → 分数一分都不变，只有评级变；
2. **A 档可达性**：反推门槛存在且自洽；被负净值封顶的样本、以及分量本身不足的样本都是结构性不可达；
   真实 T19 夹具（tests/fixtures/eval_profile_t19_ledger.json，本地文件）复算与线上落库分数逐值一致，
   并复现「宽池可达 A / hs300 不可达」这一池相关结论；
3. **不改默认口径**：实验前后 DEFAULT_PROFILE 的 payload 与指纹逐值相等，锚点/档位字面量不变，
   实验口径只能是 dataclasses.replace 派生出来的新对象；脚本不写任何表；
4. **空台账降级**：没有样本时不抛错，报告仍能生成。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_OPS = _REPO / "scripts" / "ops"
if not (_OPS / "eval_anchor_experiment.py").exists():
    pytest.skip(f"缺少 {_OPS / 'eval_anchor_experiment.py'}", allow_module_level=True)
sys.path.insert(0, str(_OPS))

import eval_anchor_experiment as ex  # noqa: E402
from quantgpt.eval_profile import DEFAULT_PROFILE, ProfileValidationError  # noqa: E402

FIXTURE = _REPO / "tests" / "fixtures" / "eval_profile_t19_ledger.json"
_DB = _REPO / "quantgpt.db"


# ---------------------------------------------------------------- 固定样例（不读文件、不发网络）

def _rec(**kw) -> dict:
    base = dict(hash="SAMPLE", batch="unit", expression="x", universe="hs300",
                start_date="2014-01-01", end_date="2026-12-04", status="completed",
                ic_mean=0.0, rank_ic_mean=0.0, ic_ir=0.0, ic_win_rate=0.5,
                long_short_sharpe=0.0, monotonicity=0.0, spread=0.0, cagr=0.05, sharpe=0.5,
                anti_overfit_score=50.0, recorded_score=None, recorded_grade=None)
    base.update(kw)
    return base


# 现状口径 78.0/B：ic_ir 分量 50 分（|0.5|/1.0），放宽 ic_ir 锚点后封顶 100 → 88.0
RELAX = _rec(hash="RELAX", ic_mean=0.06, ic_ir=0.5, ic_win_rate=0.6, long_short_sharpe=1.0,
             monotonicity=1.0, spread=0.001, anti_overfit_score=90.0)
# 现状口径 80.0/A：ic_ir=0，放宽 ic_ir 锚点对它毫无作用（用来验证「只有 IR 分量被抬」）
NO_IR = _rec(hash="NO_IR", ic_mean=0.06, ic_ir=0.0, ic_win_rate=0.7, long_short_sharpe=2.0,
             monotonicity=1.0, spread=0.001, anti_overfit_score=100.0)
# 与 RELAX 同样的分量，但净值是负的 → 被 59.9→C 封顶，任何锚点都救不回来
NEG_NAV = _rec(hash="NEG_NAV", ic_mean=0.06, ic_ir=0.5, ic_win_rate=0.6, long_short_sharpe=1.0,
               monotonicity=1.0, spread=0.001, anti_overfit_score=90.0, cagr=-0.12, sharpe=-0.4)
# 各分量本身就低：锚点压到 0 也只有 73.8 → 结构性不可达（与净值封顶无关）
STRUCTURAL = _rec(hash="STRUCTURAL", ic_mean=0.03, ic_ir=0.2, ic_win_rate=0.6,
                  long_short_sharpe=1.0, monotonicity=0.6, spread=0.001, anti_overfit_score=75.0)

SAMPLES = [RELAX, NO_IR, NEG_NAV, STRUCTURAL]


def _profile_of(results: dict, key: str):
    for s in results["scenarios"]:
        if s["key"] == key:
            return ex.experiment_profile(anchors=s["anchors"], bands=s["bands"])
    raise KeyError(key)


def _rows(results: dict, key: str) -> dict[str, dict]:
    for s in results["scenarios"]:
        if s["key"] == key:
            return {r["hash"]: r for r in s["rows"]}
    raise KeyError(key)


# ------------------------------------------------------------------ 1. 分数变化方向

def test_relaxing_ic_ir_anchor_only_raises_scores_monotonically():
    """锚点越小分数越高：对每个样例做锚点阶梯，分数必须单调不降；有 IR 信号的样例必须真的变高。"""
    anchors = [1.0, 0.9, 0.8, 0.5, 0.3, 0.1, 1e-3]
    for rec in SAMPLES:
        scores = []
        for a in anchors:
            profile = ex.experiment_profile(anchors={"ic_ir": a})
            scores.append(ex.score_record(rec, profile)["score"])
        assert scores == sorted(scores), f"{rec['hash']} 分数随锚点放宽出现回退: {scores}"

    default = ex.score_record(RELAX, DEFAULT_PROFILE)
    relaxed = ex.score_record(RELAX, ex.experiment_profile(anchors={"ic_ir": 0.5}))
    assert default["score"] == pytest.approx(78.0, abs=0.1)
    assert relaxed["score"] > default["score"]
    assert relaxed["component_scores"]["ic_ir"] > default["component_scores"]["ic_ir"]
    assert relaxed["score"] == pytest.approx(88.0, abs=0.1)

    # ic_ir=0 的样例不受 ic_ir 锚点影响（改动只作用在它声明的那一个分量上）
    untouched = ex.score_record(NO_IR, ex.experiment_profile(anchors={"ic_ir": 0.5}))
    assert untouched["score"] == ex.score_record(NO_IR, DEFAULT_PROFILE)["score"]


def test_s1_upgrades_grades_and_reorders_the_ranking():
    results = ex.run_experiment(SAMPLES, "<synthetic>")
    s0 = _rows(results, "S0")
    s1 = _rows(results, "S1")
    assert s0["RELAX"]["grade"] == "B" and s1["RELAX"]["grade"] == "A"
    assert s1["RELAX"]["score"] > s0["RELAX"]["score"]
    assert s1["NO_IR"]["score"] == s0["NO_IR"]["score"]  # 无 IR 的不被抬
    base_rank = [r["hash"] for r in results["scenarios"][0]["ranked"]]
    new_rank = [r["hash"] for r in next(s for s in results["scenarios"] if s["key"] == "S1")["ranked"]]
    assert base_rank[0] != new_rank[0], "放宽锚点后 Top 名单应该换人"
    flow = next(s for s in results["scenarios"] if s["key"] == "S1")["flow"]
    assert flow["upgraded"] >= 1 and flow["downgraded"] == 0
    assert flow["matrix"]["B"]["A"] >= 1


def test_changing_grade_bands_alters_grades_but_not_scores():
    results = ex.run_experiment(SAMPLES, "<synthetic>")
    s0 = _rows(results, "S0")
    s3 = _rows(results, "S3")
    for h, row in s3.items():
        assert row["score"] == s0[h]["score"], f"{h} 只改档位却改了分数"
        assert row["components"] == s0[h]["components"], f"{h} 只改档位却改了分量"
    # 78.0 落在新档位 [70,80) 里 → 评级从 B 变 A，而 Δscore = 0
    assert s0["RELAX"]["grade"] == "B" and s3["RELAX"]["grade"] == "A"
    moves = next(s for s in results["scenarios"] if s["key"] == "S3")["flow"]["moves"]
    assert moves and all(m["delta"] == 0.0 for m in moves)


# ------------------------------------------------------------------ 2. A 档可达性

def test_reverse_solve_finds_the_ic_ir_anchor_threshold():
    info = ex.required_ic_ir_anchor(RELAX)
    assert info["reachable_now"] is False
    assert info["anchor_max"] is not None
    am = info["anchor_max"]
    # 门槛自洽：正好在门槛上够 80，稍微收紧一点就不够
    assert ex.score_record(RELAX, ex.experiment_profile(anchors={"ic_ir": am}))["score"] >= 80.0
    assert ex.score_record(RELAX, ex.experiment_profile(anchors={"ic_ir": am + 0.01}))["score"] < 80.0
    assert 0.5 < am < 1.0  # 一定比默认锚点严、比 S1 松
    assert info["score_at_min_anchor"] == pytest.approx(88.0, abs=0.1)
    assert info["target"] == DEFAULT_PROFILE.scoring.grade_bands.A


def test_negative_nav_capped_samples_are_structurally_unreachable_for_any_anchor():
    info = ex.required_ic_ir_anchor(NEG_NAV)
    assert info["reachable_now"] is False
    assert info["anchor_max"] is None
    assert info["score_at_min_anchor"] < 80.0
    scored = ex.score_record(NEG_NAV, DEFAULT_PROFILE)
    assert scored["capped"] is True and scored["grade"] == "C"
    assert scored["score"] == pytest.approx(59.9, abs=0.05)


def test_weak_component_samples_are_unreachable_even_at_the_limit():
    info = ex.required_ic_ir_anchor(STRUCTURAL)
    assert info["anchor_max"] is None
    # 锚点压到极限也不到 80，且不是被净值封顶挡住的（区分两种不可达）
    assert info["score_at_min_anchor"] < 80.0
    assert ex.score_record(STRUCTURAL, DEFAULT_PROFILE)["capped"] is False


def test_reachability_scan_classifies_both_kinds_of_unreachable():
    results = ex.run_experiment(SAMPLES, "<synthetic>")
    reach = results["reachability"]
    assert reach["relaxable_count"] == 1
    assert {p["hash"] for p in reach["relaxable"]} == {"RELAX"}
    assert reach["relax_threshold_any"] == pytest.approx(reach["relax_threshold_all"], rel=1e-6)
    # NO_IR 现状就是 80/A → 属于「现状已可达」；两个不可达样例原因各不相同
    assert {p["hash"] for p in reach["reachable_now"]} == {"NO_IR"}
    structural = {p["hash"]: p for p in reach["structural_unreachable"]}
    assert set(structural) == {"NEG_NAV", "STRUCTURAL"}
    assert structural["NEG_NAV"]["capped"] is True
    assert structural["STRUCTURAL"]["capped"] is False
    assert reach["capped_by_nav"] == 1


# ------------------------------------------------------------------ 3. 不改默认口径

def test_default_profile_payload_and_fingerprint_survive_the_experiment():
    payload_before = json.dumps(DEFAULT_PROFILE.payload(), sort_keys=True)
    fingerprint_before = DEFAULT_PROFILE.fingerprint()
    results = ex.run_experiment(SAMPLES, "<synthetic>")
    ex.render_report(results)
    assert DEFAULT_PROFILE.fingerprint() == fingerprint_before
    assert json.dumps(DEFAULT_PROFILE.payload(), sort_keys=True) == payload_before
    assert results["default_untouched"] is True
    assert results["default_fingerprint"] == fingerprint_before


def test_default_profile_literals_are_still_the_pre_change_values():
    """决策 4：T27 不动默认锚点/档位 —— 逐值锁死。"""
    a = DEFAULT_PROFILE.scoring.anchors
    assert (a.ic_mean, a.ic_ir, a.ls_consistency, a.ls_group, a.ic_win_rate_excess) == (
        0.05, 1.0, 2.0, 1.0, 0.2)
    bands = DEFAULT_PROFILE.scoring.grade_bands
    assert (bands.A, bands.B, bands.C) == (80.0, 60.0, 40.0)
    assert DEFAULT_PROFILE.scoring.negative_nav_cap.cap_score == 59.9
    assert DEFAULT_PROFILE.scoring.negative_nav_cap.demote_to == "C"


def test_experiment_profiles_are_derived_objects_with_their_own_fingerprints():
    default_fp = DEFAULT_PROFILE.fingerprint()
    results = ex.run_experiment(SAMPLES, "<synthetic>")
    seen = set()
    for s in results["scenarios"]:
        profile = _profile_of(results, s["key"])
        assert profile.validate() is profile
        if s["key"] == "S0":
            assert profile is DEFAULT_PROFILE or profile.fingerprint() == default_fp
            continue
        assert profile is not DEFAULT_PROFILE
        assert profile.fingerprint() != default_fp
        assert profile.fingerprint() == s["fingerprint"]
        seen.add(profile.fingerprint())
    assert len(seen) == len(results["scenarios"]) - 1, "各套实验口径必须是互不相同的口径"
    # 实验口径确实改了值，而默认口径没被改
    assert _profile_of(results, "S1").scoring.anchors.ic_ir == 0.5
    assert _profile_of(results, "S3").scoring.grade_bands.A == 70.0
    assert DEFAULT_PROFILE.scoring.anchors.ic_ir == 1.0
    assert DEFAULT_PROFILE.scoring.grade_bands.A == 80.0


def test_illegal_experiment_profile_is_rejected_before_it_can_be_used():
    with pytest.raises(ProfileValidationError):
        ex.experiment_profile(bands={"A": 70.0, "B": 80.0, "C": 40.0})  # 不递减
    with pytest.raises(ProfileValidationError):
        ex.experiment_profile(anchors={"ic_ir": 0})  # 锚点必须 > 0


def test_script_never_touches_db_or_network():
    src = (_OPS / "eval_anchor_experiment.py").read_text(encoding="utf-8")
    for banned in ("SessionLocal", "sqlalchemy", "requests.", "httpx", "urlopen",
                   "from .db", "import models", "eval_profiles(", ".commit("):
        assert banned not in src, f"脚本里不该出现 {banned!r}（T27 只读）"
    assert "dataclasses.replace" in src or "replace(" in src


# ------------------------------------------------------------------ 4. 空台账降级

def test_empty_ledger_degrades_without_crash():
    results = ex.run_experiment([], "<empty>")
    assert results["total_rows"] == 0 and results["usable_rows"] == 0
    for s in results["scenarios"]:
        assert s["summary"]["n"] == 0
        assert set(s["summary"]["counts"]) == {"A", "B", "C", "D"}
        assert s["summary"]["a_reachable"] is False
        assert s["ranked"] == []
    reach = results["reachability"]
    assert reach["relaxable_count"] == 0
    assert reach["relax_threshold_any"] is None and reach["relax_threshold_all"] is None
    md = ex.render_report(results)  # 空台账也要能出报告，不能抛错
    assert "A 档可达性" in md
    assert ex.DEFAULT_PROFILE.fingerprint() == results["default_fingerprint"]


def test_missing_ledger_files_return_empty_not_an_error(tmp_path):
    records, source = ex.load_ledger(tmp_path / "nope.json", tmp_path / "nope.csv")
    assert records == [] and source == "<empty>"
    assert ex.main(["--ledger", str(tmp_path / "nope.json"),
                    "--summary", str(tmp_path / "nope.csv"), "--no-report"]) == 0


# ------------------------------------------------------------------ 5. 真实 T19 夹具（本地文件，无网络）

@pytest.mark.skipif(not FIXTURE.is_file(), reason="缺少 T19 台账夹具")
def test_real_t19_fixture_reproduces_recorded_scores_value_for_value():
    records, source = ex.load_ledger(FIXTURE, None)
    assert len(records) >= 5
    results = ex.run_experiment(records, source)
    assert results["repro_mismatch"] == 0, results["repro_examples"]
    s0 = results["scenarios"][0]
    recorded = {r["hash"]: r for r in records}
    for row in s0["rows"]:
        ref = recorded[row["hash"]]
        assert row["score"] == pytest.approx(float(ref["recorded_score"]), abs=0.05)
        assert row["grade"] == ref["recorded_grade"]


@pytest.mark.skipif(not FIXTURE.is_file(), reason="缺少 T19 台账夹具")
def test_a_reachability_on_real_ledger_is_pool_dependent_not_anchor_impossible():
    records, source = ex.load_ledger(FIXTURE, None)
    results = ex.run_experiment(records, source)
    cohorts = results["cohorts"]
    hs = [c for c in cohorts if c["universe"] == "hs300"]
    assert hs, "夹具里应该有 hs300 样本"
    # 沪深300 池：A 不可达（最高分远低于 80）
    assert all(c["a_count"] == 0 for c in hs)
    assert max(c["max_score"] for c in hs) < DEFAULT_PROFILE.scoring.grade_bands.A
    # 但同一口径在宽池里可达 A → 「A 结构性不可达」这个说法只能针对具体池，不能针对锚点
    assert any(c["a_count"] > 0 for c in cohorts)
    assert results["scenarios"][0]["summary"]["a_reachable"] is True
    # 现状锚点下已经可达 A 的样本不需要任何放宽
    assert len(results["reachability"]["reachable_now"]) >= 1
    for p in results["reachability"]["reachable_now"]:
        assert p["reachable_now"] is True


@pytest.mark.skipif(not FIXTURE.is_file(), reason="缺少 T19 台账夹具")
def test_running_the_cli_writes_only_the_report_and_leaves_the_db_file_alone(tmp_path):
    before = _DB.stat().st_mtime_ns if _DB.is_file() else None
    size_before = _DB.stat().st_size if _DB.is_file() else None
    out = tmp_path / "锚点敏感性_测试.md"
    assert ex.main(["--ledger", str(FIXTURE), "--summary", str(tmp_path / "none.csv"),
                    "--out", str(out)]) == 0
    assert out.is_file()
    md = out.read_text(encoding="utf-8")
    for section in ("## 2. 各口径下的 A/B/C/D 分布", "## 3. 相对现状口径的变级影响",
                    "## 5. A 档可达性", "## 6. 建议", "## 7. 复现"):
        assert section in md
    # --no-report 时不落盘（也不该偷偷写默认报告路径）
    default_report = ex.DEFAULT_REPORT
    report_mtime_before = default_report.stat().st_mtime_ns if default_report.is_file() else None
    assert ex.main(["--ledger", str(FIXTURE), "--no-report"]) == 0
    if report_mtime_before is not None:
        assert default_report.stat().st_mtime_ns == report_mtime_before, "--no-report 却写了报告"
    assert list(tmp_path.glob("*.md")) == [out]
    if before is not None:
        assert _DB.stat().st_mtime_ns == before and _DB.stat().st_size == size_before, "脚本不该写数据库文件"
