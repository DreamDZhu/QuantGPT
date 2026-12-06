"""T40：自动进化工作流 `evolve_factors` 的编排件（参数校验 / 预算 / 停止判定 / 跨轮谱系）。

这个模块**不取行情、不投进程池、不碰 LLM**：每一轮真正的迭代由调用方（MCP 工具
``evolve_factors``）注入的 ``run_round`` 完成。这里只负责三件事：

1. **参数与预算**：``rounds`` 1–3、``candidates_per_round`` 1–5、``max_backtests`` 1–20，
   越界在**任何取数之前**就被挡掉；: class:`BudgetLedger` 是回测次数的硬上限（每轮只允许
   ``min(candidates_per_round, 余量)`` 个候选），预算用尽即停 —— 不会无限重试。
2. **停止判定**（:func:`decide_stop`，优先级即判定顺序）：
   ``target_reached`` → ``no_new_candidates``（本轮候选全部失败或与已见表达式重复）→
   ``plateau``（连续 2 轮提升 < 2 分）→ ``budget_exhausted`` → 跑满请求轮数
   ``rounds_exhausted``；中途异常是 ``error``。未停的轮次里候选行的 ``stop_reason`` 是 null。
3. **跨轮谱系落盘**：每条候选一行 JSONL，原子追加到
   ``reports/evolution/<evolution_id>/lineage.jsonl``（可用 ``QUANTGPT_EVOLUTION_DIR``
   改根目录）。中途被杀最多丢最后一条，已完成的轮次不丢；读回时坏行跳过（可恢复）。

多轮之间为什么可比：调用方只取一次行情、只解析一次口径，然后把同一个
``market_df / params / EvalProfile`` 交给每一轮的 ``iteration_service.run_iteration_from_state``。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

#: 仓库根（reports/ 与用户报告同一棵树）
ROOT = Path(__file__).resolve().parent.parent

# ---- 参数区间（与 MCP evolve_factors 的 schema 一致） ------------------------

ROUNDS_MIN, ROUNDS_MAX = 1, 3
CANDIDATES_MIN, CANDIDATES_MAX = 1, 5
MAX_BACKTESTS_MIN, MAX_BACKTESTS_MAX = 1, 20

#: 连续这么几轮「提升不足这么多」就判定停滞
PLATEAU_ROUNDS = 2
PLATEAU_GAIN = 2.0

# ---- 停止原因（唯一真源；工具返回值与 lineage 行都从这里取） -----------------

STOP_TARGET_REACHED = "target_reached"
STOP_NO_NEW_CANDIDATES = "no_new_candidates"
STOP_PLATEAU = "plateau"
STOP_BUDGET_EXHAUSTED = "budget_exhausted"
STOP_ROUNDS_EXHAUSTED = "rounds_exhausted"
STOP_ERROR = "error"

STOP_REASONS: tuple[str, ...] = (
    STOP_TARGET_REACHED, STOP_NO_NEW_CANDIDATES, STOP_PLATEAU,
    STOP_BUDGET_EXHAUSTED, STOP_ROUNDS_EXHAUSTED, STOP_ERROR,
)


# ---- 错误 -------------------------------------------------------------------

class EvolutionValidationError(ValueError):
    """参数越界/非法：改输入才有用，不建任务、不取数。"""

    reason = "invalid_evolution_params"

    def __init__(self, message: str, *, reason: str | None = None, details: dict | None = None):
        super().__init__(message)
        if reason:
            self.reason = reason
        self.details = dict(details or {})


class EvolutionInterruptedError(RuntimeError):
    """某一轮跑挂了：已完成轮次的 lineage 已经落盘，异常里带可直接返回的残局。"""

    reason = "internal"

    def __init__(self, message: str, *, cause: BaseException | None = None, partial: dict | None = None):
        super().__init__(message)
        self.cause = cause
        self.partial = dict(partial or {})


# ---- 参数校验 ---------------------------------------------------------------

@dataclass(frozen=True)
class EvolveParams:
    """一次 evolve_factors 调用的请求（校验后的规范化形态）。"""

    parent_task_id: str
    rounds: int = 2
    candidates_per_round: int = 3
    target_score: float = 80.0
    direction: str | None = None
    max_backtests: int = 12


def _validate_int(name: str, value: Any, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EvolutionValidationError(
            f"{name} 必须是 {lo}–{hi} 之间的整数（收到 {value!r}）",
            reason=f"invalid_{name}", details={name: value},
        )
    if value < lo or value > hi:
        raise EvolutionValidationError(
            f"{name} 必须在 {lo}–{hi} 之间（收到 {value}）",
            reason=f"invalid_{name}", details={name: value, "min": lo, "max": hi},
        )
    return value


def validate_evolve_params(
    parent_task_id: str,
    rounds: Any = ROUNDS_MAX - 1,
    candidates_per_round: Any = 3,
    target_score: Any = 80.0,
    direction: Any = None,
    max_backtests: Any = 12,
) -> EvolveParams:
    """校验 evolve_factors 的入参；只校验边界，不猜语义。"""
    if not isinstance(parent_task_id, str) or not parent_task_id.strip():
        raise EvolutionValidationError(
            "parent_task_id 不能为空", reason="invalid_parent_task_id", details={"parent_task_id": parent_task_id},
        )
    rounds = _validate_int("rounds", rounds, ROUNDS_MIN, ROUNDS_MAX)
    candidates_per_round = _validate_int("candidates_per_round", candidates_per_round, CANDIDATES_MIN, CANDIDATES_MAX)
    max_backtests = _validate_int("max_backtests", max_backtests, MAX_BACKTESTS_MIN, MAX_BACKTESTS_MAX)
    if isinstance(target_score, bool) or not isinstance(target_score, (int, float)) or not math.isfinite(float(target_score)):
        raise EvolutionValidationError(
            f"target_score 必须是有限数值（收到 {target_score!r}）",
            reason="invalid_target_score", details={"target_score": target_score},
        )
    if direction is not None and not isinstance(direction, str):
        raise EvolutionValidationError(
            "direction 必须是字符串或 None", reason="invalid_direction", details={"direction": direction},
        )
    return EvolveParams(
        parent_task_id=parent_task_id.strip(),
        rounds=rounds,
        candidates_per_round=candidates_per_round,
        target_score=float(target_score),
        direction=direction,
        max_backtests=max_backtests,
    )


# ---- 预算账本 ---------------------------------------------------------------

class BudgetLedger:
    """回测次数硬上限：每轮先问「还剩多少条额度」，再决定这一轮跑几个候选。"""

    def __init__(self, max_backtests: int):
        self.max_backtests = int(max_backtests)
        self.used = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_backtests - self.used)

    def allow(self, requested: int) -> int:
        """本轮允许跑几个候选（不超过剩余额度；0 = 预算已尽）。"""
        return max(0, min(int(requested), self.remaining))

    def spend(self, n: int) -> None:
        self.used = min(self.max_backtests, self.used + max(0, int(n)))

    def snapshot(self) -> dict:
        return {"max_backtests": self.max_backtests, "used": self.used, "remaining": self.remaining}


# ---- 停止判定（纯函数，优先级即判定顺序） ------------------------------------

def normalize_expression(expr: str) -> str:
    return re.sub(r"\s+", "", (expr or "").lower())


def best_candidate(candidates: list[dict]) -> dict | None:
    """本轮最好的**成功**候选（没有成功候选返回 None）。"""
    usable = [
        c for c in (candidates or [])
        if isinstance(c, dict) and c.get("status") == "success" and c.get("expression")
    ]
    if not usable:
        return None
    best = max(usable, key=lambda c: (c.get("score") or 0))
    return {
        "expression": best["expression"],
        "score": float(best.get("score") or 0),
        "grade": best.get("grade"),
        "report_url": best.get("report_url"),
        "report_status": best.get("report_status") or ("ready" if best.get("report_url") else "skipped"),
        "strategy_used": best.get("strategy_used"),
        "profile_version": best.get("profile_version"),
    }


def decide_stop(
    *,
    best_score: float,
    target_score: float,
    gains: list[float],
    new_candidate_count: int,
    budget_remaining: int,
    rounds_remaining: int = 0,
) -> str | None:
    """这一轮结束后要不要停；返回停止原因，还要继续返回 ``None``。

    优先级（先满足哪个就报哪个）：达标 > 本轮没有新候选 > 连续停滞 > 预算用尽 > 请求轮数跑完。
    达标排最前：目标已经实现，后面几条即使同时成立也不是停下来的理由。
    ``rounds_remaining`` 是**这一轮之后**还剩几轮请求：为 0 时本轮就是最后一轮，
    其它条件都不成立也要报 ``rounds_exhausted`` —— 谱系里每一行的 stop_reason 因此说得清。
    """
    if best_score >= target_score:
        return STOP_TARGET_REACHED
    if new_candidate_count <= 0:
        return STOP_NO_NEW_CANDIDATES
    if len(gains) >= PLATEAU_ROUNDS and all(g < PLATEAU_GAIN for g in gains[-PLATEAU_ROUNDS:]):
        return STOP_PLATEAU
    if budget_remaining <= 0:
        return STOP_BUDGET_EXHAUSTED
    if rounds_remaining <= 0:
        return STOP_ROUNDS_EXHAUSTED
    return None


# ---- 跨轮谱系（JSONL 原子追加） ---------------------------------------------

_lineage_lock = threading.Lock()


def new_evolution_id() -> str:
    return f"evo_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"


def lineage_root() -> Path:
    """谱系根目录：默认 ``<repo>/reports/evolution``，``QUANTGPT_EVOLUTION_DIR`` 可改。"""
    override = os.environ.get("QUANTGPT_EVOLUTION_DIR")
    if override:
        return Path(override)
    return ROOT / "reports" / "evolution"


def lineage_path(evolution_id: str) -> Path:
    return lineage_root() / evolution_id / "lineage.jsonl"


def append_lineage_row(path: Path | str, row: dict) -> None:
    """追加一行并 flush + fsync：中途被杀最多丢最后一条，已写入的不丢。

    上一行如果是「写了一半被杀」（没有结尾换行），这里先补一个换行：半行留在原地被
    :func:`read_lineage` 跳过，新行不会因为粘连而消失。
    """
    p = Path(path)
    if p.parent and str(p.parent) not in ("", "."):
        p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(row, ensure_ascii=False, default=str)
    with _lineage_lock:
        needs_newline = p.exists() and p.stat().st_size > 0
        if needs_newline:
            with p.open("rb") as reader:
                reader.seek(-1, 2)
                needs_newline = reader.read(1) != b"\n"
        with p.open("a", encoding="utf-8") as handle:
            if needs_newline:
                handle.write("\n")
            handle.write(payload + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def read_lineage(path: Path | str) -> list[dict]:
    """读回谱系（断在中间的行、被截断的半行都跳过，不炸）。"""
    p = Path(path)
    rows: list[dict] = []
    if not p.exists():
        return rows
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            logger.warning("[evolution] lineage 跳过坏行：%s", line[:120])
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def lineage_row(
    *,
    evolution_id: str,
    round_no: int,
    parent_task_id: str | None,
    iteration_task_id: str | None,
    candidate_index: int,
    candidate: dict,
    stop_reason: str | None = None,
    extra: dict | None = None,
) -> dict:
    """谱系行的固定形状（字段先全部列出来，缺值比多值难处理）。"""
    row = {
        "evolution_id": evolution_id,
        "round": round_no,
        "parent_task_id": parent_task_id,
        "iteration_task_id": iteration_task_id,
        "candidate_index": candidate_index,
        "expression": candidate.get("expression"),
        "strategy_used": candidate.get("strategy_used"),
        "status": candidate.get("status"),
        "score": candidate.get("score"),
        "grade": candidate.get("grade"),
        "report_url": candidate.get("report_url"),
        "report_status": candidate.get("report_status"),
        "profile_version": candidate.get("profile_version"),
        "error": candidate.get("error"),
        "stop_reason": stop_reason,
        "created_at": time.time(),
    }
    row.update(extra or {})
    return row


# ---- 多轮主循环 --------------------------------------------------------------

async def run_evolution_loop(
    *,
    params: EvolveParams,
    initial_state: dict,
    run_round: Callable[[dict], Awaitable[dict]],
) -> dict:
    """最多 ``params.rounds`` 轮进化，返回可解释的残局（rounds_completed / stop_reason / lineage）。

    ``run_round(ctx)`` 必须返回::

        {"iteration_task_id": str, "candidates": [...], "trajectory_summary": {...},
         "parent_meta": {...}, "payload": <写进任务 result 的那份 payload>}

    ``ctx`` 里有 ``round`` / ``evolution_id`` / ``state``（当前最优状态）/ ``n_candidates``
    （已按预算裁剪）。某一轮抛异常 → 已完成轮次的行已在盘上，本轮补一行 ``error`` 标记，
    然后 :class:`EvolutionInterruptedError`（带 ``cause`` 与残局）向上传。
    """
    evolution_id = new_evolution_id()
    path = lineage_path(evolution_id)
    budget = BudgetLedger(params.max_backtests)

    initial_norm = normalize_expression(initial_state.get("expression") or "")
    seen: set[str] = {initial_norm} if initial_norm else set()
    best: dict[str, Any] = {
        "task_id": initial_state.get("task_id"),
        "expression": initial_state.get("expression"),
        "score": float(initial_state.get("score") or 0),
        "grade": initial_state.get("grade"),
        "report_url": initial_state.get("report_url"),
        "report_status": initial_state.get("report_status") or "skipped",
        "origin": "parent",
        "round": 0,
        "candidate_index": None,
    }

    gains: list[float] = []
    rounds_view: list[dict] = []
    lineage_rows: list[dict] = []
    rounds_completed = 0
    stop_reason: str | None = None

    try:
        for round_no in range(1, params.rounds + 1):
            allowance = budget.allow(params.candidates_per_round)
            if allowance <= 0:
                stop_reason = STOP_BUDGET_EXHAUSTED
                break

            prev_best_score = best["score"]
            prev_best_expression = best.get("expression")
            prev_best_task_id = best.get("task_id")
            outcome = await run_round({
                "round": round_no,
                "evolution_id": evolution_id,
                "state": dict(best),
                "n_candidates": allowance,
                "params": params,
            })
            candidates = list(outcome.get("candidates") or [])
            iteration_task_id = outcome.get("iteration_task_id")
            budget.spend(outcome.get("candidates_evaluated") or len(candidates))
            rounds_completed = round_no

            round_best = best_candidate(candidates)
            new_candidates = 0
            rows: list[dict] = []
            for idx, cand in enumerate(candidates):
                norm = normalize_expression(cand.get("expression") or "")
                is_new = bool(
                    cand.get("status") == "success" and norm and norm != initial_norm and norm not in seen
                )
                if is_new:
                    seen.add(norm)
                    new_candidates += 1
                rows.append(lineage_row(
                    evolution_id=evolution_id, round_no=round_no,
                    parent_task_id=best.get("task_id"), iteration_task_id=iteration_task_id,
                    candidate_index=idx, candidate=cand,
                ))

            gain = (round_best["score"] if round_best else 0.0) - prev_best_score
            gains.append(round(gain, 4))
            if round_best and round_best["score"] > best["score"]:
                best = {
                    **round_best,
                    "task_id": iteration_task_id,
                    "origin": "candidate",
                    "round": round_no,
                    "candidate_index": _index_of(candidates, round_best),
                }

            stop_reason = decide_stop(
                best_score=best["score"],
                target_score=params.target_score,
                gains=gains,
                new_candidate_count=new_candidates,
                budget_remaining=budget.remaining,
                rounds_remaining=params.rounds - round_no,
            )
            for row in rows:
                row["stop_reason"] = stop_reason
                append_lineage_row(path, row)
            lineage_rows.extend(rows)

            rounds_view.append({
                "round": round_no,
                "iteration_task_id": iteration_task_id,
                "parent_task_id": prev_best_task_id,
                "parent_expression": prev_best_expression,
                "parent_score": prev_best_score,
                "requested_candidates": params.candidates_per_round,
                "candidates_run": allowance,
                "candidates_evaluated": len(candidates),
                "new_candidates": new_candidates,
                "best_expression": round_best["expression"] if round_best else None,
                "best_score": round_best["score"] if round_best else None,
                "gain": round(gain, 4),
                "strategy_counts": (outcome.get("trajectory_summary") or {}).get("strategy_counts"),
                "profile_version": (outcome.get("parent_meta") or {}).get("profile_version"),
                "stop_reason": stop_reason,
            })
            if stop_reason:
                break
    except Exception as exc:  # 已完成轮次的行已经在盘上；本轮留一行可归因的标记
        append_lineage_row(path, {
            "evolution_id": evolution_id,
            "round": rounds_completed + 1,
            "parent_task_id": best.get("task_id"),
            "iteration_task_id": None,
            "candidate_index": None,
            "expression": best.get("expression"),
            "strategy_used": None,
            "status": "failed",
            "score": best.get("score"),
            "grade": best.get("grade"),
            "report_url": best.get("report_url"),
            "report_status": best.get("report_status"),
            "profile_version": initial_state.get("profile_version"),
            "error": f"{type(exc).__name__}: {exc}",
            "stop_reason": STOP_ERROR,
            "created_at": time.time(),
        })
        raise EvolutionInterruptedError(str(exc), cause=exc, partial=_partial(
            evolution_id, params, budget, rounds_completed, rounds_view, lineage_rows, best, STOP_ERROR, path,
        )) from exc

    if stop_reason is None:
        stop_reason = STOP_ROUNDS_EXHAUSTED

    return _partial(evolution_id, params, budget, rounds_completed, rounds_view, lineage_rows, best, stop_reason, path)


def _index_of(candidates: list[dict], best: dict) -> int | None:
    for idx, c in enumerate(candidates):
        if c is not None and c.get("expression") == best.get("expression") and c.get("status") == "success":
            return idx
    return None


def _partial(
    evolution_id: str, params: EvolveParams, budget: BudgetLedger, rounds_completed: int,
    rounds_view: list[dict], lineage_rows: list[dict], best: dict, stop_reason: str, path: Path,
) -> dict:
    return {
        "evolution_id": evolution_id,
        "parent_task_id": params.parent_task_id,
        "requested": {
            "rounds": params.rounds,
            "candidates_per_round": params.candidates_per_round,
            "target_score": params.target_score,
            "max_backtests": params.max_backtests,
            "direction": params.direction,
        },
        "rounds_completed": rounds_completed,
        "stop_reason": stop_reason,
        "budget": budget.snapshot(),
        "budget_used": budget.used,
        "rounds": rounds_view,
        "lineage": lineage_rows,
        "lineage_path": str(path),
        "final_best": best,
        "score_only": False,
    }
