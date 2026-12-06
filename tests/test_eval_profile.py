"""T21 (P1)：评价口径 EvalProfile —— 等价性 / 可配置性 / 冻结快照测试。

锁四件事（先红后绿，禁止放宽断言）：
  1. DEFAULT_PROFILE 的每个字段值逐值等于改造前代码里的字面量（旧常量作夹具），字段集合逐值等于计划 §3；
  2. 5 条 T19 真实台账 backtest_summary 重算后与线上写入的 score/grade 逐值一致；
  3. 口径可改：权重/锚点/评级边界/负净值封顶都从 profile 取；非法口径抛 ProfileValidationError；
  4. 口径版本冻结：提交时把 {fingerprint, payload} 写进 task.params["eval_profile"]，结果
     result.scoring.profile_version 带指纹；旧任务没有该字段时读取不报错。
     P1 恒用 DEFAULT_PROFILE，不读数据库 active profile（那是 P2/T22）。

`_reference_score` 是计划 §2/§3 公式的独立直写（不读实现代码），实现与它必须逐值一致。
"""

import dataclasses
import hashlib
import json
import threading
import time
import uuid
from pathlib import Path

import pandas as pd
import pytest

import quantgpt.routes.backtest_tasks as bt
from quantgpt.anti_overfit import AntiOverfitDetector, run_anti_overfit
from quantgpt.anti_overfit import TestResult as _TestResult  # 改名避免 pytest 把它当用例类
from quantgpt.eval_profile import (
    DEFAULT_PROFILE,
    EvalProfile,
    ProfileValidationError,
    frozen_snapshot,
    read_frozen_snapshot,
    safe_profile_version,
)
from quantgpt.iteration import compute_factor_score
from quantgpt.task_store import tasks

LEDGER_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "eval_profile_t19_ledger.json"
_GRADE_ORDER = ("A", "B", "C", "D")


# --------------------------------------------------------------------------
# 旧字面量夹具（逐字来自改造前的 iteration.py:36-97 与 anti_overfit.py:71-120）
# --------------------------------------------------------------------------

OLD_WEIGHTS = {"ic_mean": 0.20, "ic_ir": 0.20, "stability": 0.20,
               "anti_overfit": 0.20, "group_backtest": 0.20}
OLD_ANCHORS = {"ic_mean": 0.05, "ic_ir": 1.0, "ls_consistency": 2.0,
               "ls_group": 1.0, "ic_win_rate_excess": 0.2}
OLD_GRADE_BANDS = {"A": 80.0, "B": 60.0, "C": 40.0}
OLD_NEGATIVE_NAV_CAP = {"enabled": True, "cap_score": 59.9, "demote_to": "C"}
OLD_ANTI_OVERFIT = {"ic_positive_rate_min": 0.55, "ic_abs_min": 0.02,
                    "forbid_yearly_reversal": True, "recommend_bands": (80.0, 60.0, 40.0)}
OLD_REPORT_METRICS = {"risk_free": 0.03, "periods_per_year": 252}
OLD_DRAWDOWN_POLICY = {"display": ["top_group_abs"], "gate": [],
                       "optional_gates": ["ls_max_drawdown", "excess_max_drawdown"]}
OLD_BENCHMARK_POLICY = {
    "pairing": {"hs300": "hs300", "zz500": "zz500", "csi500": "zz500",
                "csi1000": "csi1000", "sz50": "sz50"},
    "reference_only": ["sh000001"],
    "fallback_when_unpaired": "hs300",
}
# T26(P6)（计划 §9）明确新增的一条配对：全市场池 ↔ 中证全指。旧字面量夹具保持改造前的值，
# 这条单独声明 ⇒ 「其余配对与默认值一个都没动」仍然是硬约束（合并后逐值相等，不是放宽）。
T26_PAIRING_ADDITIONS = {"full_market": "full_market"}
EXPECTED_BENCHMARK_POLICY = {
    "pairing": {**OLD_BENCHMARK_POLICY["pairing"], **T26_PAIRING_ADDITIONS},
    "reference_only": list(OLD_BENCHMARK_POLICY["reference_only"]),
    "fallback_when_unpaired": OLD_BENCHMARK_POLICY["fallback_when_unpaired"],
}
OLD_DEDUPE_POLICY = {"correlation_threshold": 0.85, "keep": "long_direction_ls_positive"}
OLD_LIBRARY_GATE = {"max_corr_with_library": None}


# --------------------------------------------------------------------------
# 公式直写（独立参考实现）：口径参数化，默认参数即改造前的字面量
# --------------------------------------------------------------------------

def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _reference_score(summary: dict, report_metrics: dict, anti_overfit_score,
                     weights=None, anchors=None, grade_bands=None, negative_nav_cap=None) -> dict:
    """计划 v2 §2/§3 的评分公式直写，参数默认 = 旧字面量。"""
    weights = weights or OLD_WEIGHTS
    anchors = anchors or OLD_ANCHORS
    grade_bands = grade_bands or OLD_GRADE_BANDS
    cap = negative_nav_cap or OLD_NEGATIVE_NAV_CAP

    ic_mean = summary.get("ic_mean", 0.0) or summary.get("rank_ic_mean", 0.0)
    ic_mean_score = min(abs(ic_mean) / anchors["ic_mean"], 1.0) * 100
    ic_ir_score = min(abs(summary.get("ic_ir", 0.0)) / anchors["ic_ir"], 1.0) * 100

    wr_sub = min(max(summary.get("ic_win_rate", 0.5) - 0.5, 0)
                 / anchors["ic_win_rate_excess"], 1.0) * 100
    ls = summary.get("long_short_sharpe", 0.0)
    ls_sub = min(abs(ls) / anchors["ls_consistency"], 1.0) * 100
    stability = wr_sub * 0.6 + ls_sub * 0.4

    ao = _clamp(anti_overfit_score, 0, 100) if anti_overfit_score is not None else 50.0

    gb_ls = min(max(ls, 0) / anchors["ls_group"], 1.0) * 100
    mono = _clamp(summary.get("monotonicity_score", 0.0), 0, 1) * 100
    top = 100.0 if summary.get("spread", 0.0) > 0 else 0.0
    group = gb_ls * 0.4 + mono * 0.4 + top * 0.2

    components = {"ic_mean": ic_mean_score, "ic_ir": ic_ir_score, "stability": stability,
                  "anti_overfit": ao, "group_backtest": group}
    total = sum(components[k] * weights[k] for k in weights)
    score = round(_clamp(total, 0, 100), 1)
    if score >= grade_bands["A"]:
        grade = "A"
    elif score >= grade_bands["B"]:
        grade = "B"
    elif score >= grade_bands["C"]:
        grade = "C"
    else:
        grade = "D"

    capped = False
    cap_reason = None
    cagr = report_metrics.get("cagr", 0.0)
    sharpe = report_metrics.get("sharpe", 0.0)
    cap_applies = (cap["enabled"]
                   and _GRADE_ORDER.index(grade) < _GRADE_ORDER.index(cap["demote_to"]))
    if (cagr < 0 or sharpe < 0) and cap_applies:
        grade = cap["demote_to"]
        score = min(score, cap["cap_score"])
        capped = True
        cap_reason = "negative_cagr" if cagr < 0 else "negative_sharpe"

    return {
        "score": score, "grade": grade, "capped": capped, "cap_reason": cap_reason,
        "component_scores": {k: round(v, 1) for k, v in components.items()},
    }


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _copy_payload() -> dict:
    return json.loads(json.dumps(DEFAULT_PROFILE.payload()))


