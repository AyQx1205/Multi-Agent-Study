"""LangGraph checkpointer 的装配与降级。

默认 `InMemorySaver`（进程内、零依赖）；配置成 `postgres` 时换成
`AsyncPostgresSaver`，让"挂起 → 进程重启 → 恢复"真的成立。

**Windows 注意**：psycopg 的异步连接不支持 ProactorEventLoop（Windows 默认）。
所以 `LANGGRAPH_CHECKPOINTER=postgres` 时，`app/api/main.py` 会在导入期把事件
循环策略切到 Selector；如果切不了（例如宿主先建了循环），这里会捕获异常并
回退内存，不会让整个服务起不来。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from app.config import Settings

logger = logging.getLogger(__name__)

MEMORY = "memory"
POSTGRES = "postgres"

CheckpointerCloser = Callable[[], Awaitable[None]]


async def open_checkpointer(
    settings: Settings,
) -> tuple[Any, CheckpointerCloser | None, str]:
    """返回 (checkpointer, closer, mode)；失败一律降级为内存。"""
    mode = (settings.langgraph_checkpointer or MEMORY).strip().lower()
    if mode != POSTGRES:
        return InMemorySaver(), None, MEMORY

    dsn = (settings.langgraph_checkpointer_dsn or settings.database_url or "").strip()
    if not dsn:
        logger.warning("LANGGRAPH_CHECKPOINTER=postgres 但缺少 DSN，回退内存 checkpointer")
        return InMemorySaver(), None, MEMORY

    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg_pool import AsyncConnectionPool
    except ImportError:
        logger.warning("未安装 langgraph-checkpoint-postgres，回退内存 checkpointer")
        return InMemorySaver(), None, MEMORY

    pool = AsyncConnectionPool(
        conninfo=dsn,
        max_size=4,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0},
    )
    try:
        await pool.open(wait=True, timeout=10)
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
    except Exception:
        logger.exception("Postgres checkpointer 初始化失败，回退内存 checkpointer")
        with suppress(Exception):
            await pool.close()
        return InMemorySaver(), None, MEMORY

    async def closer() -> None:
        await pool.close()

    logger.info("checkpointer: postgres")
    return saver, closer, POSTGRES
