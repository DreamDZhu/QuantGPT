"""AI analysis is independent of backtest completion and never backfills history."""

import threading

import pytest


def _task(grade="A", *, new=True):
    return {
        "task_id": "research-test", "user_id": "owner", "status": "completed",
        "expression": "rank(close)",
        "params": {"analysis_enabled": new, "research_instruction": "Original question"},
        "result": {"interpretation": {"rating": grade}, "metrics": {}, "backtest_summary": {}},
    }


def test_new_a_analysis_preserves_rating_and_deduplicates_running_request(monkeypatch):
    from quantgpt import task_analysis

    monkeypatch.delenv("QUANTGPT_LLM_INTERPRET", raising=False)
    monkeypatch.setattr(task_analysis, "get_llm_api_key", lambda: "test")
    started, release, finished = (threading.Event() for _ in range(3))
    prompts = []

    def interpret(**kwargs):
        prompts.append(kwargs["prompt"])
        started.set()
        assert release.wait(timeout=3)
        return {"conclusion": "Analysis", "rating": "D"}

    def persist(_id, _owner, task):
        if task["result"]["analysis_status"] == "completed":
            finished.set()

    monkeypatch.setattr(task_analysis, "call_interpret_factor", interpret)
    monkeypatch.setattr(task_analysis, "persist_task_to_db", persist)
    task = _task()
    assert task_analysis.start_task_analysis(task)
    try:
        assert started.wait(timeout=3)
        assert task["status"] == "completed"
        assert task["result"]["analysis_status"] == "running"
        assert not task_analysis.start_task_analysis(task, retry=True)
    finally:
        release.set()
    assert finished.wait(timeout=3)
    assert prompts == ["Original question"]
    assert task["result"]["interpretation"] == {"rating": "A", "conclusion": "Analysis"}


def test_historical_or_lower_grade_task_is_not_analyzed(monkeypatch):
    from quantgpt import task_analysis

    def unexpected():
        raise AssertionError("Ineligible task must not access model config")

    monkeypatch.setattr(task_analysis, "get_llm_api_key", unexpected)
    for task in (_task(new=False), _task("B")):
        assert not task_analysis.start_task_analysis(task)
        assert not task_analysis.start_task_analysis(task, retry=True)
        assert "analysis_status" not in task["result"]


def test_no_model_config_is_visible_without_changing_backtest_status(monkeypatch):
    from quantgpt import task_analysis

    monkeypatch.delenv("QUANTGPT_LLM_INTERPRET", raising=False)
    monkeypatch.setattr(task_analysis, "get_llm_api_key", lambda: "")
    monkeypatch.setattr(task_analysis, "persist_task_to_db", lambda *_: None)
    task = _task()
    assert not task_analysis.start_task_analysis(task)
    assert task["result"]["analysis_status"] == "unavailable"
    assert task["status"] == "completed"

def test_analysis_survives_a_report_worker_replacing_the_result(monkeypatch):
    from quantgpt import task_analysis

    monkeypatch.delenv("QUANTGPT_LLM_INTERPRET", raising=False)
    monkeypatch.setattr(task_analysis, "get_llm_api_key", lambda: "test")
    task = _task()
    written = threading.Event()

    def interpret(**_kwargs):
        task["result"] = {**task["result"], "report_status": "ready", "report_url": "/report.html"}
        return {"guidance": "Analysis survives"}

    def persist(*_args):
        if task["result"]["report_status"] == "ready":
            written.set()

    task["result"]["report_status"] = "generating"
    monkeypatch.setattr(task_analysis, "call_interpret_factor", interpret)
    monkeypatch.setattr(task_analysis, "persist_task_to_db", persist)
    assert task_analysis.start_task_analysis(task)
    assert written.wait(timeout=3)
    assert task["result"]["analysis_status"] == "completed"
    assert task["result"]["report_url"] == "/report.html"
    assert task["result"]["interpretation"]["guidance"] == "Analysis survives"


async def _insert_analysis_rows(db):
    from quantgpt.auth import _DEV_USER_ID
    from quantgpt.models import Task

    for task_id, params, analysis_status in (
        ("orphan", {"analysis_enabled": True}, "running"),
        ("pending", {"analysis_enabled": True}, "pending"),
        ("historic", {}, "running"),
        ("finished", {"analysis_enabled": True}, "completed"),
    ):
        db.add(Task(id=task_id, user_id=_DEV_USER_ID, status="completed", params=params,
                    result={"analysis_status": analysis_status, "report_url": "/report.html"}))
    await db.commit()


@pytest.mark.asyncio
async def test_restart_only_unlocks_orphaned_new_analysis(db_session):
    from quantgpt.models import Task
    from quantgpt.task_analysis import fail_interrupted_analyses

    async def exercise():
        await _insert_analysis_rows(db_session)
        assert await fail_interrupted_analyses(db_session) == 2
        assert await fail_interrupted_analyses(db_session) == 0
        for task_id, state in (("orphan","failed"),("pending","failed"),("historic","running"),("finished","completed")):
            task = await db_session.get(Task, task_id)
            assert task.status == "completed"
            assert task.result == {"analysis_status": state, "report_url": "/report.html"}

    await exercise()