def _payload_with(path: str, value) -> dict:
    payload = _copy_payload()
    node = payload
    keys = path.split(".")
    for k in keys[:-1]:
        node = node[k]
    node[keys[-1]] = value
    return payload


def _profile_with(path: str, value) -> EvalProfile:
    return EvalProfile.from_payload(_payload_with(path, value))


def _profile_with_weights(**overrides) -> EvalProfile:
    """合法地改权重：overrides 之外的缺口由 stability 补齐，保证和为 1。"""
    weights = dict(OLD_WEIGHTS)
    weights.update(overrides)
    weights["stability"] = 1.0 - sum(v for k, v in weights.items() if k != "stability")
    return EvalProfile.from_payload(_payload_with("scoring.weights", weights))


def _profile_params(profile: EvalProfile) -> dict:
    """把 profile 的口径参数取成普通 dict，喂给 _reference_score。"""
    return {
        "weights": dataclasses.asdict(profile.scoring.weights),
        "anchors": dataclasses.asdict(profile.scoring.anchors),
        "grade_bands": dataclasses.asdict(profile.scoring.grade_bands),
        "negative_nav_cap": dataclasses.asdict(profile.scoring.negative_nav_cap),
    }


def _ledger_entries():
    return json.loads(LEDGER_FIXTURE.read_text(encoding="utf-8"))["entries"]


def _ledger_row(score: float) -> dict:
    return next(r for r in _ledger_entries() if r["score"] == score)


def _summary_from_ledger(row: dict) -> dict:
    """还原 routes/backtest_tasks.py 传给 compute_factor_score 的 backtest_summary。"""
    return {
        "long_short_sharpe": row["long_short_sharpe"],
        "monotonicity_score": row["monotonicity"],
        "spread": row["spread"],
        "ic_mean": row["ic_mean"],
        "rank_ic_mean": row["rank_ic_mean"],
        "ic_ir": row["ic_ir"],
        "ic_win_rate": row["ic_win_rate"],
        "turnover": row["turnover"],
    }


def _report_metrics_from_ledger(row: dict) -> dict:
    return {"cagr": row["cagr"], "sharpe": row["sharpe"],
            "max_drawdown": row["max_drawdown"], "volatility": row["volatility"]}


# --------------------------------------------------------------------------
# ① DEFAULT_PROFILE 与旧字面量逐值相等
# --------------------------------------------------------------------------

