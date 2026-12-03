from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.auth import router as auth_router
from app.api.routes import router
from app.api.ws import ws_router
from app.config import Settings, get_settings
from app.content import build_junior_math_graph, build_junior_math_questions
from app.jobs import JobRunner
from app.llm.client import MockLLM, OpenAICompatibleLLM
from app.maintenance import maintenance_loop
from app.orchestration.checkpoint import open_checkpointer
from app.orchestrator import AgentOrchestrator
from app.rag import build_index as build_rag_index
from app.rate_limit import SlidingWindowLimiter
from app.store import SqliteStore
from app.store_base import SqliteStoreAdapter
from app.store_postgres import PostgresStore
from app.ws_manager import manager

_logger = logging.getLogger(__name__)

# psycopg 的异步连接不支持 Windows 的 ProactorEventLoop；只有显式要求用
# Postgres checkpointer 时才切换循环策略（必须在 uvicorn 建循环之前执行）。
if sys.platform == "win32" and os.getenv("LANGGRAPH_CHECKPOINTER", "").lower() == "postgres":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    _logger.info("win32: 已切换 SelectorEventLoop 以支持 Postgres checkpointer")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)


def build_llm(settings: Settings) -> Any:
    """构造 LLM。MOCK_LLM=false 却拿不到 key 时**直接失败**。

    之前这里会打一条 warning 然后退回 MockLLM：生产环境会静默返回罐头话术，
    日志里除了启动那一行完全看不出来，属于最危险的一类配置错误。
    """
    if settings.mock_llm:
        return MockLLM()
    if not settings.llm_api_key:
        raise RuntimeError(
            "MOCK_LLM=false 但 LLM_API_KEY 为空。请配置 LLM_API_KEY / DASHSCOPE_API_KEY，"
            "或显式设置 MOCK_LLM=true 使用离线 Mock 模型。"
        )
    return OpenAICompatibleLLM(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=settings.llm_model,
        timeout=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
        retry_backoff=settings.llm_retry_backoff_seconds,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()

    if settings.database_url:
        store = await PostgresStore.connect(
            settings.database_url,
            min_size=settings.db_pool_min,
            max_size=settings.db_pool_max,
            apply_schema=settings.auto_apply_schema,
        )
        logger.info("persistence: postgres")
    else:
        store = SqliteStoreAdapter(
            SqliteStore(
                settings.sqlite_path,
                apply_schema=settings.auto_apply_schema,
            )
        )
        logger.info("persistence: sqlite (%s)", settings.sqlite_path)

    graph = build_junior_math_graph()
    seed_questions = build_junior_math_questions()
    changed = await store.seed_questions(seed_questions)
    if changed:
        logger.info(
            "content ready: %d knowledge nodes, %d/%d questions written",
            len(graph.nodes),
            changed,
            len(seed_questions),
        )
    else:
        logger.info(
            "content ready: %d knowledge nodes, %d questions unchanged",
            len(graph.nodes),
            len(seed_questions),
        )

    llm = build_llm(settings)
    app.state.llm_mode = "mock" if isinstance(llm, MockLLM) else settings.llm_model
    app.state.rate_limiter = SlidingWindowLimiter()
    rag_index = build_rag_index(seed_questions, graph)
    checkpointer, close_checkpointer, checkpointer_mode = await open_checkpointer(settings)
    app.state.checkpointer_mode = checkpointer_mode
    app.state.orchestrator = AgentOrchestrator(
        llm=llm,
        settings=settings,
        store=store,
        graph=graph,
        rag_index=rag_index,
        checkpointer=checkpointer,
    )
    watcher = asyncio.create_task(app.state.orchestrator.engagement.start_idle_watcher())
    maintenance = asyncio.create_task(
        maintenance_loop(store, settings, manager)
    )
    # 后台任务 worker：任务由业务事务写入 outbox，这里负责抢占与重试
    job_runner = JobRunner(
        store,
        app.state.orchestrator.job_handlers(),
        batch_size=settings.job_batch_size,
        retry_backoff_seconds=settings.job_retry_backoff_seconds,
        stale_after_seconds=settings.job_stale_after_seconds,
    )
    app.state.job_runner = job_runner
    worker: asyncio.Task[None] | None = None
    if settings.jobs_enabled:
        worker = asyncio.create_task(
            job_runner.run_forever(settings.job_worker_interval_seconds)
        )
    logger.info("orchestrator ready (llm=%s)", "mock" if isinstance(llm, MockLLM) else settings.llm_model)
    try:
        yield
    finally:
        watcher.cancel()
        maintenance.cancel()
        if worker is not None:
            worker.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
        with suppress(asyncio.CancelledError):
            await maintenance
        if worker is not None:
            with suppress(asyncio.CancelledError):
                await worker
        if hasattr(llm, "aclose"):
            await llm.aclose()
        if close_checkpointer is not None:
            with suppress(Exception):
                await close_checkpointer()
        await store.close()
        logger.info("orchestrator stopped")


app = FastAPI(title="multi-agent-lite", version="0.1.0", lifespan=lifespan)
_cors_origins = list(get_settings().cors_origins)
if "*" in _cors_origins:
    raise RuntimeError("CORS_ORIGINS must list explicit origins, not '*'")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Platform-Token"],
)
app.include_router(auth_router)
app.include_router(router)
app.include_router(ws_router)

# ── 前端（web/ 构建产物）──
# `npm run build` 会把产物写到 app/static/app；这里挂到 /app 并提供 SPA 回退，
# 这样浏览器刷新 /app/practice/xxx 也不会 404，且与 API 同源、无需 CORS。
_WEB_DIST = Path(__file__).resolve().parents[1] / "static" / "app"
if (_WEB_DIST / "index.html").exists():
    app.mount(
        "/app/assets",
        StaticFiles(directory=_WEB_DIST / "assets"),
        name="web-assets",
    )

    @app.get("/app", include_in_schema=False)
    @app.get("/app/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str = "") -> FileResponse:
        # 静态文件直接给文件，其余（前端路由）统一回 index.html
        candidate = (_WEB_DIST / full_path).resolve()
        if full_path and candidate.is_file() and _WEB_DIST in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(_WEB_DIST / "index.html")

    logger.info("web ui mounted at /app (%s)", _WEB_DIST)
