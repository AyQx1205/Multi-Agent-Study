from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.core.timeutil import ensure_utc, utcnow
from app.metrics import metrics

logger = logging.getLogger(__name__)

MAX_DEPTH = 20
HISTORY_LIMIT = 1000

# 深度必须是「每条事件链自己的。」实例级计数器会被并发链共享：
# 几个学生同时答题就能把总计数顶到上限，导致正常事件被丢弃。
_DEPTH: ContextVar[int] = ContextVar("event_bus_depth", default=0)

class EventType(str, Enum):
    # 学生输入
    STUDENT_SUBMISSION = "student.submission"
    STUDENT_QUESTION = "student.question"
    STUDENT_MESSAGE = "student.message"

    # 评估
    MASTERY_UPDATED = "assessment.mastery_updated"
    WEAKNESS_DETECTED = "assessment.weakness_detected"
    ASSESSMENT_COMPLETE = "assessment.complete"

    # 教学
    TEACHING_RESPONSE = "tutor.teaching_response"
    HINT_NEEDED = "tutor.hint_needed"
    DIFFICULTY_ADJUSTED = "tutor.difficulty_adjusted"

    # 课程
    PATH_UPDATED = "curriculum.path_updated"
    NEXT_TOPIC = "curriculum.next_topic"
    REVIEW_SCHEDULED = "curriculum.review_scheduled"

    # 提示
    HINT_RESPONSE = "hint.response"

    # 互动
    ENGAGEMENT_ALERT = "engagement.alert"
    ENCOURAGEMENT = "engagement.encouragement"
    PACE_ADJUSTMENT = "engagement.pace_adjustment"

    # 工具调用（function calling）审计
    TOOL_INVOKED = "tool.invoked"

    # 人在环（human-in-the-loop）复核
    REVIEW_REQUESTED = "review.requested"
    REVIEW_DECIDED = "review.decided"

class Event(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: EventType = Field(description="事件类型")
    source: str = Field(description="事件来源")
    learner_id: str = Field(description="学习者ID")
    timestamp: datetime = Field(default_factory=utcnow,description="事件时间戳")
    data: dict[str, Any] = Field(default_factory=dict,description="事件数据")
    correlation_id: str | None = Field(None,description="事件关联ID")

    @field_validator("timestamp")
    @classmethod
    def _normalize_timestamp(cls, value: datetime) -> datetime:
        """入口统一成 aware UTC：naive 输入也按 UTC 解释。"""
        return ensure_utc(value) or utcnow()

EventHandler = Callable[[Event], Awaitable[None]]

class EventBus:
    def __init__(self) -> None:
        self._subscribers: dict[EventType, list[EventHandler]] = {}
        self._history: list[Event] = []
        self._lock = asyncio.Lock()
        # 订阅全部事件类型的 handler（例如「收集本次提交的完整事件链」）。
        self._all_handlers: list[EventHandler] = []
        # 同步提交期间，该 correlation 下的嵌套事件也必须把错误传回事务边界。
        self._strict_correlations: set[str] = set()

    def subscribe(self, event_type: EventType, handler: EventHandler) -> None:
        self._subscribers.setdefault(event_type, []).append(handler)
        logger.debug("subscribed %s -> %s", event_type.value, getattr(handler, "__name__", handler))

    def unsubscribe(self, event_type: EventType, handler: EventHandler) -> None:
        handlers = self._subscribers.get(event_type)
        if handlers and handler in handlers:
            handlers.remove(handler)

    def subscribe_all(self, handler: EventHandler) -> None:
        """订阅所有事件类型（用于一次请求内收集完整事件链）。"""
        if handler not in self._all_handlers:
            self._all_handlers.append(handler)

    def unsubscribe_all(self, handler: EventHandler) -> None:
        if handler in self._all_handlers:
            self._all_handlers.remove(handler)

    def begin_strict(self, correlation_id: str) -> None:
        self._strict_correlations.add(correlation_id)

    def end_strict(self, correlation_id: str) -> None:
        self._strict_correlations.discard(correlation_id)

    async def publish(self, event: Event, *, raise_errors: bool = False) -> None:
        strict = raise_errors or (
            event.correlation_id is not None
            and event.correlation_id in self._strict_correlations
        )
        if _DEPTH.get() >= MAX_DEPTH:
            if strict:
                raise RuntimeError("event depth limit reached during submission")
            logger.error(
                "event depth limit reached (%s); drop %s from %s",
                MAX_DEPTH,
                event.type.value,
                event.source,
            )
            metrics.inc("events_dropped_total", reason="depth_limit", type=event.type.value)
            return

        async with self._lock:
            self._history.append(event)
            if len(self._history) > HISTORY_LIMIT:
                del self._history[:len(self._history) - HISTORY_LIMIT]
        metrics.inc("events_published_total", type=event.type.value)

        handlers = list(self._subscribers.get(event.type, [])) + list(self._all_handlers)
        if not handlers:
            logger.debug("no handler for %s", event.type.value)
            return

        depth = _DEPTH.get()
        token = _DEPTH.set(depth + 1)
        try:
            results = await asyncio.gather(
                *(self._safe_call(h, event) for h in handlers)
            )
            if strict:
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
        finally:
            _DEPTH.reset(token)

    async def _safe_call(
        self, handler: EventHandler, event: Event
    ) -> BaseException | None:
        try:
            await handler(event)
            return None
        except Exception as exc:
            logger.exception(
                "handler error: %s -> %s", event.type.value, getattr(handler, "__name__", handler)
            )
            return exc

    def get_history(
            self,
            learner_id: str | None = None,
            event_type: EventType | None = None,
            correlation_id: str | None = None,
            limit: int = 50,
        ) -> list[Event]:
            events = self._history
            if learner_id:
                events = [e for e in events if e.learner_id == learner_id]
            if event_type:
                events = [e for e in events if e.type == event_type]
            if correlation_id:
                events = [e for e in events if e.correlation_id == correlation_id]
            if limit <= 0:
                return []
            return events[-limit:]

    def clear_history(self) -> None:
        self._history.clear()