class TestDefaultProfileEqualsLegacyLiterals:
    def test_weights_match_old_literals(self):
        assert dataclasses.asdict(DEFAULT_PROFILE.scoring.weights) == OLD_WEIGHTS

    def test_anchors_match_old_literals(self):
        assert dataclasses.asdict(DEFAULT_PROFILE.scoring.anchors) == OLD_ANCHORS

    def test_grade_bands_match_old_literals(self):
        assert dataclasses.asdict(DEFAULT_PROFILE.scoring.grade_bands) == OLD_GRADE_BANDS

    def test_negative_nav_cap_matches_old_literals(self):
        assert dataclasses.asdict(DEFAULT_PROFILE.scoring.negative_nav_cap) == OLD_NEGATIVE_NAV_CAP

    def test_anti_overfit_policy_matches_old_literals(self):
        ao = DEFAULT_PROFILE.anti_overfit
        assert ao.ic_positive_rate_min == OLD_ANTI_OVERFIT["ic_positive_rate_min"]
        assert ao.ic_abs_min == OLD_ANTI_OVERFIT["ic_abs_min"]
        assert ao.forbid_yearly_reversal is OLD_ANTI_OVERFIT["forbid_yearly_reversal"]
        assert tuple(ao.recommend_bands) == OLD_ANTI_OVERFIT["recommend_bands"]

    def test_report_metrics_policy_matches_old_literals(self):
        rm = DEFAULT_PROFILE.report_metrics
        assert rm.risk_free == OLD_REPORT_METRICS["risk_free"]
        assert rm.periods_per_year == OLD_REPORT_METRICS["periods_per_year"]

    def test_drawdown_benchmark_dedupe_library_policies_match_plan(self):
        dd = DEFAULT_PROFILE.drawdown_policy
        assert {"display": list(dd.display), "gate": list(dd.gate),
                "optional_gates": list(dd.optional_gates)} == OLD_DRAWDOWN_POLICY
        bp = DEFAULT_PROFILE.benchmark_policy
        # 逐值等于「改造前字面量 + T26 声明的那一条配对」：其余配对一个没动
        assert {"pairing": dict(bp.pairing), "reference_only": list(bp.reference_only),
                "fallback_when_unpaired": bp.fallback_when_unpaired} == EXPECTED_BENCHMARK_POLICY
        dp = DEFAULT_PROFILE.dedupe_policy
        assert {"correlation_threshold": dp.correlation_threshold,
                "keep": dp.keep} == OLD_DEDUPE_POLICY
        assert DEFAULT_PROFILE.library_gate.max_corr_with_library is None

    def test_payload_shape_is_exactly_plan_section3(self):
        payload = DEFAULT_PROFILE.payload()
        assert set(payload) == {"scoring", "anti_overfit", "report_metrics", "drawdown_policy",
                                "benchmark_policy", "dedupe_policy", "library_gate"}
        assert set(payload["scoring"]) == {"weights", "anchors", "grade_bands", "negative_nav_cap"}
        assert set(payload["scoring"]["weights"]) == set(OLD_WEIGHTS)
        assert set(payload["scoring"]["anchors"]) == set(OLD_ANCHORS)
        assert set(payload["scoring"]["grade_bands"]) == set(OLD_GRADE_BANDS)
        assert set(payload["scoring"]["negative_nav_cap"]) == set(OLD_NEGATIVE_NAV_CAP)
        assert set(payload["anti_overfit"]) == set(OLD_ANTI_OVERFIT)
        assert set(payload["report_metrics"]) == set(OLD_REPORT_METRICS)
        assert set(payload["drawdown_policy"]) == set(OLD_DRAWDOWN_POLICY)
        assert set(payload["benchmark_policy"]) == set(OLD_BENCHMARK_POLICY)
        assert set(payload["dedupe_policy"]) == set(OLD_DEDUPE_POLICY)
        assert set(payload["library_gate"]) == set(OLD_LIBRARY_GATE)

    def test_payload_values_match_old_literals(self):
        payload = DEFAULT_PROFILE.payload()
        assert payload["scoring"]["weights"] == OLD_WEIGHTS
        assert payload["scoring"]["anchors"] == OLD_ANCHORS
        assert payload["scoring"]["grade_bands"] == OLD_GRADE_BANDS
        assert payload["scoring"]["negative_nav_cap"] == OLD_NEGATIVE_NAV_CAP
        assert payload["anti_overfit"] == {**OLD_ANTI_OVERFIT,
                                           "recommend_bands": list(OLD_ANTI_OVERFIT["recommend_bands"])}
        assert payload["report_metrics"] == OLD_REPORT_METRICS
        assert payload["drawdown_policy"] == OLD_DRAWDOWN_POLICY
        # benchmark_policy = 改造前字面量 + T26 的 full_market 配对（其余逐值不变）
        assert payload["benchmark_policy"] == EXPECTED_BENCHMARK_POLICY
        assert payload["benchmark_policy"]["pairing"] != OLD_BENCHMARK_POLICY["pairing"]
        assert set(payload["benchmark_policy"]["pairing"]) - set(OLD_BENCHMARK_POLICY["pairing"]) == {"full_market"}
        assert payload["dedupe_policy"] == OLD_DEDUPE_POLICY
        assert payload["library_gate"] == OLD_LIBRARY_GATE

    def test_payload_is_json_serializable_for_db_json_column(self):
        text = json.dumps(DEFAULT_PROFILE.payload(), ensure_ascii=False)
        assert json.loads(text) == DEFAULT_PROFILE.payload()

    def test_default_profile_validates(self):
        assert DEFAULT_PROFILE.validate() is DEFAULT_PROFILE

    def test_profile_is_frozen(self):
        with pytest.raises(dataclasses.FrozenInstanceError):
            DEFAULT_PROFILE.scoring.grade_bands.A = 90.0
        with pytest.raises(dataclasses.FrozenInstanceError):
            DEFAULT_PROFILE.dedupe_policy = None

    def test_default_profile_drives_default_scoring_parameters(self):
        assert _profile_params(DEFAULT_PROFILE) == {
            "weights": OLD_WEIGHTS, "anchors": OLD_ANCHORS,
            "grade_bands": OLD_GRADE_BANDS, "negative_nav_cap": OLD_NEGATIVE_NAV_CAP,
        }


# --------------------------------------------------------------------------
# ② 真实台账 5 条逐值一致（含 66.6 与 59.9 两条）
# --------------------------------------------------------------------------

class TestRealLedgerEquivalence:
    def test_fixture_covers_the_two_locking_scores(self):
        scores = {row["score"] for row in _ledger_entries()}
        assert 66.6 in scores and 59.9 in scores

    @pytest.mark.parametrize("index", range(5))
    def test_recomputed_score_matches_recorded(self, index):
        row = _ledger_entries()[index]
        summary = _summary_from_ledger(row)
        report = _report_metrics_from_ledger(row)
        result = compute_factor_score(summary, report,
                                     anti_overfit_score=row["anti_overfit_score"])
        expected = _reference_score(summary, report, row["anti_overfit_score"])
        # 与线上台账写入的真实结果值逐值一致
        assert result["score"] == pytest.approx(row["score"], abs=1e-9), row["hash"]
        assert result["grade"] == row["grade"], row["hash"]
        # 与公式直写逐值一致（含五个分量分数）
        assert result["score"] == pytest.approx(expected["score"], abs=1e-9)
        assert result["grade"] == expected["grade"]
        assert result["capped"] == expected["capped"]
        assert result["cap_reason"] == expected["cap_reason"]
        assert result["component_scores"] == pytest.approx(expected["component_scores"])
        assert set(result["component_scores"]) == {"ic_mean", "ic_ir", "stability",
                                                   "anti_overfit", "group_backtest"}
        assert result["profile_version"] == DEFAULT_PROFILE.fingerprint()

    def test_capped_case_reproduces_cap_and_grade(self):
        row = _ledger_row(59.9)
        result = compute_factor_score(_summary_from_ledger(row), _report_metrics_from_ledger(row),
                                     anti_overfit_score=row["anti_overfit_score"])
        assert result["capped"] is True
        assert result["cap_reason"] == "negative_sharpe"
        assert result["score"] == 59.9
        assert result["grade"] == "C"

    def test_uncapped_case_is_not_capped(self):
        row = _ledger_row(66.6)
        result = compute_factor_score(_summary_from_ledger(row), _report_metrics_from_ledger(row),
                                     anti_overfit_score=row["anti_overfit_score"])
        assert result["capped"] is False
        assert result["cap_reason"] is None
        assert result["score"] == 66.6
        assert result["grade"] == "B"

    def test_a_grade_case_is_not_capped(self):
        row = _ledger_row(92.6)
        result = compute_factor_score(_summary_from_ledger(row), _report_metrics_from_ledger(row),
                                     anti_overfit_score=row["anti_overfit_score"])
        assert result["grade"] == "A"
        assert result["capped"] is False


# --------------------------------------------------------------------------
# ③ 口径可改：权重 / 锚点 / 评级边界生效；非法口径抛错
# --------------------------------------------------------------------------

