"""后台任务的数据模型。

任务表是**事务性 outbox**：任务和业务数据在同一个数据库事务里写入，
所以不会出现「提交成功但任务丢了」；worker 再从表里抢占执行。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.timeutil import utcnow

PENDING = "pending"
RUNNING = "running"
DONE = "done"
DEAD = "dead"

TERMINAL_STATUSES = frozenset({DONE, DEAD})


@dataclass
class JobRecord:
    id: str
    kind: str
    payload: dict[str, Any]
    status: str = PENDING
    attempts: int = 0
    max_attempts: int = 3
    run_after: datetime = field(default_factory=utcnow)
    locked_at: datetime | None = None
    error: str | None = None
    dedupe_key: str | None = None
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)

    @classmethod
    def new(
        cls,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        run_after: datetime | None = None,
        max_attempts: int = 3,
        dedupe_key: str | None = None,
    ) -> JobRecord:
        now = utcnow()
        return cls(
            id=uuid.uuid4().hex,
            kind=kind,
            payload=payload or {},
            run_after=run_after or now,
            max_attempts=max(1, max_attempts),
            dedupe_key=dedupe_key,
            created_at=now,
            updated_at=now,
        )


# 任务类型常量：字符串集中定义，避免 handler 注册和入队两边写错
KIND_LLM_ENRICHMENT = "llm_enrichment"
KIND_DUE_REVIEW = "due_review_notification"
KIND_REVIEW_TIMEOUT = "review_timeout"
