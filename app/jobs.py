"""后台任务 worker：从数据库抢占任务、执行、重试、进死信。

设计要点：
- **事务性 outbox**：任务由业务事务一起写入（见 `submit_transaction` 的 `jobs` 参数），
  所以不会出现「提交成功但任务丢了」；
- **抢占而不是轮询全表**：`claim_jobs` 用 `FOR UPDATE SKIP LOCKED`（PG）/
  `BEGIN IMMEDIATE`（SQLite），多 worker 不会重复执行同一条；
- **崩溃自愈**：worker 挂掉后 `running` 的任务会在超时后被重新抢占；
  重试次数用尽的直接进 `dead`（死信），不会被无限重跑；
- **退避**：第 n 次失败后 `run_after = now + base * 2^(n-1)`。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from app.core.jobs import DEAD, DONE, JobRecord
from app.core.timeutil import ensure_utc, utcnow
from app.metrics import metrics

logger = logging.getLogger(__name__)

JobHandler = Callable[[dict[str, Any]], Awaitable[None]]


class JobRunner:
    def __init__(
        self,
        store: Any,
        handlers: dict[str, JobHandler],
        *,
        clock: Callable[[], datetime] | None = None,
        batch_size: int = 10,
        retry_backoff_seconds: float = 5.0,
        stale_after_seconds: int = 600,
    ) -> None:
        self.store = store
        self.handlers = dict(handlers)
        self._clock = clock or utcnow
        self.batch_size = max(1, batch_size)
        self.retry_backoff_seconds = max(0.1, retry_backoff_seconds)
        self.stale_after_seconds = max(30, stale_after_seconds)

    def register(self, kind: str, handler: JobHandler) -> None:
        self.handlers[kind] = handler

    async def run_once(self) -> int:
        """抢占并处理一批任务，返回处理条数（含失败/重试）。"""
        now = ensure_utc(self._clock()) or utcnow()
        jobs = await self.store.claim_jobs(
            self.batch_size, now, self.stale_after_seconds
        )
        if not jobs:
            return 0

        processed = 0
        for job in jobs:
            processed += 1
            handler = self.handlers.get(job.kind)
            try:
                if handler is None:
                    raise RuntimeError(f"no handler registered for job kind: {job.kind}")
                await handler(job.payload)
            except Exception as exc:
                await self._handle_failure(job, exc, now)
            else:
                await self.store.finish_job(job.id, DONE)
                metrics.inc("jobs_processed_total", kind=job.kind, result="done")
        return processed

    async def _handle_failure(
        self, job: JobRecord, exc: Exception, now: datetime
    ) -> None:
        detail = f"{type(exc).__name__}: {exc}"[:500]
        if job.attempts >= job.max_attempts:
            await self.store.finish_job(job.id, DEAD, error=detail)
            metrics.inc("jobs_processed_total", kind=job.kind, result="dead")
            logger.error(
                "job %s (%s) 进入死信：attempts=%s err=%s",
                job.id,
                job.kind,
                job.attempts,
                detail,
            )
            return

        delay = self.retry_backoff_seconds * (2 ** max(0, job.attempts - 1))
        await self.store.reschedule_job(
            job.id,
            ensure_utc(now) + timedelta(seconds=delay),
            error=detail,
        )
        metrics.inc("jobs_processed_total", kind=job.kind, result="retry")
        logger.warning(
            "job %s (%s) 第 %s 次失败，%.1fs 后重试：%s",
            job.id,
            job.kind,
            job.attempts,
            delay,
            detail,
        )

    async def run_forever(self, interval_seconds: float = 2.0) -> None:
        """后台循环：没有任务时休眠，有任务时立刻继续下一批。"""
        interval = max(0.05, interval_seconds)
        while True:
            try:
                processed = await self.run_once()
                await asyncio.sleep(0.05 if processed else interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("job worker tick failed")
                await asyncio.sleep(interval)