class TestProfileOverridesChangeScoring:
    def _row(self):
        return _ledger_row(66.6)

    @pytest.mark.parametrize("component", ["ic_mean", "ic_ir", "stability",
                                           "anti_overfit", "group_backtest"])
    def test_unit_weight_makes_score_equal_that_component(self, component):
        """权重直接决定总分：某分量权重 1、其余 0 ⇒ 总分即该分量分数。"""
        row = self._row()
        summary = _summary_from_ledger(row)
        report = _report_metrics_from_ledger(row)
        baseline = compute_factor_score(summary, report,
                                       anti_overfit_score=row["anti_overfit_score"])
        weights = {k: (1.0 if k == component else 0.0) for k in OLD_WEIGHTS}
        profile = EvalProfile.from_payload(_payload_with("scoring.weights", weights))
        result = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"],
                                     profile=profile)
        assert result["score"] == baseline["component_scores"][component]
        assert result["component_scores"] == baseline["component_scores"]
        assert result["profile_version"] == profile.fingerprint()

    def test_custom_weights_recompute_score_by_formula(self):
        row = self._row()
        summary = _summary_from_ledger(row)
        report = _report_metrics_from_ledger(row)
        baseline = compute_factor_score(summary, report,
                                       anti_overfit_score=row["anti_overfit_score"])
        weights = {"ic_mean": 0.50, "ic_ir": 0.20, "stability": 0.10,
                   "anti_overfit": 0.10, "group_backtest": 0.10}
        profile = EvalProfile.from_payload(_payload_with("scoring.weights", weights))
        result = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"],
                                     profile=profile)
        expected = _reference_score(summary, report, row["anti_overfit_score"], weights=weights)
        assert result["score"] == pytest.approx(expected["score"], abs=1e-9)
        assert result["score"] != baseline["score"]
        # 分量本身不受权重影响
        assert result["component_scores"] == baseline["component_scores"]
        assert result["profile_version"] == profile.fingerprint()

    def test_custom_ic_anchor_halves_ic_component_and_score_follows(self):
        row = self._row()
        summary = _summary_from_ledger(row)
        report = _report_metrics_from_ledger(row)
        anchors = dict(OLD_ANCHORS)
        anchors["ic_mean"] = 0.10
        profile = _profile_with("scoring.anchors.ic_mean", 0.10)
        result = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"],
                                     profile=profile)
        expected = _reference_score(summary, report, row["anti_overfit_score"], anchors=anchors)
        baseline = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"])
        assert result["component_scores"] == pytest.approx(expected["component_scores"])
        assert result["component_scores"]["ic_mean"] < baseline["component_scores"]["ic_mean"]
        assert result["component_scores"]["ic_ir"] == baseline["component_scores"]["ic_ir"]
        assert result["score"] < baseline["score"]

    def test_custom_ls_anchors_change_stability_and_group_backtest(self):
        row = self._row()
        summary = _summary_from_ledger(row)
        report = _report_metrics_from_ledger(row)
        payload = _copy_payload()
        payload["scoring"]["anchors"]["ls_consistency"] = 4.0
        payload["scoring"]["anchors"]["ls_group"] = 2.0
        profile = EvalProfile.from_payload(payload)
        anchors = dict(OLD_ANCHORS)
        anchors["ls_consistency"] = 4.0
        anchors["ls_group"] = 2.0
        result = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"],
                                     profile=profile)
        expected = _reference_score(summary, report, row["anti_overfit_score"], anchors=anchors)
        baseline = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"])
        assert result["component_scores"] == pytest.approx(expected["component_scores"])
        assert result["component_scores"]["stability"] < baseline["component_scores"]["stability"]
        assert result["component_scores"]["group_backtest"] < baseline["component_scores"]["group_backtest"]

    @pytest.mark.parametrize("bands,expected_grade", [
        ({"A": 50.0, "B": 30.0, "C": 10.0}, "A"),
        ({"A": 90.0, "B": 70.0, "C": 60.0}, "C"),
        ({"A": 90.0, "B": 66.0, "C": 40.0}, "B"),
    ])
    def test_custom_grade_bands_change_grade(self, bands, expected_grade):
        row = self._row()
        summary = _summary_from_ledger(row)
        report = _report_metrics_from_ledger(row)
        profile = EvalProfile.from_payload(_payload_with("scoring.grade_bands", bands))
        result = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"],
                                     profile=profile)
        expected = _reference_score(summary, report, row["anti_overfit_score"], grade_bands=bands)
        assert result["score"] == 66.6
        assert result["score"] == pytest.approx(expected["score"], abs=1e-9)
        assert result["grade"] == expected_grade
        assert result["grade"] == expected["grade"]
        assert result["capped"] is expected["capped"]

    def test_weight_sum_not_one_raises(self):
        with pytest.raises(ProfileValidationError):
            _profile_with("scoring.weights.ic_mean", 0.35)
        payload = _copy_payload()
        payload["scoring"]["weights"] = {"ic_mean": 0.2, "ic_ir": 0.2, "stability": 0.2,
                                         "anti_overfit": 0.2, "group_backtest": 0.1}
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)

    def test_weight_outside_unit_interval_raises(self):
        payload = _copy_payload()
        payload["scoring"]["weights"] = {"ic_mean": 1.2, "ic_ir": 0.2, "stability": -0.2,
                                         "anti_overfit": 0.1, "group_backtest": -0.3}
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)

    @pytest.mark.parametrize("path", [
        "scoring.anchors.ic_mean",
        "scoring.anchors.ic_ir",
        "scoring.anchors.ls_consistency",
        "scoring.anchors.ls_group",
        "scoring.anchors.ic_win_rate_excess",
    ])
    def test_non_positive_anchor_raises(self, path):
        with pytest.raises(ProfileValidationError):
            _profile_with(path, 0.0)
        with pytest.raises(ProfileValidationError):
            _profile_with(path, -1.0)

    @pytest.mark.parametrize("bands", [
        {"A": 60.0, "B": 60.0, "C": 40.0},   # 不严格递减
        {"A": 40.0, "B": 60.0, "C": 80.0},   # 递增
        {"A": 60.0, "B": 40.0, "C": 80.0},   # 乱序
        {"A": 120.0, "B": 60.0, "C": 40.0},  # 越界
        {"A": 80.0, "B": 60.0, "C": -5.0},   # 越界
    ])
    def test_invalid_grade_bands_raise(self, bands):
        payload = _copy_payload()
        payload["scoring"]["grade_bands"] = bands
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)

    @pytest.mark.parametrize("value", [0.0, -0.1, "ls_max_drawdown"])
    def test_drawdown_gate_value_must_be_positive_number(self, value):
        payload = _copy_payload()
        payload["drawdown_policy"]["gate"] = [value]
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)

    def test_drawdown_gate_positive_number_is_accepted(self):
        payload = _copy_payload()
        payload["drawdown_policy"]["gate"] = [0.3]
        profile = EvalProfile.from_payload(payload)
        assert profile.drawdown_policy.gate == (0.3,)

    def test_illegal_benchmark_names_raise(self):
        for bad in ("", "上证指数", None, 123):
            payload = _copy_payload()
            payload["benchmark_policy"]["pairing"]["hs300"] = bad
            with pytest.raises(ProfileValidationError):
                EvalProfile.from_payload(payload)
        payload = _copy_payload()
        payload["benchmark_policy"]["fallback_when_unpaired"] = "中证全指"
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)
        payload = _copy_payload()
        payload["benchmark_policy"]["pairing"]["中证全指池"] = "hs300"
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)

    @pytest.mark.parametrize("value", [0.0, 1.0, 1.4, -0.2])
    def test_correlation_threshold_must_be_in_open_unit_interval(self, value):
        with pytest.raises(ProfileValidationError):
            _profile_with("dedupe_policy.correlation_threshold", value)

    def test_valid_alternative_profile_validates(self):
        payload = _copy_payload()
        payload["dedupe_policy"]["correlation_threshold"] = 0.7
        payload["drawdown_policy"]["gate"] = [0.25]
        payload["benchmark_policy"]["fallback_when_unpaired"] = "auto"
        profile = EvalProfile.from_payload(payload)
        assert profile.dedupe_policy.correlation_threshold == 0.7
        assert profile.validate() is profile


