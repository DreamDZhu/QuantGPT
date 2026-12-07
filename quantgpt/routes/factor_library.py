"""T11 因子库 API —— 浏览/搜索/分类、手动新建、编辑、删除、因子↔报告关联、从任务结果保存。

同一套路由挂在两个前缀上：
- ``/api/v1/factors``            —— T11 起的新前缀
- ``/api/v1/factor-library``     —— 旧前缀，保留兼容（老前端与既有测试仍在用）

分类规则见 ``quantgpt/factor_classify``：保存时自动推断，用户 PATCH 之后视为手动覆盖，
不会被再次自动改写（自动推断结果始终以 auto_category 字段返回，供 UI 提示）。
"""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import get_current_user
from ..db import get_db
from ..expression_parser import parse_expression
from ..factor_classify import CATEGORIES, classify_expression, normalize_category
from ..models import SavedFactor, SavedFactorReport, User
from ..models import Task as TaskModel
from ..schemas import VALID_UNIVERSES
from ..task_store import tasks as in_memory_tasks

MAX_EXPRESSION_LENGTH = 2000

# 两个前缀共用同一组路由；api_server 把 router / legacy_router / task_router 都注册上。
inner = APIRouter()
router = APIRouter(prefix="/api/v1/factors", tags=["factor-library"])
legacy_router = APIRouter(prefix="/api/v1/factor-library", tags=["factor-library"])
task_router = APIRouter(prefix="/api/v1/tasks", tags=["factor-library"])
router.include_router(inner)
legacy_router.include_router(inner)

DUPLICATE_FACTOR_DETAIL = "该因子已收藏"
DUPLICATE_REPORT_DETAIL = "该因子已关联该报告"


class SaveFactorRequest(BaseModel):
    expression: str
    name: str | None = None
    note: str | None = None
    tags: list[str] = Field(default_factory=list)
    category: str | None = None
    task_id: str | None = None
    metrics: dict | None = None
    backtest_summary: dict | None = None
    params: dict | None = None
    report_url: str | None = None

    @field_validator("expression")
    @classmethod
    def _validate_expression(cls, v: str) -> str:
        return _ensure_expression_syntax(v)

    @field_validator("category")
    @classmethod
    def _validate_category(cls, v: str | None) -> str | None:
        if v is None:
            return None
        normalized = normalize_category(v)
        if normalized is None:
            raise ValueError(f"category 必须是 {', '.join(CATEGORIES)} 之一")
        return normalized


class UpdateFactorRequest(BaseModel):
    name: str | None = None
    note: str | None = None
    tags: list[str] | None = None
    category: str | None = None

    @field_validator("category")
    @classmethod
    def _validate_category(cls, v: str | None) -> str | None:
        if v is None:
            return None
        normalized = normalize_category(v)
        if normalized is None:
            raise ValueError(f"category 必须是 {', '.join(CATEGORIES)} 之一")
        return normalized


class LinkReportRequest(BaseModel):
    task_id: str
    report_url: str | None = None


class SaveFromTaskRequest(BaseModel):
    name: str | None = None
    note: str | None = None
    tags: list[str] = Field(default_factory=list)
    category: str | None = None

    @field_validator("category")
    @classmethod
    def _validate_category(cls, v: str | None) -> str | None:
        if v is None:
            return None
        normalized = normalize_category(v)
        if normalized is None:
            raise ValueError(f"category 必须是 {', '.join(CATEGORIES)} 之一")
        return normalized


def _ensure_expression_syntax(expression: str) -> str:
    """因子库只收语法正确的表达式（语法错误 → 422）。"""
    cleaned = (expression or "").strip()
    if not cleaned:
        raise ValueError("expression 不能为空")
    if len(cleaned) > MAX_EXPRESSION_LENGTH:
        raise ValueError(f"expression 过长（最多 {MAX_EXPRESSION_LENGTH} 字符）")
    try:
        parse_expression(cleaned)
    except Exception as exc:  # parser 抛 ValueError / SyntaxError
        raise ValueError(f"表达式语法错误: {exc}") from exc
    return cleaned


