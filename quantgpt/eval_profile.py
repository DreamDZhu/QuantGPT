"""评价口径 EvalProfile — QuantGPT
Copyright (c) 2026 Miasyster. Licensed under the MIT License.
https://github.com/Miasyster/QuantGPT

把原先散落在 `iteration.py`（权重/锚点/评级边界/负净值封顶）、`anti_overfit.py`（四测试阈值与
推荐档位）、报告调用（rf/periods）里的评价口径收敛成一份可校验、可指纹化的口径对象。

口径版本 v2 §3 / 决策 4：**DEFAULT_PROFILE 逐值等于改造前代码里的字面量**，本期不调任何锚点。
P1（T21）只做后端：注入评分与反过拟合、任务提交时冻结 {fingerprint, payload} 快照、结果里写
`scoring.profile_version`。不建表、不做 API、不改前端（那是 P2/T22）；基准配对解析是 P3/T23。

设计约束：
- `EvalProfile` 与其所有子政策都是 frozen dataclass，值即不可变（改口径只能新建对象）；
- `payload()` 输出与计划 §3 的字段名/层级逐一对应，且 JSON 可序列化（要进 JSON 列）；
- `validate()` 只实现计划 §3 列出的规则，非法口径抛 `ProfileValidationError`（P2 映射 422）；
- `fingerprint()` = 规范化 JSON 的 sha256 前 12 位：同口径同指纹，改任一值即换指纹。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "Weights", "Anchors", "GradeBands", "NegativeNavCap", "ScoringPolicy",
    "AntiOverfitPolicy", "ReportMetricsPolicy", "DrawdownPolicy", "BenchmarkPolicy",
    "DedupePolicy", "LibraryGate", "EvalProfile", "DEFAULT_PROFILE",
    "ProfileValidationError", "frozen_snapshot", "read_frozen_snapshot",
    "safe_profile_version",
]

# 名称合法形：小写字母/数字/下划线（hs300、zz500、sh000001、auto、ls_max_drawdown…）
_NAME_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_GRADE_ORDER = ("A", "B", "C", "D")
# 计划 §3：允许出现在 benchmark_policy 里的 “auto”（随股票池解析），以及配对/对照基准名
_BENCHMARK_EXTRA_NAMES = frozenset({"auto"})


class ProfileValidationError(ValueError):
    """口径不合法（计划 §3 校验规则；P2 起映射为 HTTP 422）。消息中英双语。"""

    def __init__(self, field_name: str, message_zh: str, message_en: str):
        self.field_name = field_name
        self.message_zh = message_zh
        self.message_en = message_en
        super().__init__(f"eval_profile.{field_name}: {message_zh} / {message_en}")


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_valid_name(value: Any) -> bool:
    return isinstance(value, str) and bool(_NAME_RE.match(value))


# --------------------------------------------------------------------------
# scoring（原 iteration.py:36-97 的字面量）
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Weights:
    """五分量权重，和必须为 1。"""

    ic_mean: float = 0.20
    ic_ir: float = 0.20
    stability: float = 0.20
    anti_overfit: float = 0.20
    group_backtest: float = 0.20


@dataclass(frozen=True)
class Anchors:
    """分量归一化锚点（达到锚点即 100 分），必须 > 0。"""

    ic_mean: float = 0.05
    ic_ir: float = 1.0
    ls_consistency: float = 2.0
    ls_group: float = 1.0
    ic_win_rate_excess: float = 0.2


@dataclass(frozen=True)
class GradeBands:
    """评级边界：A ≥ A，B ≥ B，C ≥ C，其余 D。必须严格递减且落在 [0, 100]。"""

    A: float = 80.0
    B: float = 60.0
    C: float = 40.0


@dataclass(frozen=True)
class NegativeNavCap:
    """净值口径封顶：CAGR 或 Sharpe 为负时把优于 demote_to 的评级降级并封顶分数。"""

    enabled: bool = True
    cap_score: float = 59.9
    demote_to: str = "C"


@dataclass(frozen=True)
class ScoringPolicy:
    weights: Weights = field(default_factory=Weights)
    anchors: Anchors = field(default_factory=Anchors)
    grade_bands: GradeBands = field(default_factory=GradeBands)
    negative_nav_cap: NegativeNavCap = field(default_factory=NegativeNavCap)


# --------------------------------------------------------------------------
# anti_overfit（原 anti_overfit.py:71-120 的字面量）
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AntiOverfitPolicy:
    ic_positive_rate_min: float = 0.55
    ic_abs_min: float = 0.02
    forbid_yearly_reversal: bool = True
    # 推荐档位（降序三档：推荐 / 谨慎 / 需改进，低于最后一档为「不推荐」）
    recommend_bands: tuple[float, float, float] = (80.0, 60.0, 40.0)


@dataclass(frozen=True)
class ReportMetricsPolicy:
    risk_free: float = 0.03
    periods_per_year: int = 252


@dataclass(frozen=True)
class DrawdownPolicy:
    """P1 只落字段：gate 为空 ⇒ 回撤不参与评分/评级（P3/T23 才实现三档回撤）。"""

    display: tuple[str, ...] = ("top_group_abs",)
    gate: tuple[float, ...] = ()
    optional_gates: tuple[str, ...] = ("ls_max_drawdown", "excess_max_drawdown")


@dataclass(frozen=True)
class BenchmarkPolicy:
    """池↔基准配对（计划决策 1）。解析函数 resolve_benchmark 是 P3/T23，这里只落口径。"""

    pairing: dict[str, str] = field(default_factory=lambda: {
        "hs300": "hs300",
        "zz500": "zz500",
        "csi500": "zz500",
        "csi1000": "csi1000",
        "sz50": "sz50",
        # T26(P6)：全市场池 ↔ 中证全指。**当前不可达**：universe_service / schemas 里没有
        # full_market 股票池（计划明确不新增超大 universe）。这条配对是「池一旦支持就自动生效」
        # 的声明，测试锁住它同时锁住「池未支持」这一事实。
        "full_market": "full_market",
    })
    reference_only: tuple[str, ...] = ("sh000001",)
    fallback_when_unpaired: str = "hs300"


@dataclass(frozen=True)
class DedupePolicy:
    correlation_threshold: float = 0.85
    keep: str = "long_direction_ls_positive"


@dataclass(frozen=True)
class LibraryGate:
    max_corr_with_library: float | None = None


# --------------------------------------------------------------------------
# EvalProfile
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class EvalProfile:
    scoring: ScoringPolicy = field(default_factory=ScoringPolicy)
    anti_overfit: AntiOverfitPolicy = field(default_factory=AntiOverfitPolicy)
    report_metrics: ReportMetricsPolicy = field(default_factory=ReportMetricsPolicy)
    drawdown_policy: DrawdownPolicy = field(default_factory=DrawdownPolicy)
    benchmark_policy: BenchmarkPolicy = field(default_factory=BenchmarkPolicy)
    dedupe_policy: DedupePolicy = field(default_factory=DedupePolicy)
    library_gate: LibraryGate = field(default_factory=LibraryGate)

    # ---- 序列化（进 task.params["eval_profile"] / 之后的 eval_profiles.payload）----

    def payload(self) -> dict[str, Any]:
        """计划 §3 的字段名与层级，逐一对应；值全部 JSON 可序列化。"""
        return {
            "scoring": {
                "weights": {
                    "ic_mean": self.scoring.weights.ic_mean,
                    "ic_ir": self.scoring.weights.ic_ir,
                    "stability": self.scoring.weights.stability,
                    "anti_overfit": self.scoring.weights.anti_overfit,
                    "group_backtest": self.scoring.weights.group_backtest,
                },
                "anchors": {
                    "ic_mean": self.scoring.anchors.ic_mean,
                    "ic_ir": self.scoring.anchors.ic_ir,
                    "ls_consistency": self.scoring.anchors.ls_consistency,
                    "ls_group": self.scoring.anchors.ls_group,
                    "ic_win_rate_excess": self.scoring.anchors.ic_win_rate_excess,
                },
                "grade_bands": {
                    "A": self.scoring.grade_bands.A,
                    "B": self.scoring.grade_bands.B,
                    "C": self.scoring.grade_bands.C,
                },
                "negative_nav_cap": {
                    "enabled": self.scoring.negative_nav_cap.enabled,
                    "cap_score": self.scoring.negative_nav_cap.cap_score,
                    "demote_to": self.scoring.negative_nav_cap.demote_to,
                },
            },
            "anti_overfit": {
                "ic_positive_rate_min": self.anti_overfit.ic_positive_rate_min,
                "ic_abs_min": self.anti_overfit.ic_abs_min,
                "forbid_yearly_reversal": self.anti_overfit.forbid_yearly_reversal,
                "recommend_bands": list(self.anti_overfit.recommend_bands),
            },
            "report_metrics": {
                "risk_free": self.report_metrics.risk_free,
                "periods_per_year": self.report_metrics.periods_per_year,
            },
            "drawdown_policy": {
                "display": list(self.drawdown_policy.display),
                "gate": list(self.drawdown_policy.gate),
                "optional_gates": list(self.drawdown_policy.optional_gates),
            },
            "benchmark_policy": {
                "pairing": dict(self.benchmark_policy.pairing),
                "reference_only": list(self.benchmark_policy.reference_only),
                "fallback_when_unpaired": self.benchmark_policy.fallback_when_unpaired,
            },
            "dedupe_policy": {
                "correlation_threshold": self.dedupe_policy.correlation_threshold,
                "keep": self.dedupe_policy.keep,
            },
            "library_gate": {
                "max_corr_with_library": self.library_gate.max_corr_with_library,
            },
        }

    def fingerprint(self) -> str:
        """规范化 JSON 的 sha256 前 12 位：口径版本标识。"""
        canonical = json.dumps(
            self.payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()[:12]

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "EvalProfile":
        """由 payload 反建口径（P2 的 API 输入；这里先做实现与校验）。"""
        if not isinstance(payload, dict):
            raise ProfileValidationError("payload", "口径必须是对象", "payload must be an object")
        _reject_unknown(payload, {"scoring", "anti_overfit", "report_metrics", "drawdown_policy",
                                 "benchmark_policy", "dedupe_policy", "library_gate"}, "payload")
        sc = payload.get("scoring") or {}
        _reject_unknown(sc, {"weights", "anchors", "grade_bands", "negative_nav_cap"}, "scoring")
        w = sc.get("weights") or {}
        a = sc.get("anchors") or {}
        gb = sc.get("grade_bands") or {}
        cap = sc.get("negative_nav_cap") or {}
        ao = payload.get("anti_overfit") or {}
        _reject_unknown(ao, {"ic_positive_rate_min", "ic_abs_min", "forbid_yearly_reversal",
                             "recommend_bands"}, "anti_overfit")
        rm = payload.get("report_metrics") or {}
        _reject_unknown(rm, {"risk_free", "periods_per_year"}, "report_metrics")
        dd = payload.get("drawdown_policy") or {}
        _reject_unknown(dd, {"display", "gate", "optional_gates"}, "drawdown_policy")
        bp = payload.get("benchmark_policy") or {}
        _reject_unknown(bp, {"pairing", "reference_only", "fallback_when_unpaired"},
                       "benchmark_policy")
        dp = payload.get("dedupe_policy") or {}
        _reject_unknown(dp, {"correlation_threshold", "keep"}, "dedupe_policy")
        lg = payload.get("library_gate") or {}
        _reject_unknown(lg, {"max_corr_with_library"}, "library_gate")

        bands_raw = ao.get("recommend_bands", AntiOverfitPolicy().recommend_bands)
        if not isinstance(bands_raw, (list, tuple)) or len(bands_raw) != 3:
            raise ProfileValidationError(
                "anti_overfit.recommend_bands", "必须是三个降序数值",
                "must be a sequence of three descending numbers")

        profile = cls(
            scoring=ScoringPolicy(
                weights=Weights(**{
                    "ic_mean": w.get("ic_mean", Weights().ic_mean),
                    "ic_ir": w.get("ic_ir", Weights().ic_ir),
                    "stability": w.get("stability", Weights().stability),
                    "anti_overfit": w.get("anti_overfit", Weights().anti_overfit),
                    "group_backtest": w.get("group_backtest", Weights().group_backtest),
                }),
                anchors=Anchors(**{
                    "ic_mean": a.get("ic_mean", Anchors().ic_mean),
                    "ic_ir": a.get("ic_ir", Anchors().ic_ir),
                    "ls_consistency": a.get("ls_consistency", Anchors().ls_consistency),
                    "ls_group": a.get("ls_group", Anchors().ls_group),
                    "ic_win_rate_excess": a.get("ic_win_rate_excess",
                                                Anchors().ic_win_rate_excess),
                }),
                grade_bands=GradeBands(**{
                    "A": gb.get("A", GradeBands().A),
                    "B": gb.get("B", GradeBands().B),
                    "C": gb.get("C", GradeBands().C),
                }),
                negative_nav_cap=NegativeNavCap(**{
                    "enabled": cap.get("enabled", NegativeNavCap().enabled),
                    "cap_score": cap.get("cap_score", NegativeNavCap().cap_score),
                    "demote_to": cap.get("demote_to", NegativeNavCap().demote_to),
                }),
            ),
            anti_overfit=AntiOverfitPolicy(
                ic_positive_rate_min=ao.get("ic_positive_rate_min",
                                            AntiOverfitPolicy().ic_positive_rate_min),
                ic_abs_min=ao.get("ic_abs_min", AntiOverfitPolicy().ic_abs_min),
                forbid_yearly_reversal=ao.get("forbid_yearly_reversal",
                                              AntiOverfitPolicy().forbid_yearly_reversal),
                recommend_bands=tuple(bands_raw),
            ),
            report_metrics=ReportMetricsPolicy(
                risk_free=rm.get("risk_free", ReportMetricsPolicy().risk_free),
                periods_per_year=rm.get("periods_per_year",
                                        ReportMetricsPolicy().periods_per_year),
            ),
            drawdown_policy=DrawdownPolicy(
                display=tuple(dd.get("display", DrawdownPolicy().display)),
                gate=tuple(dd.get("gate", DrawdownPolicy().gate)),
                optional_gates=tuple(dd.get("optional_gates",
                                            DrawdownPolicy().optional_gates)),
            ),
            benchmark_policy=BenchmarkPolicy(
                pairing=dict(bp.get("pairing", BenchmarkPolicy().pairing)),
                reference_only=tuple(bp.get("reference_only", BenchmarkPolicy().reference_only)),
                fallback_when_unpaired=bp.get("fallback_when_unpaired",
                                              BenchmarkPolicy().fallback_when_unpaired),
            ),
            dedupe_policy=DedupePolicy(
                correlation_threshold=dp.get("correlation_threshold",
                                             DedupePolicy().correlation_threshold),
                keep=dp.get("keep", DedupePolicy().keep),
            ),
            library_gate=LibraryGate(
                max_corr_with_library=lg.get("max_corr_with_library", None),
            ),
        )
        return profile.validate()

    # ---- 校验（计划 §3）----

    def validate(self) -> "EvalProfile":
        self._validate_scoring()
        self._validate_anti_overfit()
        self._validate_drawdown()
        self._validate_benchmark()
        self._validate_dedupe_and_library()
        return self

    def _validate_scoring(self) -> None:
        w = self.scoring.weights
        values = [w.ic_mean, w.ic_ir, w.stability, w.anti_overfit, w.group_backtest]
        for name, value in zip(("ic_mean", "ic_ir", "stability", "anti_overfit",
                               "group_backtest"), values):
            if not _is_real_number(value) or not (0.0 <= value <= 1.0):
                raise ProfileValidationError(
                    f"scoring.weights.{name}", "权重必须是 0~1 之间的数值",
                    "weight must be a number in [0, 1]")
        total = sum(values)
        if abs(total - 1.0) > 1e-9:
            raise ProfileValidationError(
                "scoring.weights", f"五分量权重之和必须为 1.0（当前 {total:.6f}）",
                f"weights must sum to 1.0 (got {total:.6f})")

        a = self.scoring.anchors
        for name, value in dataclasses.asdict(a).items():
            if not _is_real_number(value) or value <= 0:
                raise ProfileValidationError(
                    f"scoring.anchors.{name}", "归一化锚点必须大于 0",
                    "anchor must be a positive number")

        gb = self.scoring.grade_bands
        bands = [gb.A, gb.B, gb.C]
        for name, value in zip(("A", "B", "C"), bands):
            if not _is_real_number(value) or not (0.0 <= value <= 100.0):
                raise ProfileValidationError(
                    f"scoring.grade_bands.{name}", "评级边界必须是 0~100 之间的数值",
                    "grade boundary must be a number in [0, 100]")
        if not (bands[0] > bands[1] > bands[2]):
            raise ProfileValidationError(
                "scoring.grade_bands", "A/B/C 边界必须严格递减",
                "grade boundaries must be strictly descending (A > B > C)")

        cap = self.scoring.negative_nav_cap
        if cap.demote_to not in _GRADE_ORDER:
            raise ProfileValidationError(
                "scoring.negative_nav_cap.demote_to", "降级目标必须是 A/B/C/D 之一",
                "demote_to must be one of A/B/C/D")
        if not _is_real_number(cap.cap_score) or not (0.0 <= cap.cap_score <= 100.0):
            raise ProfileValidationError(
                "scoring.negative_nav_cap.cap_score", "封顶分数必须是 0~100 之间的数值",
                "cap_score must be a number in [0, 100]")

    def _validate_anti_overfit(self) -> None:
        ao = self.anti_overfit
        if not _is_real_number(ao.ic_positive_rate_min) or not (0.0 <= ao.ic_positive_rate_min <= 1.0):
            raise ProfileValidationError(
                "anti_overfit.ic_positive_rate_min", "同号率阈值必须是 0~1 之间的数值",
                "ic_positive_rate_min must be a number in [0, 1]")
        if not _is_real_number(ao.ic_abs_min) or ao.ic_abs_min <= 0:
            raise ProfileValidationError(
                "anti_overfit.ic_abs_min", "IC 绝对值阈值必须大于 0",
                "ic_abs_min must be a positive number")
        bands = list(ao.recommend_bands)
        for value in bands:
            if not _is_real_number(value) or not (0.0 <= value <= 100.0):
                raise ProfileValidationError(
                    "anti_overfit.recommend_bands", "推荐档位必须是 0~100 之间的数值",
                    "recommend_bands must be numbers in [0, 100]")
        if not all(bands[i] > bands[i + 1] for i in range(len(bands) - 1)):
            raise ProfileValidationError(
                "anti_overfit.recommend_bands", "推荐档位必须严格递减",
                "recommend_bands must be strictly descending")

    def _validate_drawdown(self) -> None:
        dd = self.drawdown_policy
        for value in dd.gate:
            if not _is_real_number(value) or value <= 0:
                raise ProfileValidationError(
                    "drawdown_policy.gate", "回撤门槛必须是大于 0 的数值",
                    "every drawdown gate must be a positive number")
        for name in tuple(dd.display) + tuple(dd.optional_gates):
            if not _is_valid_name(name):
                raise ProfileValidationError(
                    "drawdown_policy", f"回撤指标名不合法：{name!r}",
                    f"invalid drawdown metric name: {name!r}")

    def _validate_benchmark(self) -> None:
        bp = self.benchmark_policy
        for key, value in bp.pairing.items():
            if not _is_valid_name(key):
                raise ProfileValidationError(
                    "benchmark_policy.pairing", f"股票池名不合法：{key!r}",
                    f"invalid universe name: {key!r}")
            if not _is_valid_name(value):
                raise ProfileValidationError(
                    "benchmark_policy.pairing", f"基准名不合法：{value!r}",
                    f"invalid benchmark name: {value!r}")
        for name in bp.reference_only:
            if not _is_valid_name(name):
                raise ProfileValidationError(
                    "benchmark_policy.reference_only", f"对照基准名不合法：{name!r}",
                    f"invalid reference benchmark name: {name!r}")
        allowed = set(bp.pairing.values()) | set(bp.reference_only) | _BENCHMARK_EXTRA_NAMES
        if bp.fallback_when_unpaired not in allowed:
            raise ProfileValidationError(
                "benchmark_policy.fallback_when_unpaired",
                f"回退基准必须是配对基准或对照基准之一（{sorted(allowed)}）",
                f"fallback must be one of the paired/reference benchmarks {sorted(allowed)}")

    def _validate_dedupe_and_library(self) -> None:
        threshold = self.dedupe_policy.correlation_threshold
        if not _is_real_number(threshold) or not (0.0 < threshold < 1.0):
            raise ProfileValidationError(
                "dedupe_policy.correlation_threshold", "去镜像相关阈值必须落在 (0, 1) 开区间",
                "correlation_threshold must be in the open interval (0, 1)")
        if not _is_valid_name(self.dedupe_policy.keep):
            raise ProfileValidationError(
                "dedupe_policy.keep", "保留策略名不合法", "invalid keep policy name")
        library = self.library_gate.max_corr_with_library
        if library is not None and (not _is_real_number(library) or not (0.0 < library <= 1.0)):
            raise ProfileValidationError(
                "library_gate.max_corr_with_library", "库内相关阈值必须是 (0, 1] 的数值或 null",
                "max_corr_with_library must be a number in (0, 1] or null")

    # ---- 评分口径助手（iteration.py 用）----

    def grade_for_score(self, score: float) -> str:
        bands = self.scoring.grade_bands
        if score >= bands.A:
            return "A"
        if score >= bands.B:
            return "B"
        if score >= bands.C:
            return "C"
        return "D"

    def negative_nav_cap_applies(self, grade: str) -> bool:
        """封顶只在当前评级严格优于 demote_to 时生效（默认 A/B → C，与改造前一致）。"""
        cap = self.scoring.negative_nav_cap
        if not cap.enabled:
            return False
        target = cap.demote_to if cap.demote_to in _GRADE_ORDER else "C"
        return _GRADE_ORDER.index(grade) < _GRADE_ORDER.index(target)


def _reject_unknown(node: Any, allowed: set[str], path: str) -> None:
    if not isinstance(node, dict):
        raise ProfileValidationError(path, "口径字段必须是对象", "section must be an object")
    unknown = sorted(set(node) - allowed)
    if unknown:
        raise ProfileValidationError(
            path, f"未知字段：{', '.join(unknown)}", f"unknown field(s): {', '.join(unknown)}")


# --------------------------------------------------------------------------
# 默认口径（逐值等于改造前的字面量；决策 4：本期不调锚点）
# --------------------------------------------------------------------------

DEFAULT_PROFILE = EvalProfile()
DEFAULT_PROFILE.validate()

PROFILE_FINGERPRINT = DEFAULT_PROFILE.fingerprint()


# --------------------------------------------------------------------------
# 冻结快照（计划 §5）
# --------------------------------------------------------------------------

def frozen_snapshot(profile: EvalProfile = DEFAULT_PROFILE) -> dict[str, Any]:
    """提交任务时写进 task.params["eval_profile"] 的口径快照。"""
    return {"fingerprint": profile.fingerprint(), "payload": profile.payload()}


def read_frozen_snapshot(source: Any) -> dict[str, Any] | None:
    """安全读取任务里的口径快照；旧任务（T21 之前）没有该字段一律返回 None，不抛错。"""
    if not isinstance(source, dict):
        return None
    params = source.get("params")
    if not isinstance(params, dict):
        return None
    snapshot = params.get("eval_profile")
    if not isinstance(snapshot, dict):
        return None
    fingerprint = snapshot.get("fingerprint")
    payload = snapshot.get("payload")
    if not isinstance(fingerprint, str) or not isinstance(payload, dict):
        return None
    return {"fingerprint": fingerprint, "payload": payload}


def safe_profile_version(source: Any) -> str | None:
    """任务/结果里的口径版本：优先 result.scoring.profile_version，其次 params 快照指纹。

    旧任务没有这两处信息时返回 None（前端按「历史默认（未冻结）」展示）。
    """
    if not isinstance(source, dict):
        return None
    result = source.get("result")
    if isinstance(result, dict):
        scoring = result.get("scoring")
        if isinstance(scoring, dict) and isinstance(scoring.get("profile_version"), str):
            return scoring["profile_version"]
    snapshot = read_frozen_snapshot(source)
    if snapshot:
        return snapshot["fingerprint"]
    return None