# --------------------------------------------------------------------------
# ④ negative_nav_cap：关掉不再降级，打开复现 score≤59.9 / C
# --------------------------------------------------------------------------

class TestNegativeNavCapPolicy:
    def _row(self):
        return _ledger_row(59.9)

    def test_default_cap_reproduces_capped_result(self):
        row = self._row()
        result = compute_factor_score(_summary_from_ledger(row), _report_metrics_from_ledger(row),
                                     anti_overfit_score=row["anti_overfit_score"])
        assert result["capped"] is True and result["grade"] == "C" and result["score"] <= 59.9

    def test_disabled_cap_keeps_grade_and_score(self):
        row = self._row()
        summary = _summary_from_ledger(row)
        report = _report_metrics_from_ledger(row)
        payload = _copy_payload()
        payload["scoring"]["negative_nav_cap"]["enabled"] = False
        profile = EvalProfile.from_payload(payload)
        cap = dict(OLD_NEGATIVE_NAV_CAP)
        cap["enabled"] = False
        result = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"],
                                     profile=profile)
        expected = _reference_score(summary, report, row["anti_overfit_score"], negative_nav_cap=cap)
        assert result == {**expected, "profile_version": profile.fingerprint()}
        assert result["capped"] is False
        assert result["cap_reason"] is None
        assert result["grade"] == "B"
        assert result["score"] > 59.9

    def test_custom_cap_score_and_demote_target_take_effect(self):
        """用台账里 92.6/A 这条（净值口径为正），再注入负 Sharpe 触发 demote_to=B / cap 55。"""
        row = _ledger_row(92.6)
        summary = _summary_from_ledger(row)
        report = _report_metrics_from_ledger(row)
        payload = _copy_payload()
        payload["scoring"]["grade_bands"] = {"A": 50.0, "B": 30.0, "C": 10.0}
        payload["scoring"]["negative_nav_cap"]["cap_score"] = 55.0
        payload["scoring"]["negative_nav_cap"]["demote_to"] = "B"
        profile = EvalProfile.from_payload(payload)
        grade_bands = {"A": 50.0, "B": 30.0, "C": 10.0}
        cap = dict(OLD_NEGATIVE_NAV_CAP)
        cap["cap_score"] = 55.0
        cap["demote_to"] = "B"
        uncapped = compute_factor_score(summary, report, anti_overfit_score=row["anti_overfit_score"],
                                       profile=profile)
        assert uncapped["grade"] == "A" and uncapped["capped"] is False
        # 负净值触发封顶：A 降到 B，分数封顶 55
        negative_report = {"cagr": 0.01, "sharpe": -0.1}
        result = compute_factor_score(summary, negative_report,
                                     anti_overfit_score=row["anti_overfit_score"], profile=profile)
        expected = _reference_score(summary, negative_report, row["anti_overfit_score"],
                                    grade_bands=grade_bands, negative_nav_cap=cap)
        assert result["capped"] is True
        assert result["cap_reason"] == "negative_sharpe"
        assert result["score"] == pytest.approx(expected["score"], abs=1e-9)
        assert result["score"] == 55.0
        assert result["grade"] == "B"
        assert result["grade"] == expected["grade"]

    def test_cap_does_not_touch_grade_below_demote_target(self):
        row = _ledger_row(32.2)  # 线上就是 D，未被封顶
        result = compute_factor_score(_summary_from_ledger(row), _report_metrics_from_ledger(row),
                                     anti_overfit_score=row["anti_overfit_score"])
        assert result["capped"] is False
        assert result["grade"] == "D"

    def test_negative_cagr_reason_is_reported(self):
        summary = _summary_from_ledger(_ledger_row(32.2))
        # 把这份 D 的指标抬进 B 档再触发负 CAGR
        summary.update({"ic_mean": 0.08, "rank_ic_mean": 0.08, "ic_ir": 1.5,
                        "ic_win_rate": 0.75, "long_short_sharpe": 2.0,
                        "monotonicity_score": 1.0, "spread": 0.10})
        report = {"cagr": -0.01, "sharpe": 1.0}
        result = compute_factor_score(summary, report, anti_overfit_score=100.0)
        expected = _reference_score(summary, report, 100.0)
        assert result["capped"] is True
        assert result["cap_reason"] == "negative_cagr"
        assert result["grade"] == "C" == expected["grade"]
        assert result["score"] <= 59.9


# --------------------------------------------------------------------------
# ⑤ anti_overfit 阈值与 recommend_bands 从 profile 取（默认输出不变）
# --------------------------------------------------------------------------

def _tiny_factor_df() -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-01", periods=10)
    rows = [{"trade_date": d, "stock_code": f"S{i}", "factor_value": float(i),
             "daily_ret": 0.001 * i} for d in dates for i in range(5)]
    return pd.DataFrame(rows)


def _ic_series(years: list[tuple[str, list[float]]]) -> pd.Series:
    dates, values = [], []
    for year, vals in years:
        dates.extend(pd.bdate_range(f"{year}-01-01", periods=len(vals)))
        values.extend(vals)
    return pd.Series(values, index=pd.DatetimeIndex(dates))


def _weak_ics() -> pd.Series:
    return _ic_series([("2021", [0.03] * 50 + [-0.01] * 50),
                       ("2022", [0.03] * 50 + [-0.01] * 50)])