def _link_to_dict(link: SavedFactorReport) -> dict:
    return {
        "id": str(link.id),
        "factor_id": str(link.factor_id),
        "task_id": link.task_id,
        "report_url": link.report_url,
        "created_at": link.created_at.isoformat() if link.created_at else None,
    }


def _factor_to_dict(f: SavedFactor, reports: list[SavedFactorReport] | None = None) -> dict:
    auto = classify_expression(f.expression)
    stored = f.category or auto.category
    # stored 与自动推断不一致即视为「用户手动覆盖」；表里只存 category 一个字段。
    source = "manual" if stored != auto.category else "auto"
    links = list(reports if reports is not None else (f.reports or []))
    summary = f.backtest_summary if isinstance(f.backtest_summary, dict) else {}
    rating = summary.get("rating") or summary.get("wq_rating")
    return {
        "rating": rating if isinstance(rating, str) and rating else None,
        "id": str(f.id),
        "task_id": f.task_id,
        "expression": f.expression,
        "name": f.name,
        "note": f.note,
        "tags": f.tags or [],
        "metrics": f.metrics,
        "backtest_summary": f.backtest_summary,
        "params": f.params,
        "report_url": f.report_url,
        "category": stored,
        "auto_category": auto.category,
        "auto_confidence": auto.confidence,
        "auto_matched": list(auto.matched),
        "category_source": source,
        "reports": [_link_to_dict(link) for link in links],
        "report_count": len(links),
        "created_at": f.created_at.isoformat() if f.created_at else None,
    }


async def _find_duplicate_factor(db: AsyncSession, user: User, expression: str) -> SavedFactor | None:
    result = await db.execute(
        select(SavedFactor).where(
            SavedFactor.user_id == user.id,
            SavedFactor.expression == expression,
        )
    )
    return result.scalars().first()


