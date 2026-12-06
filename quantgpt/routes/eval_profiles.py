"""T22(P2) 评价口径档案 API（计划 v2 §6）。

口径本身只有一份实现：`quantgpt/eval_profile.py`（字段、校验、指纹）。本模块只做：

- 档案 CRUD（非法口径 422 双语，未知/别人的档案 404/403）；
- `activate`：每用户互斥地切换默认口径（同一事务里先清空再置位）；
- `preview`：用另一套口径重算**已存结果**的评分/评级（决策 2：不重跑回测、不算回撤、不写回）；
- `resolve_active_profile` / `profile_from_task`：任务提交读 active 口径、运行侧读冻结快照。

删除保护：默认口径不可删（否则任务提交的口径来源悬空）；被任务 `params.eval_profile.fingerprint`
引用的口径不可删（台账立刻不可追溯）。引用检测只扫该用户的任务参数（计划 T22 认可内存扫描）。
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import get_db
from ..eval_profile import DEFAULT_PROFILE, PROFILE_FINGERPRINT, EvalProfile
from ..eval_profile import ProfileValidationError, read_frozen_snapshot, safe_profile_version
from ..iteration import compute_factor_score
from ..models import EvalProfile as ProfileRow
from ..models import Task as TaskModel, User
from ..task_store import tasks as memory_tasks, tasks_lock

logger = logging.getLogger(__name__)
router = APIRouter()

BASE = "/api/v1/eval-profiles"
_NAME_MIN = 1
_NAME_MAX = 100
# 引用检测只认 params.eval_profile.fingerprint（T21 冻结快照）；展示前几条作为证据
_REFERENCE_EVIDENCE = 5


# --------------------------------------------------------------------------
# 请求模型（extra="forbid"：拼错字段不要被静默丢掉）
# --------------------------------------------------------------------------

def _clean_name(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        raise ValueError("名称不能为空 / name must not be blank")
    if len(cleaned) > _NAME_MAX:
        raise ValueError(f"名称最长 {_NAME_MAX} 字 / name is too long")
    return cleaned


class ProfileCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=_NAME_MIN, max_length=_NAME_MAX)
    payload: dict[str, Any]

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        return _clean_name(value)  # type: ignore[return-value]


class ProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=_NAME_MIN, max_length=_NAME_MAX)
    payload: dict[str, Any] | None = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        return _clean_name(value)


class ProfilePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    # 走 /{profile_id}/preview 时可以不带（以路径里的 id 为准）
    profile_id: str | None = None


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------

def _bilingual(exc: ProfileValidationError) -> str:
    return (f"评价口径不合法（{exc.field_name}）：{exc.message_zh} "
            f"/ Invalid evaluation profile ({exc.field_name}): {exc.message_en}")


def _spec_from_payload(payload: Any) -> EvalProfile:
    """payload → 已校验口径；非法一律 422（双语）。存储一律用归一化后的 payload()。"""
    try:
        return EvalProfile.from_payload(payload)
    except ProfileValidationError as exc:
        raise HTTPException(status_code=422, detail=_bilingual(exc)) from exc
    except (TypeError, ValueError) as exc:  # 结构畸形（不是 dict、类型不对……）
        raise HTTPException(
            status_code=422,
            detail=f"评价口径不合法：{exc} / invalid evaluation profile: {exc}",
        ) from exc


def _parse_profile_id(raw: Any) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        raise HTTPException(status_code=404, detail="口径档案不存在 / profile not found") from None


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _profile_dict(row: ProfileRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "payload": row.payload,
        "fingerprint": row.fingerprint,
        "is_default": bool(row.is_default),
        # 「默认」在这里的含义是：等于系统内置 DEFAULT_PROFILE（前端据此显示 默认/自定义）
        "is_builtin_default": row.fingerprint == PROFILE_FINGERPRINT,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


async def _load_owned_row(db: AsyncSession, profile_id: Any, user: User) -> ProfileRow:
    """按 id 取档案：不存在 404，不是当前用户的 403（不是 404，别把越权伪装成不存在）。"""
    row = (await db.execute(
        select(ProfileRow).where(ProfileRow.id == _parse_profile_id(profile_id))
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="口径档案不存在 / profile not found")
    if str(row.user_id) != str(user.id):
        raise HTTPException(status_code=403, detail="无权操作此口径档案 / not your evaluation profile")
    return row


async def _referencing_task_ids(db: AsyncSession, user: User, fingerprint: str) -> list[str]:
    """哪些任务冻结过这套口径（params.eval_profile.fingerprint）。内存任务也算（未落库的在跑任务）。"""
    found: set[str] = set()
    rows = (await db.execute(
        select(TaskModel.id, TaskModel.params).where(TaskModel.user_id == user.id)
    )).all()
    for row in rows:
        snapshot = read_frozen_snapshot({"params": row.params})
        if snapshot and snapshot["fingerprint"] == fingerprint:
            found.add(str(row.id))
    user_id = str(user.id)
    with tasks_lock:
        for task in memory_tasks.values():
            if task.get("user_id") != user_id:
                continue
            snapshot = read_frozen_snapshot(task)
            if snapshot and snapshot["fingerprint"] == fingerprint:
                found.add(str(task.get("task_id")))
    return sorted(found)


# --------------------------------------------------------------------------
# 任务侧：提交时读 active 口径，运行时读任务里冻结的口径
# --------------------------------------------------------------------------

async def resolve_active_profile(db: AsyncSession, user: User | None) -> tuple[EvalProfile, str]:
    """提交任务用的口径：库里被 activate 的那一行；没有 active（或那一行本身坏掉）→ DEFAULT_PROFILE。

    返回 (口径, 来源) —— 来源只进日志，不写进任务参数（T21 的 params.eval_profile 形状不变）。
    """
    if user is None:
        return DEFAULT_PROFILE, "builtin_default"
    row = (await db.execute(
        select(ProfileRow).where(ProfileRow.user_id == user.id, ProfileRow.is_default.is_(True))
    )).scalar_one_or_none()
    if row is None:
        return DEFAULT_PROFILE, "builtin_default"
    try:
        spec = EvalProfile.from_payload(row.payload)
    except Exception as exc:
        logger.warning("active eval_profile %s 无法解析，回退内置默认口径: %s", row.id, exc)
        return DEFAULT_PROFILE, "builtin_default"
    if spec.fingerprint() != row.fingerprint:
        # 库里的 fingerprint 与 payload 不一致（手改过库）：以 payload 为准并留痕
        logger.warning("eval_profile %s 的指纹 %s 与 payload 指纹 %s 不一致，按 payload 走",
                       row.id, row.fingerprint, spec.fingerprint())
    return spec, "active"


def profile_from_task(task: dict | None) -> EvalProfile:
    """运行侧口径 = 任务提交时冻结的那一份（不是当前 active，更不是当前默认）。

    T21 之前的旧任务没有快照、或快照形状不对 → DEFAULT_PROFILE（不抛错）。
    """
    snapshot = read_frozen_snapshot(task)
    if not snapshot:
        return DEFAULT_PROFILE
    try:
        return EvalProfile.from_payload(snapshot["payload"])
    except Exception as exc:
        logger.warning("任务冻结口径无法解析，回退内置默认口径: %s", exc)
        return DEFAULT_PROFILE


# --------------------------------------------------------------------------
# 列表 / 详情
# --------------------------------------------------------------------------

@router.get(BASE, summary="评价口径档案列表")
async def list_profiles(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(
        select(ProfileRow).where(ProfileRow.user_id == user.id).order_by(ProfileRow.created_at)
    )).scalars().all()
    active = next((row for row in rows if row.is_default), None)
    return {
        "profiles": [_profile_dict(row) for row in rows],
        "total": len(rows),
        "active_id": str(active.id) if active else None,
        "active_fingerprint": active.fingerprint if active else None,
        "builtin_default_fingerprint": PROFILE_FINGERPRINT,
    }


@router.post(BASE, status_code=201, summary="新建评价口径")
async def create_profile(
    req: ProfileCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    spec = _spec_from_payload(req.payload)
    row = ProfileRow(
        id=uuid.uuid4(), user_id=user.id, name=req.name,
        payload=spec.payload(), fingerprint=spec.fingerprint(), is_default=False,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    logger.info("eval_profile %s (%s) created by %s", row.id, row.fingerprint, user.id)
    return _profile_dict(row)


@router.get(f"{BASE}/{{profile_id}}", summary="评价口径详情")
async def get_profile(
    profile_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return _profile_dict(await _load_owned_row(db, profile_id, user))


@router.put(f"{BASE}/{{profile_id}}", summary="修改评价口径")
async def update_profile(
    profile_id: str,
    req: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if req.payload is None and req.name is None:
        raise HTTPException(status_code=422, detail="没有要修改的内容 / nothing to update")
    row = await _load_owned_row(db, profile_id, user)

    old_fingerprint = row.fingerprint
    if req.payload is not None:
        spec = _spec_from_payload(req.payload)
        row.payload = spec.payload()          # 归一化后的完整口径（缺的字段按默认补齐）
        row.fingerprint = spec.fingerprint()
    if req.name is not None:
        row.name = req.name
    await db.commit()
    await db.refresh(row)
    if row.fingerprint != old_fingerprint:
        # 旧口径不消失：已跑过的任务里仍冻结着 old_fingerprint（计划 §5），
        # 这条档案行本身代表新版本；要留旧版本请另建一条，不要改这一条。
        logger.info("eval_profile %s 口径由 %s 改为 %s", row.id, old_fingerprint, row.fingerprint)
    return _profile_dict(row)


@router.delete(f"{BASE}/{{profile_id}}", status_code=204, summary="删除评价口径")
async def delete_profile(
    profile_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    row = await _load_owned_row(db, profile_id, user)
    if row.is_default:
        raise HTTPException(
            status_code=409,
            detail="默认口径不能删除：先激活别的口径再删 / the default profile cannot be deleted: "
                   "activate another profile first",
        )
    references = await _referencing_task_ids(db, user, row.fingerprint)
    if references:
        evidence = ", ".join(references[:_REFERENCE_EVIDENCE])
        more = f"（另有 {len(references) - _REFERENCE_EVIDENCE} 条）" if len(references) > _REFERENCE_EVIDENCE else ""
        raise HTTPException(
            status_code=409,
            detail=f"该口径被 {len(references)} 个任务引用（{evidence}{more}），不能删除 / "
                   f"cannot delete: referenced by {len(references)} task(s) via params.eval_profile "
                   f"({evidence}{more})",
        )
    await db.delete(row)
    await db.commit()
    logger.info("eval_profile %s (%s) deleted", row.id, row.fingerprint)
    return None


@router.post(f"{BASE}/{{profile_id}}/activate", summary="设为默认口径（互斥）")
async def activate_profile(
    profile_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    row = await _load_owned_row(db, profile_id, user)
    now = datetime.now(timezone.utc)
    # 同一事务内先清空当前用户的默认标记，再置位 ⇒ 任何时刻最多一条 is_default
    await db.execute(
        update(ProfileRow)
        .where(ProfileRow.user_id == user.id)
        .values(is_default=False)
    )
    await db.execute(
        update(ProfileRow)
        .where(ProfileRow.id == row.id)
        .values(is_default=True, updated_at=now)
    )
    await db.commit()
    fresh = await _load_owned_row(db, row.id, user)
    logger.info("eval_profile %s (%s) activated for %s", fresh.id, fresh.fingerprint, user.id)
    return {
        "profile": _profile_dict(fresh),
        "active_id": str(fresh.id),
        "active_fingerprint": fresh.fingerprint,
        "builtin_default_fingerprint": PROFILE_FINGERPRINT,
    }


# --------------------------------------------------------------------------
# preview：用另一套口径重算已存结果的评分/评级（不重跑、不算回撤、不写回）
# --------------------------------------------------------------------------

async def _load_task_for_preview(task_id: str, user: User, db: AsyncSession) -> dict[str, Any]:
    """与 GET /tasks/{id} 同一取法：先看内存任务，再看库里的历史任务。"""
    task = memory_tasks.get(task_id)
    if task is not None:
        if task.get("user_id") != str(user.id):
            raise HTTPException(status_code=404, detail="任务不存在 / task not found")
        return task

    row = (await db.execute(select(TaskModel).where(TaskModel.id == task_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="任务不存在 / task not found")
    if str(row.user_id) != str(user.id):
        raise HTTPException(status_code=403, detail="无权查看此任务 / not your task")
    return {
        "task_id": row.id,
        "status": row.status,
        "params": row.params,
        "result": row.result,
    }


@router.post(f"{BASE}/preview", summary="用另一套口径重算评分（不重跑回测）")
async def preview_profile(
    req: ProfilePreviewRequest,
    profile_id: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _do_preview(db, user, req.task_id, req.profile_id or profile_id)


async def _do_preview(db: AsyncSession, user: User, task_id: str,
                      profile_id: str | None) -> dict[str, Any]:
    if not profile_id:
        raise HTTPException(status_code=422, detail="缺少 profile_id / profile_id is required")
    row = await _load_owned_row(db, profile_id, user)
    target = _spec_from_payload(row.payload)
    task = await _load_task_for_preview(str(task_id), user, db)

    result = task.get("result")
    if task.get("status") != "completed" or not isinstance(result, dict):
        raise HTTPException(
            status_code=422,
            detail="该任务没有可重算的已存结果（需要 completed 任务且带 metrics/backtest_summary）"
                   " / this task has no stored result to re-score "
                   "(a completed task with metrics and backtest_summary is required)",
        )
    backtest_summary = result.get("backtest_summary")
    report_metrics = result.get("metrics")
    if not isinstance(backtest_summary, dict) or not isinstance(report_metrics, dict):
        raise HTTPException(
            status_code=422,
            detail="该任务的结果里缺少 backtest_summary 或 metrics，无法重算评分 "
                   "/ cannot re-score: the stored result has no backtest_summary or metrics",
        )

    anti_overfit = result.get("anti_overfit")
    ao_score = anti_overfit.get("score") if isinstance(anti_overfit, dict) else None

    old = result.get("scoring") if isinstance(result.get("scoring"), dict) else None
    components_old = dict(old.get("component_scores") or {}) if old else {}
    old_score = old.get("score") if old else None
    old_grade = old.get("grade") if old else None

    # 只吃已存字段：不取数、不重跑、不写回（决策 2）。反过拟合分沿用已存的那一份。
    new = compute_factor_score(
        backtest_summary=backtest_summary,
        report_metrics=report_metrics,
        anti_overfit_score=ao_score,
        profile=target,
    )
    components_new = dict(new["component_scores"])

    changed = (
        old is None
        or old_score != new["score"]
        or old_grade != new["grade"]
        or components_old != components_new
    )
    return {
        "task_id": str(task.get("task_id") or task_id),
        "profile_id": str(row.id),
        "profile_name": row.name,
        "profile_version": target.fingerprint(),
        "profile_is_builtin": target.fingerprint() == PROFILE_FINGERPRINT,
        "old_profile_version": safe_profile_version(task),
        "old_score": old_score,
        "old_grade": old_grade,
        "capped_old": old.get("capped") if old else None,
        "components_old": components_old,
        "new_score": new["score"],
        "new_grade": new["grade"],
        "capped_new": new["capped"],
        "components_new": components_new,
        "changed": changed,
    }


@router.post(f"{BASE}/{{profile_id}}/preview", summary="用这套口径重算某任务的评分")
async def preview_profile_for_id(
    profile_id: str,
    req: ProfilePreviewRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """同一个 preview 的档案视角：profile_id 以路径为准（body 里带不一致的 id 时也按路径）。"""
    return await _do_preview(db, user, req.task_id, profile_id)
