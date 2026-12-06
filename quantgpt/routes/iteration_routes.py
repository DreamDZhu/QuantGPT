"""Iteration optimization routes and background worker.

T39：编排/取数逻辑抽到 :mod:`quantgpt.iteration_service`（与 MCP iterate_factor 共用同一
服务）；本模块保留 HTTP 契约（202 + 后台线程 + 任务状态机）。
"""

import logging
import threading
import time
import traceback
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import iteration_service
from ..admission import require_admission
from ..auth import get_current_user
from ..benchmark_policy import resolve_benchmark
from ..db import get_db
from ..models import Task as TaskModel
from ..models import User
from .eval_profiles import profile_from_task
from ..task_store import (
    MAX_ACTIVE_TASKS,
    REPORT_DIR,
    SAFE_FILENAME_RE,
    active_task_count,
    check_rate_limit,
    cleanup_tasks,
    main_loop,
    persist_report_to_db,
    persist_task_to_db,
    tasks,
    tasks_lock,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class IterateRequest(BaseModel):
    n_candidates: int = Field(5, ge=1, le=10, description="候选因子数量")
    run_rolling_validation: bool = Field(False, description="是否运行滚动验证")
    direction: str | None = Field(None, description="迭代方向提示，如'加入量价信息'、'增加低波暴露'")


class SelectCandidateRequest(BaseModel):
    candidate_index: int = Field(..., ge=0, description="候选因子索引")


def _run_iteration_task(task_id: str, parent_task_id: str, user_id: str, n_candidates: int, direction: str | None = None):
    """后台线程：调用 :func:`quantgpt.iteration_service.run_iteration` 跑一次迭代。

    T39：取数/父任务加载/引擎编排全部在服务层；这里只剩任务状态机与落库（202 契约不变）。
    失败文案保持旧口径（父任务/行情不可用），错误经服务层异常映射。
    """
    task = tasks.get(task_id)
    if not task:
        return

    if not task.get("is_guest"):
        try:
            persist_task_to_db(task_id, user_id, task)
        except Exception:
            pass

    try:
        task["status"] = "iterating"

        def on_progress(done_count, candidate_result):
            task["candidates_done"] = done_count
            task["candidates"].append(candidate_result)
            if candidate_result.get("status") == "success":
                report_filename = candidate_result.get("report_filename")
                if report_filename:
                    try:
                        persist_report_to_db(task_id, user_id, report_filename)
                    except Exception as e:
                        logger.error(f"[{task_id}] report persist error: {e}")

        outcome = iteration_service.run_iteration(
            parent_task_id=parent_task_id,
            user_id=user_id,
            n_candidates=n_candidates,
            direction=direction,
            task_id=task_id,
            on_progress=on_progress,
        )

        parent_meta = outcome["parent_meta"]
        candidates = outcome["candidates"]
        task["expression"] = parent_meta["parent_expression"]
        task["candidates"] = candidates
        task["candidates_done"] = len(candidates)
        task["status"] = "iteration_completed"
        task["result"] = {
            "parent_task_id": parent_task_id,
            "parent_expression": parent_meta["parent_expression"],
            "parent_score": parent_meta["parent_score"],
            "parent_grade": parent_meta["parent_grade"],
            "candidates": candidates,
            # T39：跨任务谱系（T40 的输入）——本次迭代的轨迹摘要与有效取数窗口
            "trajectory_summary": outcome["trajectory_summary"],
            "iteration_window": {
                "start_date": parent_meta["start_date"],
                "end_date": parent_meta["end_date"],
                "universe": parent_meta["universe"],
                "benchmark": parent_meta["benchmark"],
            },
        }
        logger.info(f"[{task_id}] iteration completed: {len(candidates)} candidates")

    except iteration_service.IterationServiceError as e:
        # 服务层已经把原因归好（not_found/not_completed/missing_expression/data_unavailable）
        task["status"] = "failed"
        task["error"] = str(e)
        logger.error(f"[{task_id}] iteration failed ({e.reason}): {e}")
    except Exception as e:
        logger.error(f"[{task_id}] iteration failed: {traceback.format_exc()}")
        task["status"] = "failed"
        task["error"] = f"迭代过程中发生错误: {str(e)}"
    finally:
        if "completed_at" not in task:
            import time as _time
            task["completed_at"] = _time.time()
        if not task.get("is_guest"):
            try:
                persist_task_to_db(task_id, user_id, task)
            except Exception as e:
                logger.error(f"[{task_id}] DB persist error: {e}")


@router.post("/api/v1/tasks/{task_id}/iterate", status_code=202, summary="提交迭代优化任务")
async def iterate_task(
    task_id: str,
    req: IterateRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    client_ip = request.client.host if request.client else "unknown"
    if not check_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")

    user_id = str(user.id)

    parent_task = tasks.get(task_id)
    if parent_task:
        if parent_task.get("user_id") != user_id:
            raise HTTPException(status_code=404, detail="Task not found")
        if parent_task.get("status") != "completed":
            raise HTTPException(status_code=400, detail="只能对已完成的任务进行迭代优化")
        parent_params = parent_task.get("result", {}).get("params", {})
        parent_expression = parent_task.get("expression")
    else:
        result = await db.execute(
            select(TaskModel).where(TaskModel.id == task_id, TaskModel.user_id == user.id)
        )
        db_task = result.scalar_one_or_none()
        if not db_task:
            raise HTTPException(status_code=404, detail="Task not found")
        if db_task.status != "completed":
            raise HTTPException(status_code=400, detail="只能对已完成的任务进行迭代优化")
        parent_params = (db_task.result or {}).get("params", {})
        parent_expression = db_task.expression

    if active_task_count() >= MAX_ACTIVE_TASKS:
        raise HTTPException(status_code=503, detail="当前任务已满，请稍后再试")

    # T18c：迭代任务会连续投 N 个候选回测（iteration.submit_cpu_work），闸门在建任务之前
    require_admission()

    cleanup_tasks()

    iter_task_id = uuid.uuid4().hex[:12]
    # T23(P3)：迭代任务的基准走同一个解析器。父任务 params 里的基准就是它的显式选择
    # （历史任务不追溯）；父任务没有基准时按父任务的股票池配对解析。
    parent_profile = profile_from_task({"params": parent_params})
    benchmark_name, benchmark_source = resolve_benchmark(
        parent_params.get("universe"), parent_params.get("benchmark"), parent_profile
    )
    # T39：取数窗口与迭代服务同一口径（显式日期沿用父任务；缺省 2014-01-01→最新），
    # params 写全 parent_task_id / n_candidates / direction，谱系可查（T40）。
    iter_start, iter_end = iteration_service.resolve_iteration_window(parent_params)
    with tasks_lock:
        tasks[iter_task_id] = {
            "task_id": iter_task_id,
            "user_id": user_id,
            "status": "pending",
            "task_type": "iteration",
            "parent_task_id": task_id,
            "params": {
                **parent_params,
                "benchmark": benchmark_name,
                "benchmark_source": benchmark_source,
                "parent_task_id": task_id,
                "n_candidates": req.n_candidates,
                "direction": req.direction,
                "start_date": iter_start,
                "end_date": iter_end,
            },
            "expression": parent_expression,
            "candidates": [],
            "candidates_done": 0,
            "candidates_total": req.n_candidates,
            "created_at": time.time(),
        }
    logger.info(f"iteration task {iter_task_id} created for parent {task_id}")

    thread = threading.Thread(
        target=_run_iteration_task,
        args=(iter_task_id, task_id, user_id, req.n_candidates, req.direction),
        daemon=True,
    )
    thread.start()

    return {"task_id": iter_task_id, "status": "pending"}


@router.post("/api/v1/tasks/{task_id}/select_candidate", summary="选择迭代候选因子")
async def select_candidate(
    task_id: str,
    req: SelectCandidateRequest,
    user: User = Depends(get_current_user),
):
    user_id = str(user.id)

    task = tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.get("status") != "iteration_completed":
        raise HTTPException(status_code=400, detail="迭代任务尚未完成")

    candidates = task.get("candidates", [])
    if req.candidate_index >= len(candidates):
        raise HTTPException(status_code=400, detail="候选索引超出范围")

    candidate = candidates[req.candidate_index]
    if candidate.get("status") != "success":
        raise HTTPException(status_code=400, detail="该候选因子回测失败，无法选择")

    task["selected_candidate_index"] = req.candidate_index

    return {
        "task_id": task_id,
        "selected_index": req.candidate_index,
        "expression": candidate.get("expression"),
        "score": candidate.get("score"),
        "grade": candidate.get("grade"),
        "report_url": candidate.get("report_url"),
        "report_metrics": candidate.get("report_metrics"),
        "backtest_summary": candidate.get("backtest_summary"),
    }


@router.get("/api/v1/reports/{filename}", summary="下载 HTML 回测报告")
async def get_report(
    filename: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not SAFE_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")

    user_id = str(user.id)
    user_report_dir = REPORT_DIR / user_id
    file_path = (user_report_dir / filename).resolve()

    if not file_path.is_relative_to(user_report_dir.resolve()):
        raise HTTPException(status_code=400, detail="Invalid path")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Report not found")

    return FileResponse(str(file_path), media_type="text/html")