async def _get_factor_or_404(db: AsyncSession, user: User, factor_id: str) -> SavedFactor:
    try:
        parsed_id = uuid.UUID(factor_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Factor not found")
    result = await db.execute(
        select(SavedFactor).where(SavedFactor.id == parsed_id, SavedFactor.user_id == user.id)
    )
    factor = result.scalars().first()
    if not factor:
        raise HTTPException(status_code=404, detail="Factor not found")
    return factor


async def _load_task(db: AsyncSession, user: User, task_id: str) -> dict | None:
    """任务可能在内存（正在跑）也可能只在库里 —— 两边都查。"""
    cached = in_memory_tasks.get(task_id)
    if cached and cached.get("user_id") == str(user.id):
        return {
            "task_id": task_id,
            "expression": cached.get("expression"),
            "params": cached.get("params"),
            "result": cached.get("result"),
        }
    result = await db.execute(
        select(TaskModel).where(TaskModel.id == task_id, TaskModel.user_id == user.id)
    )
    row = result.scalars().first()
    if not row:
        return None
    return {
        "task_id": row.id,
        "expression": row.expression,
        "params": row.params,
        "result": row.result if isinstance(row.result, dict) else None,
    }


def _task_expression(task: dict) -> str:
    result = task.get("result") or {}
    params = result.get("params") or task.get("params") or {}
    expression = params.get("expression") or task.get("expression")
    return (expression or "").strip()


def _task_report_url(task: dict) -> str | None:
    result = task.get("result") or {}
    return result.get("report_url")


def _task_rating(task: dict | None) -> str | None:
    """评级快照：解释层的 rating（= 评分等级）优先，退回 WQ 评级。"""
    if not task:
        return None
    result = task.get("result") or {}
    interpretation = result.get("interpretation") or {}
    summary = result.get("backtest_summary") or {}
    rating = interpretation.get("rating") or summary.get("wq_rating")
    return rating if isinstance(rating, str) and rating else None


def _with_rating_snapshot(summary: dict | None, rating: str | None) -> dict | None:
    if summary is None and not rating:
        return None
    snapshot = dict(summary or {})
    if rating:
        snapshot.setdefault("rating", rating)
    return snapshot


async def _link_factor_report(
    db: AsyncSession,
    factor: SavedFactor,
    task_id: str,
    report_url: str | None,
) -> SavedFactorReport | None:
    link = SavedFactorReport(
        id=uuid.uuid4(),
        factor_id=factor.id,
        task_id=task_id,
        report_url=report_url,
        created_at=datetime.now(timezone.utc),
    )
    db.add(link)
    return link


@inner.post("", status_code=201, summary="新建/收藏因子到因子库")
async def save_factor(
    req: SaveFactorRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """手动新建因子，或从回测结果收藏因子。未给 category 时按表达式自动推断。"""
    if await _find_duplicate_factor(db, user, req.expression):
        raise HTTPException(status_code=409, detail=DUPLICATE_FACTOR_DETAIL)

    auto = classify_expression(req.expression)
    category = req.category or auto.category

    # 带 task_id 收藏时顺手建立因子↔报告关联，并把评级写进快照（任务不存在则跳过，保持旧接口的宽松语义）
    task = await _load_task(db, user, req.task_id) if req.task_id else None

    factor = SavedFactor(
        id=uuid.uuid4(),
        user_id=user.id,
        task_id=req.task_id,
        expression=req.expression,
        name=req.name or req.expression[:60],
        note=req.note,
        tags=req.tags,
        metrics=req.metrics,
        backtest_summary=_with_rating_snapshot(req.backtest_summary, _task_rating(task)),
        params=req.params,
        report_url=req.report_url,
        market="a_share",
        category=category,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db.add(factor)
    await db.flush()

    if task is not None:
        await _link_factor_report(
            db,
            factor,
            req.task_id or task["task_id"],
            req.report_url or _task_report_url(task),
        )

    await db.commit()
    await db.refresh(factor)
    return _factor_to_dict(factor)


@inner.get("", summary="查询因子库列表（按分类/关键词/标签过滤 + 分类统计）")
async def list_factors(
    category: str | None = None,
    q: str | None = None,
    tag: str | None = None,
    universe: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """categories 恒为该用户的全量分类计数（左侧分类栏要用），factors/total 才受过滤影响。"""
    wanted_category = None
    if category is not None:
        wanted_category = normalize_category(category)
        if wanted_category is None:
            raise HTTPException(
                status_code=422,
                detail=f"category 必须是 {', '.join(CATEGORIES)} 之一",
            )

    result = await db.execute(
        select(SavedFactor)
        .where(SavedFactor.user_id == user.id)
        .order_by(desc(SavedFactor.created_at))
    )
    all_factors = result.scalars().all()

    counts = {c: 0 for c in CATEGORIES}
    for factor in all_factors:
        counts[factor.category if factor.category in counts else "custom"] += 1

    if universe is not None and universe not in VALID_UNIVERSES | {"unclassified"}:
        raise HTTPException(status_code=422, detail="Unknown universe")
    wanted_universe = "zz500" if universe == "csi500" else universe
    report_scopes = await db.execute(
        select(SavedFactorReport.factor_id, TaskModel.params, TaskModel.result)
        .join(SavedFactor, SavedFactor.id == SavedFactorReport.factor_id)
        .join(TaskModel, TaskModel.id == SavedFactorReport.task_id)
        .where(SavedFactor.user_id == user.id, TaskModel.user_id == user.id)
    )
    scopes = {}
    for factor_id, params, result in report_scopes:
        pool = ((result or {}).get("params") or {}).get("universe") or (params or {}).get("universe")
        if isinstance(pool, str) and pool in VALID_UNIVERSES:
            scopes.setdefault(factor_id, set()).add("zz500" if pool == "csi500" else pool)

    query = (q or "").strip().lower()
    wanted_tag = (tag or "").strip().lower()
    matched: list[SavedFactor] = []
    for factor in all_factors:
        pools = scopes.get(factor.id, set())
        if wanted_universe == "unclassified":
            if pools:
                continue
        elif wanted_universe and wanted_universe not in pools:
            continue
        if wanted_category is not None and (factor.category or "custom") != wanted_category:
            continue
        if query:
            haystack = " ".join(
                part for part in (factor.name, factor.expression, factor.note, *(factor.tags or [])) if isinstance(part, str)
            ).lower()
            if query not in haystack:
                continue
        if wanted_tag:
            tags = [str(t).lower() for t in (factor.tags or [])]
            if wanted_tag not in tags:
                continue
        matched.append(factor)

    return {
        "factors": [{**_factor_to_dict(f), "universes": sorted(scopes.get(f.id, ())) } for f in matched],
        "categories": counts,
        "total": len(matched),
    }


@inner.patch("/{factor_id}", summary="更新因子信息（含手动覆盖分类）")
async def update_factor(
    factor_id: str,
    req: UpdateFactorRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    factor = await _get_factor_or_404(db, user, factor_id)

    if req.name is not None:
        factor.name = req.name
    if req.note is not None:
        factor.note = req.note
    if req.tags is not None:
        factor.tags = req.tags
    if req.category is not None:
        factor.category = req.category
    factor.updated_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(factor)
    return _factor_to_dict(factor)


@inner.delete("/{factor_id}", status_code=204)
async def delete_factor(
    factor_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    factor = await _get_factor_or_404(db, user, factor_id)
    await db.delete(factor)  # cascade 会一并删掉因子↔报告关联
    await db.commit()


@inner.get("/{factor_id}/reports", summary="列出因子关联的报告")
async def list_factor_reports(
    factor_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    factor = await _get_factor_or_404(db, user, factor_id)
    return {"reports": [_link_to_dict(link) for link in (factor.reports or [])]}


@inner.post("/{factor_id}/reports", status_code=201, summary="把任务报告关联到因子")
async def link_factor_report(
    factor_id: str,
    req: LinkReportRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    factor = await _get_factor_or_404(db, user, factor_id)

    task = await _load_task(db, user, req.task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    existing = await db.execute(
        select(SavedFactorReport).where(
            SavedFactorReport.factor_id == factor.id,
            SavedFactorReport.task_id == req.task_id,
        )
    )
    if existing.scalars().first():
        raise HTTPException(status_code=409, detail=DUPLICATE_REPORT_DETAIL)

    link = await _link_factor_report(
        db,
        factor,
        req.task_id,
        req.report_url or _task_report_url(task),
    )
    await db.commit()
    await db.refresh(link)
    return _link_to_dict(link)


@task_router.post("/{task_id}/save_factor", status_code=201, summary="从任务结果保存因子")
async def save_factor_from_task(
    task_id: str,
    req: SaveFromTaskRequest | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """研究总览「保存因子」按钮：把任务结果（表达式 + 指标快照 + 报告）存进因子库。"""
    task = await _load_task(db, user, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")

    expression = _task_expression(task)
    if not expression:
        raise HTTPException(status_code=422, detail="该任务没有可保存的因子表达式")
    try:
        expression = _ensure_expression_syntax(expression)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if await _find_duplicate_factor(db, user, expression):
        raise HTTPException(status_code=409, detail=DUPLICATE_FACTOR_DETAIL)

    payload = req or SaveFromTaskRequest()
    auto = classify_expression(expression)
    category = payload.category or auto.category
    result = task.get("result") or {}
    rating = _task_rating(task)

    factor = SavedFactor(
        id=uuid.uuid4(),
        user_id=user.id,
        task_id=task_id,
        expression=expression,
        name=payload.name or expression[:60],
        note=payload.note,
        tags=payload.tags,
        metrics=result.get("metrics"),
        backtest_summary=_with_rating_snapshot(result.get("backtest_summary"), rating),
        params=result.get("params") or task.get("params"),
        report_url=_task_report_url(task),
        market="a_share",
        category=category,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db.add(factor)
    await db.flush()
    await _link_factor_report(db, factor, task_id, _task_report_url(task))

    await db.commit()
    await db.refresh(factor)
    return {"created": True, "factor": _factor_to_dict(factor)}
