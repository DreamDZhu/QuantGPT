"""Background interpretation for newly completed grade-A research tasks."""

import logging
import os
import threading

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .llm_service import call_interpret_factor, get_llm_api_key
from .models import Task as TaskModel
from .task_store import persist_task_to_db, tasks_lock

logger = logging.getLogger(__name__)
_TEXT_FIELDS = ("conclusion", "logic", "guidance")


def _eligible(task: dict) -> bool:
    return (task.get("status") == "completed"
            and bool((task.get("params") or {}).get("analysis_enabled"))
            and ((task.get("result") or {}).get("interpretation") or {}).get("rating") == "A")


def _configured() -> bool:
    return os.environ.get("QUANTGPT_LLM_INTERPRET", "").lower() != "off" and bool(get_llm_api_key())


def prepare_task_analysis(task: dict) -> None:
    if _eligible(task):
        task["result"].setdefault("analysis_status", "pending" if _configured() else "unavailable")


def start_task_analysis(task: dict, *, retry: bool = False) -> bool:
    if not _eligible(task):
        return False
    result = task["result"]
    params = task["params"]
    rating = result["interpretation"]

    with tasks_lock:
        status = result.get("analysis_status")
        if status not in (("failed", "unavailable") if retry else (None, "pending")):
            return False
        if not _configured():
            result["analysis_status"] = "unavailable"
            return False
        result["analysis_status"] = "running"

    def persist() -> None:
        if not task.get("is_guest"):
            try:
                persist_task_to_db(task["task_id"], task["user_id"], task)
            except Exception:
                logger.exception("[%s] Failed to persist analysis state", task["task_id"])

    def run() -> None:
        persist()
        try:
            response = call_interpret_factor(
                expression=task.get("expression") or "",
                prompt=params.get("research_instruction") or params.get("prompt") or "",
                metrics=result.get("metrics") or {},
                backtest_summary=result.get("backtest_summary") or {},
            )
            text = {key: response[key] for key in _TEXT_FIELDS
                    if isinstance(response.get(key), str) and response[key].strip()}
            with tasks_lock:
                current = task.setdefault("result", {})
                if text:
                    current["interpretation"] = {**rating, **text}
                current["analysis_status"] = "completed" if text else "failed"
        except Exception:
            logger.exception("[%s] Analysis failed", task["task_id"])
            with tasks_lock:
                task.setdefault("result", {})["analysis_status"] = "failed"
        persist()

    threading.Thread(target=run, daemon=True, name="factor-analysis").start()
    return True


async def fail_interrupted_analyses(session: AsyncSession) -> int:
    """Called on startup of the single API worker; history without an analysis marker is untouched."""
    rows = (await session.execute(select(TaskModel).where(
        TaskModel.status == "completed",
        TaskModel.params["analysis_enabled"].as_boolean().is_(True),
        TaskModel.result["analysis_status"].as_string().in_(("pending", "running")),
    ))).scalars().all()
    for row in rows:
        await session.execute(update(TaskModel).where(TaskModel.id == row.id).values(
            result={**row.result, "analysis_status": "failed"}, updated_at=row.updated_at,
        ))
    if rows:
        await session.commit()
    return len(rows)
