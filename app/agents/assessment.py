from __future__ import annotations

import logging
from typing import Any

from app.agents.base import BaseAgent
from app.core.events import Event, EventType

logger = logging.getLogger(__name__)

WEAKNESS_THRESHOLD = 0.3
WEAKNESS_MIN_ATTEMPTS = 3


class AssessmentAgent(BaseAgent):
    def __init__(
        self,
        *args: Any,
        weakness_threshold: float = WEAKNESS_THRESHOLD,
        weakness_min_attempts: int = WEAKNESS_MIN_ATTEMPTS,
        **kwargs: Any,
    ) -> None:
        self._weakness_threshold = weakness_threshold
        self._weakness_min_attempts = weakness_min_attempts
        super().__init__(*args, **kwargs)

    @property
    def subscribed_events(self) -> list[EventType]:
        return [EventType.STUDENT_SUBMISSION, EventType.STUDENT_QUESTION]

    async def handle_event(self, event: Event) -> None:
        if event.type is EventType.STUDENT_SUBMISSION:
            await self._handle_submission(event)
        elif event.type is EventType.STUDENT_QUESTION:
            await self._handle_question(event)
        else:
            logger.warning("unhandled event type: %s",event.type)

    async def _handle_submission(self, event: Event) -> None:
        learner_id = event.learner_id
        knowledge_id = event.data.get("knowledge_id")
        if not knowledge_id:
            logger.warning("submission missing knowledge_id; learner=%s", learner_id)
            return

        if "is_correct" not in event.data:
            logger.warning(
                "submission missing is_correct, defaulting to False; learner=%s kp=%s",
                learner_id,
                knowledge_id,
            )
        is_correct = bool(event.data.get("is_correct", False))
        cid = event.correlation_id
        # 同一道题的重复作答只算练习：学生已经看过答案/解析，再答对不能
        # 作为掌握度提升的证据。计数仍然更新，连错判定与提示升级依赖它。
        counts_toward_mastery = bool(event.data.get("counts_toward_mastery", True))

        model = self.get_learner_model(learner_id)
        if counts_toward_mastery:
            state = model.update_mastery(knowledge_id, is_correct)
        else:
            state = model.record_attempt(knowledge_id, is_correct)

        await self.emit(
            EventType.MASTERY_UPDATED,
            learner_id,
            {
                "knowledge_id": knowledge_id,
                "mastery": round(state.mastery, 4),
                "level": state.level.value,
                "attempts": state.attempts,
                "streak": state.streak,
                "confidence": round(state.confidence, 4),
                "is_correct": is_correct,
            },
            correlation_id=cid,
        )

        if state.mastery < self._weakness_threshold and state.attempts >= self._weakness_min_attempts:
            await self.emit(
                EventType.WEAKNESS_DETECTED,
                learner_id,
                {
                    "knowledge_id": knowledge_id,
                    "mastery": round(state.mastery, 4),
                    "attempts": state.attempts,
                    "suggestion": "需要回到前置知识点复习",
                },
                correlation_id=cid,
            )

        await self.emit(
            EventType.ASSESSMENT_COMPLETE,
            learner_id,
            {
                "knowledge_id": knowledge_id,
                "is_correct": is_correct,
                "mastery": round(state.mastery, 4),
                "level": state.level.value,
                "overall_progress": model.get_overall_progress(),
                # 透传「这条链路在数据库事务里」，Tutor 据此禁止发起 LLM 调用。
                "in_submission": bool(event.data.get("in_submission", False)),
            },
            correlation_id=cid,
        )

    async def _handle_question(self, event: Event) -> None:
        learner_id = event.learner_id
        knowledge_id = event.data.get("knowledge_id", "general")
        model = self.get_learner_model(learner_id)
        state = model.peek_state(knowledge_id)
        mastery = state.mastery if state else model.bkt.p_init
        level = state.level.value if state else "not_started"

        await self.emit(
            EventType.ASSESSMENT_COMPLETE,
            learner_id,
            {
                "knowledge_id": knowledge_id,
                "question": event.data.get("question", ""),
                "is_correct": None,
                "mastery": round(mastery, 4),
                "level": level,
                "context": "student_question",
                "overall_progress": model.get_overall_progress(),
                # 透传对话历史：Tutor 只订阅 assessment.complete，收不到原始事件
                "history": event.data.get("history") or [],
                # 透传 RAG 检索结果，Tutor 用它组织回答并回填引用
                "retrieved": event.data.get("retrieved") or [],
            },
            correlation_id=event.correlation_id,
        )