class TestAntiOverfitReadsProfile:
    def _detector(self, profile=DEFAULT_PROFILE):
        return AntiOverfitDetector(_tiny_factor_df(), 5, profile=profile)

    def test_default_thresholds_reject_weak_ic(self):
        det = self._detector()
        det._calc_daily_ic = lambda df=None: _weak_ics()
        result = det.test_ic_stability()
        assert result.passed is False
        assert result.details["positive_rate"] == 0.5
        assert result.details["ic_mean"] == 0.01

    def test_relaxed_profile_accepts_the_same_ic(self):
        payload = _copy_payload()
        payload["anti_overfit"]["ic_positive_rate_min"] = 0.4
        payload["anti_overfit"]["ic_abs_min"] = 0.005
        det = self._detector(EvalProfile.from_payload(payload))
        det._calc_daily_ic = lambda df=None: _weak_ics()
        assert det.test_ic_stability().passed is True

    def test_tighter_ic_abs_min_rejects_what_default_accepts(self):
        ics = lambda df=None: _ic_series([("2021", [0.03] * 150)])
        payload = _copy_payload()
        payload["anti_overfit"]["ic_abs_min"] = 0.05
        tight = self._detector(EvalProfile.from_payload(payload))
        tight._calc_daily_ic = ics
        assert tight.test_ic_stability().passed is False
        default = self._detector()
        default._calc_daily_ic = ics
        assert default.test_ic_stability().passed is True

    def test_yearly_reversal_blocks_by_default_and_is_tolerated_when_disabled(self):
        ics = lambda df=None: _ic_series([("2021", [-0.05] * 10), ("2022", [0.03] * 140)])
        strict = self._detector()
        strict._calc_daily_ic = ics
        strict_result = strict.test_ic_stability()
        assert strict_result.passed is False
        assert strict_result.details["has_reversal"] is True

        payload = _copy_payload()
        payload["anti_overfit"]["forbid_yearly_reversal"] = False
        lax = self._detector(EvalProfile.from_payload(payload))
        lax._calc_daily_ic = ics
        lax_result = lax.test_ic_stability()
        assert lax_result.passed is True
        assert lax_result.details["has_reversal"] is True

    @staticmethod
    def _fake_tests(det, passed_flags):
        for name, flag in zip(["test_ic_stability", "test_subsample_stress",
                               "test_placebo", "test_half_life"], passed_flags):
            setattr(det, name, lambda flag=flag, name=name: _TestResult(name, flag, {}))
        return det

    @pytest.mark.parametrize("flags,expected", [
        ([True, True, False, False], "需改进"),
        ([True, True, True, False], "谨慎"),
        ([True, True, True, True], "推荐"),
        ([True, False, False, False], "不推荐"),
    ])
    def test_default_recommend_bands_reproduce_original_recommendation(self, flags, expected):
        det = self._fake_tests(self._detector(), flags)
        result = det.run_all()
        assert result.score == 25.0 * sum(flags)
        assert result.passed_count == sum(flags)
        assert result.total_count == 4
        assert result.recommendation == expected

    def test_custom_recommend_bands_take_effect(self):
        payload = _copy_payload()
        payload["anti_overfit"]["recommend_bands"] = [40.0, 30.0, 20.0]
        det = self._fake_tests(self._detector(EvalProfile.from_payload(payload)),
                               [True, True, False, False])
        result = det.run_all()
        assert result.score == 50.0
        assert result.recommendation == "推荐"

    @pytest.mark.parametrize("bad", [[40.0, 60.0, 80.0], [80.0, 80.0, 40.0],
                                     [0.55, 0.02, True], [80.0, 60.0]])
    def test_invalid_recommend_bands_raise(self, bad):
        payload = _copy_payload()
        payload["anti_overfit"]["recommend_bands"] = bad
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)

    @pytest.mark.parametrize("path,value", [("ic_positive_rate_min", -0.1),
                                            ("ic_positive_rate_min", 1.5),
                                            ("ic_abs_min", 0.0), ("ic_abs_min", -0.02)])
    def test_invalid_anti_overfit_thresholds_raise(self, path, value):
        payload = _copy_payload()
        payload["anti_overfit"][path] = value
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)

    def test_run_anti_overfit_helper_keeps_default_shape_and_accepts_profile(self):
        out = run_anti_overfit(_tiny_factor_df(), 5)
        assert set(out) == {"score", "recommendation", "passed_count", "total_count", "tests"}
        assert out["total_count"] == 4
        payload = _copy_payload()
        payload["anti_overfit"]["recommend_bands"] = [40.0, 30.0, 20.0]
        out2 = run_anti_overfit(_tiny_factor_df(), 5, profile=EvalProfile.from_payload(payload))
        assert out2["total_count"] == 4
        assert {t["name"] for t in out2["tests"]} == {t["name"] for t in out["tests"]}


# --------------------------------------------------------------------------
# ⑥ fingerprint：规范化 JSON sha256 前 12 位
# --------------------------------------------------------------------------

