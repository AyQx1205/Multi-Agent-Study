"""人在环（HITL）的复核任务。

LangGraph 的 `interrupt()` 负责「把流程挂起」，这张表负责「人做什么、做完了没」：
- 挂起时落一条 `pending`，老师端能看到；
- 老师 approve/edit/reject 之后，更新状态并把最终内容交给流程继续。

**为什么要单独一张表**：图执行器（checkpointer）可能只在进程内（InMemorySaver），
而人的决策要跨进程、可审计、可查询。所以图的 checkpoint 和人的任务分离，
恢复时优先用图恢复，图状态丢了也能用 `payload` 里的草稿兜底。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.timeutil import utcnow

PENDING = "pending"
APPROVED = "approved"
EDITED = "edited"
REJECTED = "rejected"
TIMEOUT = "timeout"

DECIDED_STATUSES = frozenset({APPROVED, EDITED, REJECTED, TIMEOUT})


@dataclass
class ReviewTask:
    id: str
    run_id: str
    learner_id: str
    kind: str
    status: str
    payload: dict[str, Any]
    created_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    decision: str | None = None
    final_content: str | None = None

    @classmethod
    def new(
        cls,
        *,
        run_id: str,
        learner_id: str,
        payload: dict[str, Any],
        kind: str = "tutor_answer",
    ) -> ReviewTask:
        return cls(
            id=uuid.uuid4().hex,
            run_id=run_id,
            learner_id=learner_id,
            kind=kind,
            status=PENDING,
            payload=payload,
            created_at=utcnow(),
        )

    @property
    def is_pending(self) -> bool:
        return self.status == PENDING


@dataclass
class ReviewDecision:
    """老师的一次决策。"""

    decision: str  # approve | edit | reject
    content: str | None = None
    reviewer_id: str | None = None
    note: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
