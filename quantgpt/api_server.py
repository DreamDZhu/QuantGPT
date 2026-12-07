"""REST API server for QuantGPT.

Endpoints:
    POST /api/v1/auto_backtest           — 提交回测任务（异步，立即返回 task_id）
    GET  /api/v1/tasks                   — 分页查询当前用户任务列表
    GET  /api/v1/tasks/{task_id}         — 查询任务状态和结果
    GET  /api/v1/tasks/{task_id}/stream  — SSE 实时推送任务状态
    POST /api/v1/tasks/{task_id}/iterate — 提交迭代优化任务
    POST /api/v1/tasks/{task_id}/select_candidate — 选择迭代候选因子
    GET  /api/v1/reports/{filename}      — 下载 HTML 报告
    POST /api/v1/feedback                — 提交问题反馈
    GET  /api/v1/health                  — 健康检查

启动: LLM_API_KEY=sk-xxx python -m quantgpt --transport http --port 8003
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, update

from . import task_store
from .db import close_db, init_db
from .models import Task as TaskModel
from .models import User

logger = logging.getLogger(__name__)


# ---- 18:00 三源同步编排（T7）----
# 默认不注册；只有 QUANTGPT_SYNC_ENABLED=1 时才挂上调度（见 quantgpt/sync_orchestrator.py）。

SYNC_JOB_ID = "data_sync"


async def _data_sync_job() -> None:
    """调度任务体：跑一次同步编排，任何异常都只记录、不外抛（不影响其它任务）。"""
    import asyncio

    from . import sync_orchestrator
    from .scheduler_registry import record_job_run

    try:
        result = await asyncio.to_thread(sync_orchestrator.run_sync)
    except Exception as exc:
        logger.exception("Daily data sync job crashed")
        record_job_run(SYNC_JOB_ID, "failed", str(exc))
        return

    failed = [str(name) for name in (result.get("failed_steps") or [])]
    optional_failed = [str(name) for name in (result.get("failed_optional_steps") or [])]
    if optional_failed:
        logger.warning("Daily data sync: optional steps failed (%s)", ", ".join(optional_failed))
    if failed:
        logger.warning("Daily data sync job partial: %s", ", ".join(failed))
        record_job_run(SYNC_JOB_ID, "partial", ", ".join(failed))
    else:
        logger.info("Daily data sync job completed (ok=%s)", result.get("ok"))
        record_job_run(SYNC_JOB_ID, "success")


def _register_sync_jobs(scheduler, tz) -> bool:
    """注册每天 18:00（Asia/Shanghai）的三源同步任务；开关关闭时什么都不注册。"""
    from apscheduler.triggers.cron import CronTrigger

    from .scheduler_registry import register_job
    from .sync_orchestrator import sync_enabled

    if not sync_enabled():
        logger.info("Daily data sync disabled (QUANTGPT_SYNC_ENABLED not set)")
        return False

    scheduler.add_job(_data_sync_job, CronTrigger(hour=18, timezone=tz), id=SYNC_JOB_ID)
    register_job(
        SYNC_JOB_ID,
        "每日 18:00 三源同步",
        "stockdb 上游(可选) → 镜像增量 → 星耀 daily 收盘校验 → 星耀 60m 当日增量 → 对账快照 → "
        "PIT 基本面增量（可选；周日增量后 --verify，不一致才 --full），"
        "状态写 data/state/sync_status.json",
        "每天 18:00 CST",
    )
    logger.info("Daily data sync job registered (18:00 Asia/Shanghai)")
    return True


# ---- Lifespan ----

@asynccontextmanager
async def lifespan(app: FastAPI):
    task_store.main_loop = asyncio.get_running_loop()
    await init_db()
    logger.info("Database initialized")

    from .db import _get_session_factory as _sf
    from .task_analysis import fail_interrupted_analyses
    async with _sf()() as session:
        result = await session.execute(
            update(TaskModel)
            .where(TaskModel.status.in_(["pending", "running", "generating_expression", "validating", "fetching_data", "backtesting"]))
            .values(status="failed", error="进程重启，任务中断")
        )
        if result.rowcount:
            await session.commit()
            logger.info(f"Cleaned up {result.rowcount} stale running tasks")
        if interrupted := await fail_interrupted_analyses(session):
            logger.info("Marked %s interrupted AI analyses as retryable", interrupted)

    from .auth import _DEV_USER_ID
    from .db import _get_session_factory
    async with _get_session_factory()() as session:
        result = await session.execute(select(User).where(User.id == _DEV_USER_ID))
        if not result.scalar_one_or_none():
            session.add(User(id=_DEV_USER_ID, email="dev@localhost", nickname="Local User"))
            await session.commit()
    logger.info("QuantGPT running in local mode (no auth)")

    from zoneinfo import ZoneInfo

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger

    from .scheduler_registry import record_job_run, register_job, register_scheduler
    CST = ZoneInfo("Asia/Shanghai")
    scheduler = AsyncIOScheduler()

    async def _market_data_refresh_job():
        import asyncio

        from .market_data import refresh_all_cached_stocks
        try:
            await asyncio.to_thread(refresh_all_cached_stocks)
            record_job_run("market_data_refresh", "success")
        except Exception as e:
            logger.error(f"Market data refresh failed: {e}")
            record_job_run("market_data_refresh", "failed", str(e))

    # 旧的多源刷新（akshare/baostock 缓存）已废弃：本地只保留 星耀/baostock/stockdb 三源，
    # 镜像增量由 data_sync（18:00）负责。仅在显式 QUANTGPT_LEGACY_REFRESH=1 时保留。
    if os.environ.get("QUANTGPT_LEGACY_REFRESH", "0") == "1":
        scheduler.add_job(_market_data_refresh_job, CronTrigger(hour=15, minute=10, day_of_week="mon-fri", timezone=CST), id="market_data_refresh")
        register_job("market_data_refresh", "行情数据增量更新（旧链路，默认关）", "收盘后从 akshare/baostock 增量更新缓存（禁用 rqdatac）", "周一至周五 15:10 CST")

    async def _weekly_report_job():
        from .db import _get_session_factory
        from .weekly_report import get_latest_report_content, send_weekly_report
        md = get_latest_report_content()
        if not md:
            logger.warning("Factor research job: no report file found")
            record_job_run("weekly_report", "skipped", "no report file found")
            return
        async with _get_session_factory()() as db:
            try:
                stats = await send_weekly_report(db, md)
                logger.info(f"Factor research job completed: {stats}")
                record_job_run("weekly_report", "success")
            except Exception as e:
                logger.error(f"Factor research job failed: {e}")
                record_job_run("weekly_report", "failed", str(e))

    scheduler.add_job(_weekly_report_job, CronTrigger(hour=9, minute=3, day_of_week="mon", timezone=CST), id="weekly_report")
    register_job("weekly_report", "因子研究周报", "每周一发送因子深度研究报告邮件给订阅用户", "每周一 09:03 CST")

    async def _daily_summary_job():
        from .daily_summary import generate_daily_summary
        from .db import _get_session_factory
        async with _get_session_factory()() as db:
            try:
                await generate_daily_summary(db, market="a_share")
                logger.info("Daily summary job completed")
                record_job_run("daily_summary", "success")
            except Exception as e:
                logger.error(f"Daily summary job failed: {e}")
                record_job_run("daily_summary", "failed", str(e))

    scheduler.add_job(_daily_summary_job, CronTrigger(hour=15, minute=30, day_of_week="mon-fri", timezone=CST), id="daily_summary")
    register_job("daily_summary", "每日大盘报告", "每个交易日收盘后生成因子信号驱动的市场解读报告", "周一至周五 15:30 CST")

    _register_sync_jobs(scheduler, CST)

    register_scheduler(scheduler)
    scheduler.start()
    logger.info("Scheduler started")

    from .mcp_server import mcp as _mcp_server
    _mcp_server.streamable_http_app()
    async with _mcp_server.session_manager.run():
        logger.info("MCP streamable-http session manager started")

        yield

    scheduler.shutdown(wait=False)
    from .task_executor import shutdown_executor
    shutdown_executor()
    await close_db()
    task_store.main_loop = None
    logger.info("Database connection closed")


# ---- App ----

_cors_origins = os.environ.get("QUANTGPT_CORS_ORIGINS", "*")
_cors_list = [o.strip() for o in _cors_origins.split(",") if o.strip()]

app = FastAPI(
    title="QuantGPT API",
    version="2.9.0",
    description="QuantGPT — Agent-Native 因子研究平台。AI Agent 通过本 API 自主完成因子设计、回测、评分、诊断、反过拟合检测和 WQ BRAIN 提交。",
    docs_url=None,
    redoc_url=None,
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_list,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)

# ---- 基本面数据不可用 → 422（T15）----------------------------------------------
# 同步路由（因子对比等）里基本面取不到时不再变 500「内部错误」：给结构化 422，
# 中英双语 message + 字段清单。异步任务面在 routes/backtest_tasks.py 里直接把同一份
# 文案写进 task["error"]，两处共用 FundamentalDataUnavailable。
from .pit_fundamentals import FundamentalDataUnavailable


async def fundamental_data_unavailable_handler(request: Request, exc: FundamentalDataUnavailable) -> JSONResponse:
    logger.warning("基本面数据不可用: %s", exc)
    return JSONResponse(status_code=422, content=exc.to_dict())


app.add_exception_handler(FundamentalDataUnavailable, fundamental_data_unavailable_handler)  # type: ignore[arg-type]

# ---- T18c：业务异常分档 → HTTP 状态（计划_业务异常分档映射_v1.md §4.1/§4.2）----------
# 422 = 参数/区间/池不足（改输入才有用）；503 + Retry-After = 数据服务不可用或内存闸门
# （可重试）。`detail` 保持字符串：前端 toast 读的就是它。未归因异常仍走 500 通用文案，
# 任务面在 routes/backtest_tasks.py 里写 task["error"] + task["error_code"] + traceback_id。
from .error_taxonomy import BusinessError


async def business_error_handler(request: Request, exc: BusinessError) -> JSONResponse:
    log = logger.info if exc.http_status == 422 else logger.warning
    log("业务异常 %s → HTTP %s: %s", exc.code, exc.http_status, exc.zh)
    return JSONResponse(
        status_code=exc.http_status,
        content=exc.to_dict(),
        headers=exc.response_headers(),
    )


app.add_exception_handler(BusinessError, business_error_handler)  # type: ignore[arg-type]

# Register route modules
from .routes.admin import router as admin_router
from .routes.backtest_tasks import router as backtest_tasks_router
from .routes.comparison import router as comparison_router
from .routes.composite import router as composite_router
from .routes.data_health import router as data_health_router
from .routes.daily_summary import router as daily_summary_router
from .routes.eval_profiles import router as eval_profiles_router
from .routes.factor_library import legacy_router as factor_library_legacy_router
from .routes.factor_library import router as factor_library_router
from .routes.factor_library import task_router as factor_task_router
from .routes.factor_values import router as factor_values_router
from .routes.feedback import router as feedback_router
from .routes.iteration_routes import router as iteration_router
from .routes.pit import router as pit_router
from .routes.sessions import router as sessions_router
from .routes.wq_brain import router as wq_brain_router
from .routes.wq_brain_batch import router as wq_brain_batch_router

app.include_router(sessions_router)
app.include_router(admin_router)
app.include_router(factor_library_router)
app.include_router(factor_library_legacy_router)  # T11: 旧前缀 /api/v1/factor-library 保留兼容
app.include_router(factor_task_router)             # T11: POST /api/v1/tasks/{task_id}/save_factor
app.include_router(composite_router)
app.include_router(comparison_router)
app.include_router(daily_summary_router)
app.include_router(backtest_tasks_router)
app.include_router(iteration_router)
app.include_router(feedback_router)
app.include_router(data_health_router)
app.include_router(pit_router)                   # T31: /api/v1/pit/{status,catalog}
app.include_router(eval_profiles_router)      # T22(P2): /api/v1/eval-profiles
app.include_router(factor_values_router)
app.include_router(wq_brain_router)
app.include_router(wq_brain_batch_router)


# ---- robots.txt ----

_ROBOTS_TXT = """\
User-agent: *
Disallow: /api/
Disallow: /mcp/
Disallow: /mcp-sse/
Allow: /
"""


@app.get("/robots.txt")
async def robots_txt():
    return HTMLResponse(content=_ROBOTS_TXT, media_type="text/plain")


# ---- SPA static files (production: serve frontend/dist) ----

_FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"


def _mount_spa():
    if not _FRONTEND_DIST.is_dir():
        return

    assets_dir = _FRONTEND_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

    _index_html = _FRONTEND_DIST / "index.html"

    @app.get("/{full_path:path}")
    async def spa_fallback(request: Request, full_path: str):
        from fastapi import HTTPException
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        if full_path and not full_path.startswith("."):
            static_file = (_FRONTEND_DIST / full_path).resolve()
            if static_file.is_file() and static_file.is_relative_to(_FRONTEND_DIST.resolve()):
                from fastapi.responses import FileResponse
                return FileResponse(str(static_file))
        if _index_html.is_file():
            return HTMLResponse(_index_html.read_text(encoding="utf-8"))
        raise HTTPException(status_code=404, detail="Frontend not built")


# ---- Mount MCP at /mcp (both streamable-http and SSE) ----
from .mcp_server import mcp as _mcp_server

_mcp_app = _mcp_server.streamable_http_app()
_mcp_sse_app = _mcp_server.sse_app()
app.mount("/mcp", _mcp_app)
app.mount("/mcp-sse", _mcp_sse_app)

# ---- Serve chart images for email reports ----
_CHARTS_DIR = Path(__file__).resolve().parent.parent / "reports" / "charts"
_CHARTS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/charts", StaticFiles(directory=str(_CHARTS_DIR)), name="charts")


@app.middleware("http")
async def _mcp_path_rewrite(request: Request, call_next):
    if request.url.path == "/mcp":
        request.scope["path"] = "/mcp/"
    return await call_next(request)


_mount_spa()