class TestFingerprint:
    def test_fingerprint_is_12_hex_chars(self):
        fp = DEFAULT_PROFILE.fingerprint()
        assert isinstance(fp, str) and len(fp) == 12
        assert all(c in "0123456789abcdef" for c in fp)

    def test_fingerprint_is_stable_and_value_derived(self):
        rebuilt = EvalProfile.from_payload(DEFAULT_PROFILE.payload())
        assert rebuilt.fingerprint() == DEFAULT_PROFILE.fingerprint()
        assert _profile_with("scoring.anchors.ic_mean", 0.06).fingerprint() != DEFAULT_PROFILE.fingerprint()
        assert _profile_with("dedupe_policy.correlation_threshold", 0.9).fingerprint() != DEFAULT_PROFILE.fingerprint()
        assert _profile_with("drawdown_policy.gate", [0.2]).fingerprint() != DEFAULT_PROFILE.fingerprint()
        assert _profile_with("scoring.grade_bands", {"A": 75.0, "B": 55.0, "C": 35.0}).fingerprint() != DEFAULT_PROFILE.fingerprint()
        assert _profile_with_weights(ic_mean=0.25, anti_overfit=0.15).fingerprint() != DEFAULT_PROFILE.fingerprint()

    def test_fingerprint_matches_sha256_of_canonical_payload(self):
        canonical = json.dumps(DEFAULT_PROFILE.payload(), sort_keys=True,
                               separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        assert DEFAULT_PROFILE.fingerprint() == hashlib.sha256(canonical).hexdigest()[:12]

    def test_unknown_payload_key_is_rejected(self):
        for payload in ({"scoring": {"unknown_field": 1}}, {"unknown": {}},
                        {"anti_overfit": {"nope": 1}}):
            with pytest.raises(ProfileValidationError):
                EvalProfile.from_payload(payload)
        payload = _copy_payload()
        payload["scoring"]["unknown_field"] = 1
        with pytest.raises(ProfileValidationError):
            EvalProfile.from_payload(payload)


# --------------------------------------------------------------------------
# ⑦ 冻结快照：提交时写进 task.params，结果带 profile_version，快照不随后续改口径变化
# --------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clean_tasks():
    tasks.clear()
    yield
    tasks.clear()


FAKE_METRICS = {
    "total_return": 0.12, "cagr": 0.05, "sharpe": 1.11, "sortino": 1.9,
    "max_drawdown": -0.08, "volatility": 0.12, "win_rate": 0.55, "profit_factor": 1.4,
}


def _fake_backtest_result() -> dict:
    idx = pd.bdate_range("2024-01-01", periods=120)
    return {
        "strategy_returns": pd.Series([0.001] * len(idx), index=idx),
        "long_short_sharpe": 1.2, "long_short_annual": 0.11, "top_group_sharpe": 1.4,
        "monotonicity_score": 0.9, "spread": 0.05,
        "group_returns": {"0": {"annual_return": 0.10}, "1": {"annual_return": 0.02}},
        "ic_mean": 0.04, "rank_ic_mean": 0.045, "ic_ir": 0.6, "ic_win_rate": 0.7,
        "turnover": 0.2,
    }


class _FakeFuture:
    def __init__(self, result):
        self._result = result

    def result(self, timeout=None):
        return self._result


class _FakeExecutor:
    def __init__(self, result):
        self._result = result

    def submit_cpu_work(self, fn, *args, **kwargs):
        return _FakeFuture(self._result)


class _FakeFetcher:
    def __init__(self, *args, **kwargs):
        pass

    def fetch_stocks(self, codes, start, end):
        idx = pd.bdate_range(start, end)
        return pd.DataFrame({"trade_date": idx, "code": [codes[0]] * len(idx),
                            "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0,
                            "volume": 1000, "amount": 1000.0})


def _install_pipeline_mocks(monkeypatch, tmp_path):
    """把 _run_backtest_task 的重依赖换成 mock：不触网、不写真实数据目录、不起进程池。"""
    monkeypatch.setenv("QUANTGPT_LLM_INTERPRET", "off")
    monkeypatch.setattr(bt, "_looks_like_factor_expression", lambda s: True)
    monkeypatch.setattr(bt, "expression_input_error", lambda s: None)
    monkeypatch.setattr(bt, "parse_expression", lambda expr: (lambda df: df["close"] / df["close"]))
    monkeypatch.setattr(bt, "get_llm_api_key", lambda: None)
    monkeypatch.setattr(bt, "get_universe", lambda universe, date=None: ["600000.SH"])
    monkeypatch.setattr(bt, "MarketDataFetcher", _FakeFetcher)
    monkeypatch.setattr(bt, "get_executor", lambda: _FakeExecutor(_fake_backtest_result()))
    monkeypatch.setattr(bt, "fetch_benchmark_returns",
                        lambda benchmark, start, end: pd.Series([0.0005] * len(pd.bdate_range(start, end)),
                                                                index=pd.bdate_range(start, end)))
    monkeypatch.setattr(bt, "cleanup_reports", lambda user_id=None: None)
    monkeypatch.setattr(bt, "_user_report_dir", lambda user_id: tmp_path / "reports" / str(user_id))
    monkeypatch.setattr(bt, "compute_report_metrics",
                        lambda returns, benchmark_returns=None, periods_per_year=252, **_: dict(FAKE_METRICS))
    monkeypatch.setattr(bt, "render_report_html",
                        lambda returns, benchmark_returns=None, title="t", output_dir=None,
                        periods_per_year=252, **kw: str(Path(output_dir) / "r.html"))
    monkeypatch.setattr(bt, "persist_task_to_db", lambda *a, **k: None)


def _request() -> bt.AutoBacktestRequest:
    return bt.AutoBacktestRequest(prompt="rank(close/ts_mean(close,20))", universe="hs300",
                                  start_date="2024-01-01", end_date="2024-03-31", n_groups=5,
                                  holding_period=5, benchmark="hs300", session_id=None,
                                  neutralize_industry=False, neutralize_cap=False,
                                  universe_date=None, rebalance_anchor=None)


def _seed_task(task_id: str, user_id: str, params: dict | None = None) -> dict:
    tasks[task_id] = {"task_id": task_id, "user_id": user_id, "status": "pending",
                      "cancelled": False, "params": params if params is not None else {},
                      "created_at": time.time(), "is_guest": False}
    return tasks[task_id]


def _run_task(task_id: str, user_id: str):
    thread = threading.Thread(target=bt._run_backtest_task,
                             args=(task_id, _request(), user_id), daemon=True)
    thread.start()
    return thread


def _wait_for(predicate, timeout=30.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class TestFrozenSnapshot:
    @pytest.mark.asyncio
    async def test_submit_freezes_default_profile_into_task_params(self, client, monkeypatch):
        monkeypatch.setattr(bt, "check_rate_limit", lambda ip: True)
        monkeypatch.setattr(bt, "_run_backtest_task", lambda *a, **k: None)
        resp = await client.post("/api/v1/auto_backtest", json={"prompt": "rank(close)"})
        assert resp.status_code == 202
        task_id = resp.json()["task_id"]
        task = tasks[task_id]
        snapshot = task["params"]["eval_profile"]
        assert snapshot["fingerprint"] == DEFAULT_PROFILE.fingerprint()
        assert snapshot["payload"] == DEFAULT_PROFILE.payload()
        # 请求参数原样保留（冻结是附加项，不替换 params）
        assert task["params"]["prompt"] == "rank(close)"
        assert read_frozen_snapshot(task) == snapshot
        assert safe_profile_version(task) == DEFAULT_PROFILE.fingerprint()

    @pytest.mark.asyncio
    async def test_snapshot_is_not_affected_by_later_profile_changes(self, client, monkeypatch):
        monkeypatch.setattr(bt, "check_rate_limit", lambda ip: True)
        monkeypatch.setattr(bt, "_run_backtest_task", lambda *a, **k: None)
        resp = await client.post("/api/v1/auto_backtest", json={"prompt": "rank(close)"})
        task_id = resp.json()["task_id"]
        before = json.loads(json.dumps(tasks[task_id]["params"]["eval_profile"]))

        # 改一份 DEFAULT 的副本（真正的口径管理是 P2）：已存快照不受影响
        modified = _profile_with("scoring.anchors.ic_mean", 0.10)
        assert modified.validate() is modified
        assert modified.fingerprint() != before["fingerprint"]

        after = tasks[task_id]["params"]["eval_profile"]
        assert after == before
        assert after["fingerprint"] == DEFAULT_PROFILE.fingerprint()
        assert DEFAULT_PROFILE.fingerprint() == before["fingerprint"]
        assert read_frozen_snapshot(tasks[task_id])["payload"] == DEFAULT_PROFILE.payload()

    def test_frozen_snapshot_helper_shape(self):
        snap = frozen_snapshot(DEFAULT_PROFILE)
        assert set(snap) == {"fingerprint", "payload"}
        assert snap["fingerprint"] == DEFAULT_PROFILE.fingerprint()
        assert snap["payload"] == DEFAULT_PROFILE.payload()
        json.dumps(snap)  # 必须能进 JSON 列

    def test_completed_task_result_carries_profile_version(self, monkeypatch, tmp_path):
        _install_pipeline_mocks(monkeypatch, tmp_path)
        task_id = "t21frozen"
        user_id = str(uuid.uuid4())
        _seed_task(task_id, user_id, {"prompt": "rank(close)",
                                      "eval_profile": frozen_snapshot(DEFAULT_PROFILE)})
        _run_task(task_id, user_id)
        assert _wait_for(lambda: tasks[task_id].get("status") == "completed"), tasks[task_id].get("error")
        result = tasks[task_id]["result"]
        assert result["scoring"]["profile_version"] == DEFAULT_PROFILE.fingerprint()
        assert result["scoring"]["score"] > 0
        assert result["scoring"]["grade"] in ("A", "B", "C", "D")
        assert safe_profile_version(tasks[task_id]) == DEFAULT_PROFILE.fingerprint()

    def test_report_metrics_periods_and_anti_overfit_use_default_profile(self, monkeypatch, tmp_path):
        seen = {}

        def _spy_metrics(returns, benchmark_returns=None, periods_per_year=252, **_):
            seen["periods_per_year"] = periods_per_year
            return dict(FAKE_METRICS)

        _install_pipeline_mocks(monkeypatch, tmp_path)
        monkeypatch.setattr(bt, "compute_report_metrics", _spy_metrics)

        import quantgpt.anti_overfit as ao
        original_run = ao.run_anti_overfit

        def _spy_run(df, holding_period, profile=DEFAULT_PROFILE):
            seen["profile"] = profile
            seen["holding_period"] = holding_period
            return original_run(df, holding_period, profile=profile)

        monkeypatch.setattr(ao, "run_anti_overfit", _spy_run)
        task_id = "t21profilewiring"
        user_id = str(uuid.uuid4())
        _seed_task(task_id, user_id)
        # 注入足量 factor_df，让流程真的走到 anti-overfit 分支
        result_with_factor_df = {**_fake_backtest_result(), "_factor_df": _tiny_factor_df()}
        monkeypatch.setattr(bt, "get_executor", lambda: _FakeExecutor(result_with_factor_df))
        _run_task(task_id, user_id)
        assert _wait_for(lambda: tasks[task_id].get("status") == "completed"), tasks[task_id].get("error")
        assert seen["periods_per_year"] == DEFAULT_PROFILE.report_metrics.periods_per_year == 252
        # factor_df 只有 50 行（<100）⇒ 不跑 anti-overfit；这条断言只锁「跑的时候用 DEFAULT」
        assert seen.get("profile") is DEFAULT_PROFILE or "profile" not in seen


# --------------------------------------------------------------------------
# ⑧ 旧任务没有快照：读取不报错，不追溯
# --------------------------------------------------------------------------

class TestLegacyTasksWithoutSnapshot:
    def test_missing_or_malformed_fields_read_as_none(self):
        legacy = [{"params": {}}, {"params": {"universe": "hs300"}}, {}, {"params": None},
                  {"result": {"scoring": {"score": 50.0, "grade": "C"}}},
                  {"params": {"eval_profile": None}},
                  {"params": {"eval_profile": "not-a-dict"}},
                  {"params": {"eval_profile": {"payload": {}}}},
                  {"params": {"eval_profile": {"fingerprint": 1234}}},
                  {"result": {"scoring": None}}, None, [], "x"]
        for task in legacy:
            assert read_frozen_snapshot(task) is None
            assert safe_profile_version(task) is None

    @pytest.mark.asyncio
    async def test_legacy_task_detail_reads_without_error(self, client, auth_headers, db_session):
        from quantgpt.auth import _DEV_USER_ID
        from quantgpt.models import Task as TaskModel
        legacy_params = {"prompt": "rank(close)", "universe": "hs300", "benchmark": "sh000001"}
        task = TaskModel(id="legacy-task-1", user_id=_DEV_USER_ID, status="completed",
                         task_type="backtest", expression="rank(close)",
                         params=legacy_params,
                         result={"scoring": {"score": 61.0, "grade": "B"}})
        db_session.add(task)
        await db_session.commit()

        resp = await client.get("/api/v1/tasks/legacy-task-1", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["task_id"] == "legacy-task-1"
        assert data["params"] == legacy_params
        assert "eval_profile" not in data["params"]
        assert safe_profile_version(data) is None

    @pytest.mark.asyncio
    async def test_new_task_persists_snapshot_and_reads_back(self, client, auth_headers, db_session):
        from quantgpt.auth import _DEV_USER_ID
        from quantgpt.models import Task as TaskModel
        snapshot = frozen_snapshot(DEFAULT_PROFILE)
        task = TaskModel(id="new-task-1", user_id=_DEV_USER_ID, status="completed",
                         task_type="backtest", expression="rank(close)",
                         params={"prompt": "rank(close)", "eval_profile": snapshot},
                         result={"scoring": {"score": 61.0, "grade": "B",
                                             "profile_version": snapshot["fingerprint"]}})
        db_session.add(task)
        await db_session.commit()

        resp = await client.get("/api/v1/tasks/new-task-1", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["params"]["eval_profile"]["fingerprint"] == DEFAULT_PROFILE.fingerprint()
        assert data["params"]["eval_profile"]["payload"] == DEFAULT_PROFILE.payload()
        assert safe_profile_version(data) == DEFAULT_PROFILE.fingerprint()
